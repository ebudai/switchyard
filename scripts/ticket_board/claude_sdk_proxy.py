#!/usr/bin/env python3
"""In-process loopback HTTP auth proxy for `claude-sdk` (SYRD-1033).

Keeps the real `ANTHROPIC_API_KEY` inside the `claude_sdk_pane.py` Python process:
- The SDK subprocess receives `ANTHROPIC_BASE_URL=http://127.0.0.1:<port>` and an
  ephemeral per-pane token `ANTHROPIC_API_KEY=syrd-proxy-<nonce>`.
- Every request carrying the valid nonce has its `x-api-key` replaced with the real
  key and is forwarded (with immediate non-buffering SSE streaming via `read1`) to
  upstream.
- A connection the client drops, as a stopped turn does, is not a fault and says nothing. Anything else that ends a
  request is said in one redacted line, never as a traceback on the terminal (SYRD-1333).
"""

from __future__ import annotations

import hmac
import http.client
import http.server
import json
import secrets
import socketserver
import sys
import threading
import traceback
from pathlib import Path
from typing import Any, Callable
from urllib import parse as urllib_parse

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
})


class _ThreadingLoopbackServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    report: Callable[[BaseException], None]

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if not isinstance(exc, ConnectionError):
            self.report(exc)


class LoopbackAuthProxy:
    """In-process loopback HTTP reverse proxy keeping the real `ANTHROPIC_API_KEY` out of child envs."""

    #: A subclass's own forwarding of a request whose token is right (`zai_proxy`, SYRD-1081); None: the one below.
    handle: Callable[[Any], None] | None = None

    def __init__(
        self,
        *,
        real_api_key: str,
        upstream_base_url: str = DEFAULT_ANTHROPIC_BASE_URL,
        proxy_token: str = "",
        redactor: Callable[[str, str, str], str] | None = None,
        on_fault: Callable[[str], None] | None = None,
    ) -> None:
        self._real_api_key = real_api_key
        self.proxy_token = proxy_token or f"syrd-proxy-{secrets.token_hex(16)}"
        self._redactor = redactor
        self._on_fault = on_fault or (lambda line: print(line, file=sys.stderr))
        parsed = urllib_parse.urlparse(upstream_base_url or DEFAULT_ANTHROPIC_BASE_URL)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(f"invalid upstream ANTHROPIC_BASE_URL: {upstream_base_url!r}")
        self._upstream_scheme = parsed.scheme
        self._upstream_host = parsed.hostname
        self._upstream_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._upstream_prefix = parsed.path.rstrip("/")
        self._server: _ThreadingLoopbackServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0
        self._requests = 0
        self._count_lock = threading.Lock()

    def _count_request(self) -> None:
        with self._count_lock:
            self._requests += 1

    def take_requests(self) -> int:
        """The requests for a message since this was last asked: the main conversation's and every sub-agent's."""
        with self._count_lock:
            taken, self._requests = self._requests, 0
        return taken

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _safe_error(self, text: str) -> str:
        if self._redactor is not None:
            return self._redactor(text, self._real_api_key, self.proxy_token)
        out = str(text or "")
        for secret in (self._real_api_key, self.proxy_token):
            if secret:
                out = out.replace(secret, "[REDACTED]")
        return out

    def _report_fault(self, exc: BaseException) -> None:
        frames = traceback.extract_tb(exc.__traceback__)
        where = f" ({Path(frames[-1].filename).name}:{frames[-1].lineno})" if frames else ""
        line = f"the loopback proxy failed on a request: {type(exc).__name__}: {exc}{where}"
        try:
            self._on_fault(self._safe_error(line))
        except Exception:  # the pane is closing: there is nowhere left to say it
            pass

    def start(self) -> None:
        if self._server is not None:
            return
        proxy = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return None

            def _check_token(self) -> bool:
                provided = (self.headers.get("x-api-key") or "").strip()
                if not provided:
                    auth = (self.headers.get("authorization") or "").strip()
                    if auth.lower().startswith("bearer "):
                        provided = auth[7:].strip()
                return bool(provided) and hmac.compare_digest(provided, proxy.proxy_token)

            def _read_request_body(self) -> bytes:
                te = (self.headers.get("transfer-encoding") or "").lower()
                if "chunked" in te:
                    chunks: list[bytes] = []
                    while True:
                        line = self.rfile.readline().strip()
                        if not line:
                            break
                        size = int(line.split(b";", 1)[0], 16)
                        if size == 0:
                            self.rfile.readline()
                            break
                        chunks.append(self.rfile.read(size))
                        self.rfile.readline()
                    return b"".join(chunks)
                raw_len = self.headers.get("content-length")
                if raw_len is None:
                    return b""
                length = int(raw_len)
                return self.rfile.read(length) if length > 0 else b""

            def _forward(self) -> None:
                if not self._check_token():
                    err = json.dumps({
                        "type": "error",
                        "error": {"type": "authentication_error", "message": "invalid proxy token"},
                    }).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err)
                    self.wfile.flush()
                    return

                if self.command == "POST" and self.path.split("?", 1)[0].endswith("/v1/messages"):
                    proxy._count_request()
                if proxy.handle is not None:
                    proxy.handle(self)
                    return
                body = self._read_request_body()
                fwd_headers: dict[str, str] = {}
                for k, v in self.headers.items():
                    lk = k.lower()
                    if lk in _HOP_BY_HOP_HEADERS or lk in {"x-api-key", "authorization", "content-length"}:
                        continue
                    fwd_headers[k] = v
                fwd_headers["x-api-key"] = proxy._real_api_key
                if body or self.command in {"POST", "PUT", "PATCH"}:
                    fwd_headers["Content-Length"] = str(len(body))

                req_path = self.path if self.path.startswith("/") else f"/{self.path}"
                target_path = f"{proxy._upstream_prefix}{req_path}" if proxy._upstream_prefix else req_path
                conn_cls = (
                    http.client.HTTPSConnection
                    if proxy._upstream_scheme == "https"
                    else http.client.HTTPConnection
                )
                conn = conn_cls(proxy._upstream_host, proxy._upstream_port, timeout=300.0)
                try:
                    conn.request(self.command, target_path, body=body if body else None, headers=fwd_headers)
                    resp = conn.getresponse()
                    self.send_response(resp.status, resp.reason)
                    resp_content_length: str | None = None
                    for k, v in resp.getheaders():
                        lk = k.lower()
                        if lk in _HOP_BY_HOP_HEADERS:
                            continue
                        if lk == "content-length":
                            resp_content_length = v
                        self.send_header(k, v)
                    use_chunked = resp_content_length is None and self.command != "HEAD"
                    if use_chunked:
                        self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if self.command == "HEAD":
                        self.wfile.flush()
                        return
                    read_chunk = getattr(resp, "read1", resp.read)
                    while True:
                        chunk = read_chunk(4096)
                        if not chunk:
                            break
                        if use_chunked:
                            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        else:
                            self.wfile.write(chunk)
                        self.wfile.flush()
                    if use_chunked:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                except Exception as exc:
                    safe = proxy._safe_error(str(exc))
                    err = json.dumps({
                        "type": "error",
                        "error": {"type": "api_error", "message": f"proxy upstream error: {safe}"},
                    }).encode("utf-8")
                    try:
                        self.send_response(502)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(err)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(err)
                        self.wfile.flush()
                    except OSError:
                        pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            do_GET = _forward
            do_POST = _forward
            do_PUT = _forward
            do_DELETE = _forward
            do_PATCH = _forward
            do_HEAD = _forward
            do_OPTIONS = _forward

        self._server = _ThreadingLoopbackServer(("127.0.0.1", 0), _Handler)
        self._server.report = self._report_fault
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:
                pass
            try:
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
