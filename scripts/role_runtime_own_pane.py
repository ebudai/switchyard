"""`set-role-runtime` on the role whose own pane runs the command: a successor outside it finishes the switch (SYRD-1086).

sapi's Director moved itself to another model on 2026-12-23. The switch ended the Director's session in-process, the
command went with it, and the restart, the display and the rollback never ran: no Director for 21 minutes.
`restart-role` had met this before (SYRD-713), and its successor carries the switch too.

- **Whose pane** is the kernel's answer (`role_self_restart.own_pane_role`), never the caller's word.
- **What refuses.** The turn that runs this command is not the pane being busy, so `--force` is neither needed nor
  offered. Any other work in the pane is refused as `restart-role` refuses it, forced or not: the pane's end kills it.
- **The order** (`hand_over`). Everything that can fail does so while the pane still lives and can undo it: the
  successor is armed, the tenant's files are written, the replacement's start is checked against them, and the board
  is written last. From then on this pane may no longer write to the board -- its registration names the runtime it
  leaves -- so nothing that can fail follows but releasing the successor.
- **The successor** (`role_self_restart.run_successor`, told of the switch by its journal) ends the pane once this
  command has exited, starts the role on what was chosen, watches it as every switch does (`prove_worker`), and
  removes the journal. When it does not come up and only its model or effort changed, `put_back` restores the files
  and the role starts as it was. A change of runtime cannot be put back without the Director the switch ended; the
  role is reported stopped, with the command that starts it, and the journal stays.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping

if TYPE_CHECKING:
    from scripts.role_runtime import RuntimeJournal
    from scripts.team_launcher import ProjectConfig, RoleConfig


#: How long a board write that timed out is given to land: past the board's own 30 second wait for another apply.
LANDING_SECONDS = 35.0
LANDING_POLL_SECONDS = 1.0


def is_own(config: ProjectConfig, role: RoleConfig, *,
           runner: Callable[..., subprocess.CompletedProcess[Any]]) -> bool:
    """Whether this process runs in `role`'s own pane, by the kernel."""
    from scripts import role_self_restart

    return role_self_restart.own_pane_role(config, [role], runner=runner) is not None


def keeps_conversation(config: ProjectConfig, role: RoleConfig, runtime: str) -> bool:
    """Whether the role's successor on `runtime` is to resume the conversation the role is in."""
    from scripts import runtime_return_records
    from scripts import team_launcher as launcher

    return (launcher._role_cli_name(role) == runtime
            and runtime_return_records.is_own_record(role, launcher.role_session_dir(config, role))
            and not launcher._uses_fresh_session_per_ticket(role))


def blockers(config: ProjectConfig, role: RoleConfig, *, runtime: str,
             runner: Callable[..., subprocess.CompletedProcess[Any]]) -> list[str]:
    """Why the pane cannot be handed to a successor, found before anything changes: what it runs besides this command,
    which its end would kill, and a conversation its successor could not resume."""
    from scripts import role_restart, role_self_restart
    from scripts import team_launcher as launcher
    from scripts.ticket_board import peer_identity

    root = peer_identity.PROC_ROOT
    pane = launcher.pane_pid_for_role(role, runner=launcher.role_process_runner_for(config, role, runner=runner))
    others = [f"{pid} {role_restart._name(pid, root)}".strip() for pid in role_restart.other_work(pane, root)]
    why = [f"{role.role} is this command's own pane, which runs work besides it (pid {', '.join(others)}) that the "
           "switch would end; let it finish first"] if others else []
    unresumable = role_self_restart.conversation_blocker(config, role) if keeps_conversation(config, role, runtime) else ""
    return [*why, unresumable] if unresumable else why


def landed(read_workflow: Callable[[], tuple[Mapping[str, Any], int]], role_name: str, runtime: str,
           expected_revision: int, error: BaseException) -> dict[str, Any] | None:
    """The workflow write that failed here with `error`, when the board took it all the same; None when it did not.

    Putting the files back under a board that declares the new runtime would leave a live Director the board refuses.
    A write that timed out may land after it, so the board is read again for a while before it is taken as refused.
    """
    from scripts.role_runtime import _declared_runtime

    timed_out, cause = False, error
    while cause is not None and not timed_out:
        timed_out, cause = isinstance(cause, TimeoutError), cause.__cause__ or cause.__context__
    deadline = time.monotonic() + (LANDING_SECONDS if timed_out else 0)
    while True:
        try:
            now, revision = read_workflow()
        except (Exception, SystemExit):  # noqa: BLE001 - unreadable now is not an answer either way
            now, revision = None, 0
        if revision > expected_revision and _declared_runtime(now, role_name) == runtime:
            return {"revision": revision}
        if time.monotonic() >= deadline:
            return None
        time.sleep(LANDING_POLL_SECONDS)


