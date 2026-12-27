#!/usr/bin/env python3
"""SYRD-1190: API credits refill probe runs as a plain script on every HTTP status and logs the last stderr line."""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board import api_credits  # noqa: E402

CHECKS = 0
FAKE_KEY = "sk-ant-api03-TESTPROBEKEY0123456789abcdef"
EXHAUSTED_MSG = "Your credit balance is too low to access the Anthropic API."


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


class _StubServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_stub_server(scripted: list[tuple[int, dict[str, Any]]]) -> tuple[_StubServer, str]:
    idx_lock = threading.Lock()
    state = {"idx": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            self.rfile.read(length)
            with idx_lock:
                code, payload = scripted[min(state["idx"], len(scripted) - 1)]
                state["idx"] += 1
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = _StubServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}/v1/messages"


class _FakeConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.calls.append((sql, params))


class _CaptureLog:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, fmt: str, *args: Any) -> None:
        self.lines.append(fmt % args if args else fmt)

    def warning(self, fmt: str, *args: Any) -> None:
        self.lines.append(fmt % args if args else fmt)


def _run_probe_via_listener(
    key_file: Path,
    probe_script: str,
    spawn_fn: Any,
    env: dict[str, str],
) -> tuple[dict[str, Any], list[str]]:
    log = _CaptureLog()
    holder: dict[str, Any] = {}

    def _spawn(cmd: list[str], **kwargs: Any) -> Any:
        holder["cmd"] = list(cmd)
        return spawn_fn(cmd, **kwargs)

    listener = SimpleNamespace(api_credits_probe_spawn=_spawn, logger=log)
    tracker = api_credits.tracker_for(listener)
    result = tracker.start(listener, time.monotonic(), environ=env)
    deadline = time.monotonic() + 8.0
    while result is None and time.monotonic() < deadline:
        time.sleep(0.02)
        result = tracker.reap(time.monotonic(), logger=log)
    check(result is not None, f"probe child did not finish in time: {holder.get('cmd')}")
    check(
        holder.get("cmd") == [sys.executable, probe_script, "probe", "--key-file", str(key_file)],
        f"unexpected probe command built by listener: {holder.get('cmd')}",
    )
    conn = _FakeConn()
    api_credits.apply_probe_result(
        conn, result, db_now=datetime.now(timezone.utc), interval=14400.0, lead=300.0, logger=log,
    )
    return result, log.lines + [str(p) for _, p in conn.calls]


