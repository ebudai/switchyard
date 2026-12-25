#!/usr/bin/env python3
"""SYRD-1024: detect and recover a Claude Code role session moved to the background,
prevent Agent View at pane launch, and refuse interrupting runtime daemon leases.

Tests every part of SYRD-1024 against a real temporary PostgreSQL board (built
from schema.sql + rbac.sql, AND upgraded via pgu1082_syrd1024_claude_daemon_lease_guard.sql),
real PaneActivityGate, real execution_lease_pass, real claude_background_session,
real claude_session_recover, real role_command, and real role_restart:

1. Launch prevention: `role_command.cli_command_for_role` sets
   `CLAUDE_CODE_DISABLE_AGENT_VIEW=1` on Claude roles only (not Codex/agy).
2. Daemon recognition: both raw `/proc/<pid>/cmdline` (`is_daemon_argv`) and
   `execution_lease.sanitize_command` output (`is_daemon_command` in Python and
   `ticket_board.is_runtime_daemon_command` in SQL) match `claude daemon run`,
   `claude daemon run --origin transient --spawned-by {...}`, service daemon,
   and node/bun wrappers -- and reject `claude daemon status/logs/stop`, normal
   `claude -p`, and ordinary ticket commands.
3. Screen detection: `screen_shows_backgrounded` recognises real Claude Code
   2.1.346 Agent View / background-session screens (including curly apostrophes
   and stranded `Session can't start`) while rejecting normal prompts and model
   prose quoting those phrases.
4. Activity gate: an idle Claude pane (both after `claude.Stop` AND before any
   turn on `team_launcher.seed`) with a live detached `claude daemon run` child
   OR a backgrounded screen returns `claude_session_backgrounded` (never
   `hook_idle`, never `pane_child_work` / `prior_turn_child_work`, never a
   `background_hold` or `composer_hold`); non-daemon detached children still
   return `pane_child_work`; zombies and non-Claude panes do not trigger it.
5. Execution leases & SQL interrupt guard:
   - `execution_lease_pass.run` never opens a lease on `claude daemon run`,
     still leases normal long commands, and cleanly ends legacy pre-upgrade
     daemon leases without sending expired alerts;
   - `ticket_board.request_execution_lease_interrupt` REFUSES any lease whose
     command (raw or sanitized) is a Claude runtime daemon while still allowing
     interrupts of ordinary leases;
   - `execution_lease_pass.carry_out_interrupts` defense-in-depth refuses to
     send any signal if a daemon interrupt is already queued in the database
     (both by command string AND by live `/proc` argv inspection).
6. Recovery & Director alerting:
   - `claude_background_session.run` spawns `claude_session_recover.py` when
     `TICKET_BOARD_PROCESS_AUTHORITY=1`, respects backoff and one-in-flight,
     and alerts Director once via `note_backgrounded_role_session` (deduped);
   - waits and alerts Director once when non-daemon child work is also running
     or when `TICKET_BOARD_PROCESS_AUTHORITY != 1`; never touches Director;
   - `claude_session_recover.recover_role` verifies registration, daemon/screen
     state, non-daemon leases/children, and holds; kills the tmux pane, sends
     `SIGTERM` ONLY to verified `(pid, start_ticks)` daemon groups, starts the
     replacement pane, awaits registration, and reconnects display slots;
   - manual `role_restart.refusals` & `_role_is_busy` do not let a legacy
     daemon lease or `claude_session_backgrounded` trace block `restart-role`.
"""

from __future__ import annotations

import json
import io
import os
import signal
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import psycopg
from psycopg.rows import dict_row

from assigned_implementation_queue_test import build_board
from temporary_cluster import temporary_cluster
from scripts import claude_session_recover, role_command, role_restart, team_launcher
from scripts.ticket_board import (
    background_hold,
    claude_background_session as cbs,
    composer_hold,
    execution_lease as lease,
    execution_lease_pass as lp,
    notify_listener as nl,
    pane_activity_gate as gate_mod,
    peer_identity,
)

CHECKS = 0


def _s(value: object) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray)) else ("" if value is None else str(value))


def check(cond: object, detail: str) -> None:
    global CHECKS
    if not cond:
        raise AssertionError(detail)
    CHECKS += 1


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    ppid: int,
    pgrp: int,
    sid: int,
    start_ticks: int,
    argv: list[str],
    state: str = "S",
    comm: str = "claude",
) -> None:
    d = proc_root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    # Linux /proc/<pid>/stat: pid (comm) state ppid pgrp session tty_nr tpgid flags
    # minflt cminflt majflt cmajflt utime stime cutime cstime priority nice num_threads itrealvalue starttime
    fields = [
        state, str(ppid), str(pgrp), str(sid), "0", "-1", "0",
        "0", "0", "0", "0", "1", "1", "0", "0", "20", "0", "1", "0", str(start_ticks),
    ]
    (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "io").write_text("rchar: 0\nwchar: 0\n", encoding="utf-8")


def _make_fake_proc_root(td: Path) -> Path:
    root = td / "proc"
    root.mkdir(parents=True, exist_ok=True)
    (root / "stat").write_text("btime 1700000000\n", encoding="utf-8")
    return root


def _make_role(role: str, cli: list[str], workdir: Path) -> team_launcher.RoleConfig:
    return team_launcher.RoleConfig(
        role=role,
        slot=None,
        detached=True,
        tmux_session=f"pgu-{role}",
        target=f"pgu-{role}:0.0",
        workdir=str(workdir),
        cli=cli,
        model="",
        model_arg="",
        effort="",
        yolo=False,
        extra_args=[],
        resume_mode="flag",
        resume_flag="--resume",
        resume_subcommand="",
        fresh_session_per_ticket=False,
        live_commands=[cli[0]],
        env={"TICKET_BOARD_CALLER_ROLE": role},
    )


def test_launch_prevention() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1024-launch-") as raw:
        td = Path(raw)
        session_dir = td / "sessions"
        session_dir.mkdir()
        for runtime, cli in (("claude", ["claude"]), ("codex", ["codex"]), ("agy", ["agy"])):
            role = _make_role("audit", cli, td)
            cmd = role_command.cli_command_for_role(role, session_dir=session_dir)
            env_pairs = {item.split("=", 1)[0]: item.split("=", 1)[1] for item in cmd if "=" in item and not item.startswith("--")}
            if runtime == "claude":
                check(env_pairs.get(role_command.CLAUDE_AGENT_VIEW_DISABLE_ENV) == "1",
                      f"claude launch sets CLAUDE_CODE_DISABLE_AGENT_VIEW=1: {env_pairs}")
                check(env_pairs.get(role_command.CLAUDE_REFUSAL_FALLBACK_ENV) == "1",
                      f"claude launch still sets CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1: {env_pairs}")
            else:
                check(role_command.CLAUDE_AGENT_VIEW_DISABLE_ENV not in env_pairs,
                      f"{runtime} launch must not set CLAUDE_CODE_DISABLE_AGENT_VIEW: {env_pairs}")


