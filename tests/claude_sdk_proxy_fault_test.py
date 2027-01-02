#!/usr/bin/env python3
"""SYRD-1333: what the loopback key proxy says of a request it could not finish.

Pure checks on loopback, no package and no account:

* a connection the client resets, while the proxy reads the request or while it answers, says nothing: no traceback,
  no line;
* any other fault is one line with its type and place, without the key or the pane's token: given to `on_fault`, or
  printed where there is none; also for a subclass's own forwarding (`zai_proxy`, `openrouter_proxy`);
* an `on_fault` that raises, as one does whose pane is closing, prints nothing either;
* the `claude-sdk` pane prints that line itself, on its own thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import queue
import socket
import struct
import sys
import threading
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import claude_sdk_pane  # noqa: E402
from scripts.ticket_board import claude_sdk_proxy  # noqa: E402

KEY = "sk-ant-api03-FAKE-KEY-SYRD1333"
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def head(proxy: Any, length: object) -> bytes:
    return (f"POST /v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {proxy.proxy_token}\r\n"
            f"Content-Length: {length}\r\n\r\n").encode("ascii")


@contextlib.contextmanager
def served(proxy: Any):
    """The started proxy, and a wait for the next request's thread to end, with all it had to print."""
    proxy.start()
    threads: queue.Queue[threading.Thread] = queue.Queue()
    shut = proxy._server.shutdown_request

    def noted(request: Any) -> None:
        shut(request)
        threads.put(threading.current_thread())

    proxy._server.shutdown_request = noted

    def finished() -> None:
        thread = threads.get(timeout=10)
        thread.join(10)
        check(not thread.is_alive(), "the request's thread finished")

    try:
        yield finished
    finally:
        proxy.close()


def send(proxy: Any, data: bytes, *, reset: bool, before: Callable[[], object] = lambda: None) -> bytes:
    client = socket.create_connection(("127.0.0.1", proxy.port), timeout=10)
    client.sendall(data)
    before()
    if reset:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        client.close()
        return b""
    answer = b""
    while part := client.recv(4096):
        answer += part
    client.close()
    return answer


def check_said(said: str, kind: str, place: str, token: str) -> None:
    check(said.startswith("the loopback proxy failed on a request: "), f"what failed is named: {said!r}")
    check(kind in said and place in said and "\n" not in said.strip(), f"one line with {kind} at {place}: {said!r}")
    check("REDACTED" in said and KEY not in said and token not in said, f"no key and no token: {said!r}")


def resets() -> None:
    """Claude Code drops a connection: before the request's line, within its headers, within its body, and unanswered."""
    said: list[str] = []
    upstream = socket.create_server(("127.0.0.1", 0))  # it takes a request and answers when told
    proxy = claude_sdk_proxy.LoopbackAuthProxy(
        real_api_key=KEY, upstream_base_url=f"http://127.0.0.1:{upstream.getsockname()[1]}", on_fault=said.append)
    printed = io.StringIO()
    with contextlib.redirect_stderr(printed), served(proxy) as finished:
        whole = head(proxy, 100)
        for where, part in (("request line", whole[:9]), ("headers", whole[:40]), ("body", whole + b"half")):
            # A moment for the proxy to read what was sent, so that the reset meets it waiting for more.
            send(proxy, part, reset=True, before=lambda: threading.Event().wait(0.2))
            finished()
            check(not said and not printed.getvalue(), f"reset in the {where}: nothing: {said} {printed.getvalue()!r}")
        taken: list[socket.socket] = []

        def asked() -> None:
            taken.append(upstream.accept()[0])
            check(taken[0].recv(4096).startswith(b"POST /v1/messages"), "the request is forwarded")

        send(proxy, head(proxy, 2) + b"{}", reset=True, before=asked)
        body = b"x" * (1 << 20)  # more than the socket takes, so that writing it to the reset client fails
        with contextlib.suppress(OSError):
            taken[0].sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        finished()
        taken[0].close()
        check(not said and not printed.getvalue(), f"reset before the answer: nothing: {said} {printed.getvalue()!r}")
    upstream.close()


