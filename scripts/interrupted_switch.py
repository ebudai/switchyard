"""A `set-role-runtime` that was cut off part-way, finished from its journal (SYRD-1086).

sapi's Director switched its own model, the switch ended the pane it ran in, and the command died with it: its journal
stopped at `worker_stopped`, and nothing ever read it again. A switch of another role is cut off the same way when the
pane it runs in ends. What is left is decided from three things: what the journal says was asked for, how the role is
configured now (`runtime_projection.configured`), and what the board declares, the one half only the Director may write:

- the board declares the runtime asked for: the switch goes forward. A tenant projection not written yet, or only in
  part, is written; the role then starts on it like any other.
- the board still declares the runtime the role had: the switch never reached it, so what it wrote is put back.
- the switch was undone already, and only its journal stayed, because a later step of the undo failed: the journal goes.
- the board declares a third runtime, or the role is configured as neither: somebody decided since, and it goes too.

Only a role configured as the switch asked is ever said to have finished it, and an undo touches this role's part of
the files and nothing written there since.

`switchyard start` does that before it launches anything (`before_launch`) and removes the journal once the role runs
(`after_launch`); `restart-role` and `present ... recover` do once they have the role back (`settled`); and the same
`set-role-runtime` run again takes up a journal it finds (`left_by`): it restarts a role still running what it ran
before, and starts one the switch had stopped.

The journal is the tenant's own file, and it names files to write, so root never reads one: a command running as root
for the project has this module run as the project's account (`_as_owner`).

A journal names the process writing it, by pid and start time. While that process lives the switch is in flight, and
nothing here touches it. A successor that gives a switch up writes start time 0 before it says so, and may then exit. `rebind-director` keeps its journal under the same name without one: an undo that must never
start the held runtime again (SYRD-738), and nothing here touches that either.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping

if TYPE_CHECKING:
    from scripts.role_runtime import RuntimeJournal
    from scripts.team_launcher import ProjectConfig, RoleConfig


def writer_identity(pid: int | None = None) -> tuple[int, int]:
    """A process as the kernel identifies it: (pid, start time); this one by default. (0, 0) when it has gone."""
    from scripts.ticket_board import peer_identity

    process = peer_identity.read_process(os.getpid() if pid is None else pid)
    return (process.pid, process.start_time) if process is not None else (0, 0)


def in_flight(journal: RuntimeJournal) -> bool:
    """Whether another process is still carrying the switch out. This one is not: it is here, asking."""
    pid, start = journal.writer
    return pid not in (0, os.getpid()) and writer_identity(pid) == (pid, start)


def load(path: Path) -> RuntimeJournal | None:
    """The switch's journal at `path`, or None: absent, unreadable, or not one a switch wrote."""
    from scripts.role_runtime import JOURNAL_SCHEMA, RuntimeJournal

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != JOURNAL_SCHEMA:
        return None
    try:
        writer = tuple(int(part) for part in raw.get("writer") or ())
        if len(writer) != 2 or writer[0] <= 0:
            return None
        known = {item.name for item in fields(RuntimeJournal)}
        return RuntimeJournal(**{**{key: value for key, value in raw.items() if key in known},
                                 "writer": writer, "slots": tuple(raw.get("slots") or ())})
    except (TypeError, ValueError):
        return None


def _find(config: ProjectConfig, config_path: Path, role_name: str) -> tuple[Path, RuntimeJournal | None]:
    from scripts.role_runtime import journal_path_for

    path = journal_path_for(config, config_path=config_path, role_name=role_name)
    journal = load(path) if os.geteuid() != 0 else None  # never as root: see `_as_owner`
    # The configuration decides which files these are, never what the journal says of itself.
    same = journal is not None and (journal.project, journal.role, journal.config_path) == (
        config.project, role_name, str(config_path))
    return path, journal if same else None


