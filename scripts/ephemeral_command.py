"""`switchyard ephemeral <project>`: switch a project to ephemeral benches, resize them, or switch back (SYRD-915).

    switchyard ephemeral <project> [status]
    switchyard ephemeral <project> enable [--concurrency N] [--apply] [--wait SECONDS]
    switchyard ephemeral <project> set-concurrency N [--apply] [--wait SECONDS]
    switchyard ephemeral <project> disable [--apply] [--wait SECONDS]

The Director runs it from its own pane, unprivileged, with no host-wide step and no User involvement: the document
goes through the board's ordinary workflow path as the Director (`workflow_manage apply`: validated by the running
board, refused on a revision race, journalled before the write, with `ticket-board-workflow rollback`), and every
session it starts or stops is a tmux session on the project account's own server. The composition is
`ephemeral_benches.py`.

Without --apply nothing changes: it says every change it would make and everything that stops it. Work is never
stranded. A role being taken out of service (a persistent implementer or auditor at enable, a bench member when
shrinking or at disable) must hold no active ticket: one that does stops the change and is named. `--wait SECONDS`
waits for them instead: the workers are put under the board's cohort drain, so they claim nothing new, and the change
is made once they hold nothing. Nobody is stopped mid-ticket.

The concurrency and what switching back restores are kept in the launcher config (`ephemeral`), and the implementer
bench is its `worker_pool`, so `switchyard worker-pool <project> list|start|stop|attach` and demand start serve it as
they serve any pool.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from scripts import ephemeral_benches as benches
from scripts import worker_pool, worker_pool_command

ACTIONS = ("status", "enable", "set-concurrency", "disable")
#: How often a --wait re-reads the board, and how long each drain it renews lasts.
WAIT_POLL_SECONDS = 15.0
DRAIN_SECONDS = 600
HELD_KEYS = (("assignee", "is assigned"), ("queued_for_assignee", "is queued for"), ("awaiting_role", "awaits"))


def holdings(tickets: list[Mapping[str, Any]], roles: set[str], *, terminal: set[str]) -> dict[str, list[str]]:
    """Each of `roles` that the board still counts as holding work, and the tickets: an active ticket assigned to
    it, queued for it (pinned rework), or awaiting it."""
    held: dict[str, list[str]] = {}
    for ticket in tickets:
        if str(ticket.get("state")) in terminal:
            continue
        for key, verb in HELD_KEYS:
            who = str(ticket.get(key) or "").strip()
            if who in roles:
                held.setdefault(who, []).append(f"{ticket.get('id')} ({verb} it, in {ticket.get('state')})")
    return held


def produced_by(tickets: list[Mapping[str, Any]], roles: set[str], *, terminal: set[str]) -> list[str]:
    """Tickets under review whose revision a role being retired produced: a kick-back of one is refused with the
    Director's repair (`set-audit-return`), never sent to a retired worker."""
    found = []
    for ticket in tickets:
        origin = ticket.get("audit_return") if isinstance(ticket.get("audit_return"), dict) else {}
        if str(ticket.get("state")) not in terminal and str(origin.get("assignee") or "") in roles:
            found.append(f"{ticket.get('id')} (in {ticket.get('state')}, produced by {origin['assignee']})")
    return found


def _terminal(document: Mapping[str, Any]) -> set[str]:
    return {str(stage.get("name")) for stage in document.get("stages") or [] if stage.get("terminal")}


def _write_config(path: Path, raw: Mapping[str, Any]) -> None:
    """Replace the launcher config atomically, keeping its mode: it is the owner's private file."""
    mode = path.stat().st_mode & 0o777
    fd, partial = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(raw, indent=2, sort_keys=True) + "\n")
        os.chmod(partial, mode)
        os.replace(partial, path)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise


def _bench_pool(document: Mapping[str, Any], bench: str, kind: str, size: int):
    live = benches.members(document, bench)
    runtime = str((benches._role(document, live[0]) or {}).get("runtime") or "") if live else ""
    return worker_pool_command.WorkerPool(name=bench, runtime=runtime, size=max(size, 1), kind=kind,
                                          presentation="on-demand", ephemeral=True)