def test_argv_and_command_recognition(conn) -> None:
    transient_argv = ["/opt/claude-code/bin/claude", "daemon", "run", "--origin", "transient",
                      "--spawned-by", '{"pid":999,"session":"s1"}']
    sanitized_transient = lease.sanitize_command(transient_argv)
    check(sanitized_transient == "claude [redacted] [redacted] --origin [redacted] --spawned-by [redacted]",
          f"unexpected sanitize_command output: {sanitized_transient!r}")

    service_argv = ["/opt/claude-code/bin/claude", "daemon", "--json-path", "/nonexistent/daemon.json",
                    "--log-file", "/nonexistent/daemon.log", "--origin", "service"]
    sanitized_service = lease.sanitize_command(service_argv)

    bare_daemon_argv = ["claude", "daemon", "run"]
    node_daemon_argv = ["node", "/opt/claude-code/claude", "daemon", "run", "--origin=transient"]

    for argv in (transient_argv, service_argv, bare_daemon_argv, node_daemon_argv):
        check(cbs.is_daemon_argv(argv), f"is_daemon_argv must match: {argv}")

    non_daemon_argvs = [
        ["claude", "daemon", "status"],
        ["claude", "daemon", "logs"],
        ["claude", "daemon", "stop", "--any"],
        ["claude", "daemon", "uninstall"],
        ["claude", "-p", "check this"],
        ["python3", "tests/sweep.py"],
        ["bash", "-c", "claude daemon run"],
    ]
    for argv in non_daemon_argvs:
        check(not cbs.is_daemon_argv(argv), f"is_daemon_argv must reject: {argv}")

    positive_cmds = [
        sanitized_transient,
        sanitized_service,
        "claude daemon run --origin transient --spawned-by {}",
        "claude daemon run",
        "claude [redacted] [redacted] --origin [redacted]",
        "node /opt/claude/claude daemon run --origin=transient",
        "claude [redacted] --spawned-by [redacted] --origin [redacted]",
    ]
    negative_cmds = [
        "",
        "claude daemon status",
        "claude daemon stop --any",
        "claude -p [redacted]",
        "claude [redacted] [redacted]",
        "python3 tests/sweep.py",
        "bash -c [redacted]",
    ]
    for cmd in positive_cmds:
        check(cbs.is_daemon_command(cmd), f"Python is_daemon_command must match: {cmd!r}")
        sql_val = conn.execute("SELECT ticket_board.is_runtime_daemon_command(%s)", (cmd,)).fetchone()[0]
        check(sql_val is True, f"SQL is_runtime_daemon_command must match: {cmd!r}")
    for cmd in negative_cmds:
        check(not cbs.is_daemon_command(cmd), f"Python is_daemon_command must reject: {cmd!r}")
        sql_val = conn.execute("SELECT ticket_board.is_runtime_daemon_command(%s)", (cmd,)).fetchone()[0]
        check(sql_val is False, f"SQL is_runtime_daemon_command must reject: {cmd!r}")


FIXTURE_PATH = ROOT / "tests/fixtures/syrd1024_claude_agent_view_screens.json"
SCREENS = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _with_transcript_above_normal_composer(extra_lines: list[str]) -> list[str]:
    """Place arbitrary transcript/tool lines above the real captured Claude Code 2.1.346 normal composer."""
    base = list(SCREENS["normal_idle_enabled"])
    # Keep header (0..5), splice extra lines, then keep the real bottom composer + footer (30..end)
    return base[:6] + extra_lines + base[30:]


def test_screen_detection() -> None:
    # 1) Real captured Claude Code 2.1.346 screens (positive and negative)
    check(cbs.has_normal_claude_composer(SCREENS["normal_idle_enabled"]),
          "real captured normal_idle_enabled must be recognised as normal composer")
    check(cbs.has_normal_claude_composer(SCREENS["normal_idle_disabled_after_left"]),
          "real captured normal_idle_disabled_after_left must be recognised as normal composer")
    check(not cbs.screen_shows_backgrounded(SCREENS["normal_idle_enabled"]),
          "real captured normal_idle_enabled must not match backgrounded")
    check(not cbs.screen_shows_backgrounded(SCREENS["normal_idle_disabled_after_left"]),
          "real captured normal_idle_disabled_after_left must not match backgrounded")
    check(not cbs.has_normal_claude_composer(SCREENS["agent_view_after_left"]),
          "real captured agent_view_after_left must not look like normal composer")
    check(cbs.screen_shows_backgrounded(SCREENS["agent_view_after_left"]),
          "real captured agent_view_after_left must match backgrounded")
    check(cbs.screen_shows_backgrounded(SCREENS["agent_view_after_kill_daemon"]),
          "real captured agent_view_after_kill_daemon must match backgrounded")
    check(cbs.screen_shows_backgrounded(SCREENS["agent_view_after_left"][-4:]),
          "Agent View fixed bottom chrome (footer + composer) matches even without top banner")
    check(cbs.screen_shows_backgrounded(SCREENS["agent_view_after_enter_dead_daemon"]),
          "real captured agent_view_after_enter_dead_daemon must match backgrounded")

    # 2) Column-0 stranded screens (no normal composer present)
    check(cbs.screen_shows_backgrounded([
        "Your session moved to the background. Resume it with: claude --resume abc123",
    ]), "col-0 moved-to-background resume banner (no composer) detected")
    check(cbs.screen_shows_backgrounded([
        "Your session moved to the background",
        "Session can\u2019t start — that session exited",
    ]), "col-0 moved-to-background + curly-apostrophe Session can't start (no composer) detected")

    # 3) Indented prose / tool output WITHOUT composer must STILL not match col-0 rules!
    check(not cbs.screen_shows_backgrounded([
        "● Checked the rlg incident.",
        "  Your session moved to the background. Resume it with: claude --resume 86af",
    ]), "indented assistant paragraph without composer must not match col-0 banner")
    check(not cbs.screen_shows_backgrounded([
        "● Bash(cat notes.txt)",
        "  ⎿  Reporter's capture",
        "     Your session moved to the background",
        "     Session can't start — that session exited",
    ]), "indented tool output without composer must not match col-0 banners")

    # 4) All Audit F1 hand-probe screens built on top of the real captured Claude 2.1.346 normal composer:
    audit_probes = [
        ("indented assistant paragraph", [
            "● Checked the rlg incident.",
            "  Your session moved to the background. Resume it with: claude --resume 86af",
        ]),
        ("tool output continuation lines", [
            "● Bash(cat notes.txt)",
            "  ⎿  Reporter's capture",
            "     Your session moved to the background",
            "     Session can't start — that session exited",
        ]),
        ("wrapped assistant sentence", [
            "● When the role pressed Left it printed",
            "  Your session moved to the background and then, after the interrupt,",
            "  Session can't start appeared in Agent View.",
        ]),
        ("unindented tool output above normal composer", [
            "Your session moved to the background. Resume it with: claude --resume abc123",
            "Session can't start — that session exited",
        ]),
        ("bullet and blockquote prose", [
            "  - Your session moved to the background. Resume it with: claude --resume abc",
            "  > Session can't start",
        ]),
    ]
    for label, snippet in audit_probes:
        screen = _with_transcript_above_normal_composer(snippet)
        check(cbs.has_normal_claude_composer(screen), f"normal composer still recognised for {label}")
        check(not cbs.screen_shows_backgrounded(screen),
              f"ordinary Claude transcript ({label}) must NEVER trigger screen_shows_backgrounded")