def faults() -> None:
    """A request that the proxy itself fails on: its length is the key, which the error's own words repeat."""
    said: list[str] = []
    printed = io.StringIO()
    proxy = claude_sdk_proxy.LoopbackAuthProxy(real_api_key=KEY, on_fault=said.append)
    with contextlib.redirect_stderr(printed), served(proxy) as finished:
        send(proxy, head(proxy, KEY), reset=False)
        finished()
        check(len(said) == 1 and not printed.getvalue(), f"given once, not printed: {said} {printed.getvalue()!r}")
        check_said(said[0], "ValueError", "claude_sdk_proxy.py:", proxy.proxy_token)

    printed = io.StringIO()
    proxy = claude_sdk_proxy.LoopbackAuthProxy(real_api_key=KEY)
    with contextlib.redirect_stderr(printed), served(proxy) as finished:
        send(proxy, head(proxy, KEY), reset=False)
        finished()
    lines = printed.getvalue().splitlines()
    check(len(lines) == 1, f"with no on_fault, one line and no traceback: {lines}")
    check_said(lines[0], "ValueError", "claude_sdk_proxy.py:", proxy.proxy_token)

    def closing(_line: str) -> None:
        raise RuntimeError("Event loop is closed")

    printed = io.StringIO()
    proxy = claude_sdk_proxy.LoopbackAuthProxy(real_api_key=KEY, on_fault=closing)
    with contextlib.redirect_stderr(printed), served(proxy) as finished:
        send(proxy, head(proxy, KEY), reset=False)
        finished()
    check(not printed.getvalue(), f"an on_fault that raises prints nothing: {printed.getvalue()!r}")

    class Broken(claude_sdk_proxy.LoopbackAuthProxy):
        def handle(self, handler: Any) -> None:
            raise RuntimeError(f"cannot use {self._real_api_key} for {self.proxy_token}")

    class Gone(claude_sdk_proxy.LoopbackAuthProxy):
        def handle(self, handler: Any) -> None:
            raise gone("the client is gone")

    for gone in (BrokenPipeError, ConnectionAbortedError):
        said, printed = [], io.StringIO()
        proxy = Gone(real_api_key=KEY, on_fault=said.append)
        with contextlib.redirect_stderr(printed), served(proxy) as finished:
            send(proxy, head(proxy, 0), reset=False)
            finished()
        check(not said and not printed.getvalue(), f"{gone.__name__}: nothing: {said} {printed.getvalue()!r}")

    said = []
    proxy = Broken(real_api_key=KEY, on_fault=said.append)
    with served(proxy) as finished:
        send(proxy, head(proxy, 0), reset=False)
        finished()
    check(len(said) == 1, f"a subclass's fault is said once: {said}")
    check_said(said[0], "RuntimeError", "claude_sdk_proxy_fault_test.py:", proxy.proxy_token)


def pane() -> None:
    """The pane's proxy thread hands the line to the pane's loop, which prints it."""
    heard: list[tuple[str, int]] = []

    async def run() -> str:
        arrived = asyncio.Event()

        def show(line: str) -> None:
            heard.append((line, threading.get_ident()))
            arrived.set()

        backend = claude_sdk_pane.ClaudeAgentSdkBackend(
            model="claude-opus-5-5", effort="", cwd=str(ROOT), yolo=True, resume="", environ={}, hooks=None,
            api_key=KEY, on_stderr=show)
        try:
            _url, token = backend._ensure_proxy()
            await asyncio.to_thread(send, backend._proxy, head(backend._proxy, KEY), reset=False)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(arrived.wait(), 10)
        finally:
            await backend.close()
        return token

    printed = io.StringIO()
    with contextlib.redirect_stderr(printed):
        token = asyncio.run(run())
    check(len(heard) == 1 and not printed.getvalue(), f"printed by the pane alone: {heard} {printed.getvalue()!r}")
    line, thread = heard[0]
    check(thread == threading.get_ident(), "on the pane's own thread, not the proxy's")
    check(line.startswith("claude-sdk: "), f"as the pane's other lines: {line!r}")
    check_said(line.removeprefix("claude-sdk: "), "ValueError", "claude_sdk_proxy.py:", token)


def main() -> int:
    resets()
    faults()
    pane()
    print(f"OK: {CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
