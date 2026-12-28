#!/usr/bin/env python3
"""SYRD-1120: a long command is filed under the ticket it was started for, and is stale only when that ticket is gone.

On sapi, 2026-12-23, ops had SAPI-241 in review and worked on SAPI-242. A ticket in review keeps its author's serial slot,
so each command for SAPI-242 was filed under SAPI-241 and, as Audit had that one, reported at once as having outlived it.

A real board (its triggers, serial queue and notice trace), the listener's own lease functions, and real processes: this
suite's own process is App's pane, and what it starts in a session of its own is a tool's command.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

import psycopg  # noqa: E402
import router_role_board_test as rrt  # noqa: E402
from execution_lease_nested_test import Gate  # noqa: E402
from publisher_board_test import example, short  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from scripts.ticket_board import background_child, execution_lease, execution_lease_pass as lp, handoff_children as hc, notify_listener as nl, work_pause  # noqa: E402
from scripts.ticket_board.pane_activity_gate import read_process_table  # noqa: E402

CHECKS = 0
TERMINAL = {"done", "cancelled"}
#: Past the second a process's start time may be rounded by.
APART = 1.2


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Pane:
    """App's pane, the board, and one look of the lease pass at it."""

    def __init__(self, board: rrt.Board, root: Path) -> None:
        self.board, self.root, self.number = board, root, 800
        self.gate = Gate(root)
        self.gate._pane_pid = lambda _target: os.getpid()
        # What the board's fixture started before this is the pane's start-up, which holds no lease.
        started = next(float(row[4]) for row in read_process_table() if int(row[0]) == os.getpid())
        self.gate.LAUNCHER_SEED_SETTLE_SECONDS = time.time() - started
        self.jobs: list[subprocess.Popen] = []
        self.inner: list[int] = []  # sessions a case's commands started
        self.conn = psycopg.connect(board.listener_url, autocommit=True)

    def routed(self, to: str = "app") -> str:
        self.number += 1
        ticket = f"PGU-{self.number}"
        rrt.fixture.seed_postgres_ticket(self.board.admin, ticket, title=ticket, state="analysis", assignee="director",
                                         commit_exempt=True)
        self.did(ticket, "route", "director", state="in_progress", assignee=to)
        return ticket

    def did(self, ticket: str, operation: str, actor: str, **payload) -> None:
        answer = self.board.act(ticket, operation, actor, **payload)
        check(short(answer) == "ok", f"{actor}: {operation} {ticket}: {short(answer)}")

    def submitted(self, ticket: str) -> None:
        self.did(ticket, "submit_to_audit_without_commit", "app", reason="nothing to change")
        check(self.board.sql("SELECT DISTINCT active_ticket FROM ticket_board.serial_queue() WHERE implementer = 'app';") == ticket,
              f"{ticket} is Audit's, and still has App's serial slot")

    def started(self, cwd: Path | None = None) -> int:
        """A command started now, a moment after whatever happened before, and before whatever happens next."""
        time.sleep(APART)
        job = fixture_processes.standin(["sleep", "1120"], cwd=cwd or self.root, start_new_session=True, stdin=subprocess.DEVNULL)
        self.jobs.append(job)
        time.sleep(APART)
        return job.pid

    def nesting(self) -> tuple[subprocess.Popen, "callable"]:
        """A command which, when told to, starts a session of its own: the command, and the telling."""
        go, said = self.root / f"go-{len(self.jobs)}", self.root / f"inner-{len(self.jobs)}"
        time.sleep(APART)
        job = fixture_processes.standin(
            [sys.executable, "-c", "import os, subprocess, sys, time\n"
             "while not os.path.exists(sys.argv[1]): time.sleep(0.05)\n"
             "child = subprocess.Popen(['sleep', '1152'], start_new_session=True, stdout=subprocess.DEVNULL, "
             "stderr=subprocess.DEVNULL)\n"
             "open(sys.argv[2] + '.new', 'w').write(str(child.pid)); os.rename(sys.argv[2] + '.new', sys.argv[2])\n"
             "time.sleep(1152)", str(go), str(said)], cwd=self.root, start_new_session=True, stdin=subprocess.DEVNULL)
        self.jobs.append(job)
        time.sleep(APART)

        def nest() -> int:
            go.touch()
            deadline = time.monotonic() + 30
            while not said.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            check(said.exists(), "the command started its session")
            self.inner.append(int(said.read_text()))
            time.sleep(APART)
            return self.inner[-1]

        return job, nest

    def look(self, role: str = "app") -> int:
        """One pass; how many alerts it raised."""
        listener = SimpleNamespace(logger=logging.getLogger("syrd1120"))
        with mock.patch.multiple(lp, MIN_AGE_SECONDS=0.0, OBSERVE_EVERY_SECONDS=0.0):
            return lp._role_pass(listener, self.conn, self.gate, nl, role, f"pgu-{role}:0.0", os.getpid(), list(read_process_table()),
                                 Path("/proc"), execution_lease.lease_dir(self.root), TERMINAL, 3600.0, {}, time.time())

    def lease(self, pid: int) -> tuple[str, str]:
        """The lease's ticket and its state."""
        row = json.loads(self.board.sql("SELECT json_build_array(coalesce(ticket_id, ''), state)::text FROM "
                                        f"ticket_board.execution_leases WHERE pid = {pid};"))
        return row[0], row[1]

    def told(self, pid: int) -> list[str]:
        return [text for text in json.loads(self.board.sql(
            "SELECT coalesce(json_agg(message ORDER BY id), '[]')::text FROM ticket_board.ticket_notification_queue "
            "WHERE target_role = 'director' AND payload->>'kind' = 'execution_lease';")) if f"pid {pid} " in text]

    def report(self) -> dict[int, str]:
        """What a work pause would tell the Director of the commands this case started: each one's ticket, by pid."""
        with mock.patch.object(work_pause, "_one", side_effect=lambda _conn, _sql, params: json.loads(params[2])) as report:
            work_pause._report_background(
                SimpleNamespace(activity_hold=SimpleNamespace(_terminal_states=lambda: TERMINAL),
                                logger=logging.getLogger("syrd1120")), self.conn, self.gate, 1, "app", "pgu-app:0.0")
        ours = {job.pid for job in self.jobs} | set(self.inner)  # whatever else runs under this process is not the case's
        return {c["pid"]: c["ticket"] for c in json.loads(report.call_args.args[2][2]) if c["pid"] in ours}

    def holder(self, pid: int) -> background_child.Holder:
        sample = nl.descendant_work_sample(os.getpid(), list(read_process_table()))
        return next(h for h in background_child.describe(sample, sample.detached, (), proc_root=Path("/proc")) if h.pid == pid)

    def lapsed(self, pid: int) -> bool:
        """Whether a hand-over goes past this command, as background_child decides it."""
        holder = self.holder(pid)
        return background_child.lapsed(background_child.origins(self.conn, [holder]).get(holder.key), "app", TERMINAL)

    def leftovers(self, role: str, sent_at: float) -> set[int]:
        """Pids `handoff_children.leftovers` would report for `role` at `sent_at`, among this case's jobs."""
        gate = SimpleNamespace(
            role_targets={role: f"pgu-{role}:0.0"}, proc_root="/proc",
            LAUNCHER_SEED_STARTUP_SECONDS=self.gate.LAUNCHER_SEED_SETTLE_SECONDS,
            _pane_pid=lambda _target: os.getpid(),
            _child_work_sample=lambda pane_pid: nl.descendant_work_sample(pane_pid, list(read_process_table())),
            provider_started_at=lambda _target: next(
                float(row[4]) for row in read_process_table() if int(row[0]) == os.getpid()))
        ours = {job.pid for job in self.jobs} | set(self.inner)
        return {holder.pid for holder, _origin in hc.leftovers(gate, self.conn, role, sent_at, TERMINAL, time.time())
                if holder.pid in ours}

    def end_inner(self) -> None:
        for pid in self.inner:
            try:
                os.kill(pid, 9)
                os.waitpid(pid, 0)  # adopted by this process, or gone already
            except (ProcessLookupError, ChildProcessError):
                pass
        self.inner = []

    def clear(self) -> None:
        for job in self.jobs:
            job.kill()
            job.wait(timeout=10)
        self.jobs = []
        self.end_inner()
        self.look("app")
        self.look("audit")
        self.board.sql("SET session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'done', assignee = 'unassigned';"
                       "DELETE FROM ticket_board.serial_focus; DELETE FROM ticket_board.ticket_notification_queue;")


