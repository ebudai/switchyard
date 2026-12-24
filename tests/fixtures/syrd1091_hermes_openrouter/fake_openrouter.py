"""A stand-in for OpenRouter, and a proxy that records any other host asked for. Loopback only.

fake_openrouter.py OUT API_PORT PROXY_PORT : each request to OUT/api.jsonl and its body to OUT/req-NNN.json; anything
the proxy is asked for to OUT/other-hosts.jsonl. Words in the turn's last message choose the answer. The refusals are
the shapes openrouter.ai/docs gives ("Limits", "Errors and debugging", read 2026-12-24); the busy one is as the live
service answered that day.
"""
import http.server
import json
import pathlib
import socketserver
import sys
import threading
import time

OUT = pathlib.Path(sys.argv[1])
LOCK = threading.Lock()
COUNT = iter(range(100000))
SEEN = {}
USED = [12]


def refusals():
    now = time.time()
    day = (int(now) // 86400 + 1) * 86400

    def limited(name, reset):
        headers = {"X-RateLimit-Limit": "1000", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(reset * 1000))}
        return 429, headers, {"message": f"Rate limit exceeded: {name}", "code": 429,
                              "metadata": {"headers": headers, "provider_name": None}}
    return {
        "DAYLIMIT": limited("free-models-per-day-high-balance. ", day),
        # Further off than the proxy's own first pause, so that a wait of this length can only be OpenRouter's.
        "MINUTELIMIT": limited("free-models-per-min. ", now + 8),
        "NOCREDIT": (402, {}, {"message": "Insufficient credits. Add more using https://openrouter.ai/settings/credits",
                               "code": 402, "metadata": {"limit_source": "openrouter_credits"}}),
        "BUSY": (429, {}, {"message": "Provider returned error", "code": 429, "metadata": {
            "raw": "temporarily rate-limited upstream", "provider_name": "Decart", "provider_error_code": "overloaded"}}),
        # A provider that refuses after the 200, as the stream's first event.
        "LATEBUSY": (200, {}, {"message": "Provider returned error", "code": 502, "metadata": {"error_type": "provider_unavailable"}}),
        "NOMODEL": (404, {}, {"message": "No endpoints found matching your data policy", "code": 404}),
        "ODD404": (404, {}, {"message": "Nothing here", "code": 404}),  # one Hermes would send again
        "NOKEY": (401, {}, {"message": "User not found.", "code": 401}),
        "FAILS": (500, {}, {"message": "Internal Server Error", "code": 500}),
        "BAD": (400, {}, {"message": "Provider returned error", "code": 400}),
        "TOOBIG": (413, {}, {"message": "Request entity too large", "code": 413}),
    }


def note(name, record):
    with LOCK, open(OUT / name, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Api(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def _json(self, status, value, headers=None):
        body = json.dumps(value).encode()
        self.send_response(status)
        for key, text in (headers or {}).items():
            self.send_header(key, text)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        note("api.jsonl", {"method": "GET", "path": self.path, "auth": self.headers.get("authorization")})
        if self.path == "/api/v1/key":
            return self._json(200, {"data": {"label": "x", "free_model_daily_requests": {
                "used": USED[0], "limit": 1000, "remaining": 1000 - USED[0]}}})
        if self.path == "/api/v1/models":
            return self._json(200, {"data": [
                {"id": "anthropic/claude-opus-4", "context_length": 200000, "pricing": {"prompt": "0.000015"}},
                {"id": "z-ai/glm-5.3:free", "context_length": 131072, "pricing": {"prompt": "0"}}]})
        self._json(404, {})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        body = json.loads(raw)
        number = next(COUNT)
        (OUT / f"req-{number:03}.json").write_bytes(raw)
        message = body["messages"][-1]
        # Hermes sends the message of a turn that failed again, in front of the next one.
        last = json.dumps({**message, "content": str(message.get("content")).rsplit("\n\n", 1)[-1]})
        main = bool(body.get("tools"))
        note("api.jsonl", {
            "method": "POST", "path": self.path, "auth": self.headers.get("authorization"), "model": body.get("model"),
            "fields": sorted(body), "tools": len(body.get("tools") or []), "messages": len(body["messages"]),
            "stream": body.get("stream"), "file": f"req-{number:03}.json", "last": last[-300:], "at": time.time(),
            "reasoning": body.get("reasoning"), "provider": body.get("provider")})
        if message.get("role") == "user" and main:
            for word, (status, headers, error) in refusals().items():
                if f"{word}:" not in last or f"LATE{word}:" in last:
                    continue
                times = 10 ** 6 if f"{word}:ALWAYS" in last else 2 if f"{word}:TWICE" in last else 1 if f"{word}:ONCE" in last else 0
                with LOCK:
                    SEEN[last] = SEEN.get(last, 0) + 1
                    refuse = SEEN[last] <= times
                if refuse:
                    USED[0] = 1000 if word == "DAYLIMIT" else USED[0]
                    if status == 200:
                        return self._events([b": OPENROUTER PROCESSING\n\n", self._data(body, {}, "error", error=error)])
                    return self._json(status, {"error": error, "user_id": "user_x"}, headers)
                with LOCK:
                    SEEN.pop(last, None)
        USED[0] = min(USED[0], 999) + 1 if USED[0] < 1000 else 13
        if "TOOLCALL:" in last and message.get("role") == "user" and main:
            name, arguments = last.split("TOOLCALL:", 1)[1].split(":END", 1)[0].split(" ", 1)
            call = {"index": 0, "id": f"call_{number}", "type": "function",
                    "function": {"name": name, "arguments": json.loads(f'"{arguments}"')}}
            return self._answer(body, {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls")
        self._answer(body, {"role": "assistant", "content": f"REPLY-{number}"}, "stop")

    def _answer(self, body, message, why):
        usage = {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55, "cost": 0}
        if not body.get("stream"):
            return self._json(200, {"id": "gen-1", "object": "chat.completion", "model": body["model"], "usage": usage,
                                    "choices": [{"index": 0, "message": message, "finish_reason": why}]})
        self._events([b": OPENROUTER PROCESSING\n\n", self._data(body, message, None), self._data(body, {}, why),
                      self._data(body, {}, None, usage=usage), b"data: [DONE]\n\n"])

    @staticmethod
    def _data(body, delta, why, **more):
        return b"data: " + json.dumps({
            "id": "gen-1", "object": "chat.completion.chunk", "model": body["model"],
            "choices": [{"index": 0, "delta": delta, "finish_reason": why}], **more}).encode() + b"\n\n"

    def _events(self, events):
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()
        self.close_connection = True
        for event in events:
            self.wfile.write(event)
            self.wfile.flush()


class Elsewhere(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _record(self):
        note("other-hosts.jsonl", {"method": self.command, "path": self.path})
        self.send_response(502)
        self.send_header("content-length", "0")
        self.end_headers()

    do_CONNECT = do_GET = do_POST = do_HEAD = _record


if __name__ == "__main__":
    threading.Thread(target=Server(("127.0.0.1", int(sys.argv[3])), Elsewhere).serve_forever, daemon=True).start()
    Server(("127.0.0.1", int(sys.argv[2])), Api).serve_forever()