def main() -> int:
    expected_cases = [
        ("200", 200, {"id": "msg_ok", "content": [{"type": "text", "text": "ok"}]}, "available", None),
        ("400-exhausted", 400, {"type": "error", "error": {
            "type": "invalid_request_error", "message": f"{EXHAUSTED_MSG} key={FAKE_KEY}",
        }}, "exhausted", 400),
        ("401-auth", 401, {"type": "error", "error": {
            "type": "authentication_error", "message": f"invalid x-api-key {FAKE_KEY}",
        }}, "auth_error", 401),
        ("403-permission", 403, {"type": "error", "error": {
            "type": "permission_error", "message": f"key {FAKE_KEY} may not use this",
        }}, "auth_error", 403),
        ("500-server", 500, {"type": "error", "error": {
            "type": "api_error", "message": f"internal error for {FAKE_KEY}",
        }}, "error", 500),
    ]
    server, stub_url = _start_stub_server([(code, body) for _, code, body, _, _ in expected_cases])
    probe_script = str((ROOT / "scripts/ticket_board/api_credits.py").resolve())
    child_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        with tempfile.TemporaryDirectory(prefix="syrd1190-probe.") as tmp:
            key_dir = Path(tmp) / "cfg"
            key_dir.mkdir(mode=0o700)
            key_file = key_dir / "anthropic-api-credits.key"
            key_file.write_text(FAKE_KEY + "\n", encoding="utf-8")
            key_file.chmod(0o600)
            env_with_key = dict(child_env, **{api_credits.KEY_FILE_ENV: str(key_file)})

            def _spawn_real(cmd: list[str], **kwargs: Any) -> subprocess.Popen[str]:
                return subprocess.Popen(cmd + ["--api-url", stub_url], env=child_env, **kwargs)

            for label, _, _, want_status, want_code in expected_cases:
                parsed, texts = _run_probe_via_listener(key_file, probe_script, _spawn_real, env_with_key)
                check(parsed.get("status") == want_status,
                      f"{label}: expected status={want_status!r}, got {parsed!r}")
                if want_code is not None:
                    check(parsed.get("code") == want_code,
                          f"{label}: expected code={want_code!r}, got {parsed!r}")
                if want_status == "auth_error":
                    # SYRD-1205: the child names the key file it read and a stamp of it, for the once-only notice.
                    info = key_file.stat()
                    check(parsed.get("key_file") == str(key_file)
                          and parsed.get("key_stamp") == f"{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}",
                          f"{label}: refused key's file and stamp: {parsed!r}")
                    check(any(str(key_file) in t and parsed["key_stamp"] in t for t in texts),
                          f"{label}: the refusal reaches the board with its key file: {texts!r}")
                combined = json.dumps(parsed) + "\n" + "\n".join(texts)
                check(FAKE_KEY not in combined, f"{label}: probe output/log leaked key: {combined!r}")
                check("Traceback" not in combined, f"{label}: probe output/log contains Traceback: {combined!r}")

            # When the child crashes with a traceback, reap and log report the last line (redacted), not Traceback.
            crash_code = (
                "import sys\n"
                "sys.stderr.write('Traceback (most recent call last):\\n')\n"
                "sys.stderr.write('  File \"/a/b/c.py\", line 10, in <module>\\n    ' + 'x' * 300 + '\\n')\n"
                f"sys.stderr.write('RuntimeError: boom {FAKE_KEY}\\n\\n')\n"
                "sys.exit(1)\n"
            )
            parsed_crash, crash_texts = _run_probe_via_listener(
                key_file, probe_script,
                lambda _cmd, **kw: subprocess.Popen([sys.executable, "-c", crash_code], env=child_env, **kw),
                env_with_key,
            )
            check(parsed_crash.get("status") == "error", f"crash status: {parsed_crash}")
            check("RuntimeError: boom" in parsed_crash.get("message", "")
                  and "Traceback" not in parsed_crash.get("message", "")
                  and FAKE_KEY not in parsed_crash.get("message", ""),
                  f"crash message must name last line redacted: {parsed_crash!r}")
            crash_log = "\n".join(crash_texts)
            check("RuntimeError: boom" in crash_log and "Traceback" not in crash_log and FAKE_KEY not in crash_log,
                  f"crash log must name last line redacted: {crash_log!r}")

            # Secret straddling the 240-char boundary on the last stderr line is still redacted cleanly.
            # Prefix is 12 + 216 + 1 = 229 chars, so [:240] leaves `sk-ant-api0` (only 4 chars after `sk-ant-`,
            # below the regex minimum of 8); cut-then-redact leaks `sk-ant-`, while redact-then-cut yields `[REDACTED]`.
            edge_code = (
                "import sys\n"
                f"sys.stderr.write('ValueError: ' + 'a' * 216 + ' {FAKE_KEY}\\n')\n"
                "sys.exit(1)\n"
            )
            parsed_edge, _ = _run_probe_via_listener(
                key_file, probe_script,
                lambda _cmd, **kw: subprocess.Popen([sys.executable, "-c", edge_code], env=child_env, **kw),
                env_with_key,
            )
            check("sk-ant-" not in parsed_edge.get("message", "")
                  and "[REDACTED]" in parsed_edge.get("message", ""),
                  f"boundary secret prefix leaked: {parsed_edge!r}")

            # Empty stderr falls back to exit code.
            parsed_empty, _ = _run_probe_via_listener(
                key_file, probe_script,
                lambda _cmd, **kw: subprocess.Popen([sys.executable, "-c", "raise SystemExit(2)"], env=child_env, **kw),
                env_with_key,
            )
            check(parsed_empty == {"status": "error", "message": "probe exited 2"},
                  f"empty stderr fallback wrong: {parsed_empty!r}")
    finally:
        server.shutdown()
        server.server_close()
    print(f"OK: SYRD-1190 API credits probe suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