def hand_over(
    config: ProjectConfig,
    role: RoleConfig,
    *,
    config_path: Path,
    runtime: str,
    model: str | None,
    effort: str | None,
    compact_at: str | None = None,
    document: Mapping[str, Any],
    board: Any,
    read_workflow: Callable[[], tuple[Mapping[str, Any], int]],
    expected_revision: int,
    journal: RuntimeJournal,
    journal_path: Path,
    pane_state_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    print_func: Callable[[str], None],
) -> str:
    """Record the switch and hand the pane to its successor; its transaction. Raises having undone everything."""
    from scripts import interrupted_switch, role_restart, role_self_restart, runtime_projection, vm_placement
    from scripts import team_launcher as launcher
    from scripts.role_runtime import RoleRuntimeRefusal
    from scripts.stopped_project_model_repair import remove_journal

    def refuse(why: str) -> RoleRuntimeRefusal:
        remove_journal(journal_path, journal.owner_user, print_func)
        return RoleRuntimeRefusal(f"switchyard: {role.role} still runs what it ran, and its pane was not ended: {why}")

    problem = role_self_restart.arm_successor(config, role, config_path=config_path, runner=runner,
                                              switch_journal=str(journal_path), resume=keeps_conversation(config, role, runtime),
                                              print_func=print_func)
    if problem:
        raise refuse(problem)
    successor = role_self_restart.armed_successor(config, role)
    try:
        updated = runtime_projection.write_runtime_projection(
            config, config_path=config_path, role_name=role.role, runtime=runtime, runner=runner, model=model,
            effort=effort, compact_at=compact_at, document=document, journal=journal, journal_path=journal_path)
        journal.record("projection")
        journal.write(journal_path)
        chosen = launcher._role_by_name(updated, role.role)
        unstartable = role_restart.launch_preflight(
            updated, chosen, session_dir=launcher.role_session_dir(updated, chosen), pane_state_dir=pane_state_dir,
            role_runner=launcher.role_process_runner_for(updated, chosen, runner=runner))
        if unstartable:
            raise RuntimeError("its replacement could not start: " + "; ".join(unstartable))
        # The successor is the one to finish this from here, so the journal is in flight while it lives.
        journal.writer = interrupted_switch.writer_identity(successor.child.pid)
        if journal.writer == (0, 0):
            raise RuntimeError(f"its successor ended before it was released; see {successor.log}")
        try:
            applied = board.configure_workflow(document, expected_revision=expected_revision, dry_run=False)
        except Exception as exc:  # noqa: BLE001 - raised again unless the board has it
            applied = landed(read_workflow, role.role, runtime, expected_revision, exc)
            if applied is None:
                raise
    except BaseException as exc:  # noqa: BLE001 - an interrupt too: the pane is alive and everything can be undone
        role_self_restart.release_armed(config, None, print_func=print_func)
        if journal.previous_projection:
            try:
                runtime_projection.put_back(journal, journal.previous_workflow_document)
            except (Exception, SystemExit) as failed:  # noqa: BLE001 - said, with the journal that repairs it
                raise RoleRuntimeRefusal(
                    f"switchyard: {role.role}'s pane was not ended, but its files could not be put back ({failed}) "
                    f"after the switch failed: {exc}. The exact prior state is in {journal_path}.") from exc
        if not isinstance(exc, (Exception, SystemExit)):
            remove_journal(journal_path, journal.owner_user, print_func)
            raise
        raise refuse(str(exc)) from exc
    journal.applied_workflow_revision = int((applied or {}).get("revision") or 0)
    journal.record("workflow")
    journal.write(journal_path)
    problem = role_self_restart.release_armed(config, role, print_func=print_func)
    if problem:
        raise RoleRuntimeRefusal(
            f"switchyard: {role.role}'s switch to {runtime} is recorded, but {problem}. Restart it from outside its "
            f"pane to finish: `{vm_placement.operator_restart_command(config.project, role.role)}`"
            f"{vm_placement.on_the_host(config.project)}")
    return successor.transaction