def prepare(config_path: Path, member: str) -> tuple[bool, str]:
    """A new worker's worktree, pane hooks and folder trust: the per-role preparation every worker needs once."""
    script = Path(__file__).resolve().with_name("ticket-board-workflow")
    done = subprocess.run([sys.executable, str(script), "prepare-role", "--config", str(config_path), "--role", member],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    said = (done.stdout + done.stderr).strip().splitlines()
    # What the preparation itself reported (its warnings name the sign-in or trust step left to do), then how it ended.
    reported = [line.strip() for line in said if line.lstrip().startswith(("warning:", "switchyard:", "team-launcher:"))]
    return done.returncode == 0, " | ".join([*reported[-6:], *(said[-1:] if said else [])])


def start_role(config, role_name: str, *, config_path: Path, runner=subprocess.run) -> tuple[str, str]:
    """Bring up one restored persistent role's session, the way a worker's is started (attach-or-start, detached)."""
    from scripts import role_pane_entry, team_launcher as launcher

    before, seen = worker_pool.observe_worker(config, role_name, runner=runner)
    if before == "running":
        return "already running", seen
    role = launcher._role_by_name(config, role_name)
    pane_user = launcher.role_run_as_user(config, role)
    args = launcher.pane_command_args(
        config.project, role, config_path=config_path, mode="attach-or-start",
        script_path=config.pane_launcher or Path(launcher.__file__).with_name(launcher.TEAM_LAUNCHER_NAME),
        pane_state_dir=launcher.default_pane_state_dir_for_user(pane_user, project=config.project),
        skip_launcher_check=True, no_attach=True, run_as_user=pane_user)
    runner(args, env=role_pane_entry.without_ambient_pane_session())
    after, seen = worker_pool.observe_worker(config, role_name, runner=runner, watch=True)
    return ("started" if after == "running" else "failed to start"), seen


class Drainer:
    """The board's cohort drain, as the Director: a drained worker claims nothing new (SYRD-628)."""

    def __init__(self) -> None:
        from scripts.ticket_board.cohort_client import CohortWriter
        self.writer = CohortWriter()

    def begin(self, role: str) -> None:
        self.writer.begin_cohort_drain(role, reason="switchyard ephemeral: waiting to retire it", seconds=DRAIN_SECONDS)

    def end(self, role: str) -> None:
        self.writer.end_cohort_drain(role)


def _drain(drains, verb: str, role: str, print_func) -> None:
    """Drain or undrain one worker; a refusal is said, and the wait goes on (the board still refuses to retire a
    worker that holds work)."""
    try:
        getattr(drains, verb)(role)
    except Exception as refused:  # noqa: BLE001 - the board's words, whatever they are
        print_func(f"  note    could not {'drain' if verb == 'begin' else 'undrain'} {role}: {refused}")


def run(project: str, action: str = "status", *, concurrency: int | None = None, apply_changes: bool = False,
        wait: float = 0.0, out: Path | None = None, config_dir: Path | None = None, registry_dir: Path | None = None,
        board_reader: Callable | None = None, snapshot_reader: Callable | None = None, applier: Callable | None = None,
        preparer: Callable = prepare, starter: Callable | None = None, stopper: Callable | None = None,
        role_starter: Callable = start_role, drainer_factory: Callable = Drainer, sleep: Callable = time.sleep,
        readiness_reader: Callable | None = None,
        clock: Callable = time.monotonic, print_func: Callable[[str], None] = print) -> int:
    from scripts import team_launcher as launcher

    say = lambda text: print_func(f"switchyard: {text}")  # noqa: E731
    entry = launcher._resolve_switchyard_project(project, config_dir=config_dir, registry_dir=registry_dir)
    config = launcher.load_project_config(entry.slug, entry.config_path)
    raw = json.loads(Path(entry.config_path).read_text(encoding="utf-8"))
    recorded = raw.get("ephemeral") if isinstance(raw.get("ephemeral"), dict) else {}
    document = worker_pool_command._worker_pool_document(
        config, (board_reader or worker_pool_command._read_board_workflow_document)(config))
    if document is None:
        say(f"{config.project}'s board runs the built-in workflow; ephemeral benches are declared in a workflow "
            f"document. Adopt one first (`switchyard adopt-workflow {config.project}`).")
        return 1
    try:
        current = benches.status(document)
    except benches.BenchRefusal as refusal:
        say(f"{config.project}: {refusal}")
        return 1
    if action == "status":
        if current.enabled:
            say(f"{config.project}: ephemeral benches on, concurrency {current.concurrency}: implementers "
                f"{', '.join(current.implementers)}; auditors {', '.join(current.auditors) or 'none'}")
        else:
            say(f"{config.project}: ephemeral benches off: persistent implementers "
                f"{', '.join(current.persistent_implementers) or 'none'}; auditors "
                f"{', '.join(current.persistent_auditors) or 'none'}")
        return 0

    pool = getattr(config, "worker_pool", None)
    try:
        if action == "enable":
            if pool is not None and pool.name != benches.IMPLEMENTER_BENCH:
                raise benches.BenchRefusal(f"{config.project} already declares its own worker pool ({pool.name}); "
                                           "it is managed with `switchyard worker-pool`")
            plan = benches.enable(document, project=config.project, worktree_base=config.worktree_base,
                                  concurrency=benches.DEFAULT_CONCURRENCY if concurrency is None else concurrency)
            leaving = set(plan.snapshot["roles"])
        elif action == "set-concurrency":
            if concurrency is None:
                raise benches.BenchRefusal("set-concurrency needs the new concurrency, e.g. `set-concurrency 3`")
            plan = benches.set_concurrency(document, concurrency, project=config.project,
                                           worktree_base=config.worktree_base)
            leaving = set(plan.retiring)
        elif action == "disable":
            plan = benches.disable(document, recorded.get("restore") or {})
            leaving = set(plan.retiring)
        else:
            raise benches.BenchRefusal(f"unknown action {action!r}; one of {', '.join(ACTIONS)}")
    except benches.BenchRefusal as refusal:
        say(f"{config.project}: {refusal}")
        return 1

    terminal = _terminal(document)
    read_snapshot = snapshot_reader or worker_pool_command._read_board_snapshot

    def blockers_now() -> tuple[dict[str, list[str]], list[str], list[str]]:
        board = read_snapshot(config)
        tickets = (board or {}).get("tickets") if isinstance(board, Mapping) else None
        if not isinstance(tickets, list):
            return {}, ["the board's tickets could not be read, so what the roles being retired hold is unknown; "
                        "refusing rather than risk stranding work"], []
        stuck = []
        if action == "disable" and (recorded.get("restore") or {}).get("added_ready_stage"):
            stuck = [f"{t.get('id')} waits in {benches.READY_STAGE}, which switching back removes: start it on a "
                     "worker or withdraw it first" for t in tickets if t.get("state") == benches.READY_STAGE]
        return (holdings(tickets, leaving, terminal=terminal), stuck,
                produced_by(tickets, leaving, terminal=terminal))

    held, stuck, produced = blockers_now()
    verb = {"enable": "enable", "set-concurrency": f"set the concurrency to {concurrency}", "disable": "disable"}[action]
    say(f"ephemeral {action} for {config.project}: {len(plan.changes)} document change(s)")
    for change in plan.changes:
        print_func(f"  would   {change.subject}: {change.detail}")
    for member in plan.added:
        print_func(f"  would   prepare {member} (worktree, pane hooks, folder trust) and start it"
                   + (" now" if member.startswith(benches.AUDITOR_BENCH) else " when work needs it (demand start)"))
    for name in sorted(leaving):
        print_func(f"  would   stop {name}'s session once it holds nothing")
    for line in produced:
        print_func(f"  note    {line}: a kick-back asks the Director where it returns (set-audit-return)")
    for name, tickets in sorted(held.items()):
        print_func(f"  BLOCKER {name} still holds work: {'; '.join(tickets)}")
    for line in stuck:
        print_func(f"  BLOCKER {line}")
    if out is not None:
        out.write_text(json.dumps(plan.document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        say(f"wrote the proposed document to {out}")
    if not apply_changes:
        say(f"nothing was changed. Run this again with --apply to {verb}"
            + (", or with --apply --wait SECONDS to wait for the work named above" if held else "") + ".")
        return 1 if held or stuck else 0
    if stuck or (held and wait <= 0):
        say("nothing was changed: finish, move or withdraw the work named above, or add --wait SECONDS")
        return 1
    if held:
        drains = drainer_factory()
        # Only bench implementers claim, so only they are drained; anyone else simply finishes what it holds.
        drained = sorted(role for role in held if role.startswith(f"{benches.IMPLEMENTER_BENCH}-"))
        for role in drained:
            _drain(drains, "begin", role, print_func)
        say(f"waiting up to {wait:.0f}s for {', '.join(sorted(held))} to finish"
            + (f"; {', '.join(drained)} drained, so they claim nothing new" if drained else ""))
        deadline, renew = clock() + wait, clock() + DRAIN_SECONDS / 2
        while held and clock() < deadline:
            sleep(WAIT_POLL_SECONDS)
            if clock() >= renew:
                for role in drained:
                    _drain(drains, "begin", role, print_func)
                renew = clock() + DRAIN_SECONDS / 2
            held, stuck, produced = blockers_now()
        for role in drained:
            _drain(drains, "end", role, print_func)
        if held or stuck:
            say("nothing was changed: still held after the wait: " + "; ".join(
                f"{name}: {', '.join(tickets)}" for name, tickets in sorted(held.items())))
            return 1
        say("the work is finished; going ahead")

    before = config
    rc = (applier or worker_pool_command._apply_worker_pool_document)(
        config, plan.document, config_path=Path(entry.config_path), print_func=print_func)
    if rc != 0:
        say("the board refused the document; nothing else was changed")
        return rc
    raw = json.loads(Path(entry.config_path).read_text(encoding="utf-8"))
    size = len(benches.members(plan.document, benches.IMPLEMENTER_BENCH))
    if action == "disable":
        raw.pop("ephemeral", None)
        if (raw.get("worker_pool") or {}).get("name") == benches.IMPLEMENTER_BENCH:
            raw.pop("worker_pool", None)
    else:
        from scripts.benches_onboarding import launcher_record  # the same record `switchyard new` writes

        raw.update(launcher_record(plan.document,
                                   plan.snapshot if action == "enable" else recorded.get("restore", {})))
    _write_config(Path(entry.config_path), raw)
    say(f"recorded in {entry.config_path}: " + ("benches off" if action == "disable" else f"concurrency {size}"))
    config = launcher.load_project_config(entry.slug, entry.config_path)

    failures = 0
    stop = stopper or (lambda cfg, name: worker_pool.stop_worker(cfg, name))
    for name in sorted(leaving):
        action_taken = stop(before, name)
        print_func(f"  {getattr(action_taken, 'action', action_taken)}  {name}")
    for member in plan.added:
        ok, said = preparer(Path(entry.config_path), member)
        print_func(f"  {'prepared' if ok else 'NOT PREPARED'}  {member}"
                   + ("" if ok else f": a step is left before it can start: {said}"))
        failures += 0 if ok else 1
    if action == "disable":
        for name in (recorded.get("restore") or {}).get("roles", {}):
            state, seen = role_starter(config, name, config_path=Path(entry.config_path))
            print_func(f"  {state}  {name}: {seen}")
            failures += 0 if state in ("started", "already running") else 1
        say("restored. Run `switchyard recover-display " + config.project + "` to show the restored roles' panes.")
    else:
        auditors = _bench_pool(plan.document, benches.AUDITOR_BENCH, benches.REVIEWER, size)
        readiness = (readiness_reader or worker_pool_command._worker_pool_readiness)(
            config, auditors, document=plan.document)
        begin = starter or (lambda cfg, pool, member, ready: worker_pool.start_worker(
            cfg, pool, member, readiness=ready, config_path=Path(entry.config_path)))
        for member in benches.members(plan.document, benches.AUDITOR_BENCH):
            started = begin(config, auditors, member, readiness)
            print_func(f"  {started.action}  {member}: {started.detail}")
            failures += 0 if started.action in worker_pool.WORKER_ACTION_SUCCESSES else 1
        say(f"done: {size} implementer(s) take admitted work as they are free (started on demand), and {size} "
            "auditor(s) share the review stage")
    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="switchyard ephemeral", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Switch a project to ephemeral benches (N interchangeable implementers and N auditors, each "
                    "ticket in a cleared session), resize them, or switch back. Unprivileged, from the Director's "
                    "pane. Without --apply it changes nothing and says what it would change and what stops it.",
        epilog="See docs/onboarding/switchyard-director-guide.md (ephemeral benches).")
    parser.add_argument("project")
    parser.add_argument("action", nargs="?", default="status", choices=ACTIONS)
    parser.add_argument("count", nargs="?", type=int, help="set-concurrency's new concurrency")
    parser.add_argument("--concurrency", type=int, help=f"enable's concurrency (default {benches.DEFAULT_CONCURRENCY})")
    parser.add_argument("--apply", dest="apply_changes", action="store_true", help="make the change")
    parser.add_argument("--wait", type=float, default=0.0, metavar="SECONDS",
                        help="wait this long for roles being retired to finish their work (drained meanwhile)")
    parser.add_argument("--out", type=Path, help="also write the proposed workflow document here")
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.action == "set-concurrency" and args.count is None and args.concurrency is None:
        raise SystemExit("switchyard: ephemeral set-concurrency needs the new concurrency, e.g. `set-concurrency 3`")
    count = args.count if args.count is not None else args.concurrency
    return run(args.project, args.action, concurrency=count, apply_changes=args.apply_changes, wait=args.wait,
               out=args.out)