def _as_owner(config: ProjectConfig, config_path: Path, role_names: list[str], action: str, *words: str,
              runner: Callable[..., subprocess.CompletedProcess[Any]], print_func: Callable[[str], None]) -> dict[str, Any]:
    """`action` run as the project's account, by a command running as root for it; what it answered, {} for nothing.

    Nothing is run when none of the roles has a journal. A journal that is there and could not be dealt with is said,
    with what finishes it, never passed over.
    """
    from scripts import team_launcher as launcher
    from scripts.role_runtime import journal_path_for

    paths = {name: journal_path_for(config, config_path=config_path, role_name=name) for name in role_names}
    left = {name: path for name, path in paths.items() if os.path.lexists(path)}
    if not left:
        return {}
    owner = config.run_as_user or launcher.current_user_name()
    try:
        done = runner(launcher._owner_command_args(owner, [
            sys.executable, "-I", "-B", str(Path(__file__).resolve()), action, config.project, "--config",
            str(config_path), *words]), stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd="/")
        *said, answer = str(done.stdout or "").splitlines() or [""]
        if done.returncode != 0:
            raise RuntimeError(f"exit {done.returncode}: {str(done.stderr or '').strip()[-300:]}")
        answer = json.loads(answer)
    except (OSError, ValueError, RuntimeError) as exc:
        print_func(f"switchyard: the interrupted switch of {', '.join(left)} was not looked at as {owner} ({exc}); "
                   f"it is recorded in {', '.join(map(str, left.values()))}. Finish it from the Director with the same "
                   "`switchyard set-role-runtime` again")
        return {}
    for line in said:
        print_func(line)
    return answer


def _remove(path: Path, journal: RuntimeJournal, print_func: Callable[[str], None]) -> None:
    from scripts.stopped_project_model_repair import remove_journal

    remove_journal(path, journal.owner_user, print_func)


def _again(journal: RuntimeJournal) -> str:
    """The command that asks for the same switch."""
    import shlex

    words = ["switchyard", "set-role-runtime", journal.project, journal.role, "--cli", journal.requested_runtime]
    for flag, value in (("--model", journal.requested_model), ("--effort", journal.requested_effort),
                        ("--compact-at", journal.requested_compact_at)):
        words += [] if value is None else [flag, value]
    return shlex.join(words)


def _asked(journal: RuntimeJournal) -> str:
    """What the switch asked for, in words: "claude" alone says nothing of a new effort."""
    chosen = [f"{name} {value or 'by default'}" for name, value in (
        ("model", journal.requested_model), ("effort", journal.requested_effort),
        ("compaction limit", journal.requested_compact_at)) if value is not None]
    return ", ".join([journal.requested_runtime, *chosen])


def pending(config: ProjectConfig, *, config_path: Path, role_name: str,
            runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run) -> bool:
    """Whether a new switch of this role takes up a cut-off one, or is refused by one still in flight."""
    from scripts.role_runtime import RoleRuntimeRefusal

    try:
        return left_by(config, config_path=config_path, role_name=role_name, runner=runner) is not None
    except RoleRuntimeRefusal:
        return True


def left_by(config: ProjectConfig, *, config_path: Path, role_name: str,
            runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run) -> RuntimeJournal | None:
    """The interrupted switch a new one of the same role takes up, or None. Refuses while that switch is in flight."""
    from scripts import runtime_projection
    from scripts import team_launcher as launcher
    from scripts.role_runtime import RoleRuntimeRefusal

    _path, journal = _find(config, config_path, role_name)
    if journal is None:
        return None
    if in_flight(journal):
        raise RoleRuntimeRefusal(f"switchyard: another switch of {role_name}, to {_asked(journal)}, is in "
                                 f"flight (pid {journal.writer[0]}); nothing was changed")
    # One that was undone, its role running, left nothing to take up.
    undone = "projection" in journal.steps_applied and runtime_projection.configured(journal) != "asked"
    return None if undone and _is_live(config, launcher._role_by_name(config, role_name), runner) else journal


