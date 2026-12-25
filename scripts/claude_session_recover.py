#!/usr/bin/env python3
"""Recover one Claude Code role whose session moved into the background (SYRD-1024).

Spawned by the notify listener (as the project account, when
`TICKET_BOARD_PROCESS_AUTHORITY=1`), following the same bounded-helper pattern
as `scripts/worker_admission.py`:

1. Takes the role's own lifecycle lock (`role_restart._lock`), so it never
   races with a manual `switchyard restart-role`.
2. Re-verifies from the live board, process table and pane screen that the role
   is a non-Director Claude role, its pane matches the board's registration,
   its session is actually backgrounded (`claude daemon run` child or
   Agent View / backgrounded screen), no non-daemon ticket work or leases run
   under the pane, and no provider quota/account hold blocks a restart.
3. Stops the backgrounded tmux pane and cleanly terminates ONLY the verified
   `claude daemon run` detached session(s) that belonged to that old pane (by
   exact PID + start_ticks, SIGTERM then SIGKILL after a short grace) so the
   conversation lock is released cleanly before resuming.
4. Starts the replacement pane, on the program, model and effort the board
   records the role as running now (`provider_fallback_switch.running_role`,
   SYRD-1131), with `CLAUDE_CODE_DISABLE_AGENT_VIEW=1` and the
   recorded conversation (`--resume`), waits for board registration, and
   reconnects any display slots showing the role.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib import request as urllib_request

sys.dont_write_bytecode = True

DAEMON_STOP_GRACE_SECONDS = 3.0
DAEMON_KILL_WAIT_SECONDS = 3.0
POLL_SECONDS = 0.2


def _stop_verified_daemons(
    daemons: list[tuple[int, int]],
    *,
    proc_root: Path,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    killpg: Callable[[int, int], None] = os.killpg,
) -> list[int]:
    """Gracefully stop ONLY verified `(pid, start_ticks)` Claude daemon sessions; returns any still alive."""
    from scripts.ticket_board import background_child, claude_background_session as cbs, execution_lease as lease

    def alive_verified() -> list[tuple[int, int]]:
        out: list[tuple[int, int]] = []
        for pid, ticks in daemons:
            if ticks and lease.start_ticks(pid, proc_root) == ticks and cbs.is_live_daemon_or_helper_pid(pid, proc_root=proc_root):
                out.append((pid, ticks))
        return out

    def signal_all(entries: list[tuple[int, int]], sig: signal.Signals) -> None:
        for pid, _ in entries:
            pgid = background_child._process_group(proc_root, pid) or pid
            if pgid > 1:
                try:
                    killpg(pgid, sig)
                except (ProcessLookupError, PermissionError):
                    pass

    remaining = alive_verified()
    if not remaining:
        return []
    # Give the transient daemon a brief moment to exit after the tmux pane closes.
    brief = clock() + 1.0
    while remaining and clock() < brief:
        sleep(POLL_SECONDS)
        remaining = alive_verified()
    if not remaining:
        return []
    signal_all(remaining, signal.SIGTERM)
    deadline = clock() + DAEMON_STOP_GRACE_SECONDS
    while remaining and clock() < deadline:
        sleep(POLL_SECONDS)
        remaining = alive_verified()
    if remaining:
        signal_all(remaining, signal.SIGKILL)
        kill_deadline = clock() + DAEMON_KILL_WAIT_SECONDS
        while remaining and clock() < kill_deadline:
            sleep(POLL_SECONDS)
            remaining = alive_verified()
    return [pid for pid, _ in remaining]


def recover_role(
    config: Any,
    *,
    config_path: Path,
    role_name: str,
    runner: Callable[..., Any] = subprocess.run,
    opener: Callable[..., Any] = urllib_request.urlopen,
    ensure: Callable[..., int] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    proc_root: Path | None = None,
    pane_state_dir: Path | None = None,
    process_table_reader: Callable[[], list[Any]] | None = None,
    killpg: Callable[[int, int], None] = os.killpg,
) -> dict[str, Any]:
    """Verify and recover one backgrounded Claude role; returns a JSON-serializable result dict."""
    from scripts import launch_environment, provider_fallback_switch, role_restart
    from scripts import team_launcher as launcher
    from scripts.ticket_board import (
        claude_background_session as cbs,
        execution_lease as lease,
        notify_listener as nl,
        pane_activity_gate as gate_mod,
        peer_identity,
    )
    from scripts.ticket_board.tmux_target import exact_tmux_target

    root = proc_root or peer_identity.PROC_ROOT
    known = {role.role: role for role in config.roles}
    if role_name not in known:
        return {"status": "refused", "role": role_name, "detail": f"unknown role {role_name}"}
    role = known[role_name]
    if role.role == "director":
        return {"status": "refused", "role": role.role, "detail": "never auto-recovers director"}
    try:
        lock = role_restart._lock(config, role)
    except role_restart.Refused as exc:
        return {"status": "refused", "role": role.role, "detail": str(exc)}
    try:
        try:
            facts = role_restart.board_facts(config, role.role, opener=opener)
        except role_restart.Refused as exc:
            return {"status": "refused", "role": role.role, "detail": str(exc)}
        declared = facts["declared"]
        if not declared or not declared.get("active", True):
            return {"status": "refused", "role": role.role, "detail": "role is not active in workflow"}
        role_runner = launcher.role_process_runner_for(config, role, runner=runner)
        alive = role_runner(launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL).returncode == 0
        if not alive:
            return {"status": "already_healthy", "role": role.role, "detail": "pane is not running"}
        pane = role_restart._process(launcher.pane_pid_for_role(role, runner=role_runner), root)
        registration = facts["registration"] or {}
        if pane is None or (registration.get("process_pid"), registration.get("process_start_time")) != pane:
            return {"status": "refused", "role": role.role, "detail": "pane does not match registered provider"}
        try:
            role = provider_fallback_switch.running_role(
                config, role, registration=registration, pane=pane, opener=opener, proc_root=root)
        except (OSError, ValueError) as exc:
            return {"status": "refused", "role": role.role,
                    "detail": f"the board did not say what {role.role} runs now ({exc})"}
        if launcher._command_name(role.cli[0]) not in ("claude", "claude-glm"):
            return {"status": "refused", "role": role.role, "detail": "not a claude role"}
        table = list(process_table_reader() if process_table_reader is not None else gate_mod.read_process_table(proc_root=root))
        sample = nl.descendant_work_sample(pane[0], table)
        daemon_roots, other_roots = cbs.partition_detached(sample, table=table, proc_root=root)
        if not daemon_roots:
            return {"status": "already_healthy", "role": role.role,
                    "detail": "no live claude daemon child under pane (screen-only states are never auto-killed)"}
        state_dir = pane_state_dir or launcher.default_pane_state_dir_for_user(
            config.run_as_user or launcher.current_user_name(), project=config.project)
        hook_state = nl.PaneHookStateStore(state_dir).read(role.target)
        if hook_state is not None and hook_state.state != "idle":
            return {"status": "refused", "role": role.role,
                    "detail": f"pane hook state is {hook_state.state}; refusing auto-recovery"}
        try:
            cap = role_runner(["tmux", "capture-pane", "-p", "-t", exact_tmux_target(role.target)],
                              check=True, text=True, capture_output=True, timeout=2.0)
            capture_lines = str(getattr(cap, "stdout", "") or "").splitlines()
        except (OSError, subprocess.SubprocessError):
            capture_lines = []
        if capture_lines and cbs.has_normal_claude_composer(capture_lines):
            return {"status": "refused", "role": role.role,
                    "detail": "pane still shows normal Claude composer; refusing auto-recovery"}
        if other_roots:
            return {"status": "refused", "role": role.role,
                    "detail": f"non-daemon child work running (pid {', '.join(map(str, other_roots))})"}
        non_daemon_leases = [row for row in facts["leases"] if not cbs.is_daemon_command(str(row.get("command") or ""))]
        if non_daemon_leases:
            ids = ", ".join(str(row.get("id")) for row in non_daemon_leases)
            return {"status": "refused", "role": role.role, "detail": f"open non-daemon execution lease(s): {ids}"}
        if facts["holds"]:
            return {"status": "refused", "role": role.role, "detail": "provider quota or account hold is active"}

        session_dir = launcher.role_session_dir(config, role)
        preflight = role_restart.launch_preflight(
            config, role, session_dir=session_dir, pane_state_dir=state_dir, role_runner=role_runner)
        if preflight:
            return {"status": "refused", "role": role.role, "detail": "; ".join(preflight)}
        refusal = provider_fallback_switch._start_refusal(role, session_dir)
        if refusal:
            return {"status": "refused", "role": role.role, "detail": refusal}

        verified_daemons = [(pid, lease.start_ticks(pid, root)) for pid in daemon_roots]
        role_runner(launcher.tmux_kill_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        lingering = _stop_verified_daemons(verified_daemons, proc_root=root, sleep=sleep, clock=clock, killpg=killpg)
        if lingering:
            return {"status": "failed", "role": role.role,
                    "detail": f"claude daemon pid {', '.join(map(str, lingering))} did not exit"}

        def session_alive() -> bool:
            return role_runner(launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL).returncode == 0

        with launch_environment.applied():
            rc = (ensure or launcher.ensure_visible_role_session_for_viewer)(
                role, mode="attach-or-start", session_dir=session_dir, pane_state_dir=state_dir,
                bin_user=config.run_as_user, runner=role_runner)
        if rc != 0:
            return {"status": "failed", "role": role.role, "detail": f"replacement start exited {rc}"}
        row = role_restart._await_registration(
            config, role.role, pane, opener=opener, sleep=sleep, clock=clock, proc_root=root, session_alive=session_alive)
        if row is None:
            return {"status": "failed", "role": role.role, "detail": "replacement pane did not register"}
        role_restart.reconnect_slots(config, config_path=config_path, role_name=role.role, runner=runner,
                                     print_func=lambda _msg: None)
        conversation = launcher.session_id_for_role(role, session_dir) or "none recorded"
        return {
            "status": "recovered",
            "role": role.role,
            "old_pid": pane[0],
            "new_pid": row.get("process_pid"),
            "conversation": conversation,
            "detail": f"pid {pane[0]} -> {row.get('process_pid')}, conversation {conversation}",
        }
    finally:
        lock.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recover a backgrounded Claude Code role session (SYRD-1024).")
    parser.add_argument("action", choices=["recover"])
    parser.add_argument("project")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--role", required=True)
    args = parser.parse_args(argv)
    from scripts import team_launcher as launcher

    config = launcher.load_project_config(args.project, args.config)
    answer = recover_role(config, config_path=args.config, role_name=args.role)
    print(json.dumps(answer, sort_keys=True))
    return 0 if answer.get("status") in {"recovered", "already_healthy"} else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
