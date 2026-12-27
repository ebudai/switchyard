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
from scripts.ticket_board import quota_hold  # noqa: E402
from scripts.ticket_board import zai_plan  # noqa: E402

CHECKS = 0
FAKE_KEY = "sk-ant-api03-TESTPROBEKEY0123456789abcdef"
CUSTOM_KEY = "CUSTOMPROBEKEY0123456789abcdef"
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


def _pad_error_body(err_type: str, msg_prefix: str, key: str, *, key_start: int = 229) -> dict[str, Any]:
    """Build an Anthropic error JSON body whose serialized text places `key` starting at `key_start`."""
    marker = f" {key}"
    base = {"type": "error", "error": {"type": err_type, "message": msg_prefix + marker}}
    pad_len = key_start - json.dumps(base).index(key)
    check(pad_len >= 0, f"prefix too long for key_start={key_start}: {msg_prefix!r}")
    payload = {"type": "error", "error": {"type": err_type, "message": msg_prefix + ("a" * pad_len) + marker}}
    check(json.dumps(payload).index(key) == key_start, f"key not positioned at {key_start}")
    return payload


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

            # SYRD-1211: keys straddling the 240-char cut in HTTP error bodies are redacted before cutting.
            boundary_cases = [
                ("400-exhausted-boundary", 400,
                 _pad_error_body("invalid_request_error", EXHAUSTED_MSG, FAKE_KEY),
                 FAKE_KEY, "sk-ant-", "exhausted", 400),
                ("400-exhausted-custom-boundary", 400,
                 _pad_error_body("invalid_request_error", EXHAUSTED_MSG, CUSTOM_KEY),
                 CUSTOM_KEY, CUSTOM_KEY[:6], "exhausted", 400),
                ("401-auth-boundary", 401,
                 _pad_error_body("authentication_error", "invalid key ", FAKE_KEY),
                 FAKE_KEY, "sk-ant-", "auth_error", 401),
                ("500-server-boundary", 500,
                 _pad_error_body("api_error", "internal error ", FAKE_KEY),
                 FAKE_KEY, "sk-ant-", "error", 500),
            ]
            bserver, bstub_url = _start_stub_server([(code, body) for _, code, body, _, _, _, _ in boundary_cases])
            try:
                def _spawn_boundary(cmd: list[str], **kwargs: Any) -> subprocess.Popen[str]:
                    return subprocess.Popen(cmd + ["--api-url", bstub_url], env=child_env, **kwargs)

                for label, _, _, used_key, leak_prefix, want_status, want_code in boundary_cases:
                    key_file.write_text(used_key + "\n", encoding="utf-8")
                    key_file.chmod(0o600)
                    parsed_b, b_texts = _run_probe_via_listener(key_file, probe_script, _spawn_boundary, env_with_key)
                    check(parsed_b.get("status") == want_status and parsed_b.get("code") == want_code,
                          f"{label}: expected status={want_status!r} code={want_code!r}, got {parsed_b!r}")
                    combined_b = json.dumps(parsed_b) + "\n" + "\n".join(b_texts)
                    check(leak_prefix not in combined_b and used_key[:4] not in parsed_b.get("message", ""),
                          f"{label}: boundary key prefix leaked: {combined_b!r}")
                    check("[REDACTED]" in parsed_b.get("message", ""),
                          f"{label}: expected [REDACTED] in message: {parsed_b!r}")
                    check(len(parsed_b.get("message", "")) <= 240,
                          f"{label}: message exceeded 240 chars: {len(parsed_b.get('message', ''))}")
            finally:
                bserver.shutdown()
                bserver.server_close()

            # SYRD-1211: ApiCreditsProbeTracker.start also redacts spawn exceptions before cutting to 240 chars.
            exc_msg = "spawn failed: " + ("a" * (229 - len("spawn failed: "))) + FAKE_KEY + " trailing words past limit"
            check(exc_msg.index(FAKE_KEY) == 229, f"spawn exception key offset wrong: {exc_msg.index(FAKE_KEY)}")

            def _spawn_boom(_cmd: list[str], **_kwargs: Any) -> Any:
                raise RuntimeError(exc_msg)

            boom_listener = SimpleNamespace(api_credits_probe_spawn=_spawn_boom, logger=_CaptureLog())
            parsed_boom = api_credits.tracker_for(boom_listener).start(boom_listener, time.monotonic(), environ=env_with_key)
            check(parsed_boom is not None and parsed_boom.get("status") == "error",
                  f"spawn error status wrong: {parsed_boom!r}")
            check("sk-ant-" not in parsed_boom.get("message", "")
                  and "[REDACTED]" in parsed_boom.get("message", ""),
                  f"spawn error boundary secret prefix leaked: {parsed_boom!r}")
            check(len(parsed_boom.get("message", "")) <= 240,
                  f"spawn error message exceeded 240 chars: {len(parsed_boom.get('message', ''))}")

            # SYRD-1211 (round 2): quota_hold.evidence_for callers whose classifiers cut to 240 chars
            # must redact before cutting so a key straddling index 240 never leaks its prefix.
            def _at_229(prefix: str) -> str:
                msg = f"{prefix} " + ("a" * (228 - len(prefix) - 1)) + f" {FAKE_KEY} trailing words past limit"
                check(msg.index(FAKE_KEY) == 229, f"key offset wrong for {prefix!r}: {msg.index(FAKE_KEY)}")
                return msg

            now = time.time()
            proc = {"pane_pid": 7, "pane_start_time": 9}
            claude_state = SimpleNamespace(
                state="idle", source="claude.StopFailure", turn_started_at=now - 5, updated_at=now,
                last_session_start={"session_id": "s"}, last_checkout=None, turn_process=proc,
                provider_error={
                    "source": "claude.StopFailure", "error": "rate_limit", "observed_at": now,
                    "session_id": "s", "quota": {"status": "rejected", "resetsAt": now + 3600, "rateLimitType": "five_hour"},
                    "account": None, "message": _at_229("You've hit your limit"), **proc,
                },
            )
            glm_state = SimpleNamespace(
                state="idle", source="claude-glm.StopFailure", turn_started_at=now - 5, updated_at=now,
                last_session_start={"session_id": "s"}, last_checkout=None, turn_process=proc,
                provider_error={
                    "source": "claude-glm.StopFailure", "error": "rate_limit", "observed_at": now,
                    "session_id": "s", "quota": {}, "account": None,
                    "message": _at_229("API Error: 429 z.ai 1308: Usage limit reached"), **proc,
                },
            )
            cs, csrc = next(iter(quota_hold.CODEX_UNENDED))
            codex_state = SimpleNamespace(
                state=cs, source=csrc, turn_started_at=now - 5, updated_at=now,
                last_session_start={"session_id": "s"}, last_checkout=None, turn_process=proc, provider_error=None,
            )
            codex_screen = _at_229("■ You've hit your usage limit.") + "\n\n› \n"
            codex_gate = SimpleNamespace(
                cursor_position_runner=lambda *_a, **_k: SimpleNamespace(stdout="2 2 40"),
                capture_pane_runner=lambda *_a, **_k: SimpleNamespace(stdout=codex_screen),
            )
            agy_state_name, agy_src = next(iter(quota_hold.AGY_ENDED))
            agy_state = SimpleNamespace(
                state=agy_state_name, source=agy_src, turn_started_at=now - 5, updated_at=now,
                last_session_start={"session_id": "s"}, last_checkout=None, turn_process=proc, provider_error=None,
            )
            agy_msg = _at_229("Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 44h55m14s.")
            agy_rule = "─" * 60
            agy_lines = ["⚠ " + agy_msg, "", agy_rule, "> ", agy_rule, "  ? for shortcuts"]

            ev_cases = [
                ("claude", quota_hold.evidence_for(None, "main", "t:0", claude_state,
                                                   {"runtime": "claude", "generation": 1, "pid": 7, "start_time": 9})),
                ("claude-glm", quota_hold.evidence_for(None, "main", "t:0", glm_state,
                                                       {"runtime": zai_plan.RUNTIME, "generation": 1, "pid": 7, "start_time": 9})),
                ("codex", quota_hold.evidence_for(codex_gate, "main", "t:0", codex_state,
                                                  {"runtime": "codex", "generation": 1, "pid": 7, "start_time": 9})),
                ("agy", quota_hold.evidence_for(None, "main", "t:0", agy_state,
                                                {"runtime": "agy", "generation": 1, "pid": 7, "start_time": 9},
                                                captured=(agy_lines, 3))),
            ]
            for label, ev in ev_cases:
                check(ev is not None, f"evidence_for {label} returned None")
                msg = ev.get("message", "")
                check("sk-ant-" not in msg and FAKE_KEY[:4] not in msg and "[REDACTED]" in msg,
                      f"evidence_for {label} leaked boundary secret prefix: {msg!r}")
                check(len(msg) <= 240, f"evidence_for {label} exceeded 240 chars: {len(msg)}")

            # SYRD-1214 / SYRD-1220: pane hook redacts provider_error.message before cutting to 240 chars,
            # its standalone redaction matches api_credits.redact_secrets on every key shape (including z.ai),
            # and its session record keeps only reader-used fields (never provider error or refusal messages).
            FAKE_ZAI_KEY = "0123456789abcdef0123456789abcdef.AbCdEfGh12345678"
            hook_path = ROOT / "scripts/ticket-board-pane-idle-hook"
            hook_ns: dict[str, Any] = {}
            exec(compile(hook_path.read_text(encoding="utf-8"), str(hook_path), "exec"), hook_ns)
            hook_patterns = [(p.pattern, p.flags) for p in hook_ns["_SECRET_PATTERNS"]]
            api_patterns = [(p.pattern, p.flags) for p in api_credits._SECRET_PATTERNS]
            check(hook_patterns == api_patterns,
                  f"hook _SECRET_PATTERNS diverged from api_credits._SECRET_PATTERNS: "
                  f"{hook_patterns!r} vs {api_patterns!r}")
            hook_redact = hook_ns["_redact_secrets"]
            for sample in (
                f"error with {FAKE_KEY} inside",
                f"Invalid key {FAKE_ZAI_KEY}",
                "header x-api-key: secret-val-12345 failed",
                "header X-API-KEY=secret-val-67890 failed",
                "env ANTHROPIC_API_KEY=secret-env-99999 failed",
                "ordinary provider error with no secret",
            ):
                check(hook_redact(sample) == api_credits.redact_secrets(sample),
                      f"hook redaction diverged from api_credits.redact_secrets on {sample!r}: "
                      f"{hook_redact(sample)!r} vs {api_credits.redact_secrets(sample)!r}")
            check(api_credits.redact_secrets(f"Invalid key {FAKE_ZAI_KEY}") == "Invalid key [REDACTED]",
                  f"z.ai key was not redacted: {api_credits.redact_secrets(f'Invalid key {FAKE_ZAI_KEY}')!r}")
            for benign in (
                "commit 9186d4553c874b2865af8238db95937927ca5c45 failed",
                "session 46ffe999-8bcb-4d01-aaa1-60a34e9d0954 timed out",
                "client version 2.1.318 returned 500",
            ):
                check(api_credits.redact_secrets(benign) == benign and hook_redact(benign) == benign,
                      f"redaction altered benign text {benign!r}: {api_credits.redact_secrets(benign)!r}")

            # SYRD-1220: z.ai key straddling index 240 in a hold's evidence leaves no part behind.
            zai_prefix = "API Error: 429 z.ai 1308: Usage limit reached"
            zai_at_229 = f"{zai_prefix} " + ("a" * (228 - len(zai_prefix) - 1)) + f" {FAKE_ZAI_KEY} trailing words past limit"
            check(zai_at_229.index(FAKE_ZAI_KEY) == 229, f"z.ai key offset wrong: {zai_at_229.index(FAKE_ZAI_KEY)}")
            zai_glm_state = SimpleNamespace(
                state=glm_state.state, source=glm_state.source, turn_started_at=glm_state.turn_started_at,
                updated_at=glm_state.updated_at, last_session_start=glm_state.last_session_start,
                last_checkout=None, turn_process=proc,
                provider_error={**glm_state.provider_error, "message": zai_at_229},
            )
            zai_ev = quota_hold.evidence_for(
                None, "main", "t:0", zai_glm_state,
                {"runtime": zai_plan.RUNTIME, "generation": 1, "pid": 7, "start_time": 9},
            )
            check(zai_ev is not None, "evidence_for z.ai returned None")
            zai_ev_msg = zai_ev.get("message", "")
            check(FAKE_ZAI_KEY[:8] not in zai_ev_msg and FAKE_ZAI_KEY[-8:] not in zai_ev_msg
                  and "[REDACTED]" in zai_ev_msg and len(zai_ev_msg) <= 240,
                  f"evidence_for z.ai leaked boundary key: {zai_ev_msg!r}")

            hook_state_dir = Path(tmp) / "hook-state"
            hook_state_dir.mkdir(mode=0o700)
            hook_session_dir = Path(tmp) / "hook-sessions"
            hook_session_dir.mkdir(mode=0o700)
            base_hook_env = {
                k: v for k, v in child_env.items()
                if k not in ("TICKET_BOARD_PANE_SESSION_DIR", "PGU_PANE_SESSION_DIR")
            }
            base_hook_env["TICKET_BOARD_PANE_STATE_DIR"] = str(hook_state_dir)
            base_hook_env["TICKET_BOARD_PANE_SESSION_DIR"] = str(hook_session_dir)
            for label, source, extra_env, key_val, boundary_msg in (
                ("claude", "claude.StopFailure", {}, FAKE_KEY, _at_229("claude API error")),
                ("claude-glm", "claude-glm.StopFailure", {"SWITCHYARD_CLAUDE_GLM_PANE": "1"},
                 FAKE_ZAI_KEY, zai_at_229),
            ):
                target = f"syrd1214-{label}:0"
                hook_env = {**base_hook_env, **extra_env}
                payload = json.dumps({
                    "session_id": f"sess-{label}",
                    "error": "rate_limit",
                    "last_assistant_message": boundary_msg,
                })
                proc_res = subprocess.run(
                    [sys.executable, str(hook_path), "idle", "--source", source,
                     "--target", target, "--state-dir", str(hook_state_dir),
                     "--session-dir", str(hook_session_dir)],
                    input=payload, text=True, capture_output=True, env=hook_env, check=False,
                )
                check(proc_res.returncode == 0, f"hook {label} failed: {proc_res.stderr!r}")
                safe_name = "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in target)
                record = json.loads((hook_state_dir / f"{safe_name}.json").read_text(encoding="utf-8"))
                pe_msg = (record.get("provider_error") or {}).get("message", "")
                check("[REDACTED]" in pe_msg and len(pe_msg) <= 240,
                      f"hook {label} message invalid: {pe_msg!r}")
                for written in (hook_state_dir / f"{safe_name}.json", hook_session_dir / f"{safe_name}.json"):
                    raw_written = written.read_text(encoding="utf-8")
                    check(key_val[:8] not in raw_written and key_val[-8:] not in raw_written
                          and "sk-ant-" not in raw_written,
                          f"hook {label} leaked key into {written.name}: {raw_written!r}")

            # Ordinary error still keeps its message; refusal still keeps none (SYRD-1206, SYRD-1220).
            ord_target = "syrd1214-ordinary:0"
            ord_res = subprocess.run(
                [sys.executable, str(hook_path), "idle", "--source", "claude.StopFailure",
                 "--target", ord_target, "--state-dir", str(hook_state_dir),
                 "--session-dir", str(hook_session_dir)],
                input=json.dumps({"session_id": "s-ord", "error": "server_error",
                                  "last_assistant_message": "Service temporarily unavailable"}),
                text=True, capture_output=True,
                env=base_hook_env, check=False,
            )
            check(ord_res.returncode == 0, f"hook ordinary failed: {ord_res.stderr!r}")
            ord_rec = json.loads((hook_state_dir / "syrd1214-ordinary_0.json").read_text(encoding="utf-8"))
            check((ord_rec.get("provider_error") or {}).get("message") == "Service temporarily unavailable",
                  f"ordinary error lost message: {ord_rec!r}")

            ref_transcript = Path(tmp) / "refusal-transcript.jsonl"
            ref_transcript.write_text(
                json.dumps({"type": "assistant", "uuid": "u-ref", "message": {"stop_reason": "refusal"}}) + "\n",
                encoding="utf-8",
            )
            refusal_phrase = "Output blocked by content filtering policy"
            for label, source, extra_env in (
                ("claude", "claude.StopFailure", {}),
                ("claude-glm", "claude-glm.StopFailure", {"SWITCHYARD_CLAUDE_GLM_PANE": "1"}),
            ):
                ref_target = f"syrd1220-refusal-{label}:0"
                ref_safe = "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in ref_target)
                ref_res = subprocess.run(
                    [sys.executable, str(hook_path), "idle", "--source", source,
                     "--target", ref_target, "--state-dir", str(hook_state_dir),
                     "--session-dir", str(hook_session_dir)],
                    input=json.dumps({"session_id": f"s-ref-{label}", "error": "invalid_request",
                                      "transcript_path": str(ref_transcript),
                                      "last_assistant_message": f"API Error: {refusal_phrase}"}),
                    text=True, capture_output=True,
                    env={**base_hook_env, **extra_env}, check=False,
                )
                check(ref_res.returncode == 0, f"hook refusal {label} failed: {ref_res.stderr!r}")
                ref_rec = json.loads((hook_state_dir / f"{ref_safe}.json").read_text(encoding="utf-8"))
                check((ref_rec.get("provider_error") or {}).get("message") == "",
                      f"refusal {label} kept message in pane state: {ref_rec!r}")
                for written in (hook_state_dir / f"{ref_safe}.json", hook_session_dir / f"{ref_safe}.json"):
                    raw_written = written.read_text(encoding="utf-8")
                    check(all(word not in raw_written for word in refusal_phrase.split()),
                          f"refusal {label} leaked refusal word into {written.name}: {raw_written!r}")
                ref_sess = json.loads((hook_session_dir / f"{ref_safe}.json").read_text(encoding="utf-8"))
                check((ref_sess.get("payload") or {}).get("transcript_path") == str(ref_transcript),
                      f"refusal {label} dropped transcript_path from session record: {ref_sess!r}")

            # SYRD-1220 (round 2): real hook preserves every reader-used payload field for Claude and agy,
            # including agy's `transcriptPath` read by `tool_denials.observe` and `model` read by
            # `session_records._session_payload_model_for_role`.
            from scripts.ticket_board import tool_denials

            claude_fields_target = "syrd1220-fields-claude:0"
            claude_fields_res = subprocess.run(
                [sys.executable, str(hook_path), "idle", "--source", "claude.SessionStart",
                 "--target", claude_fields_target, "--state-dir", str(hook_state_dir),
                 "--session-dir", str(hook_session_dir), "--record-session"],
                input=json.dumps({
                    "session_id": "s-claude-fields",
                    "transcript_path": "/tmp/claude-transcript.jsonl",
                    "model": "claude-sonnet-4-6",
                    "scratchpad_dir": "/tmp/scratch-claude",
                    "last_assistant_message": "should not be stored",
                }),
                text=True, capture_output=True, env=base_hook_env, check=False,
            )
            check(claude_fields_res.returncode == 0, f"hook claude fields failed: {claude_fields_res.stderr!r}")
            claude_fields_sess = json.loads(
                (hook_session_dir / "syrd1220-fields-claude_0.json").read_text(encoding="utf-8")
            )
            check(claude_fields_sess.get("payload") == {
                "session_id": "s-claude-fields",
                "transcript_path": "/tmp/claude-transcript.jsonl",
                "model": "claude-sonnet-4-6",
                "scratchpad_dir": "/tmp/scratch-claude",
            }, f"claude session record payload mismatch: {claude_fields_sess!r}")

            agy_transcript = Path(tmp) / "transcript.jsonl"
            agy_transcript.write_bytes(
                (ROOT / "tests/fixtures/syrd891_transcripts/denied_no_reason.jsonl").read_bytes()
            )
            agy_target = "syrd1220-agy-denials:0"
            agy_res = subprocess.run(
                [sys.executable, str(hook_path), "idle", "--source", "gemini.SessionStart",
                 "--target", agy_target, "--state-dir", str(hook_state_dir),
                 "--session-dir", str(hook_session_dir), "--record-session"],
                input=json.dumps({
                    "session_id": "s-agy-denials",
                    "transcriptPath": str(agy_transcript),
                    "model": "gemini-4-neon-low",
                    "last_assistant_message": "should not be stored",
                }),
                text=True, capture_output=True, env=base_hook_env, check=False,
            )
            check(agy_res.returncode == 0, f"hook agy failed: {agy_res.stderr!r}")
            agy_sess = json.loads((hook_session_dir / "syrd1220-agy-denials_0.json").read_text(encoding="utf-8"))
            check(agy_sess.get("payload") == {
                "session_id": "s-agy-denials",
                "transcriptPath": str(agy_transcript),
                "model": "gemini-4-neon-low",
            }, f"agy session record payload mismatch: {agy_sess!r}")
            observed = tool_denials.observe(str(hook_session_dir), agy_target)
            check(observed is not None and observed.get("denied") == 3 and bool(observed.get("suspects")),
                  f"tool_denials.observe failed on real hook session record: {observed!r}")
            check(any(hook_session_dir.iterdir()), "hook session records were not written into isolated --session-dir")
    finally:
        server.shutdown()
        server.server_close()
    print(f"OK: SYRD-1190/SYRD-1211/SYRD-1214/SYRD-1220 API credits probe suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
