#!/usr/bin/env python3
"""SYRD-1025: ephemeral role provider fallbacks on quota hold.

Covers every requirement (SYRD-1022 asks 2-5 + Director design decisions 1-3):
* Ask 2: ordered `fallbacks` declaration validated identically in Python and Postgres
  (ephemeral roles only; non-ephemeral rejected; no-fallbacks roles unchanged).
* Ask 3: switch on quota hold for ephemeral roles (never mid-turn), respecting per-provider
  and per-allowance (`agy` Gemini vs `agy` Claude vs `claude` + account safety holds),
  chained fallback 1 -> fallback 2 across runtimes, in-flight continuation handoff, and
  one-time Director notification (role, from, to, until).
* Ask 4: switch back to primary once primary's hold clears (by deadline or clear-provider-hold),
  only at a fresh-session boundary and never mid-turn / never yanking an active ticket.
* Decision 1: cross-model review independence — allow the fallback, set visible ticket flag,
  and alert the Director once when fallback model family matches an applicable review role.
* Ask 5: visible state and commit provenance in `/api/provider-fallbacks`, `/api/provider-holds`,
  `/api/tickets/<id>`, `switchyard status` (text + JSON), Board UI HTML/JS, and ticket session
  records (`ticket_role_sessions` + automatic commit provenance trigger).
* Helper (`scripts/provider_fallback_switch.py`) safety refusals & clean switch/restore flow.
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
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
from scripts import provider_fallback_status, provider_fallback_switch, team_launcher  # noqa: E402
from scripts.ticket_board import (  # noqa: E402
    frontend,
    notify_listener as nl,
    pane_activity_gate as gate_mod,
    provider_fallback,
    provider_hold_ops,
    workflow_config,
)
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0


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


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _workflow_with_fallbacks() -> dict[str, Any]:
    doc = workflow(ROOT)
    for role in doc["roles"]:
        if role["name"] == "main":
            role["runtime"] = "agy"
            role["ephemeral"] = True
            role["fallbacks"] = [
                {"runtime": "agy", "model": "claude-sonnet-4-5"},
                {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high"},
            ]
        elif role["name"] == "audit":
            role["runtime"] = "claude"
    return doc


def test_unit_helpers_and_validation(conn: psycopg.Connection[Any]) -> None:
    # 1. Model family & allowance parity between Python and SQL.
    family_cases = [
        ("agy", "gemini-4-neon-high", "gemini"),
        ("agy", "claude-sonnet-4-5", "claude"),
        ("agy", "orchestrator-neon", "gemini"),
        ("agy", "", "gemini"),
        ("claude", "claude-opus-5-5", "claude"),
        ("claude", "", "claude"),
        ("codex", "gpt-5.6-sol", "openai"),
        ("codex", "", "openai"),
        ("copilot", "claude-sonnet-5.5", "claude"),
        ("copilot", "gpt-5.5", "openai"),
        ("hermes", "qwen-2.5-coder", "qwen"),
        ("hermes", "", ""),
    ]
    for rt, model, expected in family_cases:
        py_val = provider_fallback.model_family(rt, model)
        sql_val = _dec(conn.execute("SELECT ticket_board.model_family(%s, %s)", (rt, model)).fetchone()[0])
        check(py_val == expected, f"py model_family({rt!r}, {model!r}) == {py_val!r}, expected {expected!r}")
        check(sql_val == expected, f"sql model_family({rt!r}, {model!r}) == {sql_val!r}, expected {expected!r}")

    allowance_cases = [
        ("agy", "gemini-4-neon-high", "gemini"),
        ("agy", "claude-sonnet-4-5", "claude"),
        ("agy", "orchestrator-neon", "gemini"),
        ("agy", "", ""),
        ("claude", "claude-opus-5-5", ""),
        ("codex", "gpt-5.6-sol", ""),
    ]
    for rt, model, expected in allowance_cases:
        py_val = provider_fallback.provider_allowance(rt, model)
        sql_val = _dec(conn.execute("SELECT ticket_board.provider_allowance(%s, %s)", (rt, model)).fetchone()[0])
        check(py_val == expected, f"py provider_allowance({rt!r}, {model!r}) == {py_val!r}")
        check(sql_val == expected, f"sql provider_allowance({rt!r}, {model!r}) == {sql_val!r}")

    # 2. Validation parity: valid documents pass both Python and SQL.
    valid_doc = _workflow_with_fallbacks()
    workflow_config.validate(copy.deepcopy(valid_doc))
    conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(valid_doc),))
    check(True, "valid ephemeral fallbacks accepted by Python and SQL")

    # Role with empty fallbacks list on ephemeral role is valid.
    empty_doc = copy.deepcopy(valid_doc)
    next(r for r in empty_doc["roles"] if r["name"] == "main")["fallbacks"] = []
    workflow_config.validate(copy.deepcopy(empty_doc))
    conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(empty_doc),))
    check(True, "empty fallbacks list on ephemeral role accepted by Python and SQL")

    # 3. Invalid documents rejected identically in Python AND Postgres.
    def bad_doc(mutate: Any) -> dict[str, Any]:
        d = copy.deepcopy(valid_doc)
        mutate(d)
        return d

    invalid_cases = [
        ("non-ephemeral role", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "director").update(
            {"fallbacks": [{"runtime": "agy", "model": "claude-sonnet-4-5"}]}
        ))),
        ("ephemeral explicitly false", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"ephemeral": False}
        ))),
        ("role without runtime", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "user").update(
            {"ephemeral": True, "fallbacks": [{"runtime": "claude", "model": "claude-opus-5-5"}]}
        ))),
        ("non-array fallbacks", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": {"runtime": "claude", "model": "claude-opus-5-5"}}
        ))),
        ("too many fallbacks (>8)", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "claude", "model": f"claude-opus-{i}"} for i in range(9)]}
        ))),
        ("unknown runtime", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "unknown", "model": "x"}]}
        ))),
        ("empty model", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "claude", "model": ""}]}
        ))),
        ("newline in model", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "claude", "model": "claude\nevil"}]}
        ))),
        ("unknown extra key", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "claude", "model": "claude-opus-5-5", "account": "foo"}]}
        ))),
        ("invalid effort", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "claude", "model": "claude-opus-5-5", "effort": "bad effort!"}]}
        ))),
        ("duplicate runtime/model", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [
                {"runtime": "agy", "model": "claude-sonnet-4-5"},
                {"runtime": "agy", "model": "claude-sonnet-4-5"},
            ]}
        ))),
    ]
    for label, doc in invalid_cases:
        py_failed = False
        try:
            workflow_config.validate(copy.deepcopy(doc))
        except ValueError:
            py_failed = True
        sql_failed = False
        try:
            with conn.transaction():
                conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(doc),))
        except psycopg.Error:
            sql_failed = True
        check(py_failed and sql_failed, f"validation parity failed for {label}: py={py_failed} sql={sql_failed}")


def test_helper_override_and_refusals(tmp: Path) -> None:
    base_role = team_launcher.RoleConfig(
        role="main",
        slot=1,
        detached=False,
        tmux_session="syrd-main",
        target="syrd-main:0.0",
        workdir=str(tmp),
        cli=["agy"],
        model="gemini-4-neon-high",
        model_arg="--model",
        effort="",
        yolo=True,
        extra_args=["--model", "gemini-4-neon-high", "--custom-agy-flag"],
        resume_mode="flag",
        resume_flag="--conversation",
        resume_subcommand="",
        fresh_session_per_ticket=False,
        live_commands=["agy"],
        env={"TICKET_BOARD_CALLER_ROLE": "main"},
        ephemeral=True,
    )
    # Same-runtime fallback (agy -> agy Claude): keeps non-model extra_args, strips old --model, drops effort.
    fb1 = provider_fallback_switch.override_role_config(base_role, runtime="agy", model="claude-sonnet-4-5", effort="high")
    check(fb1.cli == ["agy"] and fb1.model == "claude-sonnet-4-5", f"fb1 cli/model: {fb1}")
    check(fb1.effort == "", f"agy takes no effort: {fb1.effort!r}")
    check(fb1.extra_args == ["--custom-agy-flag"], f"fb1 strips old --model and keeps same-runtime flag: {fb1.extra_args}")
    check(fb1.fresh_session_per_ticket is True, "fallback starts fresh session")

    # Cross-runtime fallback (agy -> claude): drops agy extra_args & hermes_local, sets claude effort & resume flags.
    with_local = team_launcher.RoleConfig(**{**base_role.__dict__, "hermes_local": "local-profile"})
    fb1_local = provider_fallback_switch.override_role_config(with_local, runtime="agy", model="claude-sonnet-4-5")
    check(fb1_local.hermes_local == "local-profile", "same-runtime keeps hermes_local")
    fb2 = provider_fallback_switch.override_role_config(with_local, runtime="claude", model="claude-opus-5-5", effort="high")
    check(fb2.cli == ["claude"] and fb2.model == "claude-opus-5-5" and fb2.effort == "high", f"fb2: {fb2}")
    check(fb2.extra_args == [], f"cross-runtime drops primary extra_args: {fb2.extra_args}")
    check(fb2.resume_flag == "--resume", f"claude resume flag: {fb2.resume_flag}")
    check(fb2.hermes_local is None, f"cross-runtime clears hermes_local: {fb2.hermes_local!r}")

    # Test switch_role safety refusals (director, non-ephemeral, undeclared fallback, busy hook, open lease).
    cfg = team_launcher.ProjectConfig(
        project="syrd", project_name="SYRD", ticket_prefix="SYRD", layout=tmp / "layout",
        session_dir=tmp / "sessions", board_url="http://127.0.0.1:9999", board_socket=str(tmp / "board.sock"),
        upstream_report_url="", upstream_report_token_file="", run_as_user="", pane_launcher=None,
        repository=tmp, control_repository=tmp, worktree_base=tmp, worktree_remote="origin",
        worktree_branch="main", roles=[
            base_role,
            team_launcher.RoleConfig(
                role="director", slot=0, detached=False, tmux_session="syrd-director", target="syrd-director:0.0",
                workdir=str(tmp), cli=["claude"], model="claude-opus-5-5", model_arg="--model", effort="high",
                yolo=True, extra_args=[], resume_mode="flag", resume_flag="--resume", resume_subcommand="",
                fresh_session_per_ticket=False, live_commands=["claude"], env={}, ephemeral=False,
            ),
        ],
    )
    ans_dir = provider_fallback_switch.switch_role(
        cfg, config_path=tmp / "syrd.json", role_name="director", action="switch",
        runtime="agy", model="claude-sonnet-4-5",
    )
    check(ans_dir["status"] == "refused" and "director" in ans_dir["detail"], f"director refused: {ans_dir}")

    # Fake opener for board_facts
    def fake_opener(
        workflow_doc: dict[str, Any],
        *,
        leases: list[dict[str, Any]] = (),
        pid: int = 0,
        start: int = 0,
        primary_hold_cleared: bool = True,
    ) -> Any:
        def _open(url: str, timeout: float = 5.0) -> Any:
            if url.endswith("/api/workflow"):
                body = {"revision": 1, "document": workflow_doc}
            elif url.endswith("/api/runtime-assignments"):
                body = {"assignments": {"main": {"role": "main", "runtime": "agy", "process_pid": pid, "process_start_time": start}}}
            elif url.endswith("/api/reservations"):
                body = {"reservations": {}}
            elif url.endswith("/api/execution-leases"):
                body = {"leases": list(leases)}
            elif url.endswith("/api/provider-holds"):
                body = {"holds": [], "accounts": {"held": []}}
            elif url.endswith("/api/provider-fallbacks"):
                body = {"active": [{"role": "main", "primary_hold_cleared": primary_hold_cleared}], "roles": []}
            else:
                body = {}
            raw = json.dumps(body).encode("utf-8")

            class _Resp:
                def __enter__(self) -> "_Resp":
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

                def read(self) -> bytes:
                    return raw

            return _Resp()

        return _open

    wf = _workflow_with_fallbacks()
    # Open lease refuses switch
    ans_lease = provider_fallback_switch.switch_role(
        cfg, config_path=tmp / "syrd.json", role_name="main", action="switch",
        runtime="agy", model="claude-sonnet-4-5",
        opener=fake_opener(wf, leases=[{"id": 7, "role": "main", "ended_at": None}]),
    )
    check(ans_lease["status"] == "refused" and ans_lease.get("transient") is True and "lease" in ans_lease["detail"],
          f"lease refused (transient): {ans_lease}")

    # Held lifecycle lock refuses switch transiently (SYRD-1027)
    from scripts import role_restart as _rr_lock
    held_lock = _rr_lock._lock(cfg, base_role)
    try:
        ans_lock = provider_fallback_switch.switch_role(
            cfg, config_path=tmp / "syrd.json", role_name="main", action="switch",
            runtime="agy", model="claude-sonnet-4-5", opener=fake_opener(wf))
        check(ans_lock["status"] == "refused" and ans_lock.get("transient") is True and "in flight" in ans_lock["detail"],
              f"lock-busy refused (transient): {ans_lock}")
    finally:
        held_lock.close()

    # Undeclared fallback refuses switch
    ans_undecl = provider_fallback_switch.switch_role(
        cfg, config_path=tmp / "syrd.json", role_name="main", action="switch",
        runtime="codex", model="gpt-5.6-sol", opener=fake_opener(wf),
    )
    check(ans_undecl["status"] == "refused" and ans_undecl.get("transient") is False and "not declared" in ans_undecl["detail"],
          f"undeclared refused (actionable): {ans_undecl}")

    # Busy hook state refuses switch (never mid-turn!)
    state_dir = tmp / "pane-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "syrd-main_0.0.json").write_text(
        json.dumps({"target": "syrd-main:0.0", "state": "busy", "source": "gemini.PreInvocation", "updated_at": time.time()}),
        encoding="utf-8",
    )
    ans_busy = provider_fallback_switch.switch_role(
        cfg, config_path=tmp / "syrd.json", role_name="main", action="switch",
        runtime="agy", model="claude-sonnet-4-5",
        opener=fake_opener(wf), pane_state_dir=state_dir,
        runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr=""),
    )
    check(ans_busy["status"] == "refused" and ans_busy.get("transient") is True and "mid-turn" in ans_busy["detail"],
          f"busy hook refused (transient): {ans_busy}")

    # F1 defense-in-depth: restore refuses if primary hold has not cleared, before touching pane!
    kill_calls: list[list[str]] = []

    def tracking_runner(cmd: list[str], *a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        if "kill-session" in cmd:
            kill_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    ans_still_held = provider_fallback_switch.switch_role(
        cfg, config_path=tmp / "syrd.json", role_name="main", action="restore",
        opener=fake_opener(wf, primary_hold_cleared=False), pane_state_dir=state_dir,
        runner=tracking_runner,
    )
    check(ans_still_held["status"] == "refused" and ans_still_held.get("transient") is True
          and "not cleared" in ans_still_held["detail"] and not kill_calls,
          f"restore refused while primary hold still active: {ans_still_held} kills={kill_calls}")

    # F2a: Preflight failure refuses BEFORE killing the pane!
    from scripts import role_restart

    (state_dir / "syrd-main_0.0.json").write_text(
        json.dumps({"target": "syrd-main:0.0", "state": "idle", "source": "gemini.Stop", "updated_at": time.time()}),
        encoding="utf-8",
    )
    orig_preflight = role_restart.launch_preflight
    orig_await = role_restart._await_registration
    orig_reconnect = role_restart.reconnect_slots
    try:
        role_restart.launch_preflight = lambda *a, **kw: ["claude CLI not found on PATH"]
        ans_pre = provider_fallback_switch.switch_role(
            cfg, config_path=tmp / "syrd.json", role_name="main", action="switch",
            runtime="claude", model="claude-opus-5-5",
            opener=fake_opener(wf), pane_state_dir=state_dir, runner=tracking_runner,
            ensure=lambda *a, **kw: 1, sleep=lambda _: None,
        )
        check(ans_pre["status"] == "refused" and ans_pre.get("transient") is False
              and "claude CLI not found" in ans_pre["detail"] and not kill_calls,
              f"preflight failure must refuse without killing pane: {ans_pre} kills={kill_calls}")

        # F2c (helper): Live detached non-daemon child work under an idle pane (with no lease) refuses before kill!
        fake_proc = tmp / "fake-proc-helper"

        def _write_proc_entry(proc_dir: Path, pid: int, ppid: int, pgrp: int, sid: int, start_ticks: int, cmdline: str) -> None:
            pdir = proc_dir / str(pid)
            pdir.mkdir(parents=True, exist_ok=True)
            # /proc/<pid>/stat: pid (comm) state ppid pgrp session tty_nr tpgid flags minflt cminflt majflt cmajflt utime stime cutime cstime priority nice num_threads itrealvalue starttime
            comm = cmdline.split("\0", 1)[0] or "proc"
            fields = [str(ppid), str(pgrp), str(sid), "0", "-1", "0", "0", "0", "0", "0", "1", "0", "0", "0", "20", "0", "1", "0", str(start_ticks)]
            (pdir / "stat").write_text(f"{pid} ({comm}) S {' '.join(fields)}\n", encoding="utf-8")
            (pdir / "cmdline").write_bytes(cmdline.encode("utf-8"))

        _write_proc_entry(fake_proc, 5000, 1, 5000, 5000, 100, "agy\0")
        _write_proc_entry(fake_proc, 5001, 5000, 5001, 5001, 120, "python3\0build.py\0")

        def pane_runner(cmd: list[str], *a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
            if "kill-session" in cmd:
                kill_calls.append(list(cmd))
            if "display-message" in cmd and "#{pane_pid}" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="5000\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        role_restart.launch_preflight = lambda *a, **kw: []
        ans_detached = provider_fallback_switch.switch_role(
            cfg, config_path=tmp / "syrd.json", role_name="main", action="switch",
            runtime="claude", model="claude-opus-5-5",
            opener=fake_opener(wf, pid=5000, start=100), pane_state_dir=state_dir,
            proc_root=fake_proc,
            process_table_reader=lambda: [
                (5000, 1, 1, 5000, 100.0),
                (5001, 5000, 1, 5001, 120.0),
            ],
            runner=pane_runner, ensure=lambda *a, **kw: 1, sleep=lambda _: None,
            clock=iter([0.0, 30.0, 60.0, 90.0]).__next__,
        )
        check(ans_detached["status"] == "refused" and ans_detached.get("transient") is True
              and "detached child work" in ans_detached["detail"] and not kill_calls,
              f"helper must refuse on live detached non-daemon child work: {ans_detached} kills={kill_calls}")

        # SYRD-1027: post-kill failure returns status=failed with pane_killed=True
        ans_post_kill_fail = provider_fallback_switch.switch_role(
            cfg, config_path=tmp / "syrd.json", role_name="main", action="switch", runtime="claude", model="claude-opus-5-5",
            opener=fake_opener(wf, pid=5000, start=100), pane_state_dir=state_dir, proc_root=fake_proc,
            process_table_reader=lambda: [(5000, 1, 1, 5000, 100.0)], runner=pane_runner, ensure=lambda *a, **kw: 2,
            sleep=lambda _: None, clock=iter([0.0, 30.0, 60.0]).__next__)
        check(ans_post_kill_fail["status"] == "failed" and ans_post_kill_fail.get("pane_killed") is True
              and "exited 2" in ans_post_kill_fail["detail"] and len(kill_calls) == 2
              # SYRD-1126: this tmux says the session is alive whatever is killed, so the replacement is ended and still there
              and ans_post_kill_fail.get("replacement") == "running",
              f"post-kill ensure failure: {ans_post_kill_fail} kills={kill_calls}")
        role_restart._await_registration = lambda *a, **kw: None
        ans_no_reg = provider_fallback_switch.switch_role(
            cfg, config_path=tmp / "syrd.json", role_name="main", action="switch", runtime="claude", model="claude-opus-5-5",
            opener=fake_opener(wf, pid=5000, start=100), pane_state_dir=state_dir, proc_root=fake_proc,
            process_table_reader=lambda: [(5000, 1, 1, 5000, 100.0)], runner=pane_runner, ensure=lambda *a, **kw: 0,
            sleep=lambda _: None, clock=iter([0.0, 30.0, 60.0]).__next__)
        check(ans_no_reg["status"] == "failed" and ans_no_reg.get("pane_killed") is True
              and "did not register" in ans_no_reg["detail"], f"post-kill registration timeout failure: {ans_no_reg}")

        # Happy-path switch & restore through switch_role() with mocked tmux, preflight, ensure, and registration
        ensured_roles: list[Any] = []
        reconnected: list[str] = []
        role_restart._await_registration = lambda *a, **kw: {"role": "main", "process_pid": 4444, "process_start_time": 999}
        role_restart.reconnect_slots = lambda *a, **kw: reconnected.append(kw.get("role_name", ""))

        def fake_ensure(target_role: Any, **kw: Any) -> int:
            ensured_roles.append(target_role)
            return 0

        ans_ok = provider_fallback_switch.switch_role(
            cfg, config_path=tmp / "syrd.json", role_name="main", action="switch",
            runtime="claude", model="claude-opus-5-5",
            opener=fake_opener(wf), pane_state_dir=state_dir, ensure=fake_ensure,
            runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr=""),
        )
        check(ans_ok["status"] == "switched" and ans_ok["runtime"] == "claude"
              and ans_ok["model"] == "claude-opus-5-5" and ans_ok["new_pid"] == 4444,
              f"helper happy-path switch: {ans_ok}")
        check(len(ensured_roles) == 1 and ensured_roles[0].cli == ["claude"]
              and ensured_roles[0].model == "claude-opus-5-5" and ensured_roles[0].effort == "high"
              and ensured_roles[0].fresh_session_per_ticket is True,
              f"ensured fallback role config: {ensured_roles[0]}")
        check(reconnected == ["main"], f"reconnected slots: {reconnected}")

        ans_rest = provider_fallback_switch.switch_role(
            cfg, config_path=tmp / "syrd.json", role_name="main", action="restore",
            opener=fake_opener(wf), pane_state_dir=state_dir, ensure=fake_ensure,
            runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr=""),
        )
        check(ans_rest["status"] == "restored" and ans_rest["runtime"] == "agy"
              and ans_rest["model"] == "gemini-4-neon-high",
              f"helper happy-path restore: {ans_rest}")
        check(ensured_roles[1].cli == ["agy"] and ensured_roles[1].model == "gemini-4-neon-high"
              and ensured_roles[1].fresh_session_per_ticket is True,
              f"ensured primary role config: {ensured_roles[1]}")
    finally:
        role_restart.launch_preflight = orig_preflight
        role_restart._await_registration = orig_await
        role_restart.reconnect_slots = orig_reconnect


def test_end_to_end_board_and_listener(cluster: Any, tmp: Path) -> None:
    wf = _workflow_with_fallbacks()
    admin = build_board(fixture, cluster, ROOT, "board")
    service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
    listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
    with psycopg.connect(admin, autocommit=True) as admin_conn:
        test_unit_helpers_and_validation(admin_conn)
    app = fixture.TicketBoardApp(
        cluster.root / "frames", cluster.root / "assets",
        project="pgu", ticket_prefix="PGU", database_url=service_url,
    )
    server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
    fixture.TEST_WRITE_TOKEN = server.write_token
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    app.apply_workflow(wf, expected_revision=0, dry_run=False, caller_role="director")
    try:
        # Mock runtime_process_live so our synthetic PIDs stay "live"
        live_pids: set[tuple[int, int]] = set()
        orig_live = app.runtime_process_live
        app.runtime_process_live = staticmethod(lambda pid, start: (int(pid), int(start)) in live_pids)

        # Register director (claude), audit (claude), and main (agy, primary)
        def reg(role: str, runtime: str, target: str, pid: int, start: int, expected_gen: int) -> dict[str, Any]:
            live_pids.add((pid, start))
            return app.register_runtime_assignment(
                role=role, runtime=runtime, target=target,
                worktree=str(tmp), session_dir=str(tmp / "sess"),
                process_pid=pid, process_start_time=start, process_uid=os.getuid(),
                expected_generation=expected_gen,
            )

        reg("director", "claude", "pgu-director:0.0", 2001, 100, 0)
        reg("audit", "claude", "pgu-audit:0.0", 2002, 100, 0)
        r_main = reg("main", "agy", "pgu-main:0.0", 2003, 100, 0)
        check(r_main["generation"] == 1 and r_main["runtime"] == "agy", f"initial main reg: {r_main}")

        # Seed listener_health models via ticket_board_listener role!
        with psycopg.connect(listener_url, autocommit=True) as lconn:
            lconn.execute(
                "SELECT ticket_board.note_listener_health(%s, clock_timestamp(), clock_timestamp(), 'test', %s::jsonb)",
                (os.getpid(), json.dumps({
                    "director": {"pane_up": True, "process_live": True, "model": "claude-opus-5-5"},
                    "audit": {"pane_up": True, "process_live": True, "model": "claude-opus-5-5"},
                    "main": {"pane_up": True, "process_live": True, "model": "gemini-4-neon-high"},
                })),
            )

        # Create ticket T-1 and move to in_progress assigned to main via real HTTP API
        created = fixture.post_json(
            base_url, "/api/tickets/actions/create_ticket",
            {"title": "Test fallback ticket", "body": "Verify SYRD-1025", "assignee": "director", "needs_audit": True},
            caller="director", expect=201,
        )
        tid = created["ticket"]["id"] if "ticket" in created else created["id"]
        fixture.post_json(
            base_url, f"/api/tickets/{tid}/actions/route",
            {"assignee": "main"}, caller="director",
        )

        # Set up PaneHookStateStore + PaneActivityGate + TicketBoardNotifyListener
        state_dir = tmp / "listener-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store = nl.PaneHookStateStore(state_dir)

        def write_hook(target: str, state: str, source: str) -> None:
            safe = target.replace(":", "_")
            (state_dir / f"{safe}.json").write_text(
                json.dumps({"target": target, "state": state, "source": source, "updated_at": time.time()}),
                encoding="utf-8",
            )

        write_hook("pgu-main:0.0", "busy", "gemini.PreInvocation")
        write_hook("pgu-audit:0.0", "idle", "claude.Stop")
        write_hook("pgu-director:0.0", "idle", "claude.Stop")

        gate = gate_mod.PaneActivityGate(
            state_store=store,
            process_table_reader=lambda: [],
        )
        listener = nl.TicketBoardNotifyListener(
            conninfo=listener_url,
            sender=lambda _t, _m: None,
            activity_gate=gate.is_working,
            target_exists=lambda _t: True,
        )
        orig_sess_live = nl.session_is_live
        nl.session_is_live = lambda ident: (ident.pid, ident.start_time) in live_pids
        try:
            switched_calls: list[dict[str, Any]] = []
            next_pid = [3000]
            current_gen = [1]

            def fake_switcher(meta: dict[str, Any]) -> dict[str, Any]:
                switched_calls.append(meta)
                next_pid[0] += 1
                pid = next_pid[0]
                if meta["action"] == "switch":
                    r = reg("main", meta["fallback_runtime"], "pgu-main:0.0", pid, 200, current_gen[0])
                    current_gen[0] = r["generation"]
                    return {"status": "switched", "role": "main", "runtime": meta["fallback_runtime"], "model": meta["fallback_model"], "new_pid": pid}
                r = reg("main", "agy", "pgu-main:0.0", pid, 300, current_gen[0])
                current_gen[0] = r["generation"]
                return {"status": "restored", "role": "main", "runtime": "agy", "model": "gemini-4-neon-high", "new_pid": pid}

            listener.fallback_switcher = fake_switcher

            with psycopg.connect(listener_url, autocommit=True) as conn, psycopg.connect(admin, autocommit=True) as aconn:
                listener.refresh_workflow(conn)
                # main is working on its ticket: only that moves with it (SYRD-1167).
                conn.execute("SELECT ticket_board.record_role_session_clear(%s, 'main')", (tid,))
                # Note an agy Gemini quota hold for main (44h reset)
                now_utc = datetime.now(timezone.utc)
                reset_utc = now_utc + timedelta(hours=44)
                hold_res = _dec_json(conn.execute(
                    "SELECT ticket_board.note_provider_quota(%s, %s::jsonb)",
                    ("main", json.dumps({
                        "runtime": "agy", "generation": 1, "pid": 2003, "start_time": 100,
                        "session": "s-gemini-1", "target": "pgu-main:0.0", "source": "agy.screen",
                        "observed_at": now_utc.isoformat(), "turn": "turn:1",
                        "message": "Individual quota reached. Resets in 44h.", "limit": "gemini",
                        "reset_at": reset_utc.isoformat(), "grace_seconds": 120, "recheck_seconds": 1800,
                    })),
                ).fetchone()[0])
                check(hold_res.get("began") is True, f"gemini quota hold began: {hold_res}")

                # 1. While main is BUSY (mid-turn), provider_fallback.run MUST NOT switch!
                acts_busy = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_busy == 0 and not switched_calls, f"must not switch mid-turn: acts={acts_busy} calls={switched_calls}")

                # 1b (F2c listener): Even when IDLE with no lease, a live detached non-daemon child blocks switching!
                write_hook("pgu-main:0.0", "idle", "gemini.Stop")
                fake_listener_proc = tmp / "fake-proc-listener"
                for pid, ppid, sid, st, cmdline in (
                    (2003, 1, 2003, 100, "agy\0"),
                    (9001, 2003, 9001, 150, "pytest\0-q\0"),
                ):
                    pdir = fake_listener_proc / str(pid)
                    pdir.mkdir(parents=True, exist_ok=True)
                    comm = cmdline.split("\0", 1)[0]
                    fields = [str(ppid), str(sid), str(sid), "0", "-1", "0", "0", "0", "0", "0", "1", "0", "0", "0", "20", "0", "1", "0", str(st)]
                    (pdir / "stat").write_text(f"{pid} ({comm}) S {' '.join(fields)}\n", encoding="utf-8")
                    (pdir / "cmdline").write_bytes(cmdline.encode("utf-8"))
                orig_proc_root, orig_reader = gate.proc_root, gate.process_table_reader
                gate.proc_root = fake_listener_proc
                gate.process_table_reader = lambda: [(2003, 1, 1, 2003, 100.0), (9001, 2003, 1, 9001, 150.0)]
                try:
                    acts_child = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                    check(acts_child == 0 and not switched_calls,
                          f"listener must not switch while live detached child work runs: acts={acts_child}")
                finally:
                    gate.proc_root, gate.process_table_reader = orig_proc_root, orig_reader

                # 1c (F2b): Without TICKET_BOARD_PROCESS_AUTHORITY=1 (and no injected switcher), never spawns helper!
                spawn_calls: list[Any] = []
                listener.fallback_switcher = None
                listener.project = "pgu"
                try:
                    acts_no_auth = provider_fallback.run(
                        listener, conn,
                        environ={"TICKET_BOARD_PROCESS_AUTHORITY": "0", "TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"},
                        spawn=lambda *a, **kw: spawn_calls.append(a),
                    )
                    check(acts_no_auth == 0 and not spawn_calls,
                          f"without process authority must not spawn helper: acts={acts_no_auth} spawns={spawn_calls}")
                finally:
                    listener.fallback_switcher = fake_switcher

                # 2. Once main is IDLE with no child work, provider_fallback.run switches to fallback 1 (agy / claude-sonnet-4-5)!
                acts_fb1 = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_fb1 == 1 and len(switched_calls) == 1, f"switched to fallback 1: {switched_calls}")
                check(switched_calls[0]["fallback_index"] == 1
                      and switched_calls[0]["fallback_runtime"] == "agy"
                      and switched_calls[0]["fallback_model"] == "claude-sonnet-4-5",
                      f"chose fallback 1 (agy claude allowance): {switched_calls[0]}")

                # Verify Director got ONE fallback switch notification and ONE cross-model review flag notification!
                dir_notices = [
                    (_dec(r[0]), _dec(r[1]), _dec_json(r[2]) or {}, _dec(r[3]))
                    for r in aconn.execute(
                        "SELECT kind, message, payload, dedupe_key FROM ticket_board.ticket_notification_queue "
                        "WHERE target_role = 'director' ORDER BY id"
                    ).fetchall()
                ]
                fb_notices = [n for n in dir_notices if (n[2] or {}).get("kind") == "provider_fallback_switch"]
                cm_notices = [n for n in dir_notices if (n[2] or {}).get("kind") == "cross_model_fallback"]
                check(len(fb_notices) == 1, f"expected 1 Director fallback switch notice, got {len(fb_notices)}")
                check("main switched from agy" in fb_notices[0][1] and "fallback 1 (agy / claude-sonnet-4-5)" in fb_notices[0][1]
                      and "UTC" in fb_notices[0][1], f"Director switch notice wording: {fb_notices[0][1]}")
                check(len(cm_notices) == 1, f"expected 1 Director cross-model notice, got {len(cm_notices)}")
                check("Cross-model review flag" in cm_notices[0][1] and "audit" in cm_notices[0][1]
                      and "claude" in cm_notices[0][1], f"cross-model notice wording: {cm_notices[0][1]}")

                # Verify main is NO LONGER held by provider_quota_hold (deliveries go to fallback!)
                still_held = conn.execute("SELECT ticket_board.role_provider_hold_until('main', clock_timestamp())").fetchone()[0]
                check(still_held is None, f"main should not be held after switching to fallback: {still_held}")

                # Verify primary (agy, gemini) IS STILL remembered as held!
                prim_hold = _dec_json(conn.execute(
                    "SELECT ticket_board.provider_target_hold_until('agy', 'gemini', clock_timestamp())"
                ).fetchone()[0])
                check(prim_hold.get("held") is True, f"primary (agy, gemini) still held: {prim_hold}")
                fb1_hold = _dec_json(conn.execute(
                    "SELECT ticket_board.provider_target_hold_until('agy', 'claude', clock_timestamp())"
                ).fetchone()[0])
                check(fb1_hold.get("held") is False, f"fallback 1 (agy, claude) is NOT held: {fb1_hold}")

                # Verify in-flight continuation handoff notice queued for main (or existing notice woken!)
                main_notices = aconn.execute(
                    "SELECT kind, message, next_attempt_at FROM ticket_board.ticket_notification_queue "
                    "WHERE target_role = 'main' AND ticket_id = %s AND dead_lettered_at IS NULL",
                    (tid,),
                ).fetchall()
                check(len(main_notices) >= 1, f"expected active notice for main on {tid}")

                # Verify /api/provider-fallbacks, /api/provider-holds, and /api/tickets/<tid>
                fb_status = _get_json(f"{base_url}/api/provider-fallbacks")
                main_row = next(r for r in fb_status["roles"] if r["role"] == "main")
                check(main_row["mode"] == "fallback" and main_row["fallback_index"] == 1
                      and main_row["active_runtime"] == "agy" and main_row["active_model"] == "claude-sonnet-4-5"
                      and main_row["primary_hold_cleared"] is False,
                      f"/api/provider-fallbacks main row: {main_row}")
                holds_api = _get_json(f"{base_url}/api/provider-holds")
                check(len(holds_api.get("fallbacks") or []) == 1, f"/api/provider-holds fallbacks: {holds_api}")
                described = provider_hold_ops.describe(holds_api)
                check("main on fallback 1: agy / claude-sonnet-4-5" in described, f"describe holds: {described}")

                # Verify switchyard status helper output (text + JSON)
                fake_cfg = SimpleNamespace(project="syrd", board_url=base_url)
                status_lines = provider_fallback_status.status_lines([fake_cfg])
                status_text = "\n".join(status_lines)
                check("ROLE PROVIDERS" in status_text and "fallback 1" in status_text
                      and "agy / claude-sonnet-4-5" in status_text and "audit" in status_text and "primary" in status_text,
                      f"switchyard status ROLE PROVIDERS:\n{status_text}")
                status_j = provider_fallback_status.status_json([fake_cfg])
                check("syrd" in status_j and status_j["syrd"]["active"][0]["fallback_index"] == 1, f"status json: {status_j}")

                # Verify commit provenance trigger captures fallback model when commit_hash is written!
                fake_sha = "a" * 40
                with aconn.transaction():
                    aconn.execute("SELECT set_config('ticket_board.caller_role', 'main', true)")
                    aconn.execute("UPDATE ticket_board.tickets SET commit_hash = %s WHERE id = %s", (fake_sha, tid))
                ticket_api = _get_json(f"{base_url}/api/tickets/{tid}")
                prov = ticket_api.get("provider_record") or {}
                check(prov.get("cross_model_fallback") is True, f"ticket cross_model_fallback flag: {prov}")
                cp = prov.get("commit_provenance") or {}
                check(cp.get("commit_hash") == fake_sha and cp.get("role") == "main"
                      and cp.get("runtime") == "agy" and cp.get("model") == "claude-sonnet-4-5"
                      and cp.get("provider_mode") == "fallback" and cp.get("fallback_index") == 1,
                      f"commit provenance: {cp}")
                check(len(prov.get("sessions") or []) >= 1, f"session record populated: {prov}")

                # 3. Chained fallback: fallback 1 (agy / claude) ALSO hits quota -> switches to fallback 2 (claude)!
                reset2 = now_utc + timedelta(hours=5)
                hold2 = _dec_json(conn.execute(
                    "SELECT ticket_board.note_provider_quota(%s, %s::jsonb)",
                    ("main", json.dumps({
                        "runtime": "agy", "generation": current_gen[0], "pid": next_pid[0], "start_time": 200,
                        "session": "s-claude-1", "target": "pgu-main:0.0", "source": "agy.screen",
                        "observed_at": (now_utc + timedelta(seconds=10)).isoformat(), "turn": "turn:2",
                        "message": "Individual quota reached. Resets in 5h.", "limit": "claude",
                        "reset_at": reset2.isoformat(), "grace_seconds": 120, "recheck_seconds": 1800,
                    })),
                ).fetchone()[0])
                check(hold2.get("began") is True, f"agy claude hold began: {hold2}")

                acts_fb2 = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_fb2 == 1 and len(switched_calls) == 2, f"chained to fallback 2: {switched_calls}")
                check(switched_calls[1]["fallback_index"] == 2
                      and switched_calls[1]["fallback_runtime"] == "claude"
                      and switched_calls[1]["fallback_model"] == "claude-opus-5-5",
                      f"chose fallback 2 (claude): {switched_calls[1]}")

                # Process authority recognizes main running on cross-runtime fallback `claude`!
                auth_row = app.runtime_assignment_for_process(next_pid[0], 200, os.getuid())
                check(auth_row is not None and auth_row["role"] == "main" and auth_row["runtime"] == "claude",
                      f"process authority admits cross-runtime fallback: {auth_row}")
                targets = app.runtime_targets()
                check("main" in targets and targets["main"]["runtime"] == "claude",
                      f"runtime_targets includes cross-runtime fallback: {targets}")
                check(listener.role_runtimes.get("main") == "claude",
                      f"listener.role_runtimes tracks live fallback runtime: {listener.role_runtimes}")

                # 4. Switch back (Ask 4): Director clears primary hold while T-1 is still in-flight on main!
                fixture.post_json(
                    base_url, "/api/tickets/actions/clear_provider_hold",
                    {"role": "main", "reason": "quota topped up"}, caller="director",
                )
                prim_after_clear = _dec_json(conn.execute(
                    "SELECT ticket_board.provider_target_hold_until('agy', 'gemini', clock_timestamp())"
                ).fetchone()[0])
                check(prim_after_clear.get("held") is False, f"primary hold cleared: {prim_after_clear}")

                # T-1 is still active and already started on main -> MUST NOT yank T-1 mid-ticket!
                acts_mid_ticket = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_mid_ticket == 0 and len(switched_calls) == 2,
                      f"must not yank in-flight ticket off fallback: acts={acts_mid_ticket}")

                # Once T-1 leaves main (deferred), main is at a fresh-session boundary!
                fixture.post_json(
                    base_url, f"/api/tickets/{tid}/actions/defer",
                    {"reason": "done testing in-flight"}, caller="director",
                )
                # Even now, if main is BUSY, never switch mid-turn!
                write_hook("pgu-main:0.0", "busy", "claude.UserPromptSubmit")
                acts_busy_ret = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_busy_ret == 0, "must not switch back while busy")

                # Once idle at fresh-session boundary, switches back to primary!
                write_hook("pgu-main:0.0", "idle", "claude.Stop")
                acts_ret = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_ret == 1 and len(switched_calls) == 3 and switched_calls[2]["action"] == "restore",
                      f"restored primary: {switched_calls}")
                fb_status_after = _get_json(f"{base_url}/api/provider-fallbacks")
                main_after = next(r for r in fb_status_after["roles"] if r["role"] == "main")
                check(main_after["mode"] == "primary" and main_after["active_runtime"] == "agy",
                      f"back on primary: {main_after}")
                check(len(fb_status_after["active"]) == 0 and len(fb_status_after["history"]) >= 2,
                      f"fallback history preserved: {fb_status_after}")

                # 5. Safety account hold on fallback blocks switching to that fallback!
                fixture.post_json(
                    base_url, "/api/tickets/actions/hold_provider_account",
                    {"runtime": "claude", "reason": "safety test"}, caller="director",
                )
                acct_held = _dec_json(conn.execute(
                    "SELECT ticket_board.provider_target_hold_until('claude', '', clock_timestamp())"
                ).fetchone()[0])
                check(acct_held.get("held") is True and acct_held.get("kind") == "account",
                      f"account hold blocks claude fallback: {acct_held}")

                # 6. Cross-model independence negative check: fallback to OpenAI family while Audit is Claude -> NO flag!
                t2_created = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "OpenAI fallback ticket", "body": "Cross-family ok", "assignee": "director", "needs_audit": True},
                    caller="director", expect=201,
                )
                t2 = t2_created["ticket"]["id"]
                cm_neg = _dec_json(conn.execute(
                    "SELECT ticket_board.check_ticket_cross_model_fallback(%s, 'main', 1, 'codex', 'gpt-5.6-sol')",
                    (t2,),
                ).fetchone()[0])
                check(cm_neg.get("flagged") is False and cm_neg.get("flags") == [],
                      f"different family (openai vs claude) must not flag: {cm_neg}")

                # 7. Fresh-session boundary switch-back on natural deadline expiry + new ticket with clear_pending!
                fixture.post_json(
                    base_url, f"/api/tickets/{t2}/actions/route",
                    {"assignee": "main"}, caller="director",
                )
                # Put main on fallback 1 (agy / claude) with a primary hold whose deadline has already expired
                hold_exp = _dec_json(conn.execute(
                    "SELECT ticket_board.note_provider_quota(%s, %s::jsonb)",
                    ("main", json.dumps({
                        "runtime": "agy", "generation": current_gen[0], "pid": next_pid[0], "start_time": 300,
                        "session": "s-gemini-exp", "target": "pgu-main:0.0", "source": "agy.screen",
                        "observed_at": (now_utc + timedelta(seconds=30)).isoformat(), "turn": "turn:3",
                        "message": "Individual quota reached. Resets in 1h.", "limit": "gemini",
                        "reset_at": (now_utc + timedelta(hours=1)).isoformat(), "grace_seconds": 10, "recheck_seconds": 60,
                    })),
                ).fetchone()[0])
                check(hold_exp.get("began") is True, f"the hold began: {hold_exp}")
                # Switch to fallback 1
                write_hook("pgu-main:0.0", "idle", "gemini.Stop")
                acts_exp_fb = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_exp_fb == 1, "switched to fallback 1")
                # Now simulate deadline expiry + a brand-new ticket t3 whose clear is still pending!
                t3_created = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Fresh session ticket", "body": "Should trigger switch-back", "assignee": "director"},
                    caller="director", expect=201,
                )
                t3 = t3_created["ticket"]["id"]
                fixture.post_json(base_url, f"/api/tickets/{t2}/actions/defer", {"reason": "park t2"}, caller="director")
                fixture.post_json(base_url, f"/api/tickets/{t3}/actions/route", {"assignee": "main"}, caller="director")
                # F1: While primary's hold is STILL standing, even at a fresh-session boundary (t3 clear_pending=True),
                # provider_fallback.run MUST NOT restore onto the held primary (no ping-pong)!
                acts_early = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_early == 0 and switched_calls[-1]["action"] == "switch",
                      f"must never restore while primary hold still stands: acts={acts_early} last={switched_calls[-1]}")
                aconn.execute(
                    "UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() - interval '5 seconds' WHERE id = %s",
                    (hold_exp["hold"],),
                )
                # t3 has clear_pending=True (never cleared on fallback yet) -> switches back to primary for fresh session!
                acts_fresh_ret = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_fresh_ret == 1 and switched_calls[-1]["action"] == "restore",
                      f"switched back to primary at fresh-ticket clear boundary: {switched_calls[-1]}")

                # 8. All fallbacks held -> 0 actions, hold stands!
                # Primary (agy, gemini) held + fallback 1 (agy, claude) held + fallback 2 (claude) account held!
                aconn.execute(
                    "UPDATE ticket_board.provider_quota_holds SET end_reason = 'fallback_switched', "
                    "deadline = clock_timestamp() + interval '2 hours' WHERE id = %s",
                    (hold2["hold"],),
                )
                hold_all = _dec_json(conn.execute(
                    "SELECT ticket_board.note_provider_quota(%s, %s::jsonb)",
                    ("main", json.dumps({
                        "runtime": "agy", "generation": current_gen[0], "pid": next_pid[0], "start_time": 300,
                        "session": "s-gemini-all", "target": "pgu-main:0.0", "source": "agy.screen",
                        "observed_at": (now_utc + timedelta(seconds=60)).isoformat(), "turn": "turn:4",
                        "message": "Individual quota reached. Resets in 2h.", "limit": "gemini",
                        "reset_at": (now_utc + timedelta(hours=2)).isoformat(), "grace_seconds": 10, "recheck_seconds": 60,
                    })),
                ).fetchone()[0])
                check(hold_all.get("began") is True, f"hold when all fallbacks held began: {hold_all}")
                calls_before = len(switched_calls)
                acts_all_held = provider_fallback.run(listener, conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})
                check(acts_all_held == 0 and len(switched_calls) == calls_before,
                      f"no switch when all fallbacks are held: acts={acts_all_held}")

                # 9. SYRD-1027: Director alerts on post-kill failure and non-transient refusal; silent on transient refusals;
                # deduped once per episode across retries; recovery commands verified against role_restart.refusals.
                from scripts import role_restart as rr_mod

                rr_cfg = SimpleNamespace(project="pgu", board_url=base_url)
                rr_role = SimpleNamespace(role="main")

                def _failure_notices() -> list[tuple[str, dict[str, Any], str]]:
                    rows = aconn.execute(
                        "SELECT message, payload, dedupe_key FROM ticket_board.ticket_notification_queue "
                        "WHERE target_role = 'director' AND payload->>'kind' = 'provider_fallback_failure' ORDER BY id"
                    ).fetchall()
                    return [(_dec(r[0]), _dec_json(r[1]) or {}, _dec(r[2])) for r in rows]

                aconn.execute(
                    "UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() - interval '5 seconds' WHERE id = %s",
                    (hold2["hold"],),
                )
                write_hook("pgu-main:0.0", "idle", "gemini.Stop")
                env_zero = {"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"}

                # 9a. Transient "not yet" refusals stay silent (both explicit transient=True and detail-matched).
                for ans in (
                    {"status": "refused", "transient": True, "detail": "pane hook state is busy; never switching mid-turn"},
                    {"status": "refused", "detail": "open execution lease(s): 7"},
                    {"status": "refused", "detail": "detached child work running under pane"},
                    {"status": "refused", "detail": "primary provider hold has not cleared"},
                    {"status": "refused", "detail": "another restart of main is in flight; nothing was changed"},
                ):
                    listener.fallback_switcher = lambda _m, _ans=ans: dict(_ans)
                    check(provider_fallback.run(listener, conn, environ=env_zero) == 0, f"transient refusal: {ans}")
                check(len(_failure_notices()) == 0, f"transient refusals must send 0 alerts, got {_failure_notices()}")

                # 9b. Actionable pre-kill refusal alerts once, and retry pass sends 0 repeats.
                listener.fallback_switcher = lambda _m: {"status": "refused", "transient": False, "detail": "agy CLI not found on PATH"}
                provider_fallback.run(listener, conn, environ=env_zero)
                provider_fallback.run(listener, conn, environ=env_zero)
                ref_notices = _failure_notices()
                check(len(ref_notices) == 1, f"expected 1 alert on actionable refusal + retry, got {ref_notices}")
                ref_msg = ref_notices[0][0]
                check("main" in ref_msg and "switch" in ref_msg and "agy / gemini-4-neon-high" in ref_msg
                      and "agy / claude-sonnet-4-5" in ref_msg and "agy CLI not found on PATH" in ref_msg
                      and "left untouched" in ref_msg and "restart-role" not in ref_msg, f"refusal wording: {ref_msg}")

                # 9c. Post-kill switch failure names clear-provider-hold prerequisite + restart-role (--while-holding) + primary;
                # pin against role_restart.refusals (refuses before clear, admits after clear + --while-holding) and trace dedupe.
                listener.fallback_switcher = lambda _m: {"status": "failed", "pane_killed": True, "detail": "replacement start exited 1"}
                provider_fallback.run(listener, conn, environ=env_zero)
                fail_notices = _failure_notices()
                check(len(fail_notices) == 2, f"expected 1 new alert for post-kill switch failure, got {fail_notices}")
                fail_msg, _fail_payload, fail_dedupe = fail_notices[-1]
                check("main" in fail_msg and "switch" in fail_msg and "agy / gemini-4-neon-high" in fail_msg
                      and "agy / claude-sonnet-4-5" in fail_msg and "replacement start exited 1" in fail_msg
                      and "ticket-board-write clear-provider-hold main --reason-file PATH" in fail_msg
                      and '--reason "' not in fail_msg
                      and f"switchyard restart-role pgu main --while-holding {t3}" in fail_msg
                      and "primary" in fail_msg.lower() and "not the fallback" in fail_msg, f"switch failure wording: {fail_msg}")
                facts_held = rr_mod.board_facts(rr_cfg, "main")
                refs_before = rr_mod.refusals(rr_role, facts_held, pane=None, busy=False, while_holding=(t3,))
                check(any("held for quota" in r for r in refs_before), f"restart-role must refuse while hold stands: {refs_before}")
                # SYRD-1155: the role is recorded as having no session. Nothing switches it again meanwhile, and the
                # notice says the board starts it.
                def _restarted() -> None:  # by the board or a person: its loss is over
                    from scripts.ticket_board import role_session_loss

                    row = role_session_loss.open_losses(listener, conn)["main"]
                    asked: list[Any] = []
                    was, listener.fallback_switcher = listener.fallback_switcher, asked.append
                    check(provider_fallback.run(listener, conn, environ=env_zero) == 0 and not asked, "a lost role is not switched")
                    listener.fallback_switcher = was
                    conn.execute("SELECT ticket_board.end_role_session_loss(%s, 'running')", (row["id"],))

                check("starts main again by itself" in fail_msg, f"says what happens next: {fail_msg}")
                _restarted()
                provider_fallback.run(listener, conn, environ=env_zero)
                check(len(_failure_notices()) == 2, "retry while queued must not repeat alert")
                _restarted()
                aconn.execute("DELETE FROM ticket_board.ticket_notification_queue WHERE dedupe_key = %s", (fail_dedupe,))
                provider_fallback.run(listener, conn, environ=env_zero)
                check(len(_failure_notices()) == 1, "retry after delivery must stay deduped via notification_trace")
                _restarted()
                # Follow the alert's prerequisite (clear-provider-hold) -> role_restart.refusals now returns []!
                fixture.post_json(base_url, "/api/tickets/actions/clear_provider_hold",
                                  {"role": "main", "reason": "operator recovery"}, caller="director")
                refs_after = rr_mod.refusals(rr_role, rr_mod.board_facts(rr_cfg, "main"), pane=None, busy=False, while_holding=(t3,))
                check(refs_after == [], f"restart-role must succeed after clear-provider-hold + --while-holding: {refs_after}")

                # 9d. Post-kill restore failure alerts once (restart-role works directly with [] refusals), and a second
                # fallback episode's restore failure produces a distinct alert (pinning fallback_id in episode key).
                def _run_failed_restore(turn_tag: str, obs_offset_s: int) -> None:
                    h = _dec_json(conn.execute(
                        "SELECT ticket_board.note_provider_quota(%s, %s::jsonb)",
                        ("main", json.dumps({
                            "runtime": "agy", "generation": current_gen[0], "pid": next_pid[0], "start_time": 300,
                            "session": f"s-{turn_tag}", "target": "pgu-main:0.0", "source": "agy.screen",
                            "observed_at": (now_utc + timedelta(seconds=obs_offset_s)).isoformat(), "turn": turn_tag,
                            "message": "Individual quota reached. Resets in 2h.", "limit": "gemini",
                            "reset_at": (now_utc + timedelta(hours=2)).isoformat(), "grace_seconds": 10, "recheck_seconds": 60,
                        })),
                    ).fetchone()[0])
                    listener.fallback_switcher = fake_switcher
                    check(provider_fallback.run(listener, conn, environ=env_zero) == 1, f"switch before failed restore ({turn_tag})")
                    aconn.execute("UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() - interval '5 seconds' WHERE id = %s", (h["hold"],))
                    listener.fallback_switcher = lambda _m: {"status": "failed", "pane_killed": True, "detail": "replacement pane did not register"}
                    provider_fallback.run(listener, conn, environ=env_zero)
                    _restarted()
                    provider_fallback.run(listener, conn, environ=env_zero)
                    _restarted()

                fixture.post_json(base_url, f"/api/tickets/{t3}/actions/defer", {"reason": "park t3 for restore test"}, caller="director")
                _run_failed_restore("turn:5", 90)
                rest_notices = _failure_notices()
                check(len(rest_notices) == 2, f"expected 1 alert on failed restore + retry, got {rest_notices}")
                rest_msg = rest_notices[-1][0]
                check("main" in rest_msg and "restore" in rest_msg and "agy / claude-sonnet-4-5" in rest_msg
                      and "agy / gemini-4-neon-high" in rest_msg and "replacement pane did not register" in rest_msg
                      and "switchyard restart-role pgu main" in rest_msg and "clear-provider-hold" not in rest_msg
                      and "primary" in rest_msg.lower(), f"restore failure wording: {rest_msg}")
                refs_restore = rr_mod.refusals(rr_role, rr_mod.board_facts(rr_cfg, "main"), pane=None, busy=False, while_holding=())
                check(refs_restore == [], f"restart-role must work directly after failed restore: {refs_restore}")
                # Complete restore #1, then trigger fallback #2 + failed restore #2 -> must NOT be swallowed by #1's trace!
                listener.fallback_switcher = fake_switcher
                check(provider_fallback.run(listener, conn, environ=env_zero) == 1, "complete restore #1")
                _run_failed_restore("turn:6", 120)
                check(len(_failure_notices()) == 3, f"second fallback episode restore failure must alert: {_failure_notices()}")

                # 9e. Child helper crash (pane_killed unknown) uses honest "may have been stopped" wording, and spawn failure
                # raising RuntimeError is caught and alerts once with "left untouched".
                out_f, err_f = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
                err_f.write("Traceback: helper crashed\n")
                listener._provider_fallback_child = SimpleNamespace(
                    poll=lambda: 1, wait=lambda: 1, returncode=1, outputs=(out_f, err_f),
                    meta={"action": "switch", "role": "main", "hold_id": 999, "fallback_index": 2,
                          "primary_runtime": "agy", "primary_model": "gemini-4-neon-high",
                          "from_runtime": "agy", "from_model": "gemini-4-neon-high",
                          "fallback_runtime": "claude", "fallback_model": "claude-opus-5-5"},
                )
                provider_fallback.run(listener, conn, environ=env_zero)
                crash_notices = _failure_notices()
                check(len(crash_notices) == 4 and "Traceback: helper crashed" in crash_notices[-1][0]
                      and "may have been stopped" in crash_notices[-1][0]
                      and "The old pane was stopped" not in crash_notices[-1][0], f"reaped crash alert: {crash_notices}")

                _restarted()
                listener.fallback_switcher = None
                try:
                    acts_spawn_err = provider_fallback.run(
                        listener, conn,
                        environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1", "TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"},
                        spawn=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("exec failed")),
                    )
                    check(acts_spawn_err == 0, f"spawn failure must return 0 actions: {acts_spawn_err}")
                finally:
                    listener.fallback_switcher = fake_switcher
                spawn_notices = _failure_notices()
                check(len(spawn_notices) == 5 and "could not start fallback helper: exec failed" in spawn_notices[-1][0]
                      and "left untouched" in spawn_notices[-1][0], f"spawn failure alert: {spawn_notices}")

                # 9f. RBAC: ticket_board_service cannot execute note_provider_fallback_failure.
                svc_denied = False
                with psycopg.connect(service_url, autocommit=True) as sconn:
                    try:
                        sconn.execute("SELECT ticket_board.note_provider_fallback_failure('main', 'ep', 'msg')")
                    except psycopg.Error:
                        svc_denied = True
                check(svc_denied, "ticket_board_service must not call note_provider_fallback_failure")
        finally:
            nl.session_is_live = orig_sess_live
            app.runtime_process_live = orig_live
    finally:
        server.shutdown()
        server.server_close()


def test_board_ui_rendering_and_js_syntax() -> None:
    html = frontend.render_html(project="syrd", project_name="SYRD", ticket_prefix="SYRD")
    for needle in (
        'id="roleProvidersStrip"',
        "refreshProviderFallbacks",
        "crossModelAlerts",
        "providerRecordLines",
        "Same-family fallback",
        "Commit provenance:",
        "/api/provider-fallbacks",
    ):
        check(needle in html, f"Board UI HTML missing {needle!r}")
    # SYRD-1177: a role on a fallback is a chip in the Role providers strip, never an alert box.
    for gone in ("providerFallbackBanner", "Provider fallback active", "provider fallbacks active"):
        check(gone not in html, f"Board UI still has the fallback box: {gone!r}")
    match = re.search(r"<script>\n(.*?)\n  </script>", html, re.DOTALL)
    check(match is not None, "Board UI script block found")
    if match is not None and subprocess.run(["which", "node"], capture_output=True).returncode == 0:
        proc = subprocess.run(
            ["node", "--check"], input=match.group(1), text=True, capture_output=True,
        )
        check(proc.returncode == 0, f"Board UI JS syntax error: {proc.stderr}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1025-") as raw_tmp:
        tmp = Path(raw_tmp)
        test_helper_override_and_refusals(tmp)
        test_board_ui_rendering_and_js_syntax()
        with temporary_cluster(prefix="syrd1025-", shutdown="immediate") as cluster:
            test_end_to_end_board_and_listener(cluster, tmp / "e2e")
    print(f"OK: SYRD-1025 provider fallback suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