def test_activity_gate_detection() -> None:
    check(cbs.REASON not in background_hold.HOLD_REASONS,
          "claude_session_backgrounded must not open a ticket background_hold")
    check(cbs.REASON not in composer_hold.HOLD_REASONS,
          "claude_session_backgrounded must not open a composer_hold")

    with tempfile.TemporaryDirectory(prefix="syrd1024-gate-") as raw:
        td = Path(raw)
        proc_root = _make_fake_proc_root(td)
        state_dir = td / "state"
        store = nl.PaneHookStateStore(state_dir)

        pane_pid, daemon_pid, worker_pid, ticket_pid = 4100, 4200, 4201, 4300
        _write_fake_proc(proc_root, pane_pid, ppid=1, pgrp=pane_pid, sid=pane_pid, start_ticks=1000,
                         argv=["/opt/claude-code/bin/claude", "--resume", "s1"])
        _write_fake_proc(proc_root, daemon_pid, ppid=pane_pid, pgrp=daemon_pid, sid=daemon_pid, start_ticks=2000,
                         argv=["/opt/claude-code/bin/claude", "daemon", "run", "--origin", "transient",
                               "--spawned-by", '{"pid":4100}'])

        def make_gate(runtime: str, screen_lines: list[str], table_fn):
            def run_tmux(argv, **_k):
                if "display-message" in argv and any("#{pane_pid}" in a for a in argv):
                    return SimpleNamespace(stdout=f"{pane_pid}\n", returncode=0)
                if "display-message" in argv and any("#{cursor_x}" in a for a in argv):
                    return SimpleNamespace(stdout="2 1 24\n", returncode=0)
                if "capture-pane" in argv:
                    return SimpleNamespace(stdout="\n".join(screen_lines) + "\n", returncode=0)
                raise AssertionError(f"unexpected tmux argv: {argv}")

            gate = gate_mod.PaneActivityGate(
                state_store=store,
                role_runtimes={"audit": runtime},
                pane_pid_runner=run_tmux,
                cursor_position_runner=run_tmux,
                capture_pane_runner=run_tmux,
                process_table_reader=table_fn,
                child_work_sample_delay_seconds=0.0,
                sleeper=lambda _s: None,
            )
            gate.role_targets = {"audit": "pgu-audit:0.0"}
            gate.proc_root = proc_root
            return gate

        normal_screen = list(SCREENS["normal_idle_enabled"])
        agent_screen = list(SCREENS["agent_view_after_left"])
        normal_cursor_row = next(i for i, l in enumerate(normal_screen) if l.replace("\xa0", " ").strip() == "❯")
        agent_cursor_row = next(i for i, l in enumerate(agent_screen) if "describe a task" in l)
        now = 1700001000.0
        helper_pid = 4201
        _write_fake_proc(proc_root, helper_pid, ppid=daemon_pid, pgrp=helper_pid, sid=helper_pid, start_ticks=2001,
                         argv=["claude", "bg-pty-host", "--bg-pty-host", "/tmp/a.pty.sock"])
        table_with_daemon = [
            (pane_pid, 1, 10, pane_pid, 1700000010.0),
            (daemon_pid, pane_pid, 2, daemon_pid, now + 2.0),
            (helper_pid, daemon_pid, 0, helper_pid, now + 3.0),
        ]

        def make_gate_at(runtime: str, screen_lines: list[str], cursor_row: int, table_fn):
            def run_tmux_at(argv, **_k):
                if "display-message" in argv and any("#{pane_pid}" in a for a in argv):
                    return SimpleNamespace(stdout=f"{pane_pid}\n", returncode=0)
                if "display-message" in argv and any("#{cursor_x}" in a for a in argv):
                    return SimpleNamespace(stdout=f"2 {cursor_row} 35\n", returncode=0)
                if "capture-pane" in argv:
                    return SimpleNamespace(stdout="\n".join(screen_lines) + "\n", returncode=0)
                raise AssertionError(f"unexpected tmux argv: {argv}")

            g = gate_mod.PaneActivityGate(
                state_store=store,
                role_runtimes={"audit": runtime},
                pane_pid_runner=run_tmux_at,
                cursor_position_runner=run_tmux_at,
                capture_pane_runner=run_tmux_at,
                process_table_reader=table_fn,
                child_work_sample_delay_seconds=0.0,
                sleeper=lambda _s: None,
            )
            g.role_targets = {"audit": "pgu-audit:0.0"}
            g.proc_root = proc_root
            return g

        # 1) After Stop hook (idle), in Agent View with detached claude daemon run child -> claude_session_backgrounded
        store.write("pgu-audit:0.0", "idle", source="claude.Stop", now=now)
        gate = make_gate_at("claude", agent_screen, agent_cursor_row, lambda: table_with_daemon)
        check(gate.is_busy("pgu-audit:0.0") is True and gate.last_trace("pgu-audit:0.0").reason == cbs.REASON,
              f"is_busy on backgrounded claude pane: {gate.last_trace('pgu-audit:0.0')}")
        check(gate.pre_send_busy("pgu-audit:0.0") is True and gate.last_trace("pgu-audit:0.0").reason == cbs.REASON,
              f"pre_send_busy on backgrounded claude pane: {gate.last_trace('pgu-audit:0.0')}")

        # 1b) SYRD-1024 F2: After Left -> Enter, daemon + helpers stay alive behind the real normal_idle_enabled
        #     composer -> notices MUST DELIVER NORMALLY (not held silently)!
        gate_returned = make_gate_at("claude", normal_screen, normal_cursor_row, lambda: table_with_daemon)
        check(gate_returned.is_busy("pgu-audit:0.0") is False,
              f"daemon alive behind normal_idle_enabled composer must not hold is_busy: {gate_returned.last_trace('pgu-audit:0.0')}")
        check(gate_returned.pre_send_busy("pgu-audit:0.0") is False,
              f"daemon alive behind normal_idle_enabled composer must deliver normally on pre_send_busy: {gate_returned.last_trace('pgu-audit:0.0')}")

        # 1c) Same Left -> Enter state PLUS genuine non-daemon ticket work (pytest) -> STILL holds on pane_child_work!
        _write_fake_proc(proc_root, ticket_pid, ppid=pane_pid, pgrp=ticket_pid, sid=ticket_pid, start_ticks=3000,
                         argv=["python3", "tests/sweep.py"], comm="python3")
        table_daemon_and_ticket = table_with_daemon + [(ticket_pid, pane_pid, 5, ticket_pid, now + 5.0)]
        gate_both = make_gate_at("claude", normal_screen, normal_cursor_row, lambda: table_daemon_and_ticket)
        check(gate_both.pre_send_busy("pgu-audit:0.0") is True
              and gate_both.last_trace("pgu-audit:0.0").reason == "pane_child_work",
              f"real ticket work alongside lingering daemon must still hold pane_child_work: {gate_both.last_trace('pgu-audit:0.0')}")

        # 2) Even BEFORE any turn (team_launcher.seed -> turnless_since!), left-arrow Agent View is caught!
        store.write("pgu-audit:0.0", "idle", source="team_launcher.seed", now=1700000011.0)
        gate_seed = make_gate_at("claude", agent_screen, agent_cursor_row, lambda: table_with_daemon)
        gate_seed.wall_time = lambda: now
        check(gate_seed.pre_send_busy("pgu-audit:0.0") is True
              and gate_seed.last_trace("pgu-audit:0.0").reason == cbs.REASON,
              f"turnless claude pane in Agent View must be caught: {gate_seed.last_trace('pgu-audit:0.0')}")

        # 3) Daemon already exited/killed, foreground pane stuck on real Agent View screen -> claude_session_backgrounded
        store.write("pgu-audit:0.0", "idle", source="claude.Stop", now=now)
        bg_screen = list(SCREENS["agent_view_after_kill_daemon"])
        table_no_daemon = [(pane_pid, 1, 10, pane_pid, 1700000010.0)]
        gate_screen = make_gate("claude", bg_screen, lambda: table_no_daemon)
        check(gate_screen.is_busy("pgu-audit:0.0") is True
              and gate_screen.last_trace("pgu-audit:0.0").reason == cbs.REASON,
              f"stranded Agent View screen must be caught: {gate_screen.last_trace('pgu-audit:0.0')}")

        # 3b) Real normal Claude transcript quoting the backgrounded messages above its composer -> IDLE (not held!)
        transcript_screen = _with_transcript_above_normal_composer([
            "● Checked the rlg incident.",
            "  Your session moved to the background. Resume it with: claude --resume 86af",
            "     Session can't start — that session exited",
        ])
        # Cursor is on the empty `❯ ` row of the spliced screen (row index 11)
        def run_tmux_transcript(argv, **_k):
            if "display-message" in argv and any("#{pane_pid}" in a for a in argv):
                return SimpleNamespace(stdout=f"{pane_pid}\n", returncode=0)
            if "display-message" in argv and any("#{cursor_x}" in a for a in argv):
                row_idx = next(i for i, l in enumerate(transcript_screen) if l.replace("\xa0", " ").strip() == "❯")
                return SimpleNamespace(stdout=f"2 {row_idx} 35\n", returncode=0)
            return SimpleNamespace(stdout="\n".join(transcript_screen) + "\n", returncode=0)

        gate_tr = gate_mod.PaneActivityGate(
            state_store=store,
            role_runtimes={"audit": "claude"},
            pane_pid_runner=run_tmux_transcript,
            cursor_position_runner=run_tmux_transcript,
            capture_pane_runner=run_tmux_transcript,
            process_table_reader=lambda: table_no_daemon,
            child_work_sample_delay_seconds=0.0,
            sleeper=lambda _s: None,
        )
        gate_tr.role_targets = {"audit": "pgu-audit:0.0"}
        gate_tr.proc_root = proc_root
        check(gate_tr.is_busy("pgu-audit:0.0") is False,
              f"ordinary Claude transcript quoting backgrounded text must stay idle: {gate_tr.last_trace('pgu-audit:0.0')}")

        # 4) Zombie daemon (without normal composer) is ignored -> idle
        _write_fake_proc(proc_root, daemon_pid, ppid=pane_pid, pgrp=daemon_pid, sid=daemon_pid, start_ticks=2000,
                         argv=["/opt/claude-code/bin/claude", "daemon", "run", "--origin", "transient"], state="Z")
        _write_fake_proc(proc_root, helper_pid, ppid=daemon_pid, pgrp=helper_pid, sid=helper_pid, start_ticks=2001,
                         argv=["claude", "bg-pty-host", "--bg-pty-host", "/tmp/a.pty.sock"], state="Z")
        gate_z = make_gate_at("claude", normal_screen, normal_cursor_row, lambda: table_with_daemon)
        check(gate_z.is_busy("pgu-audit:0.0") is False,
              f"zombie daemon must not hold pane: {gate_z.last_trace('pgu-audit:0.0')}")
        check(cbs.partition_detached(nl.descendant_work_sample(pane_pid, table_with_daemon),
                                     table=table_with_daemon, proc_root=proc_root) == ((), ()),
              "zombie daemon and helper must be ignored by partition_detached")

        # 5) Non-daemon detached child (pytest) STILL returns pane_child_work
        _write_fake_proc(proc_root, ticket_pid, ppid=pane_pid, pgrp=ticket_pid, sid=ticket_pid, start_ticks=3000,
                         argv=["python3", "tests/sweep.py"], comm="python3")
        table_ticket = [
            (pane_pid, 1, 10, pane_pid, 1700000010.0),
            (ticket_pid, pane_pid, 5, ticket_pid, now + 5.0),
        ]
        gate_work = make_gate_at("claude", normal_screen, normal_cursor_row, lambda: table_ticket)
        check(gate_work.pre_send_busy("pgu-audit:0.0") is True
              and gate_work.last_trace("pgu-audit:0.0").reason == "pane_child_work",
              f"legitimate detached ticket work must stay pane_child_work: {gate_work.last_trace('pgu-audit:0.0')}")

        # 6) Non-Claude pane (codex) with screen text above an empty prompt is never classified as claude_session_backgrounded
        codex_screen = ["─" * 60, "› ", "─" * 60, *bg_screen]
        gate_codex = make_gate("codex", codex_screen, lambda: table_no_daemon)
        check(gate_codex.is_busy("pgu-audit:0.0") is False,
              f"non-claude pane must not trigger claude_session_backgrounded: {gate_codex.last_trace('pgu-audit:0.0')}")

        # 7) child_work_trace directly (no cached normal composer) returns claude_session_backgrounded for live daemon
        _write_fake_proc(proc_root, daemon_pid, ppid=pane_pid, pgrp=daemon_pid, sid=daemon_pid, start_ticks=2000,
                         argv=["/opt/claude-code/bin/claude", "daemon", "run", "--origin", "transient"])
        gate_cw = make_gate_at("claude", agent_screen, agent_cursor_row, lambda: table_with_daemon)
        cw = gate_cw.child_work_trace("pgu-audit:0.0", trusted_idle_at=now)
        check(cw is not None and cw.busy and cw.reason == cbs.REASON,
              f"child_work_trace must classify live claude daemon as claude_session_backgrounded: {cw}")


