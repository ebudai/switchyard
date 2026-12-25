#!/usr/bin/env python3
"""Restart one `agy` role pane with its conversation resumed when a quota menu ignores Esc (SYRD-1061).

Spawned by the notify listener as the project account (when
`TICKET_BOARD_PROCESS_AUTHORITY=1`), following `scripts/role_restart.py`'s own
lifecycle lock, refusals, preflight, registration wait, and display-slot
reconnection:

1. Takes `role_restart._lock(config, role)` so it never races with a manual
   `switchyard restart-role` or a fallback switch.
2. Reads `role_restart.board_facts` and enforces `role_restart.refusals`
   (refusing inactive roles, unregistered/mismatched panes, open execution
   leases, active quota/safety holds, and live turns or background commands),
   passing `--while-holding` for the role's current reserved ticket so the
   conversation resumes on it.
3. Builds the replacement from what the board records the role as running now
   (`provider_fallback_switch.running_role`), so a role on an `agy` fallback
   comes back on it, and the recorded fallback stays (SYRD-1131).
4. Ignores ONLY the stuck menu's own `provider_prompt:agy_quota_limit` or
   `provider_prompt:menu` busy reason when checking pane idleness; any live turn
   or background child work under the pane is refused.
5. Stops the old pane, starts the replacement with the role's configured resume
   rules (resuming the recorded conversation), awaits board registration, and
   reconnects display slots.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib import request as urllib_request

sys.dont_write_bytecode = True

RECOVERABLE_PROMPT_REASONS = frozenset({
    "provider_prompt:agy_quota_limit",
    "provider_prompt:menu",
})


def _pane_busy_excluding_menu(
    role: Any,
    *,
    pane_state_dir: Path,
    runner: Callable[..., Any],
    proc_root: Path,
    process_table_reader: Callable[[], list[Any]] | None = None,
) -> bool:
    """True if the role's pane is busy with real work (live turn or child work), ignoring only the stuck menu."""
    from scripts import team_launcher as launcher
    from scripts.ticket_board import claude_background_session as cbs, notify_listener as nl, pane_activity_gate as gate_mod

    gate = nl.PaneActivityGate(
        state_store=nl.PaneHookStateStore(pane_state_dir),
        client_activity_runner=runner,
        cursor_position_runner=runner,
        capture_pane_runner=runner,
        pane_pid_runner=runner,
        process_table_reader=process_table_reader or (lambda: gate_mod.read_process_table(proc_root=proc_root)),
        role_runtimes={role.role: launcher._command_name(role.cli[0])},
    )
    gate.role_targets = {role.role: role.target}
    gate.proc_root = proc_root
    if gate.is_busy(role.target):
        trace = gate.last_trace(role.target)
        if trace is None or trace.reason not in RECOVERABLE_PROMPT_REASONS:
            return True
    # Independently check live descendant / detached background child work under the pane.
    pane_pid = launcher.pane_pid_for_role(role, runner=runner)
    if pane_pid:
        table = list(process_table_reader() if process_table_reader is not None else gate_mod.read_process_table(proc_root=proc_root))
        sample = nl.descendant_work_sample(int(pane_pid), table)
        if getattr(sample, "observed", False) and (
            getattr(sample, "detached", None) or getattr(sample, "descendants", None)
        ):
            return True
    return False