class Switch:
    """What the successor does for a switch, beside ending and starting the pane: its journal, its role's records."""

    def __init__(self, journal_path: str) -> None:
        self.path = Path(journal_path)
        self.journal: RuntimeJournal | None = None

    def begin(self) -> str:
        """After its release: the journal as the command left it. '' or why the pane must not be ended."""
        from scripts import interrupted_switch

        self.journal = interrupted_switch.load(self.path)
        if self.journal is None or not {"projection", "workflow"} <= set(self.journal.steps_applied):
            return f"the switch's journal {self.path} does not say it was recorded"
        return ""

    # From here the pane is ending, and only this process is left to start the role: what goes wrong is said, never
    # raised.

    def _said(self, what: str, act: Callable[[], None], print_func: Callable[[str], None]) -> bool:
        try:
            act()
            return True
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            print_func(f"switchyard: {what}: {exc}")
            return False

    def _write(self, print_func: Callable[[str], None]) -> None:
        self._said(f"the switch's journal {self.path} could not be written", lambda: self.journal.write(self.path),
                   print_func)

    def ended(self, print_func: Callable[[str], None]) -> None:
        self.journal.record("worker_stopped")
        self._write(print_func)

    def set_aside_records(self, config: ProjectConfig, role: RoleConfig, *, print_func: Callable[[str], None]) -> None:
        """The old pane is gone, its last hook with it: what another runtime recorded is set aside."""
        from scripts import team_launcher as launcher
        from scripts.stopped_project_model_repair import clear_role_records

        self._said(f"{role.role}'s old session record could not be set aside", lambda: clear_role_records(
            config, role, keep_own=True, pane_state_dir=launcher.default_pane_state_dir_for_user(
                config.run_as_user or launcher.current_user_name(), project=config.project)), print_func)

    def keep_conversation(self, config: ProjectConfig, role: RoleConfig, *, print_func: Callable[[str], None]) -> None:
        """The conversation the role was in stays its record through a start that failed."""
        from scripts import runtime_return_records
        from scripts import team_launcher as launcher

        self._said(f"{role.role}'s conversation could not be recorded again", lambda: runtime_return_records.put_record_back(
            role, launcher.role_session_dir(config, role), self.journal.conversation_record), print_func)

    def problem(self, config: ProjectConfig, role: RoleConfig, *,
                runner: Callable[..., subprocess.CompletedProcess[Any]]) -> str:
        """'' when the started role is the declared runtime, running, registered and staying up."""
        from scripts import runtime_handover

        try:
            runtime_handover.prove_worker(config, role, runner=runner, handover=runtime_handover.RuntimeHandover())
        except RuntimeError as exc:
            return str(exc)
        return ""

    def put_back(self, print_func: Callable[[str], None]) -> bool:
        """The files as they were, when nothing but them says what the role runs; False when the board says it too."""
        from scripts import runtime_projection
        from scripts.role_runtime import _declared_runtime

        journal = self.journal
        if journal.requested_runtime != journal.previous_runtime or _declared_runtime(
                journal.previous_workflow_document, journal.role) not in (None, journal.previous_runtime):
            return False
        return self._said("the switch could not be undone", lambda: runtime_projection.put_back(
            journal, journal.previous_workflow_document), print_func)

    def done(self, print_func: Callable[[str], None]) -> None:
        from scripts.stopped_project_model_repair import remove_journal

        self._said(f"the finished switch's journal {self.path} could not be removed",
                   lambda: remove_journal(self.path, self.journal.owner_user, print_func), print_func)

    def left(self, why: str, recover: str, print_func: Callable[[str], None]) -> None:
        """The role is down: what an operator reading the journal needs. The successor is done with the switch here."""
        self.journal.rollback_problems = [why]
        self.journal.recovery = f"{self.journal.role} is stopped. `{recover}` starts it on what is configured now."
        # Start time 0 is no process's: the switch is not in flight while this one is still on its way out (SYRD-1144).
        self.journal.writer = (self.journal.writer[0], 0)
        self._write(print_func)
