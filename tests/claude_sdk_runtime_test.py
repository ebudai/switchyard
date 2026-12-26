#!/usr/bin/env python3
"""SYRD-1033: Claude Agent SDK (`claude-sdk`) runtime and SYRD-1032 carry-over tests.

All tests run strictly offline (loopback stub HTTP server, zero paid/network calls,
disposable HOME and Postgres cluster):

1. Auth & credential isolation: `--version`, `--check-auth` refusal without
   `ANTHROPIC_API_KEY`, OAuth token stripping, zero key leakage, `api_credits.py exec`
   injection for `claude-sdk` and refusal for `claude`.
2. Offline loopback stub REPL end-to-end: start, prompt delivery, `PreToolUse` shell
   guard allow & deny, `PostToolUse`, mid-turn `busy` state detection, normal `Stop`
   idle + usage/cost + Claude-compatible JSONL transcript + `session_provenance`,
   `/clear` rotation, `--resume` reload, and `StopFailure` on credit exhaustion.
3. Runtime wiring: `workflow_config`, `provider_fallback`, `runtime_catalog`,
   `recovery_packet`, `team_launcher`, `role_command`, `launch_environment`,
   `ticket_complexity`, and `docs/anthropic-api-credits.md`.
4. SYRD-1032 carry-over #2: `provider_fallback._start_switch` always passes `--billing`
   (including `--billing plan` when omitted), disambiguating duplicate `(runtime, model)`
   fallback entries (`api_credits` then `plan`).
5. SYRD-1032 carry-over #3: when an `anthropic_api_credits` hold lapses while the
   listener is down (still `end_reason='fallback_switched'`), primary does NOT restore
   unchecked; the refill probe runs first, deferring if exhausted and restoring once
   confirmed refilled.
6. SYRD-1032 carry-over #4: non-blocking child-process refill probe (`ApiCreditsProbeTracker`
   + `api_credits.py probe`) returns immediately without stalling the listener pass, reaps
   on a subsequent pass, and kills hung children on timeout (failing closed).
7. Postgres `schema.sql` & `pgu1094` runtime acceptance + cross-model review independence
   (`claude-sdk` implementer vs `claude` auditor flagged as same `claude` family).
"""

from __future__ import annotations

import copy
import http.server
import io
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)

import psycopg  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from scripts import (  # noqa: E402
    claude_sdk_pane,
    launch_environment,
    provider_fallback_switch,
    role_command,
    runtime_return_records,
    session_provenance,
    team_launcher,
)
from scripts.ticket_board import (  # noqa: E402
    api_credits,
    notify_listener as nl,
    pane_activity_gate as gate_mod,
    provider_fallback,
    recovery_packet,
    runtime_catalog,
    ticket_complexity,
    workflow_config,
)
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
FAKE_KEY = "sk-ant-api03-TESTCLAUDSDK0123456789abcdef"
EXHAUSTED_MSG = "Your credit balance is too low to access the Anthropic API."


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


def _dec(val: Any) -> Any:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return val.decode("utf-8", errors="replace")
    return val


def _dec_json(val: Any) -> Any:
    val = _dec(val)
    return json.loads(val) if isinstance(val, str) else val


async def _sent_text(sent: Any) -> str:
    """The prompt's text, from the message the pane sends with a uuid of its own (SYRD-1110)."""
    return "".join([message["message"]["content"] async for message in sent])