def worktree(root: Path, ticket: str) -> Path:
    """A real git worktree named for the ticket, as a role cuts one."""
    repo = root / "repo"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    if not repo.exists():
        subprocess.run([*git, "init", "-q", str(repo)], check=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "first"], check=True)
    path = root / ticket.lower()
    subprocess.run([*git, "-C", str(repo), "worktree", "add", "-q", "--detach", str(path)], check=True)
    return path


def one_in_review_and_the_next(pane: Pane) -> None:
    first = pane.routed()
    during = pane.started()
    second = pane.routed()
    before = pane.started()
    pane.submitted(first)
    after = pane.started()
    check(pane.look() == 0 and pane.told(before) == pane.told(after) == [], "no lease is stale at the look that first records it")
    check((pane.lease(during), pane.lease(before), pane.lease(after)) == ((first, "running"), (first, "running"), (second, "running")),
          f"what ran when {first} was submitted is its; what started later is {second}'s: "
          f"{pane.lease(during)} {pane.lease(before)} {pane.lease(after)}")
    check(pane.lapsed(before) and not pane.lapsed(after), f"only {first}'s command lets a hand-over past at once")
    alerts = [pane.look(), pane.look()]
    check(alerts == [2, 0], f"the next look reports the two left over, once: {alerts} {pane.told(during)} {pane.told(before)}")
    check(len(pane.told(before)) == 1 and f"for {first}, which is now audit (assigned to audit)" in pane.told(before)[0]
          and pane.lease(before) == (first, "stale"), f"the Director hears of what outlived {first}: {pane.told(before)}")
    check(pane.told(after) == [] and pane.lease(after) == (second, "running"), f"and nothing of {second}'s command: {pane.told(after)}")
    # The first comes back and is active again: the second is still App's.
    pane.did(first, "audit_kick_back", "audit", reason="one thing", problems=1, review_effort="normal")
    pane.look()
    check(pane.board.sql("SELECT DISTINCT active_ticket FROM ticket_board.serial_queue() WHERE implementer = 'app';") == first
          and pane.lease(after) == (second, "running") and pane.told(after) == [], f"{first} is active again, and {second}'s command is not stale")
    # With somebody else, it is.
    pane.did(second, "reassign", "director", assignee="ops", reason="ops has it")
    check(pane.look() == 1 and "in_progress (assigned to ops)" in pane.told(after)[0], f"{second} went to ops: {pane.told(after)}")