def recover_agy_menu(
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
) -> dict[str, Any]:
    """Verify and restart one `agy` role with its conversation resumed; returns a JSON-serializable dict."""
    from scripts import launch_environment, provider_fallback_switch, role_restart, team_launcher as launcher
    from scripts.ticket_board import peer_identity

    root = proc_root or peer_identity.PROC_ROOT
    known = {r.role: r for r in config.roles}
    if role_name not in known:
        return {"status": "refused", "role": role_name, "detail": f"unknown role {role_name}"}
    role = known[role_name]
    if role.role == "director":
        return {"status": "refused", "role": role.role, "transient": False, "detail": "director is never restarted automatically"}
    try:
        lock = role_restart._lock(config, role)
    except role_restart.Refused as exc:
        return {"status": "refused", "role": role.role, "transient": True, "detail": str(exc)}
    try:
        try:
            facts = role_restart.board_facts(config, role.role, opener=opener)
        except role_restart.Refused as exc:
            return {"status": "refused", "role": role.role, "transient": False, "detail": str(exc)}
        role_runner = launcher.role_process_runner_for(config, role, runner=runner)
        alive = role_runner(
            launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode == 0
        old_pane = role_restart._process(launcher.pane_pid_for_role(role, runner=role_runner), root) if alive else None
        try:
            role = provider_fallback_switch.running_role(
                config, role, registration=facts["registration"], pane=old_pane, opener=opener, proc_root=root)
        except (OSError, ValueError) as exc:
            return {"status": "refused", "role": role.role, "transient": True, "pane_killed": False,
                    "detail": f"the board did not say what {role.role} runs now ({exc})"}
        if launcher._command_name(role.cli[0]) != "agy":
            return {"status": "refused", "role": role.role, "transient": False, "pane_killed": False,
                    "detail": f"the board records {role.role} on {launcher._command_name(role.cli[0])}, not agy"}
        state_dir = pane_state_dir or launcher.default_pane_state_dir_for_user(
            config.run_as_user or launcher.current_user_name(), project=config.project
        )
        busy = alive and _pane_busy_excluding_menu(
            role,
            pane_state_dir=state_dir,
            runner=role_runner,
            proc_root=root,
            process_table_reader=process_table_reader,
        )
        reservation = facts.get("reservation")
        while_holding = (
            [str(reservation["ticket"])]
            if isinstance(reservation, dict) and reservation.get("ticket")
            else []
        )
        problems = role_restart.refusals(
            role, facts, pane=old_pane, busy=busy, while_holding=while_holding
        )
        session_dir = launcher.role_session_dir(config, role)
        if not problems:
            problems = [
                f"its replacement could not start: {why}"
                for why in role_restart.launch_preflight(
                    config, role, session_dir=session_dir, pane_state_dir=state_dir, role_runner=role_runner
                )
            ]
        if not problems:
            refusal = provider_fallback_switch._start_refusal(role, session_dir)
            problems = [refusal] if refusal else []
        if problems:
            return {"status": "refused", "role": role.role, "pane_killed": False, "detail": "; ".join(problems)}

        if old_pane is not None:
            role_runner(launcher.tmux_kill_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = clock() + role_restart.OLD_GONE_SECONDS
            while not role_restart.ended(old_pane[0], old_pane[1], root) and clock() < deadline:
                sleep(0.2)

        def session_alive() -> bool:
            return role_runner(
                launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ).returncode == 0

        def launch_and_register(mode: str) -> tuple[dict[str, Any] | None, str]:
            with launch_environment.applied():
                rc = (ensure or launcher.ensure_visible_role_session_for_viewer)(
                    role,
                    mode=mode,
                    session_dir=session_dir,
                    pane_state_dir=state_dir,
                    bin_user=config.run_as_user,
                    runner=role_runner,
                )
            if rc != 0:
                return None, f"replacement start exited {rc}"
            reg_row = role_restart._await_registration(
                config,
                role.role,
                old_pane,
                opener=opener,
                sleep=sleep,
                clock=clock,
                proc_root=root,
                session_alive=session_alive,
            )
            if reg_row is None:
                return None, "replacement pane did not register"
            return reg_row, ""

        row, first_err = launch_and_register("attach-or-start")
        if row is None:
            # Mirror role_restart's bounded second start so a transient launch failure does not leave the role dead.
            row, second_err = launch_and_register("reload" if session_alive() else "attach-or-start")
            if row is None:
                return {
                    "status": "failed",
                    "role": role.role,
                    "pane_killed": old_pane is not None,
                    "detail": f"{first_err}; second start: {second_err}",
                }
        role_restart.reconnect_slots(
            config, config_path=config_path, role_name=role.role, runner=runner, print_func=lambda _msg: None
        )
        return {
            "status": "restarted",
            "role": role.role,
            "resumed_conversation": launcher.session_id_for_role(role, session_dir) or "",
            "old_pid": old_pane[0] if old_pane else None,
            "new_pid": row.get("process_pid"),
        }
    finally:
        lock.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restart an agy role pane with conversation resumed (SYRD-1061).")
    parser.add_argument("project")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--role", required=True)
    args = parser.parse_args(argv)
    from scripts import team_launcher as launcher

    config = launcher.load_project_config(args.project, args.config)
    answer = recover_agy_menu(config, config_path=args.config, role_name=args.role)
    print(json.dumps(answer, sort_keys=True))
    return 0 if answer.get("status") == "restarted" else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