@dataclass(frozen=True)
class Pending:
    """An interrupted switch whose configuration stands, and which only lacks its role running it."""

    role: str
    was_live: bool


def _is_live(config: ProjectConfig, role: RoleConfig, runner: Callable[..., subprocess.CompletedProcess[Any]]) -> bool:
    from scripts import team_launcher as launcher

    return launcher.role_process_runner_for(config, role, runner=runner)(
        launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def before_launch(
    config: ProjectConfig,
    *,
    config_path: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    workflow_reader: Callable[..., tuple[dict[str, Any], int]] | None = None,
    print_func: Callable[[str], None] = print,
) -> tuple[ProjectConfig, list[Pending]]:
    """Bring every interrupted switch's configuration to one side, forward or back, before any role starts from it.

    Returns the configuration as it then stands, and the switches that still need their role running.
    """
    from scripts import team_launcher as launcher

    if os.geteuid() == 0:
        answer = _as_owner(config, config_path, [role.role for role in config.roles], "before", runner=runner,
                           print_func=print_func)
        if answer.get("changed"):
            config = launcher.load_project_config(config.project, config_path)
        return config, [Pending(**item) for item in answer.get("pending") or []]
    pending, changed = _bring_to_one_side(config, config_path, runner=runner, workflow_reader=workflow_reader,
                                          print_func=print_func)
    return (launcher.load_project_config(config.project, config_path) if changed else config), pending


def _bring_to_one_side(
    config: ProjectConfig,
    config_path: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    workflow_reader: Callable[..., tuple[dict[str, Any], int]] | None,
    print_func: Callable[[str], None],
) -> tuple[list[Pending], bool]:
    """`before_launch`'s work: the switches still pending, and whether any file was written."""
    from scripts import role_runtime, runtime_projection
    from scripts.ticket_board.write_client import DEFAULT_BOARD_URL

    pending: list[Pending] = []
    changed = False
    document: Mapping[str, Any] | None = None
    for role in list(config.roles):
        path, journal = _find(config, config_path, role.role)
        if journal is None or in_flight(journal):
            continue
        asked, had, steps = journal.requested_runtime, journal.previous_runtime, set(journal.steps_applied)
        what = f"the switch of {role.role} to {_asked(journal)}, interrupted at {journal.started_at}"

        def drop(why: str, verb: str = "dropped") -> None:
            _remove(path, journal, print_func)
            print_func(f"switchyard: {verb} {what}: {why}")

        try:
            if document is None:
                document, _revision = (workflow_reader or role_runtime.workflow_document)(
                    board_url=config.board_url or DEFAULT_BOARD_URL)
            declared = role_runtime._declared_runtime(document, role.role)
            now = runtime_projection.configured(journal) if journal.previous_projection else "unwritten"
            if declared not in (None, asked, had):
                drop(f"the board has since declared {role.role} as {declared}")
                continue
            if now == "other":
                drop(f"{role.role} has been configured otherwise since, and stays so")
                continue
            if declared not in (None, asked):
                if runtime_projection.put_back(journal, document):
                    changed = True
                    drop(f"it had not reached the board. Ask again: `{_again(journal)}`", "undid")
                else:
                    drop(f"it changed nothing that still stands. Ask again: `{_again(journal)}`")
                continue
            if now == "before" and "projection" in steps and asked == had:
                drop(f"it was undone when it failed, and {role.role} is configured as before. Ask again: `{_again(journal)}`")
                continue
            if "projection" not in steps or now != "asked":
                if now == "unwritten" and not steps and asked == had:
                    drop(f"it had changed nothing. Ask again: `{_again(journal)}`")
                    continue
                runtime_projection.write_runtime_projection(
                    config, config_path=config_path, role_name=role.role, runtime=asked, runner=runner,
                    model=journal.requested_model, effort=journal.requested_effort,
                    compact_at=journal.requested_compact_at, document=document,
                    # What it finds is what an undo puts back, unless an earlier attempt recorded that already.
                    **({"journal": journal, "journal_path": path} if now == "unwritten" else {}))
                changed = True
                journal.record("projection")
                journal.write(path)
                print_func(f"switchyard: finished recording {what}")
            pending.append(Pending(role.role, _is_live(config, role, runner)))
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - one role's journal never keeps the project down
            print_func(f"switchyard: {what} could not be finished ({exc}); its journal is {path}. "
                       f"Ask again from the Director: `{_again(journal)}`")
    return pending, changed


def after_launch(
    config: ProjectConfig,
    pending: list[Pending],
    *,
    config_path: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    print_func: Callable[[str], None] = print,
) -> None:
    """Once the launch has started what was down: a role now running what the switch asked for ends its journal."""
    from scripts import team_launcher as launcher

    if pending and os.geteuid() == 0:
        _as_owner(config, config_path, [item.role for item in pending], "after", "--pending",
                  json.dumps([asdict(item) for item in pending]), runner=runner, print_func=print_func)
        return
    for item in pending:
        path, journal = _find(config, config_path, item.role)
        if journal is None or not _is_live(config, launcher._role_by_name(config, item.role), runner):
            continue  # the launch says why it is down, and the next one finishes this
        if item.was_live and "worker_stopped" not in journal.steps_applied:
            print_func(f"switchyard: {item.role} still runs what it ran before its interrupted switch to "
                       f"{_asked(journal)}; finish it from the Director: `{_again(journal)}`")
            continue
        _finished(path, journal, print_func)


def _finished(path: Path, journal: RuntimeJournal, print_func: Callable[[str], None]) -> None:
    _remove(path, journal, print_func)
    print_func(f"switchyard: finished the interrupted switch of {journal.role} to {_asked(journal)}: its session runs it")


def settled(
    config: ProjectConfig,
    *,
    config_path: Path,
    role_name: str,
    restarted: bool,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    print_func: Callable[[str], None] = print,
) -> None:
    """`role_name` was just brought back from the configuration as it stands: an interrupted switch that lacked only
    that is finished, and one that was undone is over. `restarted` says its session is new; one merely attached to is
    new only if the switch had already ended the one before it."""
    from scripts import runtime_projection

    if os.geteuid() == 0:
        _as_owner(config, config_path, [role_name], "settled", "--role", role_name,
                  *(["--restarted"] if restarted else []), runner=runner, print_func=print_func)
        return
    path, journal = _find(config, config_path, role_name)
    if journal is None or in_flight(journal) or "projection" not in journal.steps_applied:
        return
    try:
        now = runtime_projection.configured(journal)
    except (OSError, ValueError, SystemExit) as exc:  # the role is back; its journal is the lesser matter
        print_func(f"switchyard: the interrupted switch recorded in {path} was left as it is ({exc})")
        return
    if now != "asked":
        _remove(path, journal, print_func)
        print_func(f"switchyard: the interrupted switch of {role_name} to {_asked(journal)} is over: " + (
            f"it was undone, and {role_name} runs what it ran before" if now == "before"
            else f"{role_name} has been configured otherwise since, and runs that"))
    elif restarted or "worker_stopped" in journal.steps_applied:
        _finished(path, journal, print_func)


def main(argv: list[str] | None = None) -> int:
    """The same steps as the project's account, for a command running as root for it (`_as_owner`): what is said, a
    line each, then the answer as one line of JSON."""
    import argparse

    from scripts import team_launcher as launcher

    parser = argparse.ArgumentParser(description="Finish an interrupted set-role-runtime as the project's account.")
    parser.add_argument("action", choices=["before", "after", "settled"])
    parser.add_argument("project")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--pending", type=json.loads, default=[])
    parser.add_argument("--role", default="")
    parser.add_argument("--restarted", action="store_true")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print("switchyard: refused: an interrupted switch is finished as the project's account, never as root",
              file=sys.stderr)
        return 2
    config = launcher.load_project_config(args.project, args.config)
    answer: dict[str, Any] = {}
    if args.action == "before":
        pending, changed = _bring_to_one_side(config, args.config, runner=subprocess.run, workflow_reader=None,
                                              print_func=print)
        answer = {"pending": [asdict(item) for item in pending], "changed": changed}
    elif args.action == "after":
        after_launch(config, [Pending(**item) for item in args.pending], config_path=args.config)
    else:
        settled(config, config_path=args.config, role_name=args.role, restarted=args.restarted)
    print(json.dumps(answer))
    return 0


def recovery_for(journal: RuntimeJournal, observed: Mapping[str, Any]) -> str:
    """Guidance consistent with what was observed, naming only commands that run."""
    project, role = journal.project, journal.role
    board = observed.get("board_runtime")
    launcher = observed.get("launcher_runtime")
    facts = []
    facts.append(
        f"the board declares {role} as {board} at workflow revision {observed.get('board_revision')}"
        if "board_error" not in observed
        else f"the board could not be read ({observed['board_error']})"
    )
    facts.append(
        f"the launcher config names {launcher} (live_commands {observed.get('launcher_live_commands')})"
        if "launcher_error" not in observed
        else f"the launcher config could not be read ({observed['launcher_error']})"
    )
    check = observed.get("worker_check")
    if observed.get("worker_live") is False:
        facts.append("it has no live session")
    elif observed.get("worker_live") is True:
        shows = observed.get("worker_command") or "a command that could not be read"
        against = f" for {launcher}" if launcher else ""
        verdict = {
            "passes": f"it passes the start check{against}",
            "fails": f"it does not pass the start check{against}",
        }.get(check, "whether it passes the start check could not be decided"
                     + (f" ({observed['worker_error']})" if "worker_error" in observed else ""))
        facts.append(f"its session is live and shows {shows}; {verdict}")
    else:
        facts.append(f"its session could not be checked ({observed.get('worker_error', 'no role to check')})")
    stated = (
        f"The switch from {journal.previous_runtime} to {journal.requested_runtime} did not finish, and its "
        f"rollback stopped at the step that failed without changing anything after it. Now "
        + "; ".join(facts) + "."
    )
    if "board_error" in observed or "launcher_error" in observed or not board or not launcher:
        return stated + f" Read both before acting; the prior state is in this journal."
    if board == launcher:
        if observed.get("worker_live") is False:
            return stated + f" They agree; bring the worker up with `switchyard present {project} recover {role}`."
        if observed.get("worker_live") is True and check == "passes":
            return stated + " They agree, and the worker passes its start check; nothing needs repairing."
        look = f"`switchyard attach {project} {role}` shows what its session is running"
        if observed.get("worker_live") is True and check == "fails":
            # Recovery attaches to a live session rather than replacing it, so
            # it is not a repair for a worker the start check rejects.
            return stated + (
                f" They agree, but the live session is not a healthy {launcher} worker. Look before acting: "
                f"{look}; `switchyard present {project} recover {role}` would attach to that session, not "
                f"replace it, so it only helps once the session has been stopped."
            )
        return stated + (
            f" They agree, but the worker's health is unverified. Observe it before acting: {look}, and "
            f"if it has no live session, bring it up with `switchyard present {project} recover {role}`."
        )
    # They disagree. Aligning the launcher with the board is one supported
    # switch, and it runs because the launcher does not already name it.
    bring_up = (
        f" A stopped worker stays stopped; bring it up with `switchyard present {project} recover {role}`."
        if observed.get("worker_live") is False
        else ""
    )
    return stated + (
        f" They disagree. `switchyard set-role-runtime {project} {role} --cli {board}` makes the launcher "
        f"follow the board (it restarts the worker if one is running); to end on {launcher} instead, run "
        f"`switchyard set-role-runtime {project} {role} --cli {launcher}` after it." + bring_up
    )


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