def later_stages_of_the_review(pane: Pane) -> None:
    """The submitted ticket moved on in review since: that is not when it left App."""
    first, second = pane.routed(), pane.routed()
    pane.submitted(first)
    after = pane.started()
    pane.did(first, "audit_sign_off", "audit", problems=0, review_effort="normal")
    check(pane.board.sql(f"SELECT assignee FROM ticket_board.tickets WHERE id = '{first}';") == "director", f"{first} is in Final Sign-Off")
    pane.look()
    pane.look()
    check(pane.lease(after) == (second, "running") and pane.told(after) == [], f"a command started while Audit had {first}: {pane.lease(after)}")


def no_trace_of_it(pane: Pane) -> None:
    """The board kept no notice of the submitted ticket: it knows only since when its present owner has it."""
    first, second = pane.routed(), pane.routed()
    before = pane.started()
    pane.submitted(first)
    pane.board.sql(f"DELETE FROM ticket_board.notification_trace WHERE ticket_id = '{first}';")
    after = pane.started()
    pane.look()
    check((pane.lease(before)[0], pane.lease(after)[0]) == (first, second), f"{pane.lease(before)} {pane.lease(after)}")


def no_guess(pane: Pane) -> None:
    first = pane.routed()
    pane.submitted(first)
    alone = pane.started()
    second = pane.routed()
    pane.look()
    check(pane.lease(alone) == ("", "running"), f"started before {second} was App's: no ticket: {pane.lease(alone)}")
    third = pane.routed()
    either, named = pane.started(), pane.started(worktree(pane.root, third))
    pane.look()
    check(pane.lease(either) == ("", "running"), f"{second} or {third}, nothing says which: {pane.lease(either)}")
    check(pane.lease(named) == (third, "running"), f"it runs in {third}'s worktree: {pane.lease(named)}")
    said = pane.report()
    check(said == {alone: "", either: "", named: third}, f"a pause's report names each command's own ticket: {said}")
    pane.look()
    check(all(pane.told(pid) == [] for pid in (alone, either, named)), "none of them is stale")
    # A worktree of a ticket App no longer has says nothing about what App has.
    pane.did(third, "reassign", "director", assignee="ops", reason="ops has it")
    stray = pane.started(pane.root / third.lower())
    pane.look()
    check(pane.lease(stray) == (second, "running"), f"{second} is the one App has: {pane.lease(stray)}")


