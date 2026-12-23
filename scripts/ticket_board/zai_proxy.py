"""Loopback proxy between a `claude-glm` pane's Claude Code and the role's declared endpoint (SYRD-1081).

It is the only process that holds the key. Beyond `claude_sdk_proxy`, which it extends, it

* serves only connections the pane's own `claude` process owns, read from the kernel's socket table, so a command the
  model runs cannot spend the plan even with the pane's token;
* forwards only message requests for the role's own model, and answers everything else here;
* puts z.ai's error code into the message, and tells the CLI not to retry what a retry cannot end.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
from typing import Any

from . import claude_sdk_proxy, zai_plan

PROC = Path("/proc")
MESSAGE_PATHS = ("/v1/messages", "/v1/messages/count_tokens")
UPSTREAM_TIMEOUT_SECONDS = 3000.0
MAX_ERROR_BYTES = 64 * 1024


def _loopback(port: int) -> str:
    return f"0100007F:{port:04X}"


def owned_by(pid: int, client_port: int, server_port: int, *, proc: Path = PROC) -> bool:
    """Whether process `pid` itself holds the client end of this loopback connection."""
    try:
        rows = (proc / "net" / "tcp").read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return False
    inode = next((f[9] for f in (row.split() for row in rows)
                  if len(f) > 9 and f[1] == _loopback(client_port) and f[2] == _loopback(server_port)), "0")
    if inode == "0":
        return False
    wanted = f"socket:[{inode}]"
    try:
        fds = os.listdir(proc / str(pid) / "fd")
    except OSError:
        return False
    for fd in fds:
        try:
            if os.readlink(proc / str(pid) / "fd" / fd) == wanted:
                return True
        except OSError:
            continue
    return False


def _error_body(kind: str, message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode("utf-8")


def rewrite_error(status: int, body: bytes) -> tuple[int, bytes, bool]:
    """`(status, body, retry)` for the CLI, from z.ai's error answer."""
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        error = None
    if not isinstance(error, dict):
        return status, body, True
    code = str(error.get("code") or "").strip()
    final = code in zai_plan.QUOTA_LIMITS or code in zai_plan.BILLING_CODES
    status = status if status >= 400 else 429
    kind = "rate_limit_error" if status == 429 else str(error.get("type") or "api_error")
    text = str(error.get("message") or "")
    return status, _error_body(kind, zai_plan.coded_message(code, text) if code else text), not final


class ZaiProxy(claude_sdk_proxy.LoopbackAuthProxy):
    def __init__(self, *, key: str, upstream: str, owner_pid: int, model: str) -> None:
        super().__init__(real_api_key=key, upstream_base_url=upstream)
        self.model = model
        self.zai_errors = zai_plan.speaks_zai(upstream)
        self.owner_pid = owner_pid

    def refusal(self, handler: Any, body: bytes) -> tuple[int, str, str] | None:
        """Why this request is not the endpoint's to answer: `(status, type, message)`, or None to forward it."""
        if not owned_by(self.owner_pid, handler.client_address[1], self.port):
            return 403, "permission_error", "only this pane's own Claude Code session may use this role's GLM key"
        path = handler.path.split("?", 1)[0]
        if handler.command != "POST" or path not in MESSAGE_PATHS:
            return 404, "not_found_error", "claude-glm forwards only message requests"
        try:
            model = json.loads(body).get("model")
        except (ValueError, AttributeError):
            model = None
        if model != self.model:
            return 400, "invalid_request_error", f"this role runs only its declared model {self.model}, not {str(model)[:80]!r}"
        return None

    def handle(self, handler: Any) -> None:
        body = handler._read_request_body()
        refused = self.refusal(handler, body)
        if refused is not None:
            status, kind, message = refused
            self._answer(handler, status, _error_body(kind, message), retry=False)
            return
        headers = {k: v for k, v in handler.headers.items()
                   if k.lower() not in claude_sdk_proxy._HOP_BY_HOP_HEADERS
                   and k.lower() not in {"x-api-key", "authorization", "content-length", "accept-encoding"}}
        headers["Authorization"] = f"Bearer {self._real_api_key}"
        headers["Content-Length"] = str(len(body))
        secure = self._upstream_scheme == "https"
        conn = (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(
            self._upstream_host, self._upstream_port, timeout=UPSTREAM_TIMEOUT_SECONDS)
        started = False
        try:
            conn.request("POST", self._upstream_prefix + handler.path, body=body, headers=headers)
            resp = conn.getresponse()
            streaming = "text/event-stream" in (resp.getheader("content-type") or "").lower()
            if not streaming:
                data = resp.read()
                status, retry = resp.status, True
                if self.zai_errors and len(data) <= MAX_ERROR_BYTES and (status >= 400 or b'"error"' in data):
                    status, data, retry = rewrite_error(status, data)
                started = True
                self._answer(handler, status, data, retry=retry, retry_after=resp.getheader("retry-after"))
                return
            started = True
            handler.send_response(resp.status)
            handler.send_header("Content-Type", resp.getheader("content-type"))
            handler.send_header("Transfer-Encoding", "chunked")
            handler.send_header("Connection", "close")
            handler.end_headers()
            while chunk := resp.read1(65536):
                handler.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                handler.wfile.flush()
            handler.wfile.write(b"0\r\n\r\n")
        except (OSError, http.client.HTTPException) as exc:
            handler.close_connection = True
            if not started:
                self._answer(handler, 502, _error_body("api_error", f"{self._upstream_host} is not reachable: {self._safe_error(exc)}"))
        finally:
            conn.close()

    @staticmethod
    def _answer(handler: Any, status: int, body: bytes, *, retry: bool = True, retry_after: str | None = None) -> None:
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            if not retry:
                handler.send_header("x-should-retry", "false")
            elif retry_after:
                handler.send_header("Retry-After", retry_after)
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(body)
        except OSError:
            handler.close_connection = True