def test_leases_sql_guard_and_listener_passes(pg_conninfo: str, listener_conninfo: str, service_conninfo: str) -> None:
    with psycopg.connect(pg_conninfo, autocommit=True) as conn:
        test_argv_and_command_recognition(conn)
    with psycopg.connect(service_conninfo, autocommit=True) as sconn:
        sconn.execute("SELECT set_config('app.actor_role', 'director', false)")
        sconn.execute("SELECT ticket_board.create_ticket('Test ticket', 'body')")

    with tempfile.TemporaryDirectory(prefix="syrd1024-leases-") as raw:
        td = Path(raw)
        proc_root = _make_fake_proc_root(td)
        state_dir = td / "state"
        store = nl.PaneHookStateStore(state_dir)
        now = 1700001000.0
        store.write("pgu-audit:0.0", "idle", source="claude.Stop", now=now - 10)

        pane_pid, daemon_pid, helper_pid, spare_pid, normal_pid = 5100, 5200, 5201, 5202, 5300
        _write_fake_proc(proc_root, pane_pid, ppid=1, pgrp=pane_pid, sid=pane_pid, start_ticks=1000,
                         argv=["/opt/claude-code/bin/claude", "--resume", "s1"])
        _write_fake_proc(proc_root, daemon_pid, ppid=pane_pid, pgrp=daemon_pid, sid=daemon_pid, start_ticks=2000,
                         argv=["/opt/claude-code/bin/claude", "daemon", "run", "--origin", "transient",
                               "--spawned-by", '{"pid":5100}'])
        # Real Claude 2.1.346 transient daemon helpers in their own detached sessions!
        _write_fake_proc(proc_root, helper_pid, ppid=daemon_pid, pgrp=helper_pid, sid=helper_pid, start_ticks=2001,
                         argv=["claude", "bg-pty-host", "--bg-pty-host", "/tmp/cc-daemon/spare/a.pty.sock",
                               "200", "50", "--", "/opt/claude-code/bin/claude", "--bg-spare", "/tmp/cc-daemon/spare/a.claim.sock"])
        _write_fake_proc(proc_root, spare_pid, ppid=helper_pid, pgrp=spare_pid, sid=spare_pid, start_ticks=2002,
                         argv=["claude", "bg-spare", "--bg-spare", "/tmp/cc-daemon/spare/a.claim.sock"])
        _write_fake_proc(proc_root, normal_pid, ppid=pane_pid, pgrp=normal_pid, sid=normal_pid, start_ticks=3000,
                         argv=["python3", "tests/sweep.py"], comm="python3")

        table = [
            (pane_pid, 1, 10, pane_pid, now - 600.0),
            (daemon_pid, pane_pid, 1, daemon_pid, now - 300.0),
            (helper_pid, daemon_pid, 0, helper_pid, now - 299.0),
            (spare_pid, helper_pid, 0, spare_pid, now - 298.0),
            (normal_pid, pane_pid, 5, normal_pid, now - 300.0),
        ]
        captured_screen = [list(SCREENS["agent_view_after_left"])]

        def run_tmux(argv, **_k):
            if any("#{pane_pid}" in a for a in argv):
                return SimpleNamespace(stdout=f"{pane_pid}\n", returncode=0)
            return SimpleNamespace(stdout="\n".join(captured_screen[0]) + "\n", returncode=0)

        gate = gate_mod.PaneActivityGate(
            state_store=store,
            role_runtimes={"audit": "claude", "director": "claude"},
            pane_pid_runner=run_tmux,
            capture_pane_runner=run_tmux,
            process_table_reader=lambda: table,
        )
        gate.role_targets = {"audit": "pgu-audit:0.0", "director": "pgu-director:0.0"}
        gate.proc_root = proc_root
        gate.role_identities = {"audit": peer_identity.SessionIdentity(pane_pid, 1000)}
        listener = SimpleNamespace(
            project="pgu",
            activity_gate=gate.is_busy,
            activity_hold=SimpleNamespace(_terminal_states=lambda: {"done"}),
            logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
            workflow={"roles": [{"name": "audit", "runtime": "claude"}]},
        )

        # 1) execution_lease_pass.run MUST NOT lease daemon_pid or its bg-pty-host/bg-spare helpers, MUST lease normal_pid
        with psycopg.connect(listener_conninfo, autocommit=True, row_factory=dict_row) as lconn:
            lp.run(listener, lconn)
            open_rows = lconn.execute("SELECT * FROM ticket_board.execution_leases WHERE ended_at IS NULL").fetchall()
            pids = {row["pid"] for row in open_rows}
            check(daemon_pid not in pids and helper_pid not in pids and spare_pid not in pids,
                  f"claude daemon and bg-pty-host/bg-spare helpers must never be leased: {open_rows}")
            check(normal_pid in pids, f"ordinary long command must still be leased: {open_rows}")
            normal_lease_id = next(row["id"] for row in open_rows if row["pid"] == normal_pid)

            # 2) Insert a legacy pre-upgrade daemon lease (with sanitized command) directly as listener
            sanitized = lease.sanitize_command(["/opt/claude-code/bin/claude", "daemon", "run",
                                                "--origin", "transient", "--spawned-by", '{"pid":5100}'])
            legacy = lconn.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "to_timestamp(%s), to_timestamp(%s), 'default', false, '{}'::jsonb) AS lease",
                ("audit", f"{daemon_pid}@{int(now - 300)}", daemon_pid, daemon_pid, 2000, now - 300,
                 sanitized, None, now - 310, now - 100),
            ).fetchone()["lease"]
            legacy_id = int(legacy["id"])

        # 3) SQL request_execution_lease_interrupt REFUSES legacy daemon lease, ALLOWS normal lease!
        with psycopg.connect(service_conninfo, autocommit=True, row_factory=dict_row) as sconn:
            sconn.execute("SELECT set_config('app.actor_role', 'director', false)")
            refused_msg = ""
            try:
                sconn.execute("SELECT ticket_board.request_execution_lease_interrupt(%s, %s)",
                              (legacy_id, "stuck lease"))
            except psycopg.errors.RaiseException as exc:
                refused_msg = str(exc)
            check("background-session daemon" in refused_msg and "restart-role" in refused_msg,
                  f"SQL interrupt-lease must refuse daemon lease clearly: {refused_msg!r}")

            # Normal lease interrupt still succeeds!
            res = sconn.execute("SELECT ticket_board.request_execution_lease_interrupt(%s, %s) AS lease",
                                (normal_lease_id, "cancel sweep")).fetchone()["lease"]
            check(res["interrupt"]["stage"] == "requested",
                  f"normal lease interrupt must still succeed: {res}")

        # 4) Listener defense-in-depth in carry_out_interrupts: even if an interrupt was pre-queued on a daemon
        #    lease (including a disguised command whose live PID is claude daemon run), ZERO signals are sent!
        with psycopg.connect(pg_conninfo, autocommit=True) as suconn:
            suconn.execute(
                "UPDATE ticket_board.execution_leases SET command = 'claude [redacted] [redacted]', "
                "interrupt = jsonb_build_object('requested_by', 'director', 'reason', 'pre-upgrade', "
                "'requested_at', clock_timestamp(), 'stage', 'requested') WHERE id = %s",
                (legacy_id,),
            )
            # Clear normal lease interrupt so only legacy_id is stepped
            suconn.execute("UPDATE ticket_board.execution_leases SET interrupt = NULL WHERE id = %s",
                           (normal_lease_id,))
        killed_groups: list[tuple[int, int]] = []
        with psycopg.connect(listener_conninfo, autocommit=True, row_factory=dict_row) as lconn:
            with mock.patch.object(lp.os, "killpg", side_effect=lambda pg, sig: killed_groups.append((pg, sig))):
                listener._execution_interrupts_looked = 0.0
                moved = lp.carry_out_interrupts(listener, lconn)
            check(moved == 1 and not killed_groups,
                  f"carry_out_interrupts must send zero signals to live claude daemon: moved={moved} killed={killed_groups}")
            row = lconn.execute("SELECT interrupt, ended_at FROM ticket_board.execution_leases WHERE id = %s",
                                (legacy_id,)).fetchone()
            check(row["interrupt"]["stage"] == "done" and "refused" in row["interrupt"]["result"],
                  f"daemon interrupt must close as refused: {row}")

            # 5) An un-interrupted legacy daemon lease is cleanly ended by execution_lease_pass.run without alerting
            legacy2 = lconn.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "to_timestamp(%s), to_timestamp(%s), 'default', false, '{}'::jsonb) AS lease",
                ("audit", f"{daemon_pid}@{int(now - 299)}", daemon_pid, daemon_pid, 2000, now - 299,
                 sanitized, None, now - 310, now - 100),
            ).fetchone()["lease"]
            legacy2_id = int(legacy2["id"])
            lp.run(listener, lconn)
            row2 = lconn.execute("SELECT state, ended_at, end_reason, alert_kind FROM ticket_board.execution_leases "
                                 "WHERE id = %s", (legacy2_id,)).fetchone()
            check(row2["ended_at"] is not None and row2["alert_kind"] is None and "daemon" in _s(row2["end_reason"]),
                  f"legacy daemon lease must be ended cleanly without alerting: {row2}")

        # 6) claude_background_session.run:
        #    (a) With other_detached (normal_pid) present alongside daemon_pid -> waits & alerts Director ONCE
        spawned: list[list[str]] = []

        class FakeProc:
            def __init__(self, argv, stdout, stderr):
                self.argv = argv
                self._rc = None
                self.returncode = None
                self.stdout_f = stdout
                self.stderr_f = stderr

            def poll(self):
                return self._rc

            def finish(self, rc: int, payload: dict):
                self._rc = rc
                self.returncode = rc
                self.stdout_f.write(json.dumps(payload) + "\n")
                self.stdout_f.flush()

            def wait(self):
                return self._rc

        fake_procs: list[FakeProc] = []

        def fake_spawn(argv, **kwargs):
            spawned.append(list(argv))
            p = FakeProc(argv, kwargs["stdout"], kwargs["stderr"])
            fake_procs.append(p)
            return p

        with psycopg.connect(listener_conninfo, autocommit=True, row_factory=dict_row) as lconn:
            n1 = cbs.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1"}, spawn=fake_spawn)
            n2 = cbs.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1"}, spawn=fake_spawn)
            check(n1 == 1 and n2 == 0 and not spawned,
                  f"non-daemon child work must block auto-recovery and alert Director once: n1={n1} n2={n2} spawned={spawned}")

            # (b) Remove normal_pid so ONLY daemon_pid + its bg-pty-host/bg-spare helpers run!
            #     First verify busy-hook and normal-composer guards NEVER spawn recovery or alert!
            table[:] = [
                (pane_pid, 1, 10, pane_pid, now - 600.0),
                (daemon_pid, pane_pid, 1, daemon_pid, now - 300.0),
                (helper_pid, daemon_pid, 0, helper_pid, now - 299.0),
                (spare_pid, helper_pid, 0, spare_pid, now - 298.0),
            ]
            store.write("pgu-audit:0.0", "busy", source="claude.UserPromptSubmit", now=now)
            nbusy = cbs.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1"}, spawn=fake_spawn)
            check(nbusy == 0 and not spawned, f"busy hook state must NEVER auto-recover: nbusy={nbusy} spawned={spawned}")
            store.write("pgu-audit:0.0", "idle", source="claude.Stop", now=now + 1)

            captured_screen[0] = list(SCREENS["normal_idle_enabled"])
            nnorm = cbs.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1"}, spawn=fake_spawn)
            check(nnorm == 0 and not spawned,
                  f"pane still showing normal Claude composer must NEVER auto-recover: nnorm={nnorm} spawned={spawned}")
            captured_screen[0] = list(SCREENS["agent_view_after_left"])

            # Without authority -> alerts once, does not spawn (and bg-pty-host/bg-spare are NOT other_detached!)
            n3 = cbs.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "0"}, spawn=fake_spawn)
            n4 = cbs.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "0"}, spawn=fake_spawn)
            check(n3 == 1 and n4 == 0 and not spawned,
                  f"no process authority must alert Director once and not spawn: n3={n3} n4={n4} spawned={spawned}")

            # (b2) Screen-only detection (daemon gone, stranded Agent View screen) alerts Director ONCE and NEVER spawns!
            table_only_pane = [(pane_pid, 1, 10, pane_pid, now - 600.0)]
            saved_table = list(table)
            table[:] = table_only_pane
            captured_screen[0] = list(SCREENS["agent_view_after_kill_daemon"])
            ns1 = cbs.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1"}, spawn=fake_spawn)
            ns2 = cbs.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1"}, spawn=fake_spawn)
            check(ns1 == 1 and ns2 == 0 and not spawned,
                  f"screen-only detection must alert Director once and NEVER auto-kill/spawn: ns1={ns1} ns2={ns2} spawned={spawned}")
            table[:] = saved_table
            captured_screen[0] = list(SCREENS["agent_view_after_left"])

            # (c) With process authority=1 -> spawns claude_session_recover.py, respects in-flight + backoff,
            #     and alerts Director once upon recovery!
            reg_dir = td / "registry"
            reg_dir.mkdir()
            cfg_path = td / "pgu.json"
            cfg_path.write_text("{}", encoding="utf-8")
            (reg_dir / "pgu.json").write_text(json.dumps({"config_path": str(cfg_path)}), encoding="utf-8")
            env_auth = {
                "TICKET_BOARD_PROCESS_AUTHORITY": "1",
                "SWITCHYARD_PROJECT_REGISTRY_DIR": str(reg_dir),
                cbs.RECOVERY_BACKOFF_ENV: "300",
            }
            now_mono = [1000.0]
            n5 = cbs.run(listener, lconn, environ=env_auth, spawn=fake_spawn, clock=lambda: now_mono[0])
            check(n5 == 1 and len(spawned) == 1 and "claude_session_recover.py" in spawned[0][1]
                  and "--role" in spawned[0] and "audit" in spawned[0],
                  f"listener must spawn claude_session_recover for audit: n5={n5} spawned={spawned}")
            # Second pass while in-flight spawns nothing
            n6 = cbs.run(listener, lconn, environ=env_auth, spawn=fake_spawn, clock=lambda: now_mono[0] + 5)
            check(n6 == 0 and len(spawned) == 1, f"in-flight recovery must not spawn duplicate: {spawned}")
            # Finish child as recovered; next pass reports it & alerts Director once, and respects backoff
            fake_procs[0].finish(0, {"status": "recovered", "role": "audit", "detail": "pid 5100 -> 5999"})
            cbs.run(listener, lconn, environ=env_auth, spawn=fake_spawn, clock=lambda: now_mono[0] + 10)
            check(len(spawned) == 1, f"backoff must prevent immediate respawn: {spawned}")
            alerts = lconn.execute(
                "SELECT message, dedupe_key FROM ticket_board.ticket_notification_queue "
                "WHERE dedupe_key LIKE 'claude_background_session:audit:%' ORDER BY id"
            ).fetchall()
            keys = [_s(a["dedupe_key"]) for a in alerts]
            check(len(keys) == 4 and any(k.startswith("claude_background_session:audit:screen_only:") for k in keys)
                  and any(k.startswith("claude_background_session:audit:recovered:") for k in keys),
                  f"expected 4 distinct once-per-episode alerts (blocked, no_authority, screen_only, recovered): {keys}")
            msgs = [_s(a["message"]) for a in alerts]
            check(all("recorded conversation" not in m for m in msgs)
                  and any("daemon fork" in m and "recorded session id" in m for m in msgs),
                  f"F3: alert wording must accurately name recorded session id and daemon-fork caveat: {msgs}")