def a_report_after_a_kick_back(pane: Pane) -> None:
    """SYRD-1152: a pause's report names the ticket a command's lease has, not the one it would be filed under now."""
    first = pane.routed()
    pane.submitted(first)
    alone = pane.started()  # nothing of App's but the ticket in review: its lease names none
    second = pane.routed()
    after = pane.started()
    check(pane.look() == 0 and (pane.lease(alone), pane.lease(after)) == (("", "running"), (second, "running")),
          f"the leases: {pane.lease(alone)} {pane.lease(after)}")
    pane.did(first, "audit_kick_back", "audit", reason="one thing", problems=1, review_effort="normal")
    late = pane.started()  # no lease yet
    now = lp.role_ticket(pane.conn, "app", TERMINAL, pane.holder(after))
    check(now == first, f"worked out afresh, {second}'s command would be {first}'s: {now!r}")
    said = pane.report()
    check(said == {alone: "", after: second, late: first},
          f"each leased command keeps its lease's ticket, none included; the one without a lease is worked out: {said}")


def a_session_folded_into_a_lease(pane: Pane) -> None:
    """A session started inside a leased command has no lease of its own (SYRD-840): it is under that one (SYRD-1152)."""
    first = pane.routed()
    pane.submitted(first)
    second = pane.routed()
    command, nest = pane.nesting()
    check(pane.look() == 0 and pane.lease(command.pid) == (second, "running"), f"{second}'s: {pane.lease(command.pid)}")
    inner = nest()  # since the lease's last look: nothing has recorded it
    pane.did(first, "audit_kick_back", "audit", reason="one thing", problems=1, review_effort="normal")
    now = lp.role_ticket(pane.conn, "app", TERMINAL, pane.holder(inner))
    check(now == first, f"worked out afresh, it would be {first}'s: {now!r}")
    both = {command.pid: second, inner: second}
    said = pane.report()
    check(said == both, f"started inside the command since the last look, it is under its lease: {said}")
    pane.look()
    check(pane.board.sql(f"SELECT count(*) FROM ticket_board.execution_leases WHERE pid = {inner};") == "0",
          "and it gets no lease of its own")
    # The command ends and its session is adopted by the pane: only the lease's record of it says whose it is.
    libc = ctypes.CDLL(None)
    libc.prctl(36, 1)  # PR_SET_CHILD_SUBREAPER
    try:
        command.kill()
        command.wait(timeout=10)
        time.sleep(APART)
        said = pane.report()
        check(said == {inner: second}, f"the lease's record of the folded session: {said}")
    finally:
        libc.prctl(36, 0)


def the_active_ticket(pane: Pane) -> None:
    """Nothing in review: as before, but for a command in another of App's worktrees."""
    first, second = pane.routed(), pane.routed()
    plain, other = pane.started(), pane.started(worktree(pane.root, second))
    pane.look()
    check((pane.lease(plain), pane.lease(other)) == ((first, "running"), (second, "running")),
          f"the active ticket's, and the one its worktree names: {pane.lease(plain)} {pane.lease(other)}")
    pane.submitted(first)
    pane.look()
    check(len(pane.told(plain)) == 1 and pane.told(other) == [], f"only what outlived {first} is reported: {pane.told(other)}")
    # Its last ticket ended while a command ran on.
    pane.did(second, "force_move", "director", state="done", assignee="unassigned")
    pane.look()
    check(len(pane.told(other)) == 1 and f"for {second}, which is now done (unassigned)" in pane.told(other)[0], f"{pane.told(other)}")


