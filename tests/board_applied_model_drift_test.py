#!/usr/bin/env python3
"""SYRD-1118: board-applied complexity and fallback models are not drift, and board-down starts work for ephemeral roles.

Verifies:
1. An ephemeral implementer whose last session ran a ticket's complexity-level model
   (default or custom project mapping) passes upgrade, start, restart (--check / reload),
   and reconcile-role-models with its saved configuration unchanged.
2. An ephemeral role on a declared, ranked, active, or recent provider fallback passes
   all four paths with its saved configuration unchanged.
3. A hand switch in the pane (/model, /effort, local_command, Alt+P saved default, or a
   turn diverging from what the launcher started) still refuses with the remedy -- even
   on an ephemeral role switching to a model that also appears in the complexity or
   fallback tables, or after a prior board-applied launch.
4. When the board cannot be reached (e.g., down at `switchyard start`), an ephemeral
   role without a hand switch does not stop the start: Switchyard prints what was found
   and goes on with the saved model. Non-ephemeral roles and hand-switched ephemeral
   roles still refuse.
5. Root's verified board opener allows `/api/provider-fallbacks` and `/api/complexity-report`.
"""

from __future__ import annotations

import http.server
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import resume_history, role_model_selection as rms, team_launcher as launcher  # noqa: E402
from scripts.ticket_board import board_identity  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"{detail}\nFAILED CHECK: {detail.split(':', 1)[0]}")
    CHECKS += 1


def _line(**record: Any) -> str:
    return json.dumps(record) + "\n"


def _turn(model: str, effort: str, at: str) -> str:
    return _line(
        type="assistant",
        isSidechain=False,
        effort=effort,
        timestamp=at,
        sessionId="s1",
        uuid=at,
        message={"id": "m1", "model": model, "role": "assistant", "content": [], "type": "message"},
    )


