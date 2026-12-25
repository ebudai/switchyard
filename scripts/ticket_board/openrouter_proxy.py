"""Loopback proxy between a Hermes pane on a `:free` OpenRouter model and OpenRouter (SYRD-1091).

It is the only process that holds the key, so what it does not forward is not spent. Beyond `claude_sdk_proxy`, which
it extends, it

* serves only connections the pane's own Hermes process owns (`zai_proxy.owned_by`);
* forwards one thing: a chat request for the role's declared model, rebuilt from the fields in `FORWARDED`. Another
  model is refused, whoever in Hermes asks for it -- a helper task, a tool, `/model` -- and what OpenRouter charges for
  beside the model (plugins, its server tools, a list of other models) never leaves;
* keeps to the role's part of the requests a minute, where the host shares them out (`openrouter_free.pace`);
* waits out a full provider and the per-minute limit itself, and answers what no wait ends with `FINAL`, which Hermes
  does not send again;
* records each refusal and each answer for the board's hold (`openrouter_free.record_path`).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import random
import select
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from . import claude_sdk_proxy, openrouter_free, zai_proxy

UPSTREAM = "https://openrouter.ai/api"
CHAT_PATH, MODELS_PATH, KEY_PATH = "/v1/chat/completions", "/v1/models", "/v1/key"
#: OpenRouter sends a comment every few seconds while a model works, so this much silence is a lost connection.
UPSTREAM_TIMEOUT_SECONDS = 600.0
KEY_TIMEOUT_SECONDS = 8.0
#: How long one request waits for a busy provider in all. Hermes gives a loopback request 30 minutes (0.15.2).
WAIT_LIMIT_SECONDS = 25 * 60.0
FIRST_DELAY_SECONDS, MAX_DELAY_SECONDS = 5.0, 120.0
MOST_WAITS = 500  # kept in the record, from which a round's time lost waiting is added up
#: The day's counter is read again this long after the last reading, and only when requests went since, or a new day began.
COUNTER_SECONDS = 300.0
#: The answer to a request that is over for good. To Hermes (0.15.2, `agent/error_classifier.py`) a 422 is an error that
#: no retry mends; it sends a 429, a 5xx and an unknown 404 again, and adds advice about credits or the key to 401-403.
FINAL = 422
#: What Hermes may act on itself, by shortening the conversation and asking again.
HERMES_ACTS = frozenset({400, 413})
#: How long Hermes has to send nothing more after such an answer to the turn's own request before the pane is said to be
#: idle: it runs no hook for a turn that ends there. It pauses 2 s before it sends a shortened conversation.
DEAD_TURN_SECONDS, SHORTENING_SECONDS = 1.0, 10.0

#: The request fields that go on. None names a model or buys anything; every other one is left out.
FORWARDED = frozenset({
    "messages", "tools", "tool_choice", "parallel_tool_calls", "stream", "stream_options", "temperature", "top_p",
    "top_k", "top_a", "min_p", "max_tokens", "max_completion_tokens", "stop", "seed", "frequency_penalty",
    "presence_penalty", "repetition_penalty", "logit_bias", "logprobs", "top_logprobs", "response_format",
    "structured_outputs", "reasoning", "reasoning_effort", "include_reasoning", "verbosity", "usage", "user", "provider",
})


def account_of_key(key: str) -> str:
    """What the board calls the account: a hash, so roles with the same key are seen to share it."""
    return "openrouter:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _error(message: str, status: int) -> bytes:
    return json.dumps({"error": {"message": message, "code": status}}).encode("utf-8")


class Refused(Exception):
    """Why this proxy does not forward a request."""


class OpenRouterProxy(claude_sdk_proxy.LoopbackAuthProxy):
    def __init__(self, *, key: str, owner_pid: int, owner_start: int, model: str, record_path: Path | None,
                 upstream: str = UPSTREAM, provider: Mapping[str, Any] | None = None, effort: str = "",
                 turn_over: Callable[[], None] | None = None, wait_limit: float = WAIT_LIMIT_SECONDS) -> None:
        if not openrouter_free.is_free_model(model):
            raise ValueError(f"{model!r} is not a free OpenRouter model")
        super().__init__(real_api_key=key, upstream_base_url=upstream)
        self.model, self.owner_pid, self.provider, self.effort = model, owner_pid, dict(provider or {}), effort
        self.turn_over, self.wait_limit, self.path = turn_over, wait_limit, record_path
        self._lock = threading.Lock()
        self._sent = 0  # requests taken from Hermes
        self._open = 0  # of those, how many have no answer yet
        #: The latest request with tools, a turn's own, and how long after its refusal the turn is over; None: not refused.
        self._turn_request, self._over_after = 0, None
        self._starts: list[float] = []  # when the last minute's requests went
        self._counted = -1  # of those, how many when the day's counter was last read
        self._listed: bytes | None = None
        self.record: dict[str, Any] = {
            "model": model, "account": account_of_key(key), "pane_pid": owner_pid, "pane_start_time": owner_start,
            "started_at": time.time(), "refused": None, "answered": None, "waiting": None, "waits": [], "last_refusal": "",
            "free_requests": None}

    def start(self) -> None:
        super().start()
        self._note()
        threading.Thread(target=self._keep_count, daemon=True).start()

    # -- the record and the day's counter

    def _note(self, **parts: Any) -> None:
        with self._lock:
            self.record.update(parts, updated_at=time.time())
            if self.path is not None:
                try:
                    openrouter_free.write_record(self.path, self.record)
                except OSError:
                    pass  # never in the way of the model's answer

    def _connect(self, timeout: float) -> http.client.HTTPConnection:
        secure = self._upstream_scheme == "https"
        return (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(
            self._upstream_host, self._upstream_port, timeout=timeout)

    def _get(self, path: str, *, key: bool) -> Any:
        conn = self._connect(KEY_TIMEOUT_SECONDS)
        try:
            conn.request("GET", self._upstream_prefix + path, headers={
                "Accept": "application/json", **({"Authorization": f"Bearer {self._real_api_key}"} if key else {})})
            resp = conn.getresponse()
            raw = resp.read()
            return json.loads(raw) if resp.status == 200 else None
        except (OSError, http.client.HTTPException, ValueError):
            return None
        finally:
            conn.close()

    def read_counter(self) -> None:
        """OpenRouter's own count of the day's free requests. It asks no model."""
        sent = self._sent
        counter = openrouter_free.free_requests(self._get(KEY_PATH, key=True), now=time.time())
        if counter is not None:
            self._counted = sent
            self._note(free_requests=counter)

    def count_is_old(self, now: float) -> bool:
        last = (self.record.get("free_requests") or {}).get("read_at")
        return last is None or openrouter_free.next_utc_day(last) != openrouter_free.next_utc_day(now) \
            or self._sent != self._counted and now - last >= COUNTER_SECONDS

    def _keep_count(self) -> None:
        while True:
            if self.count_is_old(time.time()):
                self.read_counter()
            time.sleep(COUNTER_SECONDS / 5)

    # -- what may go

    def checked(self, asked: Any) -> tuple[bytes, bool]:
        """`(body, streams)` to forward, or Refused."""
        if not isinstance(asked, dict):
            raise Refused("the request is not a JSON object")
        if asked.get("model") != self.model:
            raise Refused(f"this role runs only its declared free model {self.model}, not {str(asked.get('model'))[:80]!r}")
        if not isinstance(asked.get("messages"), list):
            raise Refused("the request has no messages")
        tools = asked.get("tools")
        if tools and (not isinstance(tools, list)
                      or any(not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools)):
            raise Refused("only Hermes's own function tools may go; OpenRouter's server tools cost money")
        for message in asked["messages"]:
            parts = message.get("content") if isinstance(message, dict) else None
            if isinstance(parts, list) and any(isinstance(part, dict) and part.get("type") == "file" for part in parts):
                raise Refused("a file in a message may not go; OpenRouter reads a PDF with a service that costs money")
        body = {"model": self.model, **{name: value for name, value in asked.items() if name in FORWARDED}}
        if self.provider:
            body["provider"] = {**self.provider, **(body["provider"] if isinstance(body.get("provider"), dict) else {})}
        if self.effort and tools and "reasoning" not in body and "reasoning_effort" not in body:
            # To an endpoint that is not openrouter.ai Hermes sends no effort. Its helper calls, which have no tools, get none.
            body["reasoning"] = {"enabled": False} if self.effort == "none" else {"enabled": True, "effort": self.effort}
        return json.dumps(body).encode("utf-8"), body.get("stream") is True

    def handle(self, handler: Any) -> None:
        raw = handler._read_request_body()
        path = handler.path.split("?", 1)[0]
        if not zai_proxy.owned_by(self.owner_pid, handler.client_address[1], self.port):
            self._answer(handler, 403, _error("only this pane's own Hermes process may use this role's OpenRouter key", 403))
        elif handler.command == "GET" and path == MODELS_PATH:
            self._models(handler)
        elif handler.command != "POST" or path != CHAT_PATH:
            self._answer(handler, 404, _error("this role's OpenRouter address takes only chat requests", 404))
        else:
            self._chat(handler, raw)

    def _chat(self, handler: Any, raw: bytes) -> None:
        try:
            asked = json.loads(raw)
        except ValueError:
            asked = None
        # A helper call has no tools, and its refusal ends no turn.
        turns_own = isinstance(asked, dict) and bool(asked.get("tools"))
        with self._lock:
            self._sent += 1
            self._open += 1
            number = self._sent
            if turns_own:
                self._turn_request, self._over_after = number, None
        over_after = None
        try:
            try:
                body, streams = self.checked(asked)
            except Refused as exc:
                self._answer(handler, FINAL, _error(str(exc), FINAL))
                over_after = DEAD_TURN_SECONDS
            else:
                over_after = self._exchange(handler, body, streams)
        finally:
            with self._lock:
                self._open -= 1
                if turns_own and number == self._turn_request:
                    self._over_after = over_after
                sent, over_after = self._sent, self._over_after
        # Also after a helper call: it may be the shortening that did not help.
        if over_after is not None and self.turn_over is not None:
            threading.Thread(target=self._end_turn, args=(sent, over_after), daemon=True).start()

    @staticmethod
    def _answer(handler: Any, status: int, body: bytes) -> None:
        zai_proxy.ZaiProxy._answer(handler, status, body, retry=False)

    def _models(self, handler: Any) -> None:
        """OpenRouter's public entry for the declared model, from which Hermes takes its context."""
        if self._listed is None:
            listing = self._get(MODELS_PATH, key=False)
            data = listing.get("data") if isinstance(listing, dict) else None
            if not isinstance(data, list):
                self._answer(handler, 503, _error("OpenRouter's list of models could not be read", 503))
                return
            self._listed = json.dumps({"object": "list", "data": [
                {**entry, "object": "model"} for entry in data
                if isinstance(entry, dict) and entry.get("id") == self.model]}).encode("utf-8")
        self._answer(handler, 200, self._listed)

    # -- one request, for as long as it takes

    def _exchange(self, handler: Any, body: bytes, streams: bool) -> float | None:
        """How long after a refusal Hermes's turn is over, unless it sends more; None when it was answered or given up."""
        give_up, delay = time.monotonic() + self.wait_limit, FIRST_DELAY_SECONDS
        waiting_since: float | None = None
        try:
            while True:
                if not self._take_turn(handler):
                    return None  # Hermes gave this request up
                refusal = self._attempt(handler, body, streams)
                if refusal is None:
                    return None
                pause = refusal["delay"]
                if pause is None:
                    pause, delay = delay * random.uniform(0.8, 1.2), min(delay * 2, MAX_DELAY_SECONDS)
                if refusal["kind"] != openrouter_free.WAIT or time.monotonic() + pause > give_up:
                    break
                waiting_since = waiting_since or time.time()
                self._note(waiting={"since": waiting_since, "why": refusal["message"]})
                if not self._sleep(handler, pause):
                    return None  # Hermes gave this request up
        finally:
            if waiting_since is not None:
                with self._lock:
                    self.record["waits"] = [*self.record["waits"], [waiting_since, time.time()]][-MOST_WAITS:]
                self._note(waiting=None)
        return self._refuse(handler, refusal)

    def _take_turn(self, handler: Any) -> bool:
        """Wait until the role may send one more this minute; whether Hermes is still there."""
        while True:
            now = time.monotonic()
            most = openrouter_free.pace(self.path, now=time.time())
            with self._lock:
                self._starts = [at for at in self._starts if now - at < 60.0]
                if most is None or len(self._starts) < most:
                    self._starts.append(now)
                    return True
                pause = 60.0 - (now - self._starts[-most])
            if not self._sleep(handler, max(pause, 0.05)):
                return False

    @staticmethod
    def _sleep(handler: Any, seconds: float) -> bool:
        """Wait, unless Hermes closes the connection first; whether it is still there."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            readable, _, _ = select.select([handler.connection], [], [], min(left, 5.0))
            if readable:
                try:
                    if not handler.connection.recv(1, socket.MSG_PEEK):
                        return False
                except OSError:
                    return False
                time.sleep(min(left, 0.5))
        return True

    def _attempt(self, handler: Any, body: bytes, streams: bool) -> dict[str, Any] | None:
        """Send it once: None when Hermes has its answer, or the connection is past repair; else the refusal."""
        sent_at = time.time()
        conn = self._connect(UPSTREAM_TIMEOUT_SECONDS)
        try:
            try:
                conn.request("POST", self._upstream_prefix + CHAT_PATH, body=body, headers={
                    "Authorization": f"Bearer {self._real_api_key}", "Content-Type": "application/json",
                    "Accept": "text/event-stream" if streams else "application/json", "X-Title": "Hermes Agent"})
                resp = conn.getresponse()
                headers = dict(resp.getheaders())
                if "text/event-stream" not in str(resp.getheader("content-type") or "").lower():
                    data = resp.read()
                    error, status = self._read_error(data), resp.status
                    if status < 400 and error is None:
                        self._note(answered={"at": time.time(), "started_at": sent_at})
                        self._answer(handler, status, data)
                        return None
                    return openrouter_free.classify(status, headers, error, now=time.time())
                head, error = self._first_event(resp)
                if error is not None:
                    return openrouter_free.classify(resp.status, headers, error, now=time.time())
                if not head.strip():
                    raise http.client.IncompleteRead(head)
            except (OSError, http.client.HTTPException) as exc:
                return {"kind": openrouter_free.WAIT, "status": 502, "reset_at": None, "delay": None,
                        "message": f"{self._upstream_host} did not answer: {self._safe_error(str(exc) or type(exc).__name__)}"}
            self._note(answered={"at": time.time(), "started_at": sent_at})
            self._stream(handler, resp, head)
            return None
        finally:
            conn.close()

    @staticmethod
    def _read_error(data: bytes) -> dict[str, Any] | None:
        try:
            return openrouter_free.error_of(json.loads(data))
        except ValueError:
            return None

    def _first_event(self, resp: Any) -> tuple[bytes, dict[str, Any] | None]:
        """The stream up to its first event, and the error that event is: OpenRouter's comments come before it, and a
        provider can refuse after the 200."""
        head = b""
        while line := resp.readline(1 << 20):
            head += line
            if line.startswith(b"data:"):
                return head, self._read_error(line[5:])
        return head, None

    @staticmethod
    def _stream(handler: Any, resp: Any, head: bytes) -> None:
        handler.close_connection = True
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.send_header("Connection", "close")
            handler.end_headers()
            chunk = head
            while chunk:
                handler.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                handler.wfile.flush()
                chunk = resp.read1(65536)
            handler.wfile.write(b"0\r\n\r\n")
        except (OSError, http.client.HTTPException):
            pass  # a stream cut short: Hermes sees no end of it, and asks again itself

    def _refuse(self, handler: Any, refusal: dict[str, Any]) -> float:
        kind, now = refusal["kind"], time.time()
        self._note(last_refusal=f"HTTP {refusal['status']}: {refusal['message']}")
        if kind in (openrouter_free.DAY, openrouter_free.CREDIT):
            self._note(refused={"at": now, "kind": kind, "status": refusal["status"], "reset_at": refusal["reset_at"],
                                "message": refusal["message"]})
            self.read_counter()
            status, message = FINAL, openrouter_free.refusal_words(self.record["refused"], self.record["free_requests"], now=now)
        elif kind == openrouter_free.WAIT:
            status, message = FINAL, (f"OpenRouter's provider for {self.model} stayed busy (HTTP {refusal['status']}) for "
                                    f"{self.wait_limit / 60:.0f} minutes; the turn ends here")
        elif refusal["status"] in HERMES_ACTS:
            self._answer(handler, refusal["status"], _error(refusal["message"], refusal["status"]))
            return SHORTENING_SECONDS
        else:
            status, message = FINAL, f"OpenRouter refused (HTTP {refusal['status']}): {refusal['message']}"
        self._answer(handler, status, _error(message, status))
        return DEAD_TURN_SECONDS

    def _end_turn(self, number: int, after: float) -> None:
        time.sleep(after)
        with self._lock:
            over = self._sent == number and not self._open and self._over_after is not None
            if over:
                self._over_after = None
        if over and self.turn_over is not None:
            self.turn_over()