def test_recover_role_and_manual_restart() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1024-recover-") as raw:
        td = Path(raw)
        proc_root = _make_fake_proc_root(td)
        session_dir = td / "sessions"
        session_dir.mkdir()
        (session_dir / "audit.session_id").write_text("conv-audit-99\n", encoding="utf-8")
        pane_pid, daemon_pid, new_pid = 6100, 6200, 6900
        _write_fake_proc(proc_root, pane_pid, ppid=1, pgrp=pane_pid, sid=pane_pid, start_ticks=1000,
                         argv=["/opt/claude-code/bin/claude", "--resume", "conv-audit-99"])
        _write_fake_proc(proc_root, daemon_pid, ppid=pane_pid, pgrp=daemon_pid, sid=daemon_pid, start_ticks=2000,
                         argv=["/opt/claude-code/bin/claude", "daemon", "run", "--origin", "transient",
                               "--spawned-by", '{"pid":6100}'])

        role = _make_role("audit", ["claude"], td)
        director = _make_role("director", ["claude"], td)
        config = SimpleNamespace(
            project="pgu", roles=[director, role], run_as_user="", session_dir=session_dir,
            role_state_isolation=False, board_url="http://board",
        )

        def no_fallbacks(_url, timeout=5.0):  # SYRD-1131: the board records no fallback for the role
            return io.BytesIO(b'{"roles": []}')

        # Director is never auto-recovered
        r_dir = claude_session_recover.recover_role(config, config_path=td / "pgu.json", role_name="director")
        check(r_dir["status"] == "refused" and "director" in r_dir["detail"],
              f"director must never be auto-recovered: {r_dir}")

        # Full recovery kills tmux session, SIGTERMs verified daemon group, starts replacement, awaits registration!
        killed_tmux: list[list[str]] = []
        killed_pg: list[tuple[int, int]] = []
        started_modes: list[str] = []
        alive_flag = [True]
        rec_screen = [list(SCREENS["agent_view_after_left"])]
        rec_state_dir = td / "rec_state"
        rec_store = nl.PaneHookStateStore(rec_state_dir)
        rec_store.write("pgu-audit:0.0", "idle", source="claude.Stop", now=1700001000.0)

        def fake_runner(argv, **_k):
            if "has-session" in argv:
                return SimpleNamespace(returncode=0 if alive_flag[0] else 1, stdout="", stderr="")
            if "kill-session" in argv:
                killed_tmux.append(list(argv))
                alive_flag[0] = False
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "capture-pane" in argv:
                return SimpleNamespace(returncode=0, stdout="\n".join(rec_screen[0]) + "\n", stderr="")
            if "display-message" in argv and any("#{pane_pid}" in a for a in argv):
                return SimpleNamespace(returncode=0, stdout=f"{pane_pid if alive_flag[0] else new_pid}\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_killpg(pgid: int, sig: int) -> None:
            killed_pg.append((pgid, sig))
            # Simulate daemon exiting on SIGTERM
            if pgid == daemon_pid and sig == signal.SIGTERM:
                _write_fake_proc(proc_root, daemon_pid, ppid=1, pgrp=daemon_pid, sid=daemon_pid,
                                 start_ticks=2000, argv=["claude", "daemon", "run"], state="Z")

        def fake_ensure(_role, *, mode: str, **_k):
            started_modes.append(mode)
            alive_flag[0] = True
            return 0

        fake_facts = {
            "declared": {"name": "audit", "active": True},
            "registration": {"process_pid": pane_pid, "process_start_time": 1000},
            "leases": [{"id": 186, "command": "claude [redacted] [redacted] --origin [redacted] --spawned-by [redacted]"}],
            "holds": [],
            "reservation": None,
        }
        table = [
            (pane_pid, 1, 10, pane_pid, 1700000010.0),
            (daemon_pid, pane_pid, 1, daemon_pid, 1700000020.0),
        ]
        clock_val = [0.0]

        def fake_sleep(dt: float) -> None:
            clock_val[0] += dt

        with mock.patch.object(role_restart, "_lock", return_value=SimpleNamespace(close=lambda: None)), \
             mock.patch.object(role_restart, "board_facts", return_value=fake_facts), \
             mock.patch.object(role_restart, "launch_preflight", return_value=[]), \
             mock.patch.object(role_restart, "_await_registration",
                               return_value={"process_pid": new_pid, "process_start_time": 9000}), \
             mock.patch.object(role_restart, "reconnect_slots", return_value=""), \
             mock.patch.object(team_launcher, "role_session_dir", return_value=session_dir), \
             mock.patch.object(team_launcher, "session_id_for_role", return_value="conv-audit-99"):
            # First verify recover_role refuses when hook state is busy OR screen still shows normal composer!
            rec_store.write("pgu-audit:0.0", "busy", source="claude.UserPromptSubmit", now=1700001005.0)
            r_busy = claude_session_recover.recover_role(
                config, config_path=td / "pgu.json", role_name="audit",
                runner=fake_runner, opener=no_fallbacks, ensure=fake_ensure, sleep=fake_sleep, clock=lambda: clock_val[0],
                proc_root=proc_root, pane_state_dir=rec_state_dir, process_table_reader=lambda: table,
                killpg=fake_killpg,
            )
            check(r_busy["status"] == "refused" and "busy" in r_busy["detail"] and not killed_tmux,
                  f"recover_role must refuse when hook state is busy: {r_busy}")
            rec_store.write("pgu-audit:0.0", "idle", source="claude.Stop", now=1700001010.0)

            rec_screen[0] = list(SCREENS["normal_idle_enabled"])
            r_norm = claude_session_recover.recover_role(
                config, config_path=td / "pgu.json", role_name="audit",
                runner=fake_runner, opener=no_fallbacks, ensure=fake_ensure, sleep=fake_sleep, clock=lambda: clock_val[0],
                proc_root=proc_root, pane_state_dir=rec_state_dir, process_table_reader=lambda: table,
                killpg=fake_killpg,
            )
            check(r_norm["status"] == "refused" and "normal Claude composer" in r_norm["detail"] and not killed_tmux,
                  f"recover_role must refuse when normal composer is still visible: {r_norm}")
            rec_screen[0] = list(SCREENS["agent_view_after_left"])

            ans = claude_session_recover.recover_role(
                config, config_path=td / "pgu.json", role_name="audit",
                runner=fake_runner, opener=no_fallbacks, ensure=fake_ensure, sleep=fake_sleep, clock=lambda: clock_val[0],
                proc_root=proc_root, pane_state_dir=rec_state_dir, process_table_reader=lambda: table,
                killpg=fake_killpg,
            )
        check(ans["status"] == "recovered" and ans["old_pid"] == pane_pid and ans["new_pid"] == new_pid,
              f"recover_role must succeed and resume conversation: {ans}")
        check(len(killed_tmux) == 1 and killed_pg == [(daemon_pid, signal.SIGTERM)]
              and started_modes == ["attach-or-start"],
              f"recover_role must kill pane, SIGTERM only verified daemon, then attach-or-start: "
              f"tmux={killed_tmux} pg={killed_pg} modes={started_modes}")

        # Verify manual role_restart.refusals ignores legacy daemon lease but STILL blocks on a real lease!
        problems_daemon = role_restart.refusals(
            role, fake_facts, pane=(pane_pid, 1000), busy=False, while_holding=())
        check(not problems_daemon, f"legacy daemon lease must not block manual restart-role: {problems_daemon}")
        facts_real_lease = dict(fake_facts, leases=[{"id": 187, "command": "python3 tests/sweep.py"}])
        problems_real = role_restart.refusals(
            role, facts_real_lease, pane=(pane_pid, 1000), busy=False, while_holding=())
        check(any("lease 187" in p for p in problems_real),
              f"non-daemon lease must still block manual restart-role: {problems_real}")

        # Verify _stop_verified_daemons NEVER signals a reused PID (mismatched start_ticks) and escalates SIGTERM->SIGKILL
        _write_fake_proc(proc_root, daemon_pid, ppid=1, pgrp=daemon_pid, sid=daemon_pid, start_ticks=2000,
                         argv=["/opt/claude-code/bin/claude", "daemon", "run", "--origin", "transient"])
        reused_kills: list[tuple[int, int]] = []
        still_reused = claude_session_recover._stop_verified_daemons(
            [(daemon_pid, 9999)], proc_root=proc_root, sleep=fake_sleep, clock=lambda: clock_val[0],
            killpg=lambda pg, sig: reused_kills.append((pg, sig)),
        )
        check(not reused_kills and not still_reused,
              f"reused PID with wrong start_ticks must never be signalled: kills={reused_kills} still={still_reused}")

        sig_log: list[tuple[int, int]] = []

        def fake_killpg_escalate(pgid: int, sig: int) -> None:
            sig_log.append((pgid, sig))
            if sig == signal.SIGKILL:
                _write_fake_proc(proc_root, daemon_pid, ppid=1, pgrp=daemon_pid, sid=daemon_pid,
                                 start_ticks=2000, argv=["claude", "daemon", "run"], state="Z")

        still_esc = claude_session_recover._stop_verified_daemons(
            [(daemon_pid, 2000)], proc_root=proc_root, sleep=fake_sleep, clock=lambda: clock_val[0],
            killpg=fake_killpg_escalate,
        )
        check(not still_esc and sig_log == [(daemon_pid, signal.SIGTERM), (daemon_pid, signal.SIGKILL)],
              f"stubborn daemon must escalate SIGTERM -> SIGKILL: sig_log={sig_log} still={still_esc}")

        # Verify recover_role refuses non-daemon child work (other_roots), non-daemon leases, active holds, and clean panes
        alive_flag[0] = True
        _write_fake_proc(proc_root, daemon_pid, ppid=pane_pid, pgrp=daemon_pid, sid=daemon_pid, start_ticks=2000,
                         argv=["/opt/claude-code/bin/claude", "daemon", "run", "--origin", "transient"])
        other_work_pid = 6350
        _write_fake_proc(proc_root, other_work_pid, ppid=pane_pid, pgrp=other_work_pid, sid=other_work_pid,
                         start_ticks=3500, argv=["python3", "tests/sweep.py"], comm="python3")
        table_with_other = list(table) + [(other_work_pid, pane_pid, 4, other_work_pid, 1700000030.0)]
        with mock.patch.object(role_restart, "_lock", return_value=SimpleNamespace(close=lambda: None)), \
             mock.patch.object(role_restart, "board_facts", return_value=fake_facts):
            r_other = claude_session_recover.recover_role(
                config, config_path=td / "pgu.json", role_name="audit",
                runner=fake_runner, opener=no_fallbacks, proc_root=proc_root, pane_state_dir=rec_state_dir,
                process_table_reader=lambda: table_with_other)
        check(r_other["status"] == "refused" and str(other_work_pid) in r_other["detail"],
              f"recover_role must refuse when non-daemon child work runs under pane: {r_other}")
        with mock.patch.object(role_restart, "_lock", return_value=SimpleNamespace(close=lambda: None)), \
             mock.patch.object(role_restart, "board_facts", return_value=facts_real_lease):
            r_lease = claude_session_recover.recover_role(
                config, config_path=td / "pgu.json", role_name="audit",
                runner=fake_runner, opener=no_fallbacks, proc_root=proc_root, pane_state_dir=rec_state_dir,
                process_table_reader=lambda: table)
        check(r_lease["status"] == "refused" and "187" in r_lease["detail"],
              f"recover_role must refuse when non-daemon lease is open: {r_lease}")

        facts_held = dict(fake_facts, holds=[{"role": "audit", "state": "held"}])
        with mock.patch.object(role_restart, "_lock", return_value=SimpleNamespace(close=lambda: None)), \
             mock.patch.object(role_restart, "board_facts", return_value=facts_held):
            r_held = claude_session_recover.recover_role(
                config, config_path=td / "pgu.json", role_name="audit",
                runner=fake_runner, opener=no_fallbacks, proc_root=proc_root, pane_state_dir=rec_state_dir,
                process_table_reader=lambda: table)
        check(r_held["status"] == "refused" and "hold" in r_held["detail"],
              f"recover_role must refuse when provider hold is active: {r_held}")

        table_clean = [(pane_pid, 1, 10, pane_pid, 1700000010.0)]
        with mock.patch.object(role_restart, "_lock", return_value=SimpleNamespace(close=lambda: None)), \
             mock.patch.object(role_restart, "board_facts", return_value=fake_facts):
            r_clean = claude_session_recover.recover_role(
                config, config_path=td / "pgu.json", role_name="audit",
                runner=fake_runner, opener=no_fallbacks, proc_root=proc_root, pane_state_dir=rec_state_dir,
                process_table_reader=lambda: table_clean)
        check(r_clean["status"] == "already_healthy",
              f"recover_role must never auto-kill without a live daemon child: {r_clean}")

        # Verify role_restart._role_is_busy returns False on claude_session_backgrounded and True on hook_busy
        from scripts import role_runtime

        state_dir = td / "restart_state"
        store = nl.PaneHookStateStore(state_dir)
        store.write("pgu-audit:0.0", "idle", source="claude.Stop", now=1700001000.0)
        with mock.patch.object(gate_mod.PaneActivityGate, "is_busy", return_value=True), \
             mock.patch.object(gate_mod.PaneActivityGate, "last_trace",
                               return_value=nl.ActivityTrace(True, cbs.REASON)):
            check(role_restart._role_is_busy(role, pane_state_dir=state_dir, runner=fake_runner,
                                             proc_root=proc_root, fallback=role_runtime._is_busy) == "",
                  "role_restart._role_is_busy must allow restarting a backgrounded Claude role")
        with mock.patch.object(gate_mod.PaneActivityGate, "is_busy", return_value=True), \
             mock.patch.object(gate_mod.PaneActivityGate, "last_trace",
                               return_value=nl.ActivityTrace(True, "hook_busy")):
            check(role_restart._role_is_busy(role, pane_state_dir=state_dir, runner=fake_runner,
                                             proc_root=proc_root, fallback=role_runtime._is_busy).startswith("may be working"),
                  "role_restart._role_is_busy must still refuse a genuinely working Claude role")


def test_pgu1082_upgrade_path() -> None:
    """Apply pgu1082 cleanly on top of a board built from schema.sql + rbac.sql."""
    import ticket_board_write_api_test as fixture

    with temporary_cluster(prefix="s1024-") as cluster:
        dbname = "s1024"
        su = build_board(fixture, cluster, ROOT, dbname)
        listener_ci = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, user="ticket_board_listener")
        service_ci = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, user="ticket_board_service")
        # Also re-apply pgu1082 directly to prove migration idempotency and grant alignment
        mig = (ROOT / "scripts/ticket_board/migrations/pgu1082_syrd1024_claude_daemon_lease_guard.sql").read_text()
        with psycopg.connect(su, autocommit=True) as conn:
            conn.execute(mig)
        test_leases_sql_guard_and_listener_passes(su, listener_ci, service_ci)


def main() -> int:
    test_launch_prevention()
    test_screen_detection()
    test_activity_gate_detection()
    test_recover_role_and_manual_restart()
    test_pgu1082_upgrade_path()
    print(f"claude_background_session_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
