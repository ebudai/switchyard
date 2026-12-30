"""Starting and stopping a role's tmux session.

- `_start_role_session` starts one role's session on its owner's tmux
  server, first dropping any real-time priority or negative nice this process
  inherited from whoever launched it (SYRD-895, `tenant_limits`). The pane runs the role's CLI either fresh for each ticket
  (`_uses_fresh_session_per_ticket`) or resuming its recorded provider
  session. Before the session starts it seeds the pane's idle state, clears
  the previous session record, and records a resume that has not yet been
  verified (`record_unverified_resume_for_role`).
- `_start_role_sessions_without_a_window` restarts every role's session with
  no viewer window, as the identities cutover does.
- `stop_role_sessions` stops them.
- `tmux_has_session_by_name_args` and `tmux_kill_session_by_name_args` build
  the argv that asks for a session by exact name, and kills it.

Everything a start needs is read from `scripts/team_launcher.py` when a
function runs: the resume checks and their timeouts, the tmux session argv,
the pane launcher and command, the role's process runner, session records,
paths and idle state. So the suites' patches on the launcher reach it. The
suites also patch `_start_role_sessions_without_a_window` and
`stop_role_sessions` there, and their callers reach them there.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-312). `team_launcher`
imports this module at its top and still exports every name callers read there.
This module never imports `team_launcher` at its top.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from scripts.ticket_board.tmux_target import exact_tmux_target

if TYPE_CHECKING:
    from scripts.team_launcher import ProjectConfig, RoleConfig


def record_unverified_resume_for_role(role: RoleConfig, session_dir: Path, session_id: str) -> None:
    from scripts import team_launcher as launcher

    launcher._write_private_json_atomic(
        session_dir / f"{launcher.session_file_name(role.target)}.resume_timeout",
        {
            "reason": "resume_startup_timeout",
            "session_id": session_id,
            "target": role.target,
            "updated_at": time.time(),
        },
    )


def _uses_fresh_session_per_ticket(role: RoleConfig) -> bool:
    return role.fresh_session_per_ticket


def tmux_has_session_by_name_args(session: str) -> list[str]:
    return ["tmux", "has-session", "-t", exact_tmux_target(session)]


def tmux_kill_session_by_name_args(session: str) -> list[str]:
    return ["tmux", "kill-session", "-t", exact_tmux_target(session)]


def _disarm_startup_capture(
    role: RoleConfig,
    capture: Path | None,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> None:
    """A session that stays up stops being armed; a failure to disarm never fails the start."""
    if capture is None:
        return
    from scripts import startup_capture

    try:
        runner(startup_capture.disarm_args(role.tmux_session), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def _report_startup_exit(role: RoleConfig, capture: Path | None) -> None:
    from scripts import startup_capture

    line = startup_capture.report(role.role, capture)
    if line:
        print(line, file=sys.stderr)


#: The longest a pane's registrar is waited for: its own board connection gives up after 10 seconds.
REGISTRAR_HANDOVER_SECONDS = 12.0


def _registration_refused(
    role: RoleConfig,
    capture: Path | None,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> str:
    """Why the board refused the new pane's registration -- said once its pane has closed -- or "" (SYRD-767).

    A pane on a process-authority board runs `ticket-board-register-runtime` first, which execs the CLI only once the
    board has registered it. Until it has, the CLI's name is already on the pane's command line, so a start check
    that looked for it passed at once, disarmed the capture, and the refusal that closed the pane a moment later went
    unrecorded and was read as a failed resume. So a start waits here for the registrar to hand over -- or for its
    pane to close, when the capture holds the registrar's own `runtime registration refused` line.
    """
    from scripts import startup_capture
    from scripts import team_launcher as launcher
    from scripts.role_command import role_registers_runtime

    if not role_registers_runtime(role):
        return ""
    from scripts.tmux_session_argv import expected_live_commands

    cli = expected_live_commands(role)
    deadline = time.monotonic() + REGISTRAR_HANDOVER_SECONDS
    while time.monotonic() < deadline:
        if runner(launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            reason = startup_capture.registration_refusal(capture)
            return (f"team-launcher: the board refused {role.role}'s new pane ({reason}), so its CLI never started; "
                    "its recorded conversation is kept") if reason else ""
        pane = launcher.pane_pid_for_role(role, runner=runner)
        # Handed over only once the CLI itself runs: a process whose program -- or the script its interpreter runs --
        # is the CLI, which the registrar becomes only once the board has registered the pane. Never a name on a
        # shell's `-c` line or after the registrar's `--`, and never the registrar merely not seen yet: a shell that
        # forks (fish) has not always started it at the first look.
        programs = [{Path(arg).name for arg in argv[:2]} for argv in launcher.process_tree_argvs(pane)] if pane > 0 else []
        if any(names & cli for names in programs):
            return ""
        time.sleep(launcher.RESUME_STARTUP_POLL_SECONDS)
    return ""


def _decided(role: RoleConfig, session_dir: Path, entry: str, event: str, message: str = "", session_id: str = "") -> None:
    """Print what a start decided, if it says anything, and keep it in the pane's resume history (SYRD-569)."""
    from scripts.resume_history import record_resume_decision

    if message:
        print(message, file=sys.stderr)
    from scripts.fresh_start_note import noted

    noted(role, session_dir, event, session_id, message)  # SYRD-950: before this start's own entry is written
    record_resume_decision(role, session_dir, event, entry=entry, session_id=session_id, detail=message)