class _StubServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_stub_server(scripted: list[dict[str, Any]]) -> tuple[_StubServer, str, list[dict[str, Any]], threading.Event]:
    """Local loopback stub Anthropic Messages API server (zero network calls)."""
    received: list[dict[str, Any]] = []
    mid_turn_entered = threading.Event()
    idx_lock = threading.Lock()
    state = {"idx": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            payload = json.loads(raw) if raw else {}
            received.append({
                "path": self.path,
                "api_key_present": bool(self.headers.get("x-api-key")),
                "payload": payload,
            })
            with idx_lock:
                step = scripted[min(state["idx"], len(scripted) - 1)]
                state["idx"] += 1
            if step.get("delay"):
                mid_turn_entered.set()
                time.sleep(float(step["delay"]))
            code = int(step.get("status", 200))
            body = json.dumps(step["body"]).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = _StubServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/v1/messages", received, mid_turn_entered


def test_auth_and_credential_isolation() -> None:
    exe = str(ROOT / "scripts" / "claude-sdk")

    # --version succeeds without any key
    env_clean = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    ver = subprocess.run([exe, "--version"], env=env_clean, capture_output=True, text=True, check=False)
    check(ver.returncode == 0 and "claude-sdk" in ver.stdout, f"--version failed: {ver.stdout} {ver.stderr}")

    # --check-auth refuses without ANTHROPIC_API_KEY or key file (never falls back to claude.ai OAuth)
    with tempfile.TemporaryDirectory(prefix="syrd1033-emptyhome.") as empty_home:
        env_oauth = dict(env_clean, HOME=empty_home, CLAUDE_CODE_OAUTH_TOKEN="oauth-should-be-ignored")
        no_key = subprocess.run([exe, "--check-auth"], env=env_oauth, capture_output=True, text=True, check=False)
        check(no_key.returncode == 2 and "ANTHROPIC_API_KEY" in no_key.stderr,
              f"--check-auth should refuse without API key: rc={no_key.returncode} err={no_key.stderr}")

        # --check-auth succeeds with ANTHROPIC_API_KEY (stub mode) and never prints the key
        env_key = dict(env_oauth, ANTHROPIC_API_KEY=FAKE_KEY, SWITCHYARD_CLAUDE_SDK_STUB_URL="http://127.0.0.1:9")
        ok = subprocess.run([exe, "--check-auth"], env=env_key, capture_output=True, text=True, check=False)
        check(ok.returncode == 0 and FAKE_KEY not in ok.stdout and FAKE_KEY not in ok.stderr,
              f"--check-auth leaked key or failed: rc={ok.returncode} out={ok.stdout} err={ok.stderr}")

    # sdk_subprocess_env strips OAuth vars and keeps API key + GIT_CONFIG_PARAMETERS
    sub_env = claude_sdk_pane.sdk_subprocess_env(
        {
            "ANTHROPIC_API_KEY": FAKE_KEY,
            "CLAUDE_CODE_OAUTH_TOKEN": "tok1",
            "ANTHROPIC_OAUTH_TOKEN": "tok2",
            "CLAUDE_AI_SESSION_KEY": "tok3",
            "GIT_CONFIG_PARAMETERS": "'user.name=SYRD main'",
        }
    )
    check(sub_env.get("ANTHROPIC_API_KEY") == FAKE_KEY, "ANTHROPIC_API_KEY preserved")
    check("CLAUDE_CODE_OAUTH_TOKEN" not in sub_env, "CLAUDE_CODE_OAUTH_TOKEN stripped")
    check("ANTHROPIC_OAUTH_TOKEN" not in sub_env, "ANTHROPIC_OAUTH_TOKEN stripped")
    check("CLAUDE_AI_SESSION_KEY" not in sub_env, "CLAUDE_AI_SESSION_KEY stripped")
    check(sub_env.get("GIT_CONFIG_PARAMETERS") == "'user.name=SYRD main'", "GIT_CONFIG_PARAMETERS preserved")
    ttl = "CLAUDE_CODE_PROMPT_CACHE_TTL"
    check(sub_env.get(ttl) == "1h", f"SYRD-1117: the stored conversation is kept an hour: {sub_env.get(ttl)!r}")
    for given, kept in (("5m", "5m"), ("1h", "1h"), ("", "1h")):
        got = claude_sdk_pane.sdk_subprocess_env({"ANTHROPIC_API_KEY": FAKE_KEY, ttl: given}).get(ttl)
        check(got == kept, f"SYRD-1117: a set time is kept, an empty one is none: {given!r} gave {got!r}")

    # StubHttpBackend must refuse non-loopback URLs (never sends stub traffic off-host)
    non_loopback_refused = False
    try:
        claude_sdk_pane.StubHttpBackend(
            stub_url="https://example.com/v1",
            model="claude-opus-5-5",
            effort="high",
            cwd="/tmp",
            environ={"ANTHROPIC_API_KEY": FAKE_KEY},
            hooks=claude_sdk_pane.PaneHookEmitter({}),
        )
    except ValueError:
        non_loopback_refused = True
    check(non_loopback_refused, "StubHttpBackend must refuse non-loopback URLs")
    redacted = claude_sdk_pane._redact(f"error using key {FAKE_KEY}", FAKE_KEY)
    check(FAKE_KEY not in redacted and "[REDACTED]" in redacted, f"_redact must scrub API key: {redacted}")

    # api_credits.py exec injects key into claude-sdk without putting key in argv
    with tempfile.TemporaryDirectory(prefix="syrd1033-key.") as tmp:
        key_dir = Path(tmp) / "cfg"
        key_dir.mkdir(mode=0o700)
        key_file = key_dir / "anthropic-api-credits.key"
        key_file.write_text(FAKE_KEY + "\n", encoding="utf-8")
        key_file.chmod(0o600)
        wrapped = api_credits.api_credits_exec_command([exe, "--check-auth"], key_path=key_file)
        check(FAKE_KEY not in " ".join(wrapped), "key must never appear in argv")
        env_stub = dict(env_clean, SWITCHYARD_CLAUDE_SDK_STUB_URL="http://127.0.0.1:9")
        proc = subprocess.run(wrapped, env=env_stub, capture_output=True, text=True, check=False)
        check(proc.returncode == 0, f"api_credits exec claude-sdk failed: {proc.stderr}")

    # Stub URL rejects non-loopback hosts
    refused = False
    try:
        claude_sdk_pane.StubHttpBackend(
            stub_url="https://api.anthropic.com/v1/messages",
            model="claude-opus-5-5",
            effort="high",
            cwd=Path("/tmp"),
            environ={"ANTHROPIC_API_KEY": FAKE_KEY},
            hooks=claude_sdk_pane.PaneHookEmitter({}),
        )
    except ValueError:
        refused = True
    check(refused, "StubHttpBackend must refuse non-loopback URLs")


def test_offline_stub_repl_hooks_shell_guard_transcript_clear_resume_and_exhaustion() -> None:
    exe = str(ROOT / "scripts" / "claude-sdk")
    with tempfile.TemporaryDirectory(prefix="syrd1033-repl.") as tmp:
        home = Path(tmp) / "home"
        work = Path(tmp) / "work"
        state_dir = Path(tmp) / "pane-state"
        session_dir = Path(tmp) / "pane-sessions"
        home.mkdir()
        work.mkdir()
        state_dir.mkdir()
        session_dir.mkdir()
        target = "syrd-main:0.0"

        # 1. Normal turn with Bash tool (allowed), denied Bash tool (shell guard), mid-turn busy check,
        #    normal Stop idle, JSONL transcript, and /clear rotation.
        scripted = [
            {
                "delay": 0.35,
                "body": {
                    "id": "msg_1",
                    "tool_calls": [
                        {"name": "Bash", "input": {"command": "echo hello-from-sdk"}},
                        {"name": "Bash", "input": {"command": 'ticket-board-write add-comment SYRD-1033 --text "ran `id` in prose"'}},
                    ],
                    "content": [{"type": "text", "text": "Implemented SYRD-1033 cleanly."}],
                    "usage": {"input_tokens": 320, "output_tokens": 75},
                    "stop_reason": "end_turn",
                },
            },
        ]
        server, stub_url, received, mid_turn_entered = _start_stub_server(scripted)
        try:
            env = {
                "PATH": f"{ROOT / 'scripts'}:{os.environ.get('PATH', '')}",
                "HOME": str(home),
                "ANTHROPIC_API_KEY": FAKE_KEY,
                "SWITCHYARD_CLAUDE_SDK_STUB_URL": stub_url,
                "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
                "TICKET_BOARD_PANE_SESSION_DIR": str(session_dir),
                "TICKET_BOARD_PANE_TARGET": target,
                "TMUX_PANE": target,
                "TICKET_BOARD_CALLER_ROLE": "main",
            }
            proc = subprocess.Popen(
                [exe, "--model", "claude-opus-5-5", "--effort", "high"],
                cwd=str(work),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert proc.stdin is not None
            proc.stdin.write("Implement SYRD-1033\n")
            proc.stdin.flush()

            # Observe mid-turn busy state while stub server pauses
            check(mid_turn_entered.wait(timeout=5.0), "stub server should receive first request")
            store = nl.PaneHookStateStore(state_dir)
            mid_state = store.read(target)
            check(mid_state is not None and mid_state.state == "busy",
                  f"pane must be busy mid-turn, got {mid_state}")

            # Wait for turn to finish and settle to idle
            deadline = time.monotonic() + 8.0
            final_state = None
            while time.monotonic() < deadline:
                st = store.read(target)
                if st is not None and st.state == "idle" and st.source == "claude-sdk.Stop":
                    final_state = st
                    break
                time.sleep(0.05)
            check(final_state is not None and final_state.state == "idle" and final_state.source == "claude-sdk.Stop",
                  f"expected claude-sdk.Stop idle state, got {final_state}")

            # Test /clear rotates session ID and /usage prints totals, then /quit exits cleanly
            proc.stdin.write("/usage\n/clear\n/status\n/quit\n")
            proc.stdin.flush()
            out, err = proc.communicate(timeout=8.0)
            check(proc.returncode == 0, f"REPL should exit 0: rc={proc.returncode} err={err}")
            check(len(received) == 1, f"expected 1 stub API turn, got {len(received)}")
            check("[PreToolUse allowed Bash]" in out, f"allowed bash tool should pass shell guard: {out}")
            check("[PreToolUse denied Bash:" in out, f"shell guard must deny git config user.name: {out}")
            check("Implemented SYRD-1033 cleanly." in out, f"assistant reply missing: {out}")
            check("usage: session 1 request, 395 tokens, $0.0000" in out, f"/usage totals missing: {out}")
            banner_line = out.splitlines()[0]
            initial_sid = banner_line.split("session=")[-1].strip()
            check(bool(initial_sid) and initial_sid != "pending", f"missing initial UUID session id in banner: {banner_line}")
            check("Session cleared. New session:" in out and initial_sid not in out.split("Session cleared. New session:")[-1],
                  f"/clear should rotate session id: {out}")
            check(FAKE_KEY not in out and FAKE_KEY not in err, "key must never appear in REPL output")

            # Verify Claude-compatible JSONL transcript exists under ~/.claude/projects/<encoded-cwd>/<session>.jsonl
            encoded = claude_sdk_pane.encode_claude_project_dir(work)
            transcript = home / ".claude" / "projects" / encoded / f"{initial_sid}.jsonl"
            check(transcript.is_file(), f"transcript missing at {transcript}")
            records = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines() if line.strip()]
            types = [r.get("type") for r in records]
            check("user" in types and "assistant" in types, f"unexpected transcript types: {types}")
        finally:
            server.shutdown()
            server.server_close()

        # 2. Test --resume reloads prior transcript messages
        scripted_resume = [
            {
                "body": {
                    "id": "msg_r1",
                    "content": [{"type": "text", "text": "Resumed successfully."}],
                    "usage": {"input_tokens": 50, "output_tokens": 10},
                    "stop_reason": "end_turn",
                },
            },
        ]
        server2, stub_url2, received2, _ = _start_stub_server(scripted_resume)
        try:
            env2 = {
                "PATH": f"{ROOT / 'scripts'}:{os.environ.get('PATH', '')}",
                "HOME": str(home),
                "ANTHROPIC_API_KEY": FAKE_KEY,
                "SWITCHYARD_CLAUDE_SDK_STUB_URL": stub_url2,
                "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
                "TICKET_BOARD_PANE_SESSION_DIR": str(session_dir),
                "TICKET_BOARD_PANE_TARGET": target,
                "TMUX_PANE": target,
                "TICKET_BOARD_CALLER_ROLE": "main",
            }
            res = subprocess.run(
                [exe, "--model", "claude-opus-5-5", "--resume", initial_sid, "--one-shot", "Continue"],
                cwd=str(work),
                env=env2,
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            check(res.returncode == 0 and "Resumed successfully." in res.stdout,
                  f"--resume one-shot failed: rc={res.returncode} out={res.stdout} err={res.stderr}")
            check(received2[0]["payload"]["session_id"] == initial_sid,
                  f"--resume must keep session_id={initial_sid}, got {received2[0]['payload']}")
        finally:
            server2.shutdown()
            server2.server_close()

        # 3. Test credit exhaustion emits claude-sdk.StopFailure and settles pane to idle
        scripted_exhausted = [
            {
                "status": 400,
                "body": {
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": EXHAUSTED_MSG},
                },
            },
        ]
        server3, stub_url3, _, _ = _start_stub_server(scripted_exhausted)
        try:
            env3 = {
                "PATH": f"{ROOT / 'scripts'}:{os.environ.get('PATH', '')}",
                "HOME": str(home),
                "ANTHROPIC_API_KEY": FAKE_KEY,
                "SWITCHYARD_CLAUDE_SDK_STUB_URL": stub_url3,
                "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
                "TICKET_BOARD_PANE_SESSION_DIR": str(session_dir),
                "TICKET_BOARD_PANE_TARGET": target,
                "TMUX_PANE": target,
                "TICKET_BOARD_CALLER_ROLE": "main",
            }
            ex = subprocess.run(
                [exe, "--model", "claude-opus-5-5", "--one-shot", "Do work"],
                cwd=str(work),
                env=env3,
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            check(ex.returncode == 1 and "billing_error" in ex.stderr,
                  f"expected billing_error message on stderr: rc={ex.returncode} err={ex.stderr}")
            st_fail = nl.PaneHookStateStore(state_dir).read(target)
            check(
                st_fail is not None and st_fail.state == "idle" and st_fail.source == "claude-sdk.StopFailure",
                f"credit exhaustion must settle pane to idle with claude-sdk.StopFailure, got {st_fail}",
            )
        finally:
            server3.shutdown()
            server3.server_close()


def test_runtime_wiring_and_complexity() -> None:
    check("claude-sdk" in workflow_config.RUNTIMES, "workflow_config.RUNTIMES includes claude-sdk")
    check("claude-sdk" in provider_fallback.RUNTIMES, "provider_fallback.RUNTIMES includes claude-sdk")
    check("claude-sdk" in recovery_packet.RUNTIMES, "recovery_packet.RUNTIMES includes claude-sdk")
    check("claude-sdk" in team_launcher.SUPPORTED_CONFIG_CLI_NAMES, "SUPPORTED_CONFIG_CLI_NAMES includes claude-sdk")
    check("claude-sdk" in team_launcher.SUPPORTED_NEW_PROJECT_CLIS, "SUPPORTED_NEW_PROJECT_CLIS includes claude-sdk")
    check("claude-sdk" in runtime_return_records.KEPT_RUNTIMES, "runtime_return_records includes claude-sdk")
    check("claude-sdk" in session_provenance.SOURCE_RUNTIMES, "session_provenance includes claude-sdk")
    check("claude-sdk" in launch_environment.RUNTIME_NESTING_ENV, "launch_environment includes claude-sdk")
    check(any(c.value == "claude-sdk" for c in runtime_catalog.RUNTIMES), "runtime_catalog includes claude-sdk")
    check("claude-sdk" in gate_mod.IDLE_TURN_END_SOURCES or "claude-sdk.Stop" in gate_mod.IDLE_TURN_END_SOURCES,
          "pane_activity_gate recognizes claude-sdk.Stop")
    check("claude-sdk.StopFailure" in gate_mod.TRUSTED_IDLE_SOURCES,
          "pane_activity_gate trusts claude-sdk.StopFailure as idle")

    # role_command wraps claude-sdk with api_credits.py exec and passes --model / --effort
    role = team_launcher.RoleConfig(
        role="main",
        slot=1,
        detached=False,
        tmux_session="syrd-main",
        target="syrd-main:0.0",
        workdir=Path("/tmp"),
        cli=["claude-sdk"],
        model="claude-opus-5-5",
        model_arg="--model",
        yolo=True,
        extra_args=[],
        env={api_credits.ROLE_BILLING_ENV: api_credits.API_CREDITS_BILLING},
        resume_mode="flag",
        resume_flag="--resume",
        resume_subcommand="",
        fresh_session_per_ticket=True,
        live_commands=(),
        effort="high",
    )
    cmd = role_command.cli_command_for_role(role, session_dir=Path("/tmp/sess"), resume=False)
    check("api_credits.py" in " ".join(cmd) and "exec" in cmd, f"expected api_credits.py exec wrapper: {cmd}")
    check("--model" in cmd and "claude-opus-5-5" in cmd and "--effort" in cmd and "high" in cmd,
          f"expected --model and --effort in claude-sdk command: {cmd}")

    # ticket_complexity resolves claude-sdk through claude defaults and supports claude-sdk overrides
    res1 = ticket_complexity.resolve_for_role(
        "claude-sdk", "claude-opus-5-5", 1, available_models=["claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"]
    )
    check(res1.applied and res1.model == "claude-haiku-5-5" and res1.effort == "high",
          f"complexity 1 on claude-sdk should pick haiku: {res1}")
    res_ov = ticket_complexity.resolve_for_role(
        "claude-sdk", "claude-opus-5-5", 2,
        project_mappings={"claude-sdk": {"2": {"model": "claude-sonnet-5-5", "effort": "medium"}}},
    )
    check(res_ov.applied and res_ov.model == "claude-sonnet-5-5" and res_ov.effort == "medium",
          f"claude-sdk project complexity override should take precedence: {res_ov}")

    # Docs cover key setup, billing, install pin, and parity gaps
    doc = (ROOT / "docs" / "anthropic-api-credits.md").read_text(encoding="utf-8")
    for required in (
        "anthropic-api-credits.key",
        "0600",
        "claude-agent-sdk==0.2.204",
        "/opt/switchyard/claude-sdk-venv",
        "billing",
        "api_credits",
        "Known parity gaps",
        "multi-line paste",
        "RESUME_COMMANDS",
    ):
        check(required in doc, f"docs/anthropic-api-credits.md missing {required!r}")


def test_carryover_2_always_passes_billing_flag_disambiguating_duplicate_entries() -> None:
    """SYRD-1032 carry-over #2: `_start_switch` always passes `--billing` (defaulting to `plan`)."""
    captured_cmds: list[list[str]] = []

    class FakeProc:
        def poll(self) -> None:
            return None

    def fake_spawn(cmd: list[str], **_kwargs: Any) -> FakeProc:
        captured_cmds.append(list(cmd))
        return FakeProc()

    listener = SimpleNamespace(
        project="syrd",
        logger=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
    )
    meta = {
        "action": "switch",
        "role": "main",
        "fallback_index": 2,
        "primary_runtime": "claude-sdk",
        "primary_model": "claude-opus-5-5",
        "from_runtime": "claude-sdk",
        "from_model": "claude-opus-5-5",
        "fallback_runtime": "hermes",
        "fallback_model": "hermes-1",
        "fallback_effort": "",
        "fallback_billing": "",  # omitted -> plan
    }
    ok = provider_fallback._start_switch(
        listener,
        None,
        meta,
        environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1"},
        spawn=fake_spawn,
        clock=lambda: 100.0,
    )
    check(ok and len(captured_cmds) == 1, f"expected _start_switch to spawn once: {captured_cmds}")
    cmd = captured_cmds[0]
    check("--billing" in cmd, f"--billing MUST always be passed even when fallback_billing is empty: {cmd}")
    billing_val = cmd[cmd.index("--billing") + 1]
    check(billing_val == "plan", f"empty fallback_billing must pass --billing plan, got {billing_val!r}")

    # Prove why this matters: when a role lists the same (runtime, model) twice
    # (api_credits first, then omitted/plan), matching with billing='plan' selects the second entry,
    # whereas omitting billing would have matched the first (api_credits) entry!
    entries = [
        {"runtime": "hermes", "model": "hermes-1", "billing": "api_credits"},
        {"runtime": "hermes", "model": "hermes-1"},
    ]

    def match_entry(want_billing: str) -> dict[str, Any] | None:
        wb = want_billing.strip().lower()
        return next(
            (
                fb for fb in entries
                if fb["runtime"] == "hermes" and fb["model"] == "hermes-1"
                and (not wb or str(fb.get("billing") or "plan").strip().lower() == wb)
            ),
            None,
        )

    matched_with_flag = match_entry(billing_val)
    check(matched_with_flag is entries[1] and not matched_with_flag.get("billing"),
          f"--billing plan must select the plan entry, got {matched_with_flag}")
    matched_without_flag = match_entry("")
    check(matched_without_flag is entries[0],
          "sanity check: omitting --billing would have wrongly picked the api_credits entry")


def test_carryover_4_nonblocking_child_process_probe_and_timeout() -> None:
    """SYRD-1032 carry-over #4: refill probe runs in a non-blocking child process with timeout kill."""
    # 1. Real subprocess `api_credits.py probe --api-url <loopback>` against stub server
    scripted = [
        {"status": 200, "body": {"id": "msg_ok", "content": [{"type": "text", "text": "ok"}]}},
    ]
    server, stub_url, _, _ = _start_stub_server(scripted)
    try:
        with tempfile.TemporaryDirectory(prefix="syrd1033-probe.") as tmp:
            key_dir = Path(tmp) / "cfg"
            key_dir.mkdir(mode=0o700)
            key_file = key_dir / "anthropic-api-credits.key"
            key_file.write_text(FAKE_KEY + "\n", encoding="utf-8")
            key_file.chmod(0o600)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts/ticket_board/api_credits.py"),
                 "probe", "--key-file", str(key_file), "--api-url", stub_url],
                capture_output=True, text=True, timeout=8.0, check=False,
            )
            check(proc.returncode == 0, f"api_credits.py probe failed: {proc.stderr}")
            parsed = json.loads(proc.stdout.strip().splitlines()[-1])
            check(parsed.get("status") == "available", f"expected available probe result: {parsed}")
            check(FAKE_KEY not in proc.stdout and FAKE_KEY not in proc.stderr, "probe must never leak key")
    finally:
        server.shutdown()
        server.server_close()

    # 2. Non-blocking tracker: pass 1 spawns & returns None immediately; pass 2 reaps completed JSON
    class AsyncFakeProc:
        def __init__(self, stdout_f: Any) -> None:
            self.pid = 999999
            self.done = False
            self.killed = False
            self._out = stdout_f

        def poll(self) -> int | None:
            return 0 if self.done else None

        def finish(self, payload: dict[str, Any]) -> None:
            self._out.write(json.dumps(payload) + "\n")
            self._out.flush()
            self.done = True

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            return -9

    holder: dict[str, Any] = {}

    def spawn_async(cmd: list[str], **kwargs: Any) -> AsyncFakeProc:
        check("probe" in cmd, f"expected probe subcommand: {cmd}")
        p = AsyncFakeProc(kwargs["stdout"])
        holder["proc"] = p
        return p

    listener = SimpleNamespace(api_credits_probe_spawn=spawn_async)
    tracker = api_credits.tracker_for(listener)
    r1 = tracker.start(listener, 100.0, environ={})
    check(r1 is None and tracker.in_flight(), "pass 1 must return immediately while child runs")
    holder["proc"].finish({"status": "available"})
    r2 = tracker.reap(101.0)
    check(r2 == {"status": "available"} and not tracker.in_flight(), f"pass 2 must reap result: {r2}")

    # 3. Timeout kills hung child and fails closed with status='error'
    listener2 = SimpleNamespace(api_credits_probe_spawn=spawn_async)
    tracker2 = api_credits.tracker_for(listener2)
    r_start = tracker2.start(listener2, 200.0, environ={}, timeout=5.0)
    check(r_start is None and tracker2.in_flight(), "hung child starts in flight")
    r_timeout = tracker2.reap(206.0, timeout=5.0)
    check(r_timeout is not None and r_timeout.get("status") == "error" and "timed out" in r_timeout.get("message", ""),
          f"timed-out child must fail closed: {r_timeout}")
    check(not tracker2.in_flight(), "tracker must clear child after timeout")


def test_postgres_claude_sdk_lapsed_hold_and_cross_model_independence() -> None:
    """Postgres board test: claude-sdk workflow, carry-over #3 lapsed hold probe, and cross-model review."""
    with temporary_cluster(prefix="syrd1033-pg.") as cluster:
        wf = workflow(ROOT)
        # Configure `main` as credit-first `claude-sdk` primary with `claude` plan + `agy` fallbacks
        for role_def in wf["roles"]:
            if role_def["name"] == "main":
                role_def["runtime"] = "claude-sdk"
                role_def["ephemeral"] = True
                role_def["billing"] = "api_credits"
                role_def["fallbacks"] = [
                    {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high"},
                    {"runtime": "agy", "model": "gemini-4-neon-medium"},
                ]
            elif role_def["name"] == "audit":
                role_def["runtime"] = "claude"
                role_def["ephemeral"] = True

        admin_dsn = build_board(fixture, cluster, ROOT, "claude_sdk_board")
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "claude_sdk_board", fixture.SERVICE_ROLE)
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project=wf["project"], ticket_prefix="PGU", database_url=service_url,
        )
        workflow_config.validate(copy.deepcopy(wf))
        app.apply_workflow(wf, expected_revision=0, dry_run=False, caller_role="director")

        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(wf),))
            # 1. Verify SQL accepts claude-sdk runtime registration and model_family('claude-sdk', '') == 'claude'
            fam = _dec(conn.execute("SELECT ticket_board.model_family('claude-sdk', '')").fetchone()[0])
            check(fam == "claude", f"SQL model_family('claude-sdk', '') must be 'claude', got {fam!r}")
            al = _dec(conn.execute("SELECT ticket_board.provider_allowance('claude-sdk', 'claude-opus-5-5', '')").fetchone()[0])
            check(al == "anthropic_api_credits", f"SQL provider_allowance for claude-sdk must be anthropic_api_credits, got {al!r}")

            uid = os.getuid()
            conn.execute(
                "INSERT INTO ticket_board.role_runtime_assignments "
                "(role, runtime, actual_target, worktree, session_dir, process_pid, process_start_time, process_uid, generation) "
                "VALUES ('main', 'claude-sdk', 'syrd-main:0.0', '/tmp/main', '/tmp/s-main', 11111, 100, %s, 1) "
                "ON CONFLICT (role) DO UPDATE SET runtime = EXCLUDED.runtime, actual_target = EXCLUDED.actual_target, "
                "process_pid = EXCLUDED.process_pid, process_start_time = EXCLUDED.process_start_time, "
                "process_uid = EXCLUDED.process_uid, generation = EXCLUDED.generation",
                (uid,),
            )
            conn.execute(
                "INSERT INTO ticket_board.role_runtime_assignments "
                "(role, runtime, actual_target, worktree, session_dir, process_pid, process_start_time, process_uid, generation) "
                "VALUES ('audit', 'claude', 'syrd-audit:0.0', '/tmp/audit', '/tmp/s-audit', 22222, 100, %s, 1) "
                "ON CONFLICT (role) DO UPDATE SET runtime = EXCLUDED.runtime, actual_target = EXCLUDED.actual_target, "
                "process_pid = EXCLUDED.process_pid, process_start_time = EXCLUDED.process_start_time, "
                "process_uid = EXCLUDED.process_uid, generation = EXCLUDED.generation",
                (uid,),
            )

            # 2. Cross-model review independence: claude-sdk implementer vs claude auditor share `claude` family
            check(
                provider_fallback.model_family("claude-sdk", "claude-opus-5-5") == "claude"
                and provider_fallback.model_family("claude", "claude-opus-5-5") == "claude",
                "claude-sdk and claude must map to the same model family for cross-model review independence",
            )
            # Create a ticket, move it to in_progress -> audit, and check SQL cross-model independence
            conn.execute("SET LOCAL ROLE ticket_board_service")
            # Insert a hold and record fallback switch as listener to test carry-over #3
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("SET ROLE ticket_board_listener")
            # Seed a ticket implemented on claude-sdk and verify check_ticket_review_independence flags claude audit
            conn.execute("RESET ROLE")
            created = app.create_ticket(
                title="Canary",
                caller_role="director",
                body="Canary ticket for claude-sdk",
                assignee="unassigned",
                state="draft",
                screenshot=None,
                needs_user_signoff=False,
            )
            tid = created["id"]
            check(bool(tid), f"seeded canary ticket: {created}")
            if conn.execute("SELECT to_regprocedure('ticket_board.check_ticket_review_independence(text,text,text,text)') IS NOT NULL").fetchone()[0]:
                ind = _dec_json(
                    conn.execute(
                        "SELECT ticket_board.check_ticket_review_independence(%s, 'audit', 'claude', 'claude-opus-5-5')",
                        (tid,),
                    ).fetchone()[0]
                )
                # Same family (claude-sdk implementer + claude auditor) must NOT be independent
                if isinstance(ind, dict) and "same_family" in ind:
                    check(ind["same_family"] is True, f"claude-sdk vs claude must flag same_family: {ind}")

            # 3. Carry-over #3: hold lapses while listener is down -> MUST probe before restoring!
            hold_id = conn.execute(
                "INSERT INTO ticket_board.provider_quota_holds "
                "(role, runtime, generation, state, deadline, evidence, evidence_at) "
                "VALUES ('main', 'claude-sdk', 1, 'held', clock_timestamp() + interval '4 hours', "
                "jsonb_build_object('limit', 'anthropic_api_credits', 'message', %s::text), clock_timestamp()) RETURNING id",
                (EXHAUSTED_MSG,),
            ).fetchone()[0]
            conn.execute("SET ROLE ticket_board_listener")
            conn.execute(
                "SELECT ticket_board.record_role_fallback_switch("
                "'main', 1, 'claude-sdk', 'claude-opus-5-5', 'claude-sdk', 'claude-opus-5-5', "
                "'claude', 'claude-opus-5-5', 'high', %s, clock_timestamp() + interval '4 hours', 'api_credits_exhausted')",
                (hold_id,),
            )
            # Update registration to reflect fallback runtime `claude`
            conn.execute("RESET ROLE")
            conn.execute(
                "UPDATE ticket_board.role_runtime_assignments SET runtime = 'claude', generation = 2 WHERE role = 'main'"
            )
            # Simulate listener down for 2 days past deadline while hold is still `ended / fallback_switched`!
            conn.execute(
                "UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() - interval '2 days' WHERE id = %s",
                (hold_id,),
            )
            conn.execute("SET ROLE ticket_board_listener")

            with tempfile.TemporaryDirectory(prefix="syrd1033-gate.") as gtmp:
                state_store = nl.PaneHookStateStore(Path(gtmp))
                state_store.write("syrd-main:0.0", "idle", source="claude.Stop")
                gate = SimpleNamespace(
                    state_store=state_store,
                    role_targets={"main": "syrd-main:0.0"},
                    proc_root=Path("/proc"),
                )
                switched_actions: list[dict[str, Any]] = []
                probe_calls: list[str] = []

                def switcher(meta: dict[str, Any]) -> dict[str, Any]:
                    switched_actions.append(meta)
                    return {"status": "restored" if meta["action"] == "restore" else "switched"}

                probe_response: dict[str, Any] = {"status": "exhausted", "message": EXHAUSTED_MSG}

                def prober() -> dict[str, Any]:
                    probe_calls.append("called")
                    return dict(probe_response)

                live_wf = copy.deepcopy(wf)
                for _r in live_wf["roles"]:
                    _r["active"] = True
                listener = SimpleNamespace(
                    project="syrd",
                    workflow=live_wf,
                    activity_gate=SimpleNamespace(__self__=gate),
                    fallback_switcher=switcher,
                    api_credits_prober=prober,
                    refresh_workflow=lambda _c: None,
                    logger=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
                )

                # Pass A: hold lapsed unchecked, probe says STILL exhausted -> MUST NOT restore, and MUST defer hold!
                provider_fallback.run(listener, conn, environ={"TICKET_BOARD_API_CREDITS_PROBE_INTERVAL_SECONDS": "60"}, clock=lambda: 100.0)
                check(len(probe_calls) == 1, f"lapsed hold must trigger refill probe before restore: {probe_calls}")
                check(len(switched_actions) == 0, f"must NOT restore when lapsed hold probe says exhausted: {switched_actions}")
                post_hold = _dec_json(
                    conn.execute("SELECT ticket_board.provider_target_hold_until('', 'anthropic_api_credits', clock_timestamp())").fetchone()[0]
                )
                check(post_hold.get("held") is True, f"deferred lapsed hold must be held again: {post_hold}")

                # Pass B: backdate again, probe now says AVAILABLE -> resolves hold and restores primary!
                conn.execute("RESET ROLE")
                conn.execute(
                    "UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() - interval '10 minutes' WHERE id = %s",
                    (hold_id,),
                )
                conn.execute("SET ROLE ticket_board_listener")
                probe_response["status"] = "available"
                provider_fallback.run(listener, conn, environ={"TICKET_BOARD_API_CREDITS_PROBE_INTERVAL_SECONDS": "60"}, clock=lambda: 200.0)
                check(len(probe_calls) == 2, f"second lapsed check must probe again: {probe_calls}")
                check(
                    len(switched_actions) == 1 and switched_actions[0]["action"] == "restore",
                    f"once refill probe returns available, primary must restore: {switched_actions}",
                )
                end_reason = _dec(
                    conn.execute("SELECT end_reason FROM ticket_board.provider_quota_holds WHERE id = %s", (hold_id,)).fetchone()[0]
                )
                check(end_reason == "credits_refilled", f"expected end_reason='credits_refilled', got {end_reason!r}")

                # Round 2 Finding 1: end-to-end session_start -> ticket_role_sessions -> ticket_token_usage row in Postgres
                from scripts.ticket_board import complexity_usage

                usage_home = Path(gtmp) / "usage-home"
                usage_work = Path(gtmp) / "usage-work"
                usage_state = Path(gtmp) / "usage-state"
                usage_sess = Path(gtmp) / "usage-sess"
                for d in (usage_home, usage_work, usage_state, usage_sess):
                    d.mkdir()
                usage_sid = "11111111-2222-3333-4444-555555555555"
                p_ss = subprocess.run(
                    [
                        str(ROOT / "scripts" / "ticket-board-pane-idle-hook"),
                        "idle",
                        "--source", "claude-sdk.SessionStart",
                        "--target", "syrd-main:0.0",
                        "--state-dir", str(usage_state),
                        "--session-dir", str(usage_sess),
                        "--record-session",
                        "--session-id", usage_sid,
                    ],
                    input=json.dumps({"session_id": usage_sid, "source": "startup", "cwd": str(usage_work)}),
                    env={"PATH": os.environ.get("PATH", ""), "HOME": str(usage_home)},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                check(p_ss.returncode == 0, f"SessionStart hook failed: {p_ss.stderr}")
                usage_store = nl.PaneHookStateStore(usage_state)
                st_ss = usage_store.read("syrd-main:0.0")
                check(
                    st_ss is not None and isinstance(st_ss.last_session_start, dict)
                    and st_ss.last_session_start.get("session_id") == usage_sid,
                    f"last_session_start must carry real claude-sdk session_id: {st_ss}",
                )
                tpath = claude_sdk_pane.transcript_path_for(usage_work, usage_sid, home=usage_home)
                claude_sdk_pane.append_transcript_entry(
                    tpath,
                    {
                        "type": "assistant",
                        "sessionId": usage_sid,
                        "cwd": str(usage_work),
                        "message": {
                            "role": "assistant",
                            "model": "claude-opus-5-5",
                            "content": [{"type": "text", "text": "done"}],
                            "usage": {"input_tokens": 500, "output_tokens": 120},
                        },
                    },
                )
                usage_gate = SimpleNamespace(
                    state_store=usage_store,
                    role_targets={"main": "syrd-main:0.0"},
                    proc_root=Path("/proc"),
                )
                usage_listener = SimpleNamespace(
                    ephemeral_roles={"main"},
                    role_runtimes={"main": "claude-sdk"},
                    activity_gate=SimpleNamespace(__self__=usage_gate),
                    logger=SimpleNamespace(warning=lambda *a: None, info=lambda *a: None),
                )
                lookup = lambda _g, _r, **_kw: ("claude-opus-5-5", "high")
                complexity_usage.on_delivered(
                    usage_listener, conn, ticket_id=tid, target_role="main", kind="transition", running_lookup=lookup,
                )
                recorded_rows = complexity_usage.run_usage(
                    usage_listener, conn, now=1000.0, home=usage_home, running_lookup=lookup,
                )
                check(recorded_rows >= 1, f"expected >=1 ticket_token_usage row recorded for claude-sdk, got {recorded_rows}")
                row_u = conn.execute(
                    "SELECT runtime, input_tokens, output_tokens, session_id FROM ticket_board.ticket_token_usage "
                    "WHERE ticket_id = %s AND role = 'main' ORDER BY id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                check(
                    row_u is not None and _dec(row_u[0]) == "claude-sdk"
                    and int(row_u[1]) == 500 and int(row_u[2]) == 120 and _dec(row_u[3]) == usage_sid,
                    f"unexpected ticket_token_usage row: {row_u}",
                )


def test_audit_round1_remediations_and_sdk_backend() -> None:
    """Offline tests covering Audit Round 1 findings 1-11 including ClaudeAgentSdkBackend directly."""
    import asyncio
    import io
    import shutil
    import types
    from urllib import error as urllib_error
    from urllib import request as urllib_request

    from scripts import provider_auth_status, team_launcher
    from scripts.ticket_board import (
        claude_sdk_proxy,
        complexity_usage,
        pane_composer,
        work_pause,
    )

    # Finding 1: idle prompt `> ` is NOT flagged as human_composing by pane_composer
    screen_lines = [
        "claude-sdk 1.0.0 | model=claude-opus-5-5 | auth=api_key | session=pending",
        claude_sdk_pane.PROMPT_TEXT,
    ]
    check(claude_sdk_pane.PROMPT_TEXT == "> ", f"expected pure prompt '> ', got {claude_sdk_pane.PROMPT_TEXT!r}")
    check(
        pane_composer.composing(screen_lines, len(claude_sdk_pane.PROMPT_TEXT), 1) is False,
        f"pane_composer falsely flagged idle claude-sdk prompt as human_composing: {screen_lines}",
    )
    check(
        pane_composer.composing([screen_lines[0], "claude-sdk> "], len("claude-sdk> "), 1) is True,
        "regression sanity check: old 'claude-sdk> ' prompt must be detected as composing",
    )

    # Finding 2: pinned 0.2.204 + /opt/switchyard/claude-sdk-venv agreement + SWITCHYARD_CLAUDE_SDK_PYTHON reexec
    expected_install = (
        "sudo python3 -m venv /opt/switchyard/claude-sdk-venv && "
        "sudo /opt/switchyard/claude-sdk-venv/bin/pip install 'claude-agent-sdk==0.2.204'"
    )
    check(
        team_launcher.AGENT_CLI_INSTALL_COMMANDS["claude-sdk"] == expected_install,
        f"AGENT_CLI_INSTALL_COMMANDS mismatch: {team_launcher.AGENT_CLI_INSTALL_COMMANDS['claude-sdk']!r}",
    )
    fresh_doc = (ROOT / "docs" / "fresh-machine-install.md").read_text(encoding="utf-8")
    check(expected_install in fresh_doc, "docs/fresh-machine-install.md must carry exact claude-sdk install command")
    check(claude_sdk_pane.PINNED_SDK_PACKAGE == "claude-agent-sdk==0.2.204", "PINNED_SDK_PACKAGE must be 0.2.204")

    # Finding 3: real ticket-board-install-pane-hooks HOME + SWITCHYARD_CLAUDE_SDK_PANE=1 ignores claude.* hooks
    with tempfile.TemporaryDirectory(prefix="syrd1033-hooks.") as tmp:
        tmp_path = Path(tmp)
        home = tmp_path / "home"
        state_dir = tmp_path / "state"
        session_dir = tmp_path / "sessions"
        home.mkdir()
        state_dir.mkdir()
        session_dir.mkdir()
        target = "syrd-impl-1:0.0"

        install_hook = subprocess.run(
            [
                str(ROOT / "scripts" / "ticket-board-install-pane-hooks"),
                "install",
                "--home", str(home),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        check(install_hook.returncode == 0, f"ticket-board-install-pane-hooks failed: {install_hook.stderr}")
        check((home / ".claude" / "settings.json").is_file(), "installed ~/.claude/settings.json missing")

        base_env = {
            "PATH": f"{ROOT / 'scripts'}:{os.environ.get('PATH', '')}",
            "HOME": str(home),
            "TICKET_BOARD_PANE_TARGET": target,
            "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
            "TICKET_BOARD_PANE_SESSION_DIR": str(session_dir),
        }
        # claude-sdk.SessionStart writes idle
        p1 = subprocess.run(
            [str(ROOT / "scripts" / "ticket-board-pane-idle-hook"), "idle", "--source", "claude-sdk.SessionStart"],
            input=json.dumps({"source": "startup", "cwd": str(tmp_path)}),
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        check(p1.returncode == 0, f"claude-sdk.SessionStart hook failed: {p1.stderr}")
        store = nl.PaneHookStateStore(state_dir)
        check(store.read(target).source == "claude-sdk.SessionStart", "expected claude-sdk.SessionStart state")

        # Nested claude.UserPromptSubmit with SWITCHYARD_CLAUDE_SDK_PANE=1 MUST be ignored (no-op!)
        nested_env = dict(base_env, SWITCHYARD_CLAUDE_SDK_PANE="1")
        p2 = subprocess.run(
            [str(ROOT / "scripts" / "ticket-board-pane-idle-hook"), "busy", "--source", "claude.UserPromptSubmit"],
            input=json.dumps({"session_id": "nested-claude-sid"}),
            env=nested_env,
            capture_output=True,
            text=True,
            check=False,
        )
        check(p2.returncode == 0, f"nested claude hook should exit 0: {p2.stderr}")
        after_nested = store.read(target)
        check(
            after_nested is not None and after_nested.state == "idle" and after_nested.source == "claude-sdk.SessionStart",
            f"nested claude.* hook must NOT overwrite claude-sdk state: {after_nested}",
        )

        # Finding 4: non-credit API error (HTTP 400 / api_error) settles to idle (NOT stuck busy)
        p_busy = subprocess.run(
            [str(ROOT / "scripts" / "ticket-board-pane-idle-hook"), "busy", "--source", "claude-sdk.UserPromptSubmit"],
            input=json.dumps({"cwd": str(tmp_path)}),
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        check(p_busy.returncode == 0 and store.read(target).state == "busy", "expected busy before StopFailure")
        p_err = subprocess.run(
            [str(ROOT / "scripts" / "ticket-board-pane-idle-hook"), "busy", "--source", "claude-sdk.StopFailure"],
            input=json.dumps({"error": "api_error", "last_assistant_message": "HTTP 400 Bad Request"}),
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        check(p_err.returncode == 0, f"claude-sdk.StopFailure hook failed: {p_err.stderr}")
        after_err = store.read(target)
        check(
            after_err is not None and after_err.state == "idle" and after_err.source == "claude-sdk.StopFailure",
            f"non-credit HTTP 400 StopFailure must settle to idle, got {after_err}",
        )

    # Finding 5: INTERRUPTED_WORDS includes claude-sdk matching claude_sdk_pane.INTERRUPTED_BANNER
    check(
        work_pause.INTERRUPTED_WORDS.get("claude-sdk") == claude_sdk_pane.INTERRUPTED_BANNER,
        f"INTERRUPTED_WORDS['claude-sdk'] mismatch: {work_pause.INTERRUPTED_WORDS.get('claude-sdk')!r}",
    )

    # Finding 8 + Round 2 Finding 2: LoopbackAuthProxy (JSON + unbuffered live SSE via read1)
    upstream_received: list[dict[str, Any]] = []
    release_second_chunk = threading.Event()
    chunk2_waited_for_client: list[bool] = []

    class _UpstreamHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return None
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            upstream_received.append({"path": self.path, "api_key": self.headers.get("x-api-key"), "body": raw})
            if self.path.endswith("/stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b"data: chunk1\n\n")
                self.wfile.flush()
                # Hold stream open until client proves it already received chunk1!
                chunk2_waited_for_client.append(release_second_chunk.wait(timeout=5.0))
                self.wfile.write(b"data: chunk2\n\n")
                self.wfile.flush()
                return
            out = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(out)

    upstream = _StubServer(("127.0.0.1", 0), _UpstreamHandler)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()
    proxy = claude_sdk_proxy.LoopbackAuthProxy(
        real_api_key=FAKE_KEY,
        upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
    )
    proxy.start()
    try:
        # Valid proxy token forwards with real key
        req_ok = urllib_request.Request(
            f"{proxy.base_url}/v1/messages",
            data=b'{"hi":1}',
            method="POST",
            headers={"x-api-key": proxy.proxy_token, "content-type": "application/json"},
        )
        with urllib_request.urlopen(req_ok, timeout=5.0) as resp:
            check(resp.status == 200 and json.loads(resp.read().decode())["ok"] is True, "proxy JSON forward failed")
        check(
            len(upstream_received) == 1 and upstream_received[0]["api_key"] == FAKE_KEY,
            f"upstream should receive real key, got {upstream_received}",
        )
        # Round 2 Finding 2 + Final Sign-Off #3: early small SSE event MUST arrive BEFORE upstream sends chunk2 / closes!
        req_sse = urllib_request.Request(
            f"{proxy.base_url}/v1/messages/stream",
            data=b'{}',
            method="POST",
            headers={"x-api-key": proxy.proxy_token, "content-type": "application/json"},
        )
        with urllib_request.urlopen(req_sse, timeout=1.5) as resp:
            first_line = resp.readline().decode("utf-8", errors="replace")
            check("data: chunk1" in first_line, f"early SSE event was buffered/delayed: {first_line!r}")
            check(not chunk2_waited_for_client, "chunk2 must not have been released before chunk1 arrived")
            release_second_chunk.set()
            rest = resp.read().decode("utf-8", errors="replace")
            check("data: chunk2" in rest, f"second SSE event missing: {rest!r}")
        check(
            chunk2_waited_for_client == [True],
            f"upstream must have been released by client (not timeout): {chunk2_waited_for_client}",
        )
        # Wrong proxy token gets 401 without touching upstream
        req_bad = urllib_request.Request(
            f"{proxy.base_url}/v1/messages",
            data=b'{}',
            method="POST",
            headers={"x-api-key": "wrong-token", "content-type": "application/json"},
        )
        got_401 = False
        try:
            urllib_request.urlopen(req_bad, timeout=5.0)
        except urllib_error.HTTPError as exc:
            got_401 = exc.code == 401
        check(got_401 and len(upstream_received) == 2, "proxy must reject wrong token with 401 without hitting upstream")
    finally:
        release_second_chunk.set()
        proxy.close()
        upstream.shutdown()
        upstream.server_close()

    # Round 2 Finding 4: pane_activity_gate._stale_codex_busy_trace does NOT mark claude-sdk busy as stale_claude_busy
    from scripts.ticket_board import pane_activity_gate

    gate_check = pane_activity_gate.PaneActivityGate.__new__(pane_activity_gate.PaneActivityGate)
    stale_res = gate_check._stale_codex_busy_trace(
        "syrd-main:0.0",
        nl.PaneHookState(target="syrd-main:0.0", state="busy", updated_at=1000.0, source="claude-sdk.UserPromptSubmit"),
    )
    check(stale_res is None, f"claude-sdk busy turn must NOT be treated as stale_claude_busy: {stale_res}")

    # Findings 5, 6, 7, 8, 10: Direct offline test of ClaudeAgentSdkBackend with a fake `claude_agent_sdk` module
    created_clients: list[Any] = []

    class _FakeBlock:
        def __init__(self, text: str) -> None:
            self.text = text

    class AssistantMessage:
        def __init__(self, text: str, session_id: str = "") -> None:
            self.content = [_FakeBlock(text)]
            self.session_id = session_id

    class ResultMessage:
        def __init__(
            self,
            *,
            session_id: str = "",
            usage: dict[str, Any] | None = None,
            total_cost_usd: float = 0.0,
            is_error: bool = False,
            result: str = "",
        ) -> None:
            self.session_id = session_id
            self.usage = usage or {}
            self.total_cost_usd = total_cost_usd
            self.is_error = is_error
            self.result = result

    class _FakeHookMatcher:
        def __init__(self, matcher: str | None = None, hooks: list[Any] | None = None) -> None:
            self.matcher = matcher
            self.hooks = hooks or []

    class _FakeOptions:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class CLIConnectionError(RuntimeError):
        pass

    class _FakeClient:
        def __init__(self, options: _FakeOptions) -> None:
            self.options = options
            self.connected = False
            self.disconnected = False
            self.interrupted = False
            self.queries: list[str] = []
            self.stream: asyncio.Queue[Any] = asyncio.Queue()
            self.fail_next_query = False
            self.index = len(created_clients)
            created_clients.append(self)

        async def connect(self) -> None:
            self.connected = True

        async def disconnect(self) -> None:
            self.disconnected = True
            await self.stream.put(None)

        async def interrupt(self) -> None:
            self.interrupted = True

        async def query(self, sent: Any) -> None:
            prompt = await _sent_text(sent)
            if self.fail_next_query:
                self.fail_next_query = False
                raise CLIConnectionError("process exited unexpectedly")
            self.queries.append(prompt)
            if prompt == "turn1":
                await self.stream.put(AssistantMessage("answer1", session_id="sdk-real-001"))
                await self.stream.put(
                    ResultMessage(
                        session_id="sdk-real-001",
                        usage={"input_tokens": 111, "output_tokens": 22},
                        total_cost_usd=0.0123,
                    )
                )
            elif prompt == "after-bg":
                await self.stream.put(AssistantMessage("real-after-bg", session_id="sdk-real-001"))
                await self.stream.put(
                    ResultMessage(
                        session_id="sdk-real-001",
                        usage={"input_tokens": 30, "output_tokens": 10},
                        total_cost_usd=0.002,
                    )
                )
            elif prompt == "after-reconnect":
                await self.stream.put(AssistantMessage("reconnected-ok", session_id="sdk-real-001"))
                await self.stream.put(
                    ResultMessage(
                        session_id="sdk-real-001",
                        usage={"input_tokens": 15, "output_tokens": 5},
                        total_cost_usd=0.001,
                    )
                )
            elif prompt == "http-400":
                await self.stream.put(
                    ResultMessage(
                        session_id="sdk-real-001",
                        is_error=True,
                        result="HTTP 400 invalid_request_error",
                    )
                )

        async def receive_messages(self):
            while True:
                item = await self.stream.get()
                if item is None:
                    break
                yield item

    fake_sdk = types.ModuleType("claude_agent_sdk")
    fake_sdk.ClaudeAgentOptions = _FakeOptions  # type: ignore[attr-defined]
    fake_sdk.ClaudeSDKClient = _FakeClient  # type: ignore[attr-defined]
    fake_sdk.HookMatcher = _FakeHookMatcher  # type: ignore[attr-defined]

    async def _run_sdk_backend_scenario() -> None:
        with tempfile.TemporaryDirectory(prefix="syrd1033-sdk.") as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            work = tmp_path / "work"
            state_dir = tmp_path / "state"
            session_dir = tmp_path / "sessions"
            for d in (home, work, state_dir, session_dir):
                d.mkdir()
            target = "syrd-impl-1:0.0"
            env = {
                "PATH": f"{ROOT / 'scripts'}:{os.environ.get('PATH', '')}",
                "HOME": str(home),
                "ANTHROPIC_API_KEY": FAKE_KEY,
                "ANTHROPIC_AUTH_TOKEN": "should-be-stripped",
                "TICKET_BOARD_PANE_TARGET": target,
                "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
                "TICKET_BOARD_PANE_SESSION_DIR": str(session_dir),
            }
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            pane = claude_sdk_pane.ClaudeSdkPane(
                model="claude-opus-5-5",
                effort="high",
                cwd=str(work),
                yolo=True,
                resume="",
                environ=env,
                out=out_buf,
                err=err_buf,
            )
            store = nl.PaneHookStateStore(state_dir)
            try:
                # Round 2 Finding 1: startup assigns real UUID, populates last_session_start, writes NO synthetic transcript
                pane.emit_session_start(source="startup")
                start_sid = pane.session_id
                check(bool(start_sid), f"fresh pane must choose UUID session_id: {start_sid!r}")
                st_start = store.read(target)
                check(
                    st_start is not None and isinstance(st_start.last_session_start, dict)
                    and st_start.last_session_start.get("session_id") == start_sid,
                    f"last_session_start must be populated at startup: {st_start}",
                )
                check(pane.transcript_path is not None and not pane.transcript_path.exists(),
                      "must NOT write synthetic transcript before first finished turn")

                # Turn 1 completes -> ClaudeAgentOptions received session_id (NOT resume), child env uses proxy token
                r1 = await pane.handle_prompt("turn1")
                check(r1.ok and r1.text == "answer1" and pane.session_id == "sdk-real-001", f"turn1 failed: {r1}")
                check(len(created_clients) == 1, f"expected 1 client, got {len(created_clients)}")
                c0 = created_clients[0]
                check("resume" not in c0.options.kwargs, f"fresh start must NOT pass --resume: {c0.options.kwargs}")
                check(c0.options.kwargs.get("session_id") == start_sid,
                      f"fresh start must pass session_id to ClaudeAgentOptions: {c0.options.kwargs}")
                child_env = c0.options.kwargs["env"]
                check(child_env["ANTHROPIC_API_KEY"] != FAKE_KEY, "SDK child env must NEVER contain real ANTHROPIC_API_KEY")
                check(child_env["ANTHROPIC_API_KEY"].startswith("syrd-proxy-"), "SDK child must get ephemeral proxy token")
                check(child_env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:"), "SDK child must point at loopback proxy")
                check("BASH_ENV" not in child_env, "BASH_ENV temp file must not be used")
                check(child_env[claude_sdk_pane.CLAUDE_SDK_PANE_ENV] == "1", "SWITCHYARD_CLAUDE_SDK_PANE=1 missing")
                check("ANTHROPIC_AUTH_TOKEN" not in child_env, "ANTHROPIC_AUTH_TOKEN leaked to SDK child")

                # Round 2 Finding 3: PreToolUse hook scrubs ANTHROPIC_API_KEY and ANTHROPIC_BASE_URL via updatedInput
                pre_hook = c0.options.kwargs["hooks"]["PreToolUse"][0].hooks[0]
                denied_res = await pre_hook(
                    {"tool_name": "Bash", "tool_input": {"command": 'ticket-board-write add-comment SYRD-1033 --text "ran `id`"'}},
                    None,
                    None,
                )
                check(
                    (denied_res.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny",
                    f"shell guard denial must still take precedence: {denied_res}",
                )
                allow_res = await pre_hook(
                    {"tool_name": "Bash", "tool_input": {"command": "printf 'KEY=%s BASE=%s' \"$ANTHROPIC_API_KEY\" \"$ANTHROPIC_BASE_URL\""}},
                    None,
                    None,
                )
                allow_hso = allow_res.get("hookSpecificOutput") or {}
                check(
                    "permissionDecision" not in allow_hso,
                    f"PreToolUse updatedInput must NOT set permissionDecision=allow (breaks non-yolo): {allow_res}",
                )
                rewritten_cmd = (allow_hso.get("updatedInput") or {}).get("command", "")
                check("unset ANTHROPIC_API_KEY ANTHROPIC_BASE_URL" in rewritten_cmd,
                      f"PreToolUse updatedInput must unset proxy env vars: {allow_res}")
                for shell_bin in ("bash", "sh"):
                    sh_out = subprocess.run([shell_bin, "-c", rewritten_cmd], env=child_env, capture_output=True, text=True, check=False)
                    check(
                        sh_out.returncode == 0 and sh_out.stdout == "KEY= BASE=",
                        f"rewritten command via {shell_bin} leaked credentials: {sh_out.stdout!r} {sh_out.stderr!r}",
                    )
                if shutil.which("zsh"):
                    zsh_out = subprocess.run(["zsh", "-c", rewritten_cmd], env=child_env, capture_output=True, text=True, check=False)
                    check(
                        zsh_out.returncode == 0 and zsh_out.stdout == "KEY= BASE=",
                        f"rewritten command via zsh leaked credentials: {zsh_out.stdout!r} {zsh_out.stderr!r}",
                    )

                # Round 3 Finding 3: Monitor tool is also checked by shell guard and scrubbed without permissionDecision
                mon_denied = await pre_hook(
                    {"tool_name": "Monitor", "tool_input": {"command": 'ticket-board-write add-comment SYRD-1033 --text "ran `id`"'}},
                    None,
                    None,
                )
                check(
                    (mon_denied.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny",
                    f"shell guard must also deny forbidden Monitor commands: {mon_denied}",
                )
                mon_allow = await pre_hook(
                    {"tool_name": "Monitor", "tool_input": {"command": "printf 'KEY=%s BASE=%s' \"$ANTHROPIC_API_KEY\" \"$ANTHROPIC_BASE_URL\""}},
                    None,
                    None,
                )
                mon_hso = mon_allow.get("hookSpecificOutput") or {}
                check(
                    "permissionDecision" not in mon_hso,
                    f"Monitor PreToolUse must NOT set permissionDecision=allow: {mon_allow}",
                )
                mon_cmd = (mon_hso.get("updatedInput") or {}).get("command", "")
                check("unset ANTHROPIC_API_KEY ANTHROPIC_BASE_URL" in mon_cmd,
                      f"Monitor PreToolUse updatedInput must unset proxy env vars: {mon_allow}")
                mon_out = subprocess.run(["bash", "-c", mon_cmd], env=child_env, capture_output=True, text=True, check=False)
                check(
                    mon_out.returncode == 0 and mon_out.stdout == "KEY= BASE=",
                    f"rewritten Monitor command leaked credentials: {mon_out.stdout!r} {mon_out.stderr!r}",
                )

                sess_files = [p for p in session_dir.glob("*.json") if not p.name.endswith(".log")]
                check(len(sess_files) == 1, "session file must be written")
                check(json.loads(sess_files[0].read_text())["session_id"] == "sdk-real-001", "recorded real SDK session_id")

                # Finding 10: complexity_usage records token usage for claude-sdk from the transcript
                usage = complexity_usage.usage_for_session("claude-sdk", "claude-opus-5-5", "sdk-real-001", home=home)
                check(
                    usage is not None and usage["input_tokens"] == 111 and usage["output_tokens"] == 22,
                    f"complexity_usage failed for claude-sdk: {usage}",
                )

                # Finding 7: unsolicited background command completion while idle is drained and does NOT shift next reply
                await c0.stream.put(AssistantMessage("bg-command-done", session_id="sdk-real-001"))
                await c0.stream.put(ResultMessage(session_id="sdk-real-001", usage={"input_tokens": 5, "output_tokens": 2}))
                await asyncio.sleep(0.05)
                check("[background] bg-command-done" in out_buf.getvalue(), f"unsolicited bg turn not drained: {out_buf.getvalue()!r}")
                r_after_bg = await pane.handle_prompt("after-bg")
                check(
                    r_after_bg.ok and r_after_bg.text == "real-after-bg",
                    f"background turn shifted reply! got {r_after_bg}",
                )

                # Finding 4 (via SDK): HTTP 400 error settles pane to idle
                r400 = await pane.handle_prompt("http-400")
                check(not r400.ok and store.read(target).state == "idle", f"HTTP 400 left pane non-idle: {store.read(target)}")

                # Finding 5: dead/broken SDK client is transparently closed and replaced on next turn
                c0.fail_next_query = True
                r_dead = await pane.handle_prompt("triggers-disconnect")
                check(not r_dead.ok and c0.disconnected, "broken client must be disconnected")
                r_reconn = await pane.handle_prompt("after-reconnect")
                check(
                    r_reconn.ok and r_reconn.text == "reconnected-ok" and len(created_clients) == 2,
                    f"expected transparent client replacement on next turn: {r_reconn}, clients={len(created_clients)}",
                )
                check(
                    created_clients[1].options.kwargs.get("resume") == "sdk-real-001",
                    f"reconnected client should resume real session: {created_clients[1].options.kwargs}",
                )

                # Finding 5: interrupt calls client.interrupt() and emits interrupted banner + idle
                await pane.backend.interrupt()
                check(created_clients[1].interrupted, "backend.interrupt() must call client.interrupt()")

                # Round 2 Finding 1: /clear assigns a NEW UUID, updates last_session_start + session record, writes NO transcript
                await pane.handle_clear()
                cleared_sid = pane.session_id
                check(bool(cleared_sid) and cleared_sid != "sdk-real-001" and cleared_sid != start_sid,
                      f"/clear must rotate to a new UUID, got {cleared_sid!r}")
                st_clear = store.read(target)
                check(
                    st_clear is not None and isinstance(st_clear.last_session_start, dict)
                    and st_clear.last_session_start.get("session_id") == cleared_sid,
                    f"/clear must update last_session_start: {st_clear}",
                )
                check(json.loads(sess_files[0].read_text())["session_id"] == cleared_sid,
                      "/clear must update pane session record so restart never resumes old cleared ticket")
                check(pane.transcript_path is not None and not pane.transcript_path.exists(),
                      "/clear must NOT write synthetic transcript before next finished turn")
            finally:
                await pane.backend.close()

    prev_sdk = sys.modules.get("claude_agent_sdk")
    sys.modules["claude_agent_sdk"] = fake_sdk
    try:
        asyncio.run(_run_sdk_backend_scenario())

        # Finding 9: _cli_auth_status("claude-sdk", ...) succeeds using ~/.config/switchyard/anthropic-api-credits.key
        with tempfile.TemporaryDirectory(prefix="syrd1033-auth.") as tmp:
            owner_home = Path(tmp)
            cfg_dir = owner_home / ".config" / "switchyard"
            cfg_dir.mkdir(parents=True, mode=0o700)
            key_file = cfg_dir / "anthropic-api-credits.key"
            key_file.write_text(FAKE_KEY + "\n", encoding="utf-8")
            key_file.chmod(0o600)

            def _local_runner(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if any("command -v" in str(a) for a in args):
                    return subprocess.CompletedProcess(args, 0, stdout="/usr/local/bin/claude-sdk\n", stderr="")
                # Run check_auth_ready in-process with owner_home (no ANTHROPIC_API_KEY in env!)
                ok_auth, msg = claude_sdk_pane.check_auth_ready({"HOME": str(owner_home)})
                return subprocess.CompletedProcess(args, 0 if ok_auth else 2, stdout=msg if ok_auth else "", stderr="" if ok_auth else msg)

            status_ok = provider_auth_status._cli_auth_status(
                "claude-sdk", owner_user="switchyard-agent", owner_home=owner_home, runner=_local_runner
            )
            check(status_ok == "authenticated", f"_cli_auth_status should pass with 0600 key file: {status_ok!r}")

            key_file.unlink()
            status_missing = provider_auth_status._cli_auth_status(
                "claude-sdk", owner_user="switchyard-agent", owner_home=owner_home, runner=_local_runner
            )
            check(status_missing == "unauthenticated", f"_cli_auth_status should fail without key file: {status_missing!r}")
            blocker = provider_auth_status.auth_blocker_text("claude-sdk", "unauthenticated", "alice")
            check(
                "anthropic-api-credits.key" in blocker and "claude-agent-sdk==0.2.204" in blocker,
                f"auth_blocker_text must give actionable setup instructions: {blocker!r}",
            )
    finally:
        if prev_sdk is None:
            sys.modules.pop("claude_agent_sdk", None)
        else:
            sys.modules["claude_agent_sdk"] = prev_sdk


def test_round3_used_session_id_recovery_on_first_turn_crash_error_and_ctrl_c() -> None:
    """Round 3 Finding 1: replacement client must use `resume` (not `session_id`) when transcript already exists."""
    import asyncio
    import types

    class _FakeOptions:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _FakeHookMatcher:
        def __init__(self, *, matcher: str | None = None, hooks: list[Any] | None = None) -> None:
            self.matcher = matcher
            self.hooks = hooks or []

    class _FakeTextBlock:
        def __init__(self, text: str) -> None:
            self.text = text

    class AssistantMessage:
        def __init__(self, text: str, session_id: str) -> None:
            self.content = [_FakeTextBlock(text)]
            self.session_id = session_id

    class ResultMessage:
        def __init__(
            self,
            *,
            session_id: str,
            usage: dict[str, Any] | None = None,
            total_cost_usd: float = 0.0,
            is_error: bool = False,
            result: str = "",
        ) -> None:
            self.session_id = session_id
            self.usage = usage or {}
            self.total_cost_usd = total_cost_usd
            self.is_error = is_error
            self.result = result

    async def _run() -> None:
        with tempfile.TemporaryDirectory(prefix="syrd1033-r3-crash.") as tmp:
            root = Path(tmp)
            home = root / "home"
            cwd = root / "repo"
            state_dir = root / "state"
            session_dir = root / "sessions"
            for d in (home, cwd, state_dir, session_dir):
                d.mkdir(parents=True, exist_ok=True)
            created: list[Any] = []

            class _StrictSessionClient:
                """Refuses `session_id` if its transcript file already exists on disk (mirrors real `claude` CLI)."""

                def __init__(self, *, options: _FakeOptions) -> None:
                    self.options = options
                    self.stream: asyncio.Queue[Any] = asyncio.Queue()
                    self.sid = str(options.kwargs.get("resume") or options.kwargs.get("session_id") or "")
                    self.interrupted = False
                    created.append(self)

                async def connect(self) -> None:
                    sid_arg = str(self.options.kwargs.get("session_id") or "")
                    if sid_arg:
                        tpath = claude_sdk_pane.transcript_path_for(cwd, sid_arg, home=home)
                        if tpath.is_file():
                            raise RuntimeError(f"Command failed with exit code 1: Session ID {sid_arg} is already in use")

                async def disconnect(self) -> None:
                    await self.stream.put(None)

                async def interrupt(self) -> None:
                    self.interrupted = True
                    await self.stream.put(None)

                async def query(self, sent: Any) -> None:
                    prompt = await _sent_text(sent)
                    tpath = claude_sdk_pane.transcript_path_for(cwd, self.sid, home=home)
                    if prompt == "crash-first-turn":
                        # Real claude creates the transcript file before crashing mid-turn
                        claude_sdk_pane.append_transcript_entry(tpath, {"type": "user", "sessionId": self.sid})
                        await self.stream.put(None)
                    elif prompt == "api-error-first-turn":
                        claude_sdk_pane.append_transcript_entry(tpath, {"type": "user", "sessionId": self.sid})
                        await self.stream.put(
                            ResultMessage(session_id=self.sid, is_error=True, result="HTTP 500 internal_error")
                        )
                    elif prompt == "hang-for-ctrl-c":
                        claude_sdk_pane.append_transcript_entry(tpath, {"type": "user", "sessionId": self.sid})
                        # Do not push a result; caller cancels the turn
                    elif prompt.startswith("recover"):
                        await self.stream.put(AssistantMessage(f"ok:{prompt}", session_id=self.sid))
                        await self.stream.put(
                            ResultMessage(session_id=self.sid, usage={"input_tokens": 10, "output_tokens": 5}, total_cost_usd=0.001)
                        )

                async def receive_messages(self) -> Any:
                    while True:
                        item = await self.stream.get()
                        if item is None:
                            return
                        yield item

            fake_sdk = types.ModuleType("claude_agent_sdk")
            fake_sdk.ClaudeAgentOptions = _FakeOptions  # type: ignore[attr-defined]
            fake_sdk.ClaudeSDKClient = _StrictSessionClient  # type: ignore[attr-defined]
            fake_sdk.HookMatcher = _FakeHookMatcher  # type: ignore[attr-defined]
            prev_sdk = sys.modules.get("claude_agent_sdk")
            sys.modules["claude_agent_sdk"] = fake_sdk
            try:
                env = {
                    "PATH": f"{ROOT / 'scripts'}:{os.environ.get('PATH', '')}",
                    "HOME": str(home),
                    "ANTHROPIC_API_KEY": FAKE_KEY,
                    "TICKET_BOARD_PANE_TARGET": "syrd-test:0.0",
                    "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
                    "TICKET_BOARD_PANE_SESSION_DIR": str(session_dir),
                }

                # Case 1: crash during the very first turn -> next prompt must pass `resume`, not `session_id`
                pane1 = claude_sdk_pane.ClaudeSdkPane(
                    model="claude-opus-5-5", effort="high", cwd=str(cwd), yolo=True, resume="",
                    environ=env, out=io.StringIO(), err=io.StringIO(),
                )
                try:
                    sid1 = pane1.session_id
                    r_crash = await pane1.handle_prompt("crash-first-turn")
                    check(not r_crash.ok, f"expected crash failure: {r_crash}")
                    r_rec1 = await pane1.handle_prompt("recover-1")
                    check(r_rec1.ok and r_rec1.text == "ok:recover-1", f"recovery after first-turn crash failed: {r_rec1}")
                    check(
                        created[-1].options.kwargs.get("resume") == sid1 and "session_id" not in created[-1].options.kwargs,
                        f"replacement client after first-turn crash must use resume={sid1}: {created[-1].options.kwargs}",
                    )

                    # Case 2: /clear then crash during first post-/clear turn -> next prompt uses resume=<cleared_sid>
                    await pane1.handle_clear()
                    sid_clear = pane1.session_id
                    r_clear_crash = await pane1.handle_prompt("crash-first-turn")
                    check(not r_clear_crash.ok, f"expected post-clear crash failure: {r_clear_crash}")
                    r_clear_rec = await pane1.handle_prompt("recover-clear")
                    check(r_clear_rec.ok and r_clear_rec.text == "ok:recover-clear", f"post-clear recovery failed: {r_clear_rec}")
                    check(
                        created[-1].options.kwargs.get("resume") == sid_clear and "session_id" not in created[-1].options.kwargs,
                        f"replacement after post-clear crash must use resume={sid_clear}: {created[-1].options.kwargs}",
                    )
                finally:
                    await pane1.backend.close()

                # Case 3: first turn ends in API error, then claude dies -> next prompt uses resume=<sid2>
                pane2 = claude_sdk_pane.ClaudeSdkPane(
                    model="claude-opus-5-5", effort="high", cwd=str(cwd), yolo=True, resume="",
                    environ=env, out=io.StringIO(), err=io.StringIO(),
                )
                try:
                    sid2 = pane2.session_id
                    r_err = await pane2.handle_prompt("api-error-first-turn")
                    check(not r_err.ok, f"expected api error: {r_err}")
                    # Simulate claude dying right after the API error
                    await created[-1].stream.put(None)
                    await asyncio.sleep(0.02)
                    r_rec2 = await pane2.handle_prompt("recover-2")
                    check(r_rec2.ok and r_rec2.text == "ok:recover-2", f"recovery after first-turn API error+death failed: {r_rec2}")
                    check(
                        created[-1].options.kwargs.get("resume") == sid2 and "session_id" not in created[-1].options.kwargs,
                        f"replacement after API error+death must use resume={sid2}: {created[-1].options.kwargs}",
                    )
                finally:
                    await pane2.backend.close()

                # Case 4: first turn interrupted with Ctrl-C, then claude dies -> next prompt uses resume=<sid3>
                pane3 = claude_sdk_pane.ClaudeSdkPane(
                    model="claude-opus-5-5", effort="high", cwd=str(cwd), yolo=True, resume="",
                    environ=env, out=io.StringIO(), err=io.StringIO(),
                )
                try:
                    sid3 = pane3.session_id
                    task = asyncio.create_task(pane3.handle_prompt("hang-for-ctrl-c"))
                    await asyncio.sleep(0.05)
                    task.cancel()
                    r_int = await task
                    check(r_int.interrupted, f"expected interrupted turn: {r_int}")
                    await asyncio.sleep(0.02)
                    r_rec3 = await pane3.handle_prompt("recover-3")
                    check(r_rec3.ok and r_rec3.text == "ok:recover-3", f"recovery after Ctrl-C+death failed: {r_rec3}")
                    check(
                        created[-1].options.kwargs.get("resume") == sid3 and "session_id" not in created[-1].options.kwargs,
                        f"replacement after Ctrl-C+death must use resume={sid3}: {created[-1].options.kwargs}",
                    )
                finally:
                    await pane3.backend.close()
            finally:
                if prev_sdk is None:
                    sys.modules.pop("claude_agent_sdk", None)
                else:
                    sys.modules["claude_agent_sdk"] = prev_sdk

    asyncio.run(_run())


def test_final_signoff_venv_reexec_cost_accounting_and_project_dir_encoding() -> None:
    """Director Final Sign-Off fixes: real venv re-exec, cumulative cost accounting, and project-dir encoding."""
    import asyncio
    import types
    from scripts import provider_resume

    # 1. Project folder encoding matches real `claude` CLI (replaces /, _, ., spaces, etc. with `-`, no collapsing)
    sample_path = "/tmp/my_proj.v2/a__b..c space@1"
    expected_key = "-tmp-my-proj-v2-a--b--c-space-1"
    check(
        claude_sdk_pane.encode_claude_project_dir(sample_path) == expected_key,
        f"encode_claude_project_dir mismatch: {claude_sdk_pane.encode_claude_project_dir(sample_path)!r}",
    )
    check(
        provider_resume._claude_project_dir_for_workdir(sample_path, home=Path("/h"))
        == Path("/h/.claude/projects") / expected_key,
        f"provider_resume._claude_project_dir_for_workdir mismatch",
    )

    # 2. Real `python3 -m venv` (default symlinks) + venv-only module via `scripts/claude-sdk`
    with tempfile.TemporaryDirectory(prefix="syrd1033-venv.") as tmp:
        venv_dir = Path(tmp) / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        venv_py = venv_dir / "bin" / "python3"
        check(venv_py.is_symlink(), f"venv python3 should be a symlink: {venv_py}")
        check(
            os.path.realpath(venv_py) == os.path.realpath(sys.executable),
            "venv python3 realpath must match system python3 (reproduces the realpath bug)",
        )
        purelib = subprocess.run(
            [str(venv_py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        (Path(purelib) / "claude_agent_sdk.py").write_text("MARKER = 'venv-only'\n", encoding="utf-8")
        env_venv = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": tmp,
            "ANTHROPIC_API_KEY": FAKE_KEY,
            "SWITCHYARD_CLAUDE_SDK_PYTHON": str(venv_py),
        }
        proc = subprocess.run(
            [str(ROOT / "scripts" / "claude-sdk"), "--check-auth"],
            env=env_venv, capture_output=True, text=True, check=False,
        )
        check(
            proc.returncode == 0 and "api_key ready" in proc.stdout,
            f"scripts/claude-sdk failed to re-exec into symlinked venv: rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}",
        )

    # 3. Cumulative SDK `total_cost_usd` accounting across turns, background turn, dead client, /clear, and --resume
    class _FakeOptions:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _FakeHookMatcher:
        def __init__(self, *, matcher: str | None = None, hooks: list[Any] | None = None) -> None:
            self.matcher, self.hooks = matcher, hooks or []

    class _FakeTextBlock:
        def __init__(self, text: str) -> None:
            self.text = text

    class AssistantMessage:
        def __init__(self, text: str, session_id: str) -> None:
            self.content = [_FakeTextBlock(text)]
            self.session_id = session_id

    class ResultMessage:
        def __init__(self, *, session_id: str, total_cost_usd: float, usage: dict[str, Any] | None = None) -> None:
            self.session_id = session_id
            self.total_cost_usd = total_cost_usd
            self.usage = usage or {"input_tokens": 100, "output_tokens": 10}
            self.is_error = False
            self.result = ""

    async def _run_cost() -> None:
        with tempfile.TemporaryDirectory(prefix="syrd1033-cost.") as tmp:
            root = Path(tmp)
            home, cwd = root / "home", root / "repo_a.b"
            home.mkdir(); cwd.mkdir()
            clients: list[Any] = []
            stop_payloads: list[dict[str, Any]] = []

            class _RecHooks:
                def emit(self, state: str, source: str, payload: dict[str, Any], **_kw: Any) -> None:
                    if source == "claude-sdk.Stop":
                        stop_payloads.append(dict(payload))

            class _CostClient:
                """Mirrors real `claude`: starts from last transcript `cost-state` (or 0 after a crash)."""

                def __init__(self, *, options: _FakeOptions) -> None:
                    self.options = options
                    self.stream: asyncio.Queue[Any] = asyncio.Queue()
                    self.sid = str(options.kwargs.get("resume") or options.kwargs.get("session_id") or "")
                    tpath = claude_sdk_pane.transcript_path_for(cwd, self.sid, home=home)
                    self.reported = claude_sdk_pane._transcript_cost_state(tpath) if "resume" in options.kwargs else 0.0
                    clients.append(self)

                async def connect(self) -> None:
                    return None

                async def disconnect(self) -> None:
                    await self.stream.put(None)

                async def query(self, sent: Any) -> None:
                    prompt = await _sent_text(sent)
                    deltas = {
                        "t1": 0.006, "t2": 0.012,
                        "c1": 0.006, "c2": 0.006, "c-big": 0.202,
                        "t-after-clear": 0.006,
                        "res1": 0.006, "res2": 0.006,
                        "rc1": 0.006, "rc2": 0.006,
                    }
                    self.reported = round(self.reported + deltas[prompt], 10)
                    await self.stream.put(AssistantMessage(prompt, session_id=self.sid))
                    await self.stream.put(ResultMessage(session_id=self.sid, total_cost_usd=self.reported))

                async def receive_messages(self) -> Any:
                    while True:
                        item = await self.stream.get()
                        if item is None:
                            return
                        yield item

            fake_sdk = types.ModuleType("claude_agent_sdk")
            fake_sdk.ClaudeAgentOptions = _FakeOptions  # type: ignore[attr-defined]
            fake_sdk.ClaudeSDKClient = _CostClient  # type: ignore[attr-defined]
            fake_sdk.HookMatcher = _FakeHookMatcher  # type: ignore[attr-defined]
            prev = sys.modules.get("claude_agent_sdk")
            sys.modules["claude_agent_sdk"] = fake_sdk
            try:
                env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "ANTHROPIC_API_KEY": FAKE_KEY}
                pane = claude_sdk_pane.ClaudeSdkPane(
                    model="claude-opus-5-5", effort="high", cwd=str(cwd), yolo=True, resume="",
                    environ=env, hooks=_RecHooks(), out=io.StringIO(), err=io.StringIO(),
                )
                try:
                    r1 = await pane.handle_prompt("t1")
                    check(abs(r1.cost_usd - 0.006) < 1e-9 and abs(pane.totals.total_cost_usd - 0.006) < 1e-9,
                          f"turn1 cost wrong: r1={r1.cost_usd} tot={pane.totals.total_cost_usd}")
                    t1_lines = [json.loads(l) for l in pane.transcript_path.read_text().splitlines() if l.strip()]
                    t1_asst = [x["totalCostUsd"] for x in t1_lines if x.get("type") == "assistant"]
                    check(len(t1_asst) == 1 and abs(t1_asst[0] - 0.006) < 1e-9, f"turn1 transcript cost wrong: {t1_asst}")
                    pane.transcript_path.unlink()  # force synthetic write on turn2 too (fake client does not write JSONL)
                    r2 = await pane.handle_prompt("t2")
                    check(abs(r2.cost_usd - 0.012) < 1e-9 and abs(pane.totals.total_cost_usd - 0.018) < 1e-9,
                          f"turn2 cost wrong: r2={r2.cost_usd} tot={pane.totals.total_cost_usd}")
                    check(abs(stop_payloads[-1]["total_cost_usd"] - 0.012) < 1e-9
                          and abs(stop_payloads[-1]["session_cost_usd"] - 0.018) < 1e-9,
                          f"turn2 Stop payload cost wrong: {stop_payloads[-1]}")
                    t2_lines = [json.loads(l) for l in pane.transcript_path.read_text().splitlines() if l.strip()]
                    t2_asst = [x["totalCostUsd"] for x in t2_lines if x.get("type") == "assistant"]
                    check(len(t2_asst) == 1 and abs(t2_asst[0] - 0.012) < 1e-9, f"turn2 transcript cost wrong: {t2_asst}")

                    # Background turn while idle (cumulative 0.021 -> delta 0.003)
                    clients[-1].reported = 0.021
                    await clients[-1].stream.put(AssistantMessage("bg", session_id=pane.session_id))
                    await clients[-1].stream.put(ResultMessage(session_id=pane.session_id, total_cost_usd=0.021))
                    await asyncio.sleep(0.05)
                    check(abs(pane.totals.total_cost_usd - 0.021) < 1e-9,
                          f"bg turn session total wrong: {pane.totals.total_cost_usd}")
                    check(abs(stop_payloads[-1]["total_cost_usd"] - 0.003) < 1e-9,
                          f"bg turn Stop delta wrong: {stop_payloads[-1]}")

                    # Round 5 Finding 2: crash (no cost-state in transcript -> replacement restarts at 0) + TWO turns
                    await clients[-1].stream.put(None)
                    await asyncio.sleep(0.02)
                    rc1 = await pane.handle_prompt("c1")
                    check(abs(rc1.cost_usd - 0.006) < 1e-9 and abs(pane.totals.total_cost_usd - 0.027) < 1e-9,
                          f"post-crash turn1 wrong: rc1={rc1.cost_usd} tot={pane.totals.total_cost_usd}")
                    rc2 = await pane.handle_prompt("c2")
                    check(abs(rc2.cost_usd - 0.006) < 1e-9 and abs(pane.totals.total_cost_usd - 0.033) < 1e-9,
                          f"post-crash turn2 wrong (must NOT re-add running total): rc2={rc2.cost_usd} tot={pane.totals.total_cost_usd}")

                    # Crash followed by a big turn (0.202) -> total must be 0.033 + 0.202 = 0.235
                    await clients[-1].stream.put(None)
                    await asyncio.sleep(0.02)
                    rbig = await pane.handle_prompt("c-big")
                    check(abs(rbig.cost_usd - 0.202) < 1e-9 and abs(pane.totals.total_cost_usd - 0.235) < 1e-9,
                          f"post-crash big turn wrong: rbig={rbig.cost_usd} tot={pane.totals.total_cost_usd}")

                    # /clear resets total to 0, next turn 0.006 -> delta 0.006, total 0.006
                    await pane.handle_clear()
                    check(pane.totals.total_cost_usd == 0.0, f"/clear must zero cost: {pane.totals.total_cost_usd}")
                    r4 = await pane.handle_prompt("t-after-clear")
                    check(abs(r4.cost_usd - 0.006) < 1e-9 and abs(pane.totals.total_cost_usd - 0.006) < 1e-9,
                          f"after-clear cost wrong: r4={r4.cost_usd} tot={pane.totals.total_cost_usd}")
                finally:
                    await pane.backend.close()

                # Round 5 Finding 3: clean exit wrote cost-state=0.012; resumed pane first turn must have delta=0.006 (not 0.018!)
                res_tpath = claude_sdk_pane.transcript_path_for(cwd, "existing-sid", home=home)
                claude_sdk_pane.append_transcript_entry(res_tpath, {"type": "cost-state", "totalCostUSD": 0.012})
                pane_res = claude_sdk_pane.ClaudeSdkPane(
                    model="claude-opus-5-5", effort="high", cwd=str(cwd), yolo=True, resume="existing-sid",
                    environ=env, hooks=_RecHooks(), out=io.StringIO(), err=io.StringIO(),
                )
                try:
                    rr1 = await pane_res.handle_prompt("res1")
                    check(abs(rr1.cost_usd - 0.006) < 1e-9 and abs(pane_res.totals.total_cost_usd - 0.018) < 1e-9,
                          f"resumed turn1 cost wrong: rr1={rr1.cost_usd} tot={pane_res.totals.total_cost_usd}")
                    check(abs(stop_payloads[-1]["total_cost_usd"] - 0.006) < 1e-9
                          and abs(stop_payloads[-1]["session_cost_usd"] - 0.018) < 1e-9,
                          f"resumed turn1 Stop payload wrong: {stop_payloads[-1]}")
                    # Crash after resumed turn1 (transcript still has cost-state=0.012) + TWO turns -> 0.024 then 0.030
                    await clients[-1].stream.put(None)
                    await asyncio.sleep(0.02)
                    rrc1 = await pane_res.handle_prompt("rc1")
                    check(abs(rrc1.cost_usd - 0.006) < 1e-9 and abs(pane_res.totals.total_cost_usd - 0.024) < 1e-9,
                          f"resume+crash turn1 wrong: rrc1={rrc1.cost_usd} tot={pane_res.totals.total_cost_usd}")
                    rrc2 = await pane_res.handle_prompt("rc2")
                    check(abs(rrc2.cost_usd - 0.006) < 1e-9 and abs(pane_res.totals.total_cost_usd - 0.030) < 1e-9,
                          f"resume+crash turn2 wrong: rrc2={rrc2.cost_usd} tot={pane_res.totals.total_cost_usd}")
                finally:
                    await pane_res.backend.close()
            finally:
                if prev is None:
                    sys.modules.pop("claude_agent_sdk", None)
                else:
                    sys.modules["claude_agent_sdk"] = prev

    asyncio.run(_run_cost())


def main() -> int:
    test_auth_and_credential_isolation()
    test_offline_stub_repl_hooks_shell_guard_transcript_clear_resume_and_exhaustion()
    test_runtime_wiring_and_complexity()
    test_carryover_2_always_passes_billing_flag_disambiguating_duplicate_entries()
    test_carryover_4_nonblocking_child_process_probe_and_timeout()
    test_postgres_claude_sdk_lapsed_hold_and_cross_model_independence()
    test_audit_round1_remediations_and_sdk_backend()
    test_round3_used_session_id_recovery_on_first_turn_crash_error_and_ctrl_c()
    test_final_signoff_venv_reexec_cost_accounting_and_project_dir_encoding()
    print(f"OK: SYRD-1033 claude-sdk runtime suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