def _dummy_runner(args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    argv = [str(a) for a in args]
    if "has-session" in argv:
        return subprocess.CompletedProcess(argv, 1, "", "")
    return subprocess.CompletedProcess(argv, 0, "", "")


class _BoardServer:
    """Tiny local HTTP server serving /api/workflow, /api/provider-fallbacks, and /api/complexity-report."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path in parent.responses:
                    body = json.dumps(parent.responses[self.path]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _build_tenant(
    root: Path,
    *,
    board_url: str,
    role_specs: list[dict[str, Any]],
) -> tuple[Any, Path, Path]:
    home = root / "home"
    provision = home / "Projects" / "demo" / ".switchyard" / "provision"
    sessions = home / ".local" / "state" / "switchyard" / "projects" / "demo" / "pane-sessions"
    provision.mkdir(parents=True, exist_ok=True)
    (provision / "demo-konsole-layout.json").write_text(
        json.dumps(launcher._new_project_layout_payload(max(len(role_specs), 1))) + "\n"
    )
    roles: list[dict[str, Any]] = []
    for slot, spec in enumerate(role_specs):
        name = spec["role"]
        workdir = home / "worktrees" / name
        workdir.mkdir(parents=True, exist_ok=True)
        cli = list(spec.get("cli") or ["claude"])
        roles.append({
            "cli": cli,
            "live_commands": list(spec.get("live_commands") or cli),
            "role": name,
            "slot": slot,
            "yolo": True,
            "model": spec.get("configured_model", "claude-opus-5-6"),
            "effort": spec.get("configured_effort", "high"),
            "ephemeral": bool(spec.get("ephemeral", False)),
            "target": f"demo-{name}:0.0",
            "tmux_session": f"demo-{name}",
            "workdir": str(workdir),
        })
    config_path = provision / "demo.json"
    config_path.write_text(json.dumps({
        "project": "demo",
        "layout": "demo-konsole-layout.json",
        "roles": roles,
        "run_as_user": launcher.current_user_name(),
        "session_dir": str(sessions),
        "board_url": board_url,
        "role_state_isolation": True,
        "desktop_access": {"mode": "headless"},
    }, indent=2) + "\n")
    (provision.parent / "demo.project.json").write_text(json.dumps({
        "project": {
            "role_models": {s["role"]: s.get("configured_model", "claude-opus-5-6") for s in role_specs},
            "role_efforts": {s["role"]: s.get("configured_effort", "high") for s in role_specs},
        }
    }) + "\n")
    config = launcher.load_project_config("demo", config_path)
    for role, spec in zip(config.roles, role_specs):
        sid = f"sid-{role.role}"
        store = launcher.role_session_dir(config, role)
        store.mkdir(parents=True, exist_ok=True)
        transcript = launcher._claude_project_dir_for_workdir(role.workdir, home=home) / f"{sid}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        (store / launcher.session_file_name(role.target)).write_text(json.dumps({
            "target": role.target,
            "session_id": sid,
            "source": "claude.SessionStart",
            "payload": {"session_id": sid, "transcript_path": str(transcript)},
        }) + "\n")
        transcript.write_text(spec["transcript"])
        if "resume_entry" in spec:
            resume_history.append_resume_history(
                resume_history.resume_history_path(role.target, store),
                spec["resume_entry"],
            )
    if any(s.get("saved_settings") is not None for s in role_specs):
        claude_dir = home / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        for s in role_specs:
            if s.get("saved_settings") is not None:
                (claude_dir / "settings.json").write_text(json.dumps(s["saved_settings"]) + "\n")
    return config, config_path, home


def _saved_model(config_path: Path, role_name: str) -> str:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    for entry in raw["roles"]:
        if entry["role"] == role_name:
            return str(entry.get("model") or "")
    raise KeyError(role_name)


def _assert_all_four_pass(config: Any, config_path: Path, role_name: str, expected_model: str, label: str) -> list[str]:
    lines: list[str] = []
    drifts = rms.role_model_drift(config, config_path=config_path)
    check(drifts == [], f"{label}: role_model_drift empty, got {[d.describe() for d in drifts]}")

    held = rms.hold_role_selections_for_upgrade(config, config_path=config_path, print_func=lines.append)
    check(held is not None, f"{label}: upgrade allowed, output={lines}")

    refused_start = rms.refuse_restart_on_another_model(
        config, config_path=config_path, mode="attach-or-start", runner=_dummy_runner, print_func=lines.append
    )
    check(not refused_start, f"{label}: start allowed, output={lines}")

    refused_reload = rms.refuse_restart_on_another_model(
        config, config_path=config_path, mode="reload", runner=_dummy_runner, print_func=lines.append
    )
    check(not refused_reload, f"{label}: reload allowed, output={lines}")

    check_rc = rms.check_start_command(config, config_path=config_path, print_func=lines.append)
    check(check_rc == 0, f"{label}: start --check allowed (got {check_rc}), output={lines}")

    rec_rc = rms.reconcile_role_models_command(
        config, config_path=config_path, runner=_dummy_runner, print_func=lines.append
    )
    check(rec_rc == 0, f"{label}: reconcile-role-models exited 0 (got {rec_rc}), output={lines}")
    check(
        _saved_model(config_path, role_name) == expected_model,
        f"{label}: saved model unchanged ({_saved_model(config_path, role_name)!r} != {expected_model!r})",
    )
    return lines


def _assert_refuses_with_remedy(config: Any, config_path: Path, role_name: str, label: str) -> None:
    drifts = rms.role_model_drift(config, config_path=config_path)
    check([d.role for d in drifts] == [role_name], f"{label}: drift detected for {role_name}, got {[d.role for d in drifts]}")

    upgrade_out: list[str] = []
    held = rms.hold_role_selections_for_upgrade(config, config_path=config_path, print_func=upgrade_out.append)
    check(held is None, f"{label}: upgrade refused")
    check(any("reconcile-role-models" in line for line in upgrade_out), f"{label}: upgrade prints remedy: {upgrade_out}")

    start_out: list[str] = []
    refused = rms.refuse_restart_on_another_model(
        config, config_path=config_path, mode="attach-or-start", runner=_dummy_runner, print_func=start_out.append
    )
    check(refused is True, f"{label}: start refused")
    check(any("reconcile-role-models" in line for line in start_out), f"{label}: start prints remedy: {start_out}")

    check_out: list[str] = []
    rc = rms.check_start_command(config, config_path=config_path, print_func=check_out.append)
    check(rc == rms.START_REFUSED, f"{label}: start --check refused ({rc})")
    check(any("reconcile-role-models" in line for line in check_out), f"{label}: check prints remedy: {check_out}")


def test_root_read_routes() -> None:
    routes = board_identity.ROOT_READ_ROUTES
    check("/api/provider-fallbacks" in routes, f"root routes include /api/provider-fallbacks: {routes}")
    check("/api/complexity-report" in routes, f"root routes include /api/complexity-report: {routes}")
    for i, r1 in enumerate(routes):
        for j, r2 in enumerate(routes):
            if i != j:
                check(not r1.endswith(r2), f"no root route is a suffix of another: {r1!r} vs {r2!r}")


def test_complexity_applied_model() -> None:
    board = _BoardServer({
        "/api/workflow": {
            "document": {
                "roles": [
                    {"name": "app", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude"},
                    {"name": "ops", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude"},
                    {"name": "main", "active": True, "ephemeral": False, "kind": "implementer", "runtime": "claude"},
                ]
            }
        },
        "/api/provider-fallbacks": {"roles": [], "active": [], "history": []},
        "/api/complexity-report": {
            "config": {
                "mappings": {"claude": {"2": {"model": "claude-sonnet-5-6", "effort": "medium"}}},
                "fable_enabled": False,
            }
        },
    })
    try:
        # 1a. Ephemeral implementers launched by the board on level-2 Sonnet 5.6 (custom effort medium & default high).
        with tempfile.TemporaryDirectory() as tmp:
            t_launch = 1798000000.0
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[
                    {
                        "role": "app",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        "transcript": _turn("claude-sonnet-5-6", "medium", "2026-12-23T10:00:00.000Z"),
                        "resume_entry": {
                            "by": "launcher", "event": "fresh_started", "cli": "claude",
                            "model": "claude-sonnet-5-6", "effort": "medium", "time": t_launch, "saved": {},
                        },
                    },
                    {
                        "role": "ops",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T10:05:00.000Z"),
                        "resume_entry": {
                            "by": "launcher", "event": "fresh_started", "cli": "claude",
                            "model": "claude-sonnet-5-6", "effort": "high", "time": t_launch, "saved": {},
                        },
                    },
                ],
            )
            _assert_all_four_pass(config, config_path, "app", "claude-opus-5-6", "complexity-level-2")
            check(_saved_model(config_path, "ops") == "claude-opus-5-6", "complexity-level-2: ops config unchanged")

        # 1b. Non-ephemeral implementer running Sonnet 5.6 is STILL drift.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "main",
                    "ephemeral": False,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T10:00:00.000Z"),
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "main", "non-ephemeral-implementer")
    finally:
        board.close()


def test_provider_fallback_model() -> None:
    board = _BoardServer({
        "/api/workflow": {
            "document": {
                "provider_ranking": ["claude", "codex"],
                "roles": [
                    {
                        "name": "audit", "active": True, "ephemeral": True, "kind": "reviewer", "runtime": "claude",
                        "fallbacks": [{"runtime": "claude", "model": "claude-sonnet-5-6"}],
                    },
                    {
                        "name": "librarian", "active": True, "ephemeral": True, "kind": "reviewer", "runtime": "claude",
                        "fallbacks": "ranked",
                    },
                ],
            }
        },
        "/api/provider-fallbacks": {
            "roles": [],
            "active": [{"role": "audit", "fallback_runtime": "claude", "fallback_model": "claude-sonnet-5-6"}],
            "history": [],
        },
        "/api/complexity-report": {"config": {"mappings": {}, "fable_enabled": False}},
    })
    try:
        with tempfile.TemporaryDirectory() as tmp:
            t_launch = 1798000000.0
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[
                    {
                        "role": "audit",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        # Fallback entry has no explicit effort -> Claude default effort (medium) stands.
                        "transcript": _turn("claude-sonnet-5-6", "medium", "2026-12-23T10:00:00.000Z"),
                        "resume_entry": {
                            "by": "launcher", "event": "fresh_started", "cli": "claude",
                            "model": "claude-sonnet-5-6", "effort": "", "time": t_launch, "saved": {},
                        },
                    },
                    {
                        "role": "librarian",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        "transcript": _turn("claude-haiku-5-5", "high", "2026-12-23T10:00:00.000Z"),
                        "resume_entry": {
                            "by": "launcher", "event": "fresh_started", "cli": "claude",
                            "model": "claude-haiku-5-5", "effort": "high", "time": t_launch, "saved": {},
                        },
                    },
                ],
            )
            _assert_all_four_pass(config, config_path, "audit", "claude-opus-5-6", "declared-fallback")
            check(_saved_model(config_path, "librarian") == "claude-opus-5-6", "ranked-fallback: librarian unchanged")
    finally:
        board.close()


def test_hand_switches_still_refuse() -> None:
    board = _BoardServer({
        "/api/workflow": {
            "document": {
                "roles": [
                    {
                        "name": "app", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude",
                        "fallbacks": [{"runtime": "claude", "model": "claude-sonnet-5-6"}],
                    },
                ]
            }
        },
        "/api/provider-fallbacks": {"roles": [], "active": [], "history": []},
        "/api/complexity-report": {"config": {"mappings": {}, "fable_enabled": False}},
    })
    try:
        t_launch = 1798000000.0  # 2026-12-23T04:26:40Z

        # 3a. Launcher started app on configured claude-opus-5-6, human switched by hand to claude-sonnet-5-6.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": (
                        _turn("claude-opus-5-6", "high", "2026-12-23T05:00:00.000Z")
                        + _line(
                            type="user", isSidechain=False, timestamp="2026-12-23T05:01:00.000Z",
                            message={"role": "user", "content": "<command-name>/model</command-name>"},
                        )
                        + _turn("claude-sonnet-5-6", "high", "2026-12-23T05:02:00.000Z")
                    ),
                    "resume_entry": {
                        "by": "launcher", "event": "resumed", "cli": "claude",
                        "model": "claude-opus-5-6", "effort": "high", "time": t_launch, "saved": {},
                    },
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "app", "hand-switch-to-level-model")

        # 3b. No resume.log, but transcript shows local_command /model pick.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": (
                        _line(
                            type="system", subtype="local_command",
                            content="Set model to Sonnet 5.6 and saved as your default for new sessions",
                            timestamp="2026-12-23T05:01:00.000Z",
                        )
                        + _turn("claude-sonnet-5-6", "high", "2026-12-23T05:02:00.000Z")
                    ),
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "app", "hand-switch-no-resume-log")

        # 3c. Board applied level-2 Sonnet 5.6, then human hand-switched to Haiku 5.5 (or effort low).
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": (
                        _turn("claude-sonnet-5-6", "high", "2026-12-23T05:00:00.000Z")
                        + _turn("claude-haiku-5-5", "high", "2026-12-23T05:05:00.000Z")
                    ),
                    "resume_entry": {
                        "by": "launcher", "event": "fresh_started", "cli": "claude",
                        "model": "claude-sonnet-5-6", "effort": "high", "time": t_launch, "saved": {},
                    },
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "app", "hand-switch-after-board-apply")

        # 3d. Alt+P hand switch changed ~/.claude/settings.json since launch.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T05:05:00.000Z"),
                    "resume_entry": {
                        "by": "launcher", "event": "fresh_started", "cli": "claude",
                        "model": "claude-sonnet-5-6", "effort": "high", "time": t_launch, "saved": {},
                    },
                    "saved_settings": {"model": "sonnet"},
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "app", "hand-switch-alt-p")

        # 3e. Unrelated model (not a complexity level or declared fallback) with board UP -> still refuses.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-opus-5-5", "high", "2026-12-23T05:05:00.000Z"),
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "app", "unrelated-model-board-up")
    finally:
        board.close()


def test_board_down_start() -> None:
    # Reserve and immediately close a local port so HTTP requests fail with ConnectionRefusedError.
    closed = _BoardServer({})
    dead_url = closed.url
    closed.close()

    # 4a. Board down + ephemeral role (no hand switch): start proceeds, prints what was found, config unchanged.
    with tempfile.TemporaryDirectory() as tmp:
        config, config_path, _home = _build_tenant(
            Path(tmp),
            board_url=dead_url,
            role_specs=[{
                "role": "app",
                "ephemeral": True,
                "configured_model": "claude-opus-5-6",
                "configured_effort": "high",
                "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T10:00:00.000Z"),
            }],
        )
        lines = _assert_all_four_pass(config, config_path, "app", "claude-opus-5-6", "board-down-ephemeral")
        check(
            any("board could not say which models it applies" in line and "ephemeral" in line and "saved model" in line for line in lines),
            f"board-down-ephemeral: explains what was found and going on with saved model: {lines}",
        )

    # 4b. Board down + non-ephemeral role: STILL refuses.
    with tempfile.TemporaryDirectory() as tmp:
        config, config_path, _home = _build_tenant(
            Path(tmp),
            board_url=dead_url,
            role_specs=[{
                "role": "director",
                "ephemeral": False,
                "configured_model": "claude-opus-5-6",
                "configured_effort": "high",
                "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T10:00:00.000Z"),
            }],
        )
        _assert_refuses_with_remedy(config, config_path, "director", "board-down-non-ephemeral")

    # 4c. Board down + ephemeral role WITH a hand switch: STILL refuses.
    with tempfile.TemporaryDirectory() as tmp:
        config, config_path, _home = _build_tenant(
            Path(tmp),
            board_url=dead_url,
            role_specs=[{
                "role": "app",
                "ephemeral": True,
                "configured_model": "claude-opus-5-6",
                "configured_effort": "high",
                "transcript": (
                    _line(
                        type="user", isSidechain=False, timestamp="2026-12-23T09:59:00.000Z",
                        message={"role": "user", "content": "<command-name>/model</command-name>"},
                    )
                    + _turn("claude-sonnet-5-6", "high", "2026-12-23T10:00:00.000Z")
                ),
            }],
        )
        _assert_refuses_with_remedy(config, config_path, "app", "board-down-ephemeral-hand-switch")


def test_reconcile_live_board_applied_panes() -> None:
    """Finding 1: reconcile-role-models leaves live board-applied panes running and prints truthful summaries."""
    from unittest import mock

    board = _BoardServer({
        "/api/workflow": {
            "document": {
                "roles": [
                    {
                        "name": "ops", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude",
                    },
                    {
                        "name": "app", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude",
                        "fallbacks": [{"runtime": "agy", "model": "gemini-4-neon-medium"}],
                    },
                    {
                        "name": "audit", "active": True, "ephemeral": True, "kind": "reviewer", "runtime": "claude",
                        "fallbacks": [{"runtime": "claude", "model": "claude-sonnet-5-6"}],
                    },
                    {
                        "name": "main", "active": True, "ephemeral": False, "kind": "implementer", "runtime": "claude",
                    },
                ]
            }
        },
        "/api/provider-fallbacks": {
            "roles": [{"role": "app", "mode": "fallback", "active_model": "gemini-4-neon-low"}],
            "active": [{"role": "app", "fallback_runtime": "agy", "fallback_model": "gemini-4-neon-low"}],
            "history": [],
        },
        "/api/complexity-report": {"config": {"mappings": {}, "fable_enabled": False}},
    })

    def live_runner(args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = [str(a) for a in args]
        if "has-session" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    try:
        t_launch = 1798000000.0
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[
                    {
                        "role": "ops",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T10:00:00.000Z"),
                        "resume_entry": {
                            "by": "launcher", "event": "fresh_started", "cli": "claude",
                            "model": "claude-sonnet-5-6", "effort": "high", "time": t_launch, "saved": {},
                        },
                    },
                    {
                        "role": "app",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        "transcript": _turn("claude-opus-5-6", "high", "2026-12-23T10:00:00.000Z"),
                    },
                    {
                        "role": "audit",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        "transcript": _turn("claude-sonnet-5-6", "medium", "2026-12-23T10:00:00.000Z"),
                        "resume_entry": {
                            "by": "launcher", "event": "fresh_started", "cli": "claude",
                            "model": "claude-sonnet-5-6", "effort": "", "time": t_launch, "saved": {},
                        },
                    },
                ],
            )
            live_models = {
                "ops": "claude-sonnet-5-6",
                "app": "gemini-4-neon-medium",
                "audit": "claude-sonnet-5-6",
            }
            for dry_run in (True, False):
                out: list[str] = []
                with (
                    mock.patch.object(launcher, "live_model_for_role", side_effect=lambda r, **_kw: live_models[r.role]),
                    mock.patch.object(launcher, "ensure_visible_role_session_for_viewer") as reload_mock,
                    mock.patch("scripts.role_runtime._is_busy", return_value=False),
                ):
                    rc = rms.reconcile_role_models_command(
                        config, config_path=config_path, dry_run=dry_run, runner=live_runner, print_func=out.append
                    )
                label = f"reconcile-live-board-applied(dry_run={dry_run})"
                check(rc == 0, f"{label}: exited 0, got {rc}, out={out}")
                check(reload_mock.call_count == 0, f"{label}: never reloaded live board-applied roles: {reload_mock.call_args_list}")
                check(not any("would restart" in line or "restarted " in line for line in out), f"{label}: no restart lines: {out}")
                check(not any("ran its configured model last" in line for line in out), f"{label}: no false configured-model claim: {out}")
                check(
                    any("left app, audit, ops running on its board-applied model" in line for line in out),
                    f"{label}: explains roles left running: {out}",
                )

            # Stopped ephemeral role on board-applied model: neither "left ... running" nor "ran its configured model last".
            stopped_out: list[str] = []
            rc_stopped = rms.reconcile_role_models_command(
                config, config_path=config_path, roles=("ops",), runner=_dummy_runner, print_func=stopped_out.append
            )
            check(rc_stopped == 0, f"reconcile-stopped-exempt: exited 0, got {rc_stopped}")
            check(
                not any("left ops running" in line or "ran its configured model last" in line for line in stopped_out),
                f"reconcile-stopped-exempt: truthful summary: {stopped_out}",
            )

        # Five additional live-pane cases that must NOT be restarted without --model:
        # 1) agy fallback on another level's model (already tested above: active=gemini-4-neon-low, live=gemini-4-neon-medium)
        # 2) Claude pane just started on its level, no turn yet (empty transcript)
        # 3) Claude pane started on its level after an Opus turn, no turn since
        # 4) claude-sdk ephemeral role on its level
        # 5) /api/provider-fallbacks does not answer (404)
        no_fb_board = _BoardServer({
            "/api/workflow": {
                "document": {
                    "roles": [
                        {"name": "app", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude"},
                        {"name": "fresh", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude"},
                        {"name": "after_opus", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude"},
                        {"name": "sdk_impl", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude-sdk"},
                    ]
                }
            },
            "/api/complexity-report": {"config": {"mappings": {}, "fable_enabled": False}},
        })
        try:
            with tempfile.TemporaryDirectory() as tmp:
                config, config_path, _home = _build_tenant(
                    Path(tmp),
                    board_url=no_fb_board.url,
                    role_specs=[
                        {
                            "role": "app",
                            "ephemeral": True,
                            "configured_model": "claude-opus-5-6",
                            "configured_effort": "high",
                            "transcript": _turn("claude-opus-5-6", "high", "2026-12-23T10:00:00.000Z"),
                        },
                        {
                            "role": "fresh",
                            "ephemeral": True,
                            "configured_model": "claude-opus-5-6",
                            "configured_effort": "high",
                            "transcript": "",
                        },
                        {
                            "role": "after_opus",
                            "ephemeral": True,
                            "configured_model": "claude-opus-5-6",
                            "configured_effort": "high",
                            "transcript": _turn("claude-opus-5-6", "high", "2026-12-23T10:00:00.000Z"),
                        },
                        {
                            "role": "sdk_impl",
                            "ephemeral": True,
                            "cli": ["claude-sdk"],
                            "configured_model": "claude-opus-5-6",
                            "configured_effort": "high",
                            "transcript": "",
                        },
                    ],
                )
                extra_live = {
                    "app": "gemini-4-neon-medium",
                    "fresh": "claude-sonnet-5-6",
                    "after_opus": "claude-sonnet-5-6",
                    "sdk_impl": "claude-sonnet-5-6",
                }
                for dry_run in (True, False):
                    out_extra: list[str] = []
                    with (
                        mock.patch.object(launcher, "live_model_for_role", side_effect=lambda r, **_kw: extra_live[r.role]),
                        mock.patch.object(launcher, "ensure_visible_role_session_for_viewer") as reload_mock,
                        mock.patch("scripts.role_runtime._is_busy", return_value=False),
                    ):
                        rc_extra = rms.reconcile_role_models_command(
                            config, config_path=config_path, dry_run=dry_run, runner=live_runner, print_func=out_extra.append
                        )
                    lbl = f"reconcile-live-five-cases(dry_run={dry_run})"
                    check(rc_extra == 0, f"{lbl}: exited 0, got {rc_extra}, out={out_extra}")
                    check(reload_mock.call_count == 0, f"{lbl}: never reloaded ephemeral panes: {reload_mock.call_args_list}")
                    check(not any("would restart" in line or "restarted " in line for line in out_extra), f"{lbl}: no restarts: {out_extra}")
                    check(
                        any("left after_opus, app, fresh, sdk_impl running on its board-applied model" in line for line in out_extra),
                        f"{lbl}: names all four live ephemeral roles: {out_extra}",
                    )
        finally:
            no_fb_board.close()

        # Live, idle drifted non-ephemeral role in dry_run: prints "would restart" and NOT "nothing to reconcile".
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "main",
                    "ephemeral": False,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-opus-5-6", "high", "2026-12-23T10:00:00.000Z"),
                }],
            )
            out_dry: list[str] = []
            with (
                mock.patch.object(launcher, "live_model_for_role", return_value="claude-sonnet-5-6"),
                mock.patch.object(launcher, "ensure_visible_role_session_for_viewer") as reload_mock,
            ):
                rc_dry = rms.reconcile_role_models_command(
                    config, config_path=config_path, dry_run=True, runner=live_runner, print_func=out_dry.append
                )
            check(rc_dry == 0, f"reconcile-dry-run-restart: exited 0, got {rc_dry}")
            check(reload_mock.call_count == 0, "reconcile-dry-run-restart: dry run does not reload")
            check(any("would restart main" in line for line in out_dry), f"reconcile-dry-run-restart: prints would restart: {out_dry}")
            check(not any("nothing to reconcile" in line for line in out_dry), f"reconcile-dry-run-restart: no nothing-to-reconcile: {out_dry}")
    finally:
        board.close()


def test_reconcile_ephemeral_rules() -> None:
    """SYRD-1164: three rules of the reconcile loop for a live, idle ephemeral role."""
    from unittest import mock

    def live_runner(args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, "", "")

    def board_with(ephemeral: bool) -> _BoardServer:
        app = {"name": "app", "active": True, "ephemeral": ephemeral, "kind": "implementer", "runtime": "claude"}
        return _BoardServer({
            "/api/workflow": {"document": {"roles": [app]}},
            "/api/provider-fallbacks": {"roles": [], "active": [], "history": []},
            "/api/complexity-report": {"config": {"mappings": {}, "fable_enabled": False}},
        })

    def reconcile(board_url: str, *, saved_ephemeral: bool, transcript: str = "", **kwargs: Any) -> tuple[list[str], int]:
        spec: dict[str, Any] = {"role": "app", "ephemeral": saved_ephemeral, "transcript": transcript}
        if transcript:  # the launcher started it on the saved model, before the hand switch
            spec["resume_entry"] = {
                "by": "launcher", "event": "fresh_started", "cli": "claude", "model": "claude-opus-5-6",
                "effort": "high", "time": datetime(2026, 12, 23, 9, tzinfo=timezone.utc).timestamp(), "saved": {},
            }
        out: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(Path(tmp), board_url=board_url, role_specs=[spec])
            live = ["claude-sonnet-5-6"]

            def reload(*_args: Any, **_kw: Any) -> int:
                live[0] = "claude-opus-5-6"
                return 0

            with (
                mock.patch.object(launcher, "live_model_for_role", side_effect=lambda *_a, **_kw: live[0]),
                mock.patch.object(launcher, "ensure_visible_role_session_for_viewer", side_effect=reload) as reload_mock,
                mock.patch("scripts.role_runtime._is_busy", return_value=False),
            ):
                rc = rms.reconcile_role_models_command(
                    config, config_path=config_path, runner=live_runner, print_func=out.append, **kwargs
                )
            check(rc == 0, f"reconcile-ephemeral-rules: exited 0, got {rc}, out={out}")
        return out, reload_mock.call_count

    left = "left app running on its board-applied model"

    # 1. Somebody switched it by hand: --keep configured still restarts it.
    switched = _line(
        type="user", timestamp="2026-12-23T09:59:00.000Z",
        message={"role": "user", "content": "<command-name>/model</command-name>"},
    ) + _turn("claude-sonnet-5-6", "high", "2026-12-23T10:00:00.000Z")
    board = board_with(True)
    try:
        for dry_run, said, reloads in ((True, "would restart app on claude-opus-5-6", 0),
                                       (False, "restarted app on claude-opus-5-6", 1)):
            out, count = reconcile(
                board.url, saved_ephemeral=True, transcript=switched, keep="configured", dry_run=dry_run
            )
            label = f"hand-switch-keep-configured(dry_run={dry_run})"
            check(any(said in line for line in out), f"{label}: restarted: {out}")
            check(count == reloads, f"{label}: {reloads} reload(s), got {count}")
    finally:
        board.close()

    # 2. The board is down: the saved configuration is enough, and the board is not asked.
    down = board_with(False)
    down.close()
    asked: list[str] = []

    def down_opener(url: str) -> Any:
        asked.append(url)
        raise OSError("board is down")

    out, count = reconcile(down.url, saved_ephemeral=True, board_opener=down_opener)
    check(any(left in line for line in out) and count == 0, f"saved-ephemeral-board-down: left running: {count} {out}")
    check(asked == [], f"saved-ephemeral-board-down-unasked: the board was asked: {asked}")

    # 3. Only the board's workflow says it is ephemeral.
    board = board_with(True)
    try:
        out, count = reconcile(board.url, saved_ephemeral=False)
        check(any(left in line for line in out) and count == 0, f"workflow-only-ephemeral: left running: {count} {out}")
    finally:
        board.close()


def test_model_tries_and_unavailable_complexity_report() -> None:
    """Finding 2: SYRD-1102 model tries and unavailable /api/complexity-report."""
    # 2a. Model tries launched by Switchyard (not in default complexity level table, empty project mappings).
    board = _BoardServer({
        "/api/workflow": {
            "document": {
                "roles": [
                    {"name": "app", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude"},
                ]
            }
        },
        "/api/provider-fallbacks": {"roles": [], "active": [], "history": []},
        "/api/complexity-report": {"config": {"mappings": {}, "fable_enabled": False}},
    })
    try:
        t_launch = 1798000000.0
        for try_model, try_effort in (
            ("claude-sonnet-5-6", "medium"),
            ("claude-opus-5-6", "medium"),
            ("claude-haiku-5-5", "xhigh"),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                config, config_path, _home = _build_tenant(
                    Path(tmp),
                    board_url=board.url,
                    role_specs=[{
                        "role": "app",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        "transcript": _turn(try_model, try_effort, "2026-12-23T10:00:00.000Z"),
                        "resume_entry": {
                            "by": "launcher", "event": "fresh_started", "cli": "claude",
                            "model": try_model, "effort": try_effort, "time": t_launch, "saved": {},
                        },
                    }],
                )
                _assert_all_four_pass(config, config_path, "app", "claude-opus-5-6", f"model-try-{try_model}-{try_effort}")
    finally:
        board.close()

    # 2b. /api/workflow answers 200, /api/complexity-report returns 404 (unavailable).
    partial_board = _BoardServer({
        "/api/workflow": {
            "document": {
                "roles": [
                    {"name": "app", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude"},
                    {"name": "main", "active": True, "ephemeral": False, "kind": "implementer", "runtime": "claude"},
                ]
            }
        },
        "/api/provider-fallbacks": {"roles": [], "active": [], "history": []},
    })
    try:
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=partial_board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-opus-5-5", "high", "2026-12-23T10:00:00.000Z"),
                }],
            )
            lines = _assert_all_four_pass(config, config_path, "app", "claude-opus-5-6", "complexity-report-unavailable")
            check(
                any("board could not say which models it applies" in line and "saved model" in line for line in lines),
                f"complexity-report-unavailable: notes unverified ephemeral role: {lines}",
            )

        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=partial_board.url,
                role_specs=[{
                    "role": "main",
                    "ephemeral": False,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-opus-5-5", "high", "2026-12-23T10:00:00.000Z"),
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "main", "complexity-report-unavailable-non-ephemeral")
    finally:
        partial_board.close()


def test_mutant_killers() -> None:
    """Finding 3: targeted tests killing every edge-case branch in board-applied drift detection."""
    t_launch = 1798000000.0  # 2026-12-23T04:26:40Z

    board = _BoardServer({
        "/api/workflow": {
            "document": {
                "provider_ranking": ["claude", "codex"],
                "roles": [
                    {"name": "app", "active": True, "ephemeral": True, "kind": "implementer", "runtime": "claude"},
                    {"name": "audit", "active": True, "ephemeral": True, "kind": "reviewer", "runtime": "claude"},
                    {
                        "name": "excl", "active": True, "ephemeral": True, "kind": "reviewer", "runtime": "claude",
                        "fallbacks": {"mode": "ranked", "exclude": ["claude"]},
                    },
                    {
                        "name": "decl", "active": True, "ephemeral": True, "kind": "reviewer", "runtime": "claude",
                        "fallbacks": [{"runtime": "claude", "model": "claude-sonnet-5-6"}],
                    },
                ],
            }
        },
        "/api/provider-fallbacks": {"roles": [], "active": [], "history": []},
        "/api/complexity-report": {"config": {"mappings": {}, "fable_enabled": False}},
    })
    try:
        # M1a: launch_effort != turn.effort on a model/effort that IS in the default level-2 table -> refuses.
        # Configured effort=medium, launched on Sonnet/medium, turn ran Sonnet/high (no /effort in transcript).
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "medium",
                    "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T05:00:00.000Z"),
                    "resume_entry": {
                        "by": "launcher", "event": "fresh_started", "cli": "claude",
                        "model": "claude-sonnet-5-6", "effort": "medium", "time": t_launch, "saved": {},
                    },
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "app", "mutant-launch-effort-differs-in-level-table")

        # M1b: launch_effort != turn.effort even when turn.effort equals configured_effort (r2/eff.py gap) -> refuses.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T05:00:00.000Z"),
                    "resume_entry": {
                        "by": "launcher", "event": "fresh_started", "cli": "claude",
                        "model": "claude-sonnet-5-6", "effort": "medium", "time": t_launch, "saved": {},
                    },
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "app", "mutant-launch-effort-differs-matches-configured")

        # M2: pick typed after board launch with NO turn since -> refuses.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": (
                        _turn("claude-sonnet-5-6", "high", "2026-12-23T05:00:00.000Z")
                        + _line(
                            type="user", isSidechain=False, timestamp="2026-12-23T05:05:00.000Z",
                            message={"role": "user", "content": "<command-name>/model</command-name>"},
                        )
                    ),
                    "resume_entry": {
                        "by": "launcher", "event": "fresh_started", "cli": "claude",
                        "model": "claude-sonnet-5-6", "effort": "high", "time": t_launch, "saved": {},
                    },
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "app", "mutant-pick-after-launch-no-turn")

        # M3: ephemeral reviewer (kind: reviewer, no fallbacks) on level-2 model -> refuses (with AND without resume.log).
        for with_resume in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                spec: dict[str, Any] = {
                    "role": "audit",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T05:00:00.000Z"),
                }
                if with_resume:
                    spec["resume_entry"] = {
                        "by": "launcher", "event": "fresh_started", "cli": "claude",
                        "model": "claude-sonnet-5-6", "effort": "high", "time": t_launch, "saved": {},
                    }
                config, config_path, _home = _build_tenant(Path(tmp), board_url=board.url, role_specs=[spec])
                _assert_refuses_with_remedy(
                    config, config_path, "audit", f"mutant-reviewer-not-implementer(resume={with_resume})"
                )

        # M4: role ephemeral ONLY in board's /api/workflow (ephemeral=False in saved config.json) -> passes.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "app",
                    "ephemeral": False,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T05:00:00.000Z"),
                }],
            )
            _assert_all_four_pass(config, config_path, "app", "claude-opus-5-6", "mutant-ephemeral-only-in-workflow")

        # M6: claude in ranked role's exclude list -> refuses.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "excl",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-haiku-5-5", "high", "2026-12-23T05:00:00.000Z"),
                }],
            )
            _assert_refuses_with_remedy(config, config_path, "excl", "mutant-ranked-excludes-claude")

        # M8: declared fallbacks ALONE (empty active: [] and history: []) -> passes.
        with tempfile.TemporaryDirectory() as tmp:
            config, config_path, _home = _build_tenant(
                Path(tmp),
                board_url=board.url,
                role_specs=[{
                    "role": "decl",
                    "ephemeral": True,
                    "configured_model": "claude-opus-5-6",
                    "configured_effort": "high",
                    "transcript": _turn("claude-sonnet-5-6", "medium", "2026-12-23T05:00:00.000Z"),
                }],
            )
            _assert_all_four_pass(config, config_path, "decl", "claude-opus-5-6", "mutant-declared-fallback-only")
    finally:
        board.close()

    # M7: active fallback ALONE and history fallback ALONE (no declared fallbacks on workflow role) -> both pass.
    for section in ("active", "history"):
        fb_payload: dict[str, Any] = {"roles": [], "active": [], "history": []}
        fb_payload[section] = [{"role": "audit", "fallback_runtime": "claude", "fallback_model": "claude-sonnet-5-6"}]
        fb_board = _BoardServer({
            "/api/workflow": {
                "document": {
                    "roles": [
                        {"name": "audit", "active": True, "ephemeral": True, "kind": "reviewer", "runtime": "claude"},
                    ]
                }
            },
            "/api/provider-fallbacks": fb_payload,
            "/api/complexity-report": {"config": {"mappings": {}, "fable_enabled": False}},
        })
        try:
            with tempfile.TemporaryDirectory() as tmp:
                config, config_path, _home = _build_tenant(
                    Path(tmp),
                    board_url=fb_board.url,
                    role_specs=[{
                        "role": "audit",
                        "ephemeral": True,
                        "configured_model": "claude-opus-5-6",
                        "configured_effort": "high",
                        "transcript": _turn("claude-sonnet-5-6", "medium", "2026-12-23T05:00:00.000Z"),
                    }],
                )
                _assert_all_four_pass(config, config_path, "audit", "claude-opus-5-6", f"mutant-{section}-fallback-only")
        finally:
            fb_board.close()

    # M5: running role left out of board-down message in mode="attach-or-start".
    closed = _BoardServer({})
    dead_url = closed.url
    closed.close()

    def running_runner(args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = [str(a) for a in args]
        if "has-session" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "display-message" in argv:
            return subprocess.CompletedProcess(argv, 0, "claude\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with tempfile.TemporaryDirectory() as tmp:
        config, config_path, _home = _build_tenant(
            Path(tmp),
            board_url=dead_url,
            role_specs=[{
                "role": "app",
                "ephemeral": True,
                "configured_model": "claude-opus-5-6",
                "configured_effort": "high",
                "transcript": _turn("claude-sonnet-5-6", "high", "2026-12-23T10:00:00.000Z"),
            }],
        )
        out_running: list[str] = []
        refused = rms.refuse_restart_on_another_model(
            config, config_path=config_path, mode="attach-or-start", runner=running_runner, print_func=out_running.append
        )
        check(refused is False, f"mutant-running-role-board-down: allowed, out={out_running}")
        check(out_running == [], f"mutant-running-role-board-down: no message printed for already-running role: {out_running}")


def main() -> int:
    test_root_read_routes()
    test_complexity_applied_model()
    test_provider_fallback_model()
    test_hand_switches_still_refuse()
    test_board_down_start()
    test_reconcile_live_board_applied_panes()
    test_reconcile_ephemeral_rules()
    test_model_tries_and_unavailable_complexity_report()
    test_mutant_killers()
    print(f"board_applied_model_drift_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