def _start_role_session(
    role: RoleConfig,
    *,
    session_dir: Path,
    pane_state_dir: Path,
    prefer_resume: bool,
    seed_source: str,
    post_start_verifier: Callable[[], bool] | None = None,
    bin_user: str = "",
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    startup_capture: bool = False,
    fresh_if_unrecorded: bool = False,
) -> int:
    from scripts import team_launcher as launcher
    from scripts.hermes_local_profile import start_refusal
    from scripts.tenant_limits import drop_inherited_scheduling

    # SYRD-895: before any tmux command that could start the owner's tmux server, which every pane inherits from:
    # never the launching user's real-time priority or negative nice (the User's @audio rtprio 99 reached every pane).
    drop_inherited_scheduling()
    # SYRD-693: a local role whose service is stopped (it stops itself once idle) would exit at once, which
    # reads below as a failed resume and sets its conversation aside; it is refused first, changing nothing.
    refusal = start_refusal(role)
    if refusal:
        _decided(role, session_dir, seed_source, "local_model_unavailable", refusal)
        return 1
    # SYRD-622: back on a runtime it left, the role resumes the conversation it left it with.
    from scripts.runtime_return_records import settle_return_record

    settle_return_record(role, session_dir, resume=prefer_resume)
    if prefer_resume:
        # SYRD-569: the last conversation may be recorded in the project's shared store.
        from scripts.stranded_session_records import adopt_stranded_session_record

        adopt_stranded_session_record(role, session_dir)
        # SYRD-622: agy may have opened the role's conversation without a hook to record it.
        from scripts.agy_last_conversation import adopt_agy_last_conversation

        adopt_agy_last_conversation(role, session_dir)
        # SYRD-694: a conversation the control role explicitly adopted becomes its record once, at this start.
        from scripts.conversation_adoption import install_adopted_record

        install_adopted_record(role, session_dir, seed_source)
    recovery = None
    declared = role  # its home follows the declaration, not this launch's resume (SYRD-693)
    if prefer_resume and _uses_fresh_session_per_ticket(role):
        # SYRD-626: a launch is not a ticket boundary; the board says what this role's work needs.
        from dataclasses import replace

        from scripts import role_context_recovery

        recovery = role_context_recovery.prepare(role, session_dir, entry=seed_source,
                                                 fresh_if_unrecorded=fresh_if_unrecorded)
        if recovery is not None and recovery.action == "refuse":
            return 1
        if recovery is not None and recovery.action == "fresh":
            prefer_resume = False
        if recovery is not None and recovery.action == "resume":
            role = replace(role, fresh_session_per_ticket=False)  # this launch resumes; the next ticket still clears
    session_id = launcher.session_id_for_role(role, session_dir) if prefer_resume else ""
    if not prefer_resume and recovery is None:
        _decided(role, session_dir, seed_source, "fresh_requested")
    if prefer_resume and not session_id:
        _decided(role, session_dir, seed_source, "no_record",
                 f"team-launcher: no recorded session id for {role.role}; starting fresh session")
        prefer_resume = False
    if prefer_resume and _uses_fresh_session_per_ticket(role):
        _decided(role, session_dir, seed_source, "fresh_per_ticket",
                 f"team-launcher: {role.role} is configured for fresh sessions per ticket; "
                 "starting a fresh session instead of inheriting the previous ticket context", session_id)
        prefer_resume = False
    if prefer_resume:
        from scripts.hermes_role_config import boundary_cutover

        if boundary_cutover(declared, session_dir=session_dir):
            # SYRD-693: its conversation was held with Hermes memory and session search open.
            _decided(role, session_dir, seed_source, "ticket_boundary_cutover",
                     f"team-launcher: {role.role} starts fresh: its recorded Hermes conversation predates its closed "
                     "ticket boundary, so it is set aside, not resumed", session_id)
            prefer_resume = False
    if prefer_resume:
        # SYRD-638: another role's conversation is set aside with its reason, never resumed.
        from scripts.session_provenance import refuse_foreign

        prefer_resume = not refuse_foreign(role, session_id, session_dir, seed_source)
    if prefer_resume:
        preflight_ok, preflight_message = launcher._resume_preflight_allows_attempt(role, session_id, session_dir=session_dir)
        if not preflight_ok:
            _decided(role, session_dir, seed_source, "preflight_refused", preflight_message, session_id)
            prefer_resume = False
    if not prefer_resume:
        launcher.clear_session_record_for_role(role, session_dir)
    launcher.prepare_hermes_home_for_role(declared, session_dir=session_dir)
    # SYRD-532: a command that exits during startup keeps its last lines. Asked for by the detached start `worker-pool
    # start` runs, and armed for every pane that registers with its board first (SYRD-767): the board can refuse it
    # and close it before its CLI ever runs, which a restart's start did on syrd with nothing left to say why.
    from scripts.role_command import role_registers_runtime

    armed = startup_capture or role_registers_runtime(role)
    from scripts import startup_capture as capture_module

    capture_file = capture_module.capture_path(session_dir, launcher.session_file_name(role.target))
    capture = capture_module.prepare(capture_file) if armed else None
    start_proc = runner(
        [
            *launcher.tmux_new_session_args(
                role,
                session_dir=session_dir,
                pane_state_dir=pane_state_dir,
                resume=prefer_resume,
                bin_user=bin_user,
            ),
            *capture_module.arm_args(role.tmux_session, capture),
        ]
    )
    if start_proc.returncode != 0:
        _decided(role, session_dir, seed_source, "start_failed",
                 session_id=session_id if prefer_resume else "")
        return int(start_proc.returncode)
    refused = _registration_refused(role, capture, runner=runner)
    if refused:
        # The CLI never ran, so neither its conversation nor a fresh one is at fault: nothing is set aside.
        _decided(role, session_dir, seed_source, "registration_refused", refused,
                 session_id=session_id if prefer_resume else "")
        _report_startup_exit(role, capture)
        return 1
    if not prefer_resume:
        if post_start_verifier is not None and not post_start_verifier():
            launcher.clear_pane_idle_state_for_role(role, pane_state_dir=pane_state_dir)
            _decided(role, session_dir, seed_source, "fresh_not_live",
                     f"team-launcher: role {role.role} did not leave a live {role.tmux_session} session")
            _report_startup_exit(role, capture)
            return 1
        _disarm_startup_capture(role, capture, runner=runner)
        configure_result = launcher.configure_tmux_session_options(role.tmux_session, runner=runner)
        if configure_result != 0:
            return configure_result
        launcher.clear_unverified_resume_for_role(role, session_dir)
        launcher.seed_initial_pane_idle_state(role, pane_state_dir=pane_state_dir, source=seed_source)
        _decided(role, session_dir, seed_source, "fresh_started")
        return 0
    resume_status = launcher._resume_launch_status(role, runner=runner)
    if resume_status == launcher.RESUME_LAUNCH_VERIFIED and (post_start_verifier is None or post_start_verifier()):
        _disarm_startup_capture(role, capture, runner=runner)
        configure_result = launcher.configure_tmux_session_options(role.tmux_session, runner=runner)
        if configure_result != 0:
            return configure_result
        launcher.clear_unverified_resume_for_role(role, session_dir)
        launcher.seed_initial_pane_idle_state(role, pane_state_dir=pane_state_dir, source=seed_source)
        _decided(role, session_dir, seed_source, "resumed", session_id=session_id)
        return 0
    if resume_status == launcher.RESUME_LAUNCH_TIMEOUT:
        _disarm_startup_capture(role, capture, runner=runner)
        configure_result = launcher.configure_tmux_session_options(role.tmux_session, runner=runner)
        if configure_result != 0:
            return configure_result
        record_unverified_resume_for_role(role, session_dir, session_id)
        _decided(role, session_dir, seed_source, "resume_unverified",
                 f"team-launcher: resume for {role.role} using session {session_id} was not verified within "
                 f"{launcher.RESUME_STARTUP_TIMEOUT_SECONDS:g}s; leaving tmux session and session record intact",
                 session_id)
        return 0
    _decided(role, session_dir, seed_source, "resume_failed",
             f"team-launcher: resume failed for {role.role} using session {session_id}; falling back to fresh session",
             session_id)
    _report_startup_exit(role, capture)
    if runner(launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        kill_proc = runner(launcher.tmux_kill_session_args(role))
        if kill_proc.returncode != 0:
            return int(kill_proc.returncode)
        # SYRD-1271: waits out a server this kill ended, which would refuse the new session below.
        runner(launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    launcher.clear_session_record_for_role(role, session_dir)
    launcher.prepare_hermes_home_for_role(declared, session_dir=session_dir)
    capture = capture_module.prepare(capture_file) if armed else None
    fresh_proc = runner(
        [
            *launcher.tmux_new_session_args(
                role,
                session_dir=session_dir,
                pane_state_dir=pane_state_dir,
                resume=False,
                bin_user=bin_user,
            ),
            *capture_module.arm_args(role.tmux_session, capture),
        ]
    )
    if fresh_proc.returncode != 0:
        _decided(role, session_dir, seed_source, "fallback_start_failed")
        return int(fresh_proc.returncode)
    if post_start_verifier is not None and not post_start_verifier():
        launcher.clear_pane_idle_state_for_role(role, pane_state_dir=pane_state_dir)
        _decided(role, session_dir, seed_source, "fallback_not_live",
                 f"team-launcher: role {role.role} did not leave a live {role.tmux_session} session after resume fallback")
        _report_startup_exit(role, capture)
        return 1
    _disarm_startup_capture(role, capture, runner=runner)
    configure_result = launcher.configure_tmux_session_options(role.tmux_session, runner=runner)
    if configure_result != 0:
        return configure_result
    launcher.clear_unverified_resume_for_role(role, session_dir)
    launcher.seed_initial_pane_idle_state(role, pane_state_dir=pane_state_dir, source=f"{seed_source}.fallback")
    _decided(role, session_dir, seed_source, "fallback_started",
             f"team-launcher: started fresh session for {role.role} after resume fallback")
    return 0


def _start_role_sessions_without_a_window(
    config: ProjectConfig,
    *,
    config_path: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> int:
    """Bring each role's session back under its own account, opening no window.

    The display slots already exist and are reconnected in place; relaunching
    the project instead opens a second six-pane window and stacks two status
    bars on the tenant that is mid-cutover (SYRD-45).
    """
    from scripts import team_launcher as launcher

    failures = 0
    for role in config.roles:
        result = runner(
            launcher.pane_command_args(
                config.project,
                role,
                config_path=config_path,
                mode="attach-or-start",
                script_path=launcher.switchyard_pane_launcher_for(config),
                skip_launcher_check=True,
                no_attach=True,
                run_as_user=launcher.role_run_as_user(config, role),
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            failures += 1
    return 1 if failures else 0


def stop_role_sessions(
    config: ProjectConfig,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    print_func: Callable[[str], None] = print,
) -> int:
    """Stop the workers and nothing else, leaving the presentation standing.

    A display slot is a frame around a worker, not the worker: its pane keeps
    running after the session it proxies goes away, says so, and is re-pointed
    when the worker comes back. So a transaction that only needs the workers
    quiescent must stop only the workers. Taking the whole presentation down
    with them destroys the window the tenant was actually looking at, and
    nothing in the restart path opens a replacement -- re-pointing slots that
    no terminal displays leaves every session attached to a viewer nobody can
    see (SYRD-65).
    """
    from scripts import team_launcher as launcher
    from scripts import role_self_restart

    exit_code = 0
    # The caller's own pane last: ending it ends this process, so everything else is stopped first (SYRD-713).
    own = role_self_restart.own_pane_role(config, config.roles, runner=runner)
    for role in role_self_restart.last(config.roles, own):
        role_runner = launcher.role_process_runner_for(config, role, runner=runner)
        exists = role_runner(launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        if not exists:
            print_func(f"already stopped {role.role}: {role.tmux_session}")
            continue
        result = role_runner(launcher.tmux_kill_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if result.returncode != 0:
            reason = launcher._proc_failure_reason(result, f"tmux kill-session failed with exit {result.returncode}")
            print_func(f"failed to stop {role.role}: {role.tmux_session}: {reason}")
            exit_code = exit_code or int(result.returncode)
            continue
        print_func(f"stopped {role.role}: {role.tmux_session}")
    return exit_code