def reviewer_with_several_tickets(pane: Pane) -> None:
    """SYRD-1234: a role with no serial slot and several open tickets does not guess the last-changed one;
    a command started when it had only one, or declaring --ticket, is filed under that ticket."""
    first = pane.routed("app")
    pane.submitted(first)  # now in audit, assigned to audit
    only_one = pane.started()
    second = pane.routed("ops")
    pane.did(second, "submit_to_audit_without_commit", "ops", reason="nothing to change")
    both = pane.started()
    late = pane.started()
    declared = pane.started()
    over_worktree = pane.started(worktree(pane.root, second))
    foreign = pane.started()
    other = pane.routed("app")  # still with app, not audit
    leases = execution_lease.lease_dir(pane.root)
    execution_lease.declare(leases, declared, execution_lease.start_ticks(declared),
                            deadline=time.time() + 3600, hard=False, command="sleep 1120", ticket=first.lower())
    execution_lease.declare(leases, over_worktree, execution_lease.start_ticks(over_worktree),
                            deadline=time.time() + 3600, hard=False, command="sleep 1120", ticket=first)
    execution_lease.declare(leases, foreign, execution_lease.start_ticks(foreign),
                            deadline=time.time() + 3600, hard=False, command="sleep 1120", ticket=other)
    check(pane.look("audit") == 0, "first look raises no stale alert")
    check(pane.lease(only_one) == (first, "running"), f"started when audit held only {first}: {pane.lease(only_one)}")
    check(pane.lease(both) == ("", "running"), f"audit holds both {first} and {second}, no guess: {pane.lease(both)}")
    check(pane.lease(late) == ("", "running"), f"late starts with no ticket: {pane.lease(late)}")
    check(pane.lease(declared) == (first, "running"), f"declared --ticket {first}: {pane.lease(declared)}")
    check(pane.lease(over_worktree) == (first, "running"),
          f"declared --ticket {first} outranks {second}'s worktree: {pane.lease(over_worktree)}")
    check(pane.lease(foreign) == ("", "running"), f"declared --ticket {other} (not audit's) is ignored: {pane.lease(foreign)}")
    check(lp.role_ticket(pane.conn, "audit", TERMINAL) == "", "with no holder and several open tickets, no guess")
    # Point 2: a late --ticket declaration fills in a lease that had no ticket; once set, a second declaration keeps it.
    execution_lease.declare(leases, late, execution_lease.start_ticks(late),
                            deadline=time.time() + 3600, hard=False, command="sleep 1120", ticket=first)
    pane.look("audit")
    check(pane.lease(late) == (first, "running"), f"late --ticket fills in empty lease: {pane.lease(late)}")
    execution_lease.declare(leases, late, execution_lease.start_ticks(late),
                            deadline=time.time() + 3600, hard=False, command="sleep 1120", ticket=second)
    pane.look("audit")
    check(pane.lease(late) == (first, "running"), f"second --ticket does not overwrite existing ticket: {pane.lease(late)}")
    # Point 1: while audit still holds first and second, handing over a third review must not report `both` as leftover.
    time.sleep(APART)
    third = pane.routed("main")
    pane.did(third, "submit_to_audit_without_commit", "main", reason="nothing to change")
    check(pane.leftovers("audit", time.time()) == set(),
          f"undeclared command under open reviews is not a hand-over leftover: {pane.leftovers('audit', time.time())}")
    # Moving second away from audit must not report `both`, `declared`, `over_worktree`, `late`, or `only_one` as stale.
    pane.did(second, "audit_sign_off", "audit", problems=0, review_effort="normal")
    check(pane.look("audit") == 0 and pane.told(both) == [] and pane.told(declared) == []
          and pane.told(over_worktree) == [] and pane.told(late) == [] and pane.told(only_one) == [],
          f"moving {second} away raises no false stale alert: {pane.told(both)} {pane.told(declared)}")
    # Moving first away reports only what was filed under first; and now `both` & `foreign` belong to no open review
    # assigned before they started, so a new hand-over reports them as leftovers.
    pane.did(first, "audit_sign_off", "audit", problems=0, review_effort="normal")
    check(pane.look("audit") == 4 and len(pane.told(only_one)) == 1 and len(pane.told(declared)) == 1
          and len(pane.told(over_worktree)) == 1 and len(pane.told(late)) == 1
          and pane.told(both) == [] and pane.told(foreign) == [],
          f"moving {first} away reports only its leases: {pane.told(only_one)} {pane.told(declared)} {pane.told(both)}")
    left = pane.leftovers("audit", time.time())
    check({both, foreign}.issubset(left),
          f"once both reviews are gone, undeclared commands are reported as leftovers: {left}")


def main() -> int:
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    chosen = [name for name in os.environ.get("SYRD1120_CASES", "").split(",") if name]
    with temporary_cluster(prefix="syrd1120-", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="syrd1120.") as tmp:
        board = rrt.Board(cluster, "leases", example())
        pane = Pane(board, Path(tmp))
        try:
            for case in (one_in_review_and_the_next, later_stages_of_the_review, no_trace_of_it, no_guess, a_report_after_a_kick_back, a_session_folded_into_a_lease,
                         the_active_ticket, reviewer_with_several_tickets):
                if not chosen or case.__name__ in chosen:
                    case(pane)
                    pane.clear()
        finally:
            for job in pane.jobs:
                job.kill()
                job.wait(timeout=10)
            pane.end_inner()
            pane.conn.close()
            board.close()
    print(f"execution_lease_ticket_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
