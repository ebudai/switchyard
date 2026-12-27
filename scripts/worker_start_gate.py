"""What a worker-pool start refuses, asked by start and, before it stops anything, by restart (SYRD-635).

A restart stops the live worker and then starts it. When the start half was
going to be refused, the stop left the worker down for nothing: the Director
asked for a fresh worker and got none. So restart asks this first, and a
refusal leaves the worker exactly as it was.

It also asks what to start again (SYRD-1217). A worker on a fallback restarts on
it, as `restart-role` does (SYRD-1184); its launcher entry names the program the
board moved it away from. When the board does not say, nothing is stopped.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable, Sequence


def start_refusal(pool, member: str, *, readiness: Sequence[Any], config_path: Path, force: bool) -> tuple[Any, str]:
    """(the member's readiness, why starting it would be refused, or "")."""
    from scripts.worker_pool import PREPARATION_BLOCKERS, prepare_role_command

    state = next((candidate for candidate in readiness if candidate.role == member), None)
    if state is None:
        raise ValueError(f"{member} is not a live member of the {pool.name} pool")
    if not state.blockers or force:
        return state, ""
    detail = "; ".join(state.blockers)
    if any(blocker in state.blockers for blocker in PREPARATION_BLOCKERS):
        # Preparation is its own supported step; start does not do it.
        detail += f". Prepare it first, then start it again: {prepare_role_command(config_path, member)}"
    return state, detail


def restart_on(config: Any, pool, member: str, *, readiness: Sequence[Any], config_path: Path, force: bool = False,
               pane_state_dir: Path | None = None, runner: Callable[..., Any] | None = None,
               **_start: Any) -> tuple[Any, str]:
    """(the fallback role a restart starts instead of the launcher entry, or None; why nothing may be stopped, or "")."""
    from scripts import provider_fallback_switch as fallbacks, role_restart, team_launcher as launcher
    from scripts.ticket_board import peer_identity

    refused = start_refusal(pool, member, readiness=readiness, config_path=config_path, force=force)[1]
    if refused:
        return None, refused
    role = launcher._role_by_name(config, member)
    said = fallbacks.board_reader(config)()
    if said is None:
        return None, "the board did not say what it runs, a fallback or its own program"
    registered, recorded = said
    role_runner = launcher.role_process_runner_for(config, role, runner=runner or subprocess.run)
    pane = role_restart._process(launcher.pane_pid_for_role(role, runner=role_runner), peer_identity.PROC_ROOT)
    runs = fallbacks.running_role(config, role, registration=registered.get(member), pane=pane,
                                  fallback_only=True, recorded=recorded)
    if runs is role:
        return None, ""
    on = f"the board records it on a fallback ({launcher._command_name(runs.cli[0])} / {runs.model})"
    owner = launcher.role_run_as_user(config, role)
    if owner and launcher.current_user_name() != owner:
        return None, f"{on}, which only {owner}'s account can start: run this as {owner}"
    session_dir = launcher.role_session_dir(config, runs)
    problems = role_restart.launch_preflight(
        config, runs, session_dir=session_dir, role_runner=role_runner,
        pane_state_dir=pane_state_dir or launcher.default_pane_state_dir_for_user(owner, project=config.project))
    problems += [refusal] if (refusal := fallbacks._start_refusal(runs, session_dir)) else []
    return runs, f"{on}, and that could not start: {'; '.join(problems)}" if problems else ""


def start_on(config: Any, runs: Any, *, pane_state_dir: Path, runner: Callable[..., Any]) -> subprocess.CompletedProcess:
    """Start the worker's fallback pane, as `pane attach-or-start` starts a launcher entry's."""
    from scripts import launch_environment, role_pane_entry, team_launcher as launcher

    with launch_environment.applied():  # never the caller's pane identity (SYRD-752)
        code = role_pane_entry.run_detached_role(
            runs, mode="attach-or-start", session_dir=launcher.role_session_dir(config, runs),
            pane_state_dir=pane_state_dir, bin_user=config.run_as_user,
            runner=launcher.role_process_runner_for(config, runs, runner=runner))
    return subprocess.CompletedProcess([], code)
