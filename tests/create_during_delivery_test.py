#!/usr/bin/env python3
"""SYRD-1149: a ticket is created while the listener is sending a notice, and neither waits for the other.

A delivery holds its ticket's row on a second connection until the send is over (SYRD-631). Numbering a new ticket
locked the whole table against row locks, so the creation waited for the hold; the listener's own record of the send
locks a ticket row too, and queued behind the creation. The listener then waited for itself until lock_timeout: the
client gave up, the pass failed, and the send's records were lost.

On a production-built board with the real server and listener:

* a creation, a filed bug and a tenant's report made during a send finish while it runs, also when the new ticket waits
  on the very ticket being sent; the pass records its send and its acknowledgement;
* creations at the same moment get different numbers, whichever function makes them;
* a ticket created straight to an implementer while its active ticket is closed is handed over (Audit, round 1);
* a blocker closed at the same moment as a ticket that waits on it is created is resolved, whichever commits first,
  also when the ticket names a second one that waits on the first (Audit, round 1);
* a creation that waits for a ticket's row, or for an implementer, holds up nobody and deadlocks with nobody.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import held_notice_revalidation_test as held  # noqa: E402  (isolates the tmux bus as it loads)
import psycopg  # noqa: E402

import router_role_board_test as router  # noqa: E402
import schema_function_drift  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

fixture = held.fixture
CHECKS = 0
#: A creation takes a fraction of a second; the wait this guards against ends at the listener's lock_timeout, 10 s.
PROMPT = 4.0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Call:
    """One board call in a thread of its own: what it answered, and how long it took."""

    def __init__(self, call) -> None:
        self.answer: object = None
        self.error = ""
        self.took = 0.0
        self.thread = threading.Thread(target=self._run, args=(call,), daemon=True)
        self.thread.start()

    def _run(self, call) -> None:
        started = time.monotonic()
        try:
            self.answer = call()
        except Exception as exc:  # noqa: BLE001 - a refusal or a timeout is an answer
            self.error = repr(exc)[:400]
        self.took = time.monotonic() - started

    def done(self, seconds: float = 30.0) -> bool:
        self.thread.join(seconds)
        return not self.thread.is_alive()

    def __repr__(self) -> str:
        return f"<{self.answer or self.error or 'still running'} after {self.took:.1f} s>"


class Creations:
    """The three ways a ticket is made, through the board, and as an open transaction."""

    def __init__(self, board: held.Board) -> None:
        self.board = board
        self.service = board.app.database_url

    def _create(self, title: str, caller: str, **more) -> str:
        made = fixture.post_json(self.board.base, "/api/tickets/actions/create_ticket",
                                 {"title": title, "body": "b", **more}, caller=caller, expect=201)
        return made["ticket"]["id"]

    def ticket(self, title: str, **more) -> str:
        return self._create(title, "director", **more)

    def bug(self, title: str, **more) -> str:
        return self._create(title, "app", parent_id="PGU-700", **more)

    def report(self, title: str) -> str:
        return self.board.app.file_report(title=title, body="b", origin_project="otherproject")["id"]

    def transaction(self) -> psycopg.Connection:
        """A transaction of the board service's, for the Director, left open."""
        conn = psycopg.connect(self.service)
        self.board.app._pg_set_caller_role(conn, "director")
        return conn

    def transaction_after(self, lock: str) -> psycopg.Connection:
        """The same, holding a lock the service takes only inside a board function."""
        conn = psycopg.connect(self.board.admin)
        conn.execute(lock)
        conn.execute(f"SET SESSION AUTHORIZATION {fixture.SERVICE_ROLE}")
        self.board.app._pg_set_caller_role(conn, "director")
        return conn

    def open(self, statement: str, *params) -> tuple[psycopg.Connection, str]:
        """Run one board function as the Director in a transaction left open."""
        conn = self.transaction()
        made = conn.execute(statement, params).fetchone()[0]
        return conn, made.decode() if isinstance(made, bytes) else made


def waits_for_lock(board: held.Board, call: Call, waiting: int = 1) -> bool:
    """Whether `call` is waiting on a database lock, as the `waiting`th to do so (False once it has finished)."""
    for _ in range(100):
        if call.done(0.05):
            return False
        if int(board.sql("SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted;")) >= waiting:
            return True
    return False


def events(board: held.Board, ticket: str) -> list[str]:
    listed = board.sql("SELECT coalesce(string_agg(event, ',' ORDER BY id), '') FROM ticket_board.notification_trace "
                       f"WHERE ticket_id = '{ticket}' AND target_role = 'ops';")
    return listed.split(",")


def during_a_send(board: held.Board, make: Creations) -> None:
    ways = {
        "a creation": lambda ticket: make.ticket("made during a send"),
        "a creation that waits on the ticket being sent": lambda ticket: make.ticket(
            "waits on it", blocked_by=[ticket], blocked_reason="waits on it"),
        "a filed bug": lambda ticket: make.bug("bug filed during a send"),
        "a tenant's report": lambda ticket: make.report("report during a send"),
    }
    for number, (what, way) in enumerate(ways.items(), start=701):
        ticket = f"PGU-{number}"
        check(board.act(ticket, "route", "director", state="in_progress", assignee="ops") == "ok", f"{ticket} routed to Ops")
        calls: list[Call] = []

        def mid_send() -> None:
            calls.append(Call(lambda: way(ticket)))
            calls[0].done(PROMPT)

        board.during_send = [mid_send]
        failed = ""
        started = time.monotonic()
        try:
            sent = board.one_pass()
        except psycopg.Error as exc:
            sent, failed = [], repr(exc)[:200]
        took = time.monotonic() - started
        check(len(calls) == 1 and calls[0].done(), f"{what} was made during the send and has ended")
        check(calls[0].answer and calls[0].took < PROMPT, f"{what} made during a send finishes promptly: {calls[0]}")
        check(not failed and held.about(sent, "ops", ticket) and took < 3 * PROMPT,
              f"{what}: the listener's pass delivers and does not fail: {failed or sent} after {took:.1f} s")
        recorded = events(board, ticket)
        check("send" in recorded and "listener_ack" in recorded and board.pending(ticket, "ops") == [],
              f"{what}: the send and its acknowledgement are recorded: {recorded} {board.pending(ticket, 'ops')}")
        check(board.act(ticket, "cancel", "director") == "ok", f"{ticket} is done with")
        board.one_pass()


def behind_a_write_that_waits(board: held.Board, make: Creations) -> None:
    """A write that holds the table as any change does waits for the row being sent, and a creation waits for it: both
    end with the send, which must need nothing that they queue for."""
    ticket = "PGU-705"
    check(board.act(ticket, "route", "director", state="in_progress", assignee="ops") == "ok", f"{ticket} routed to Ops")
    calls: list[Call] = []
    waited: list[bool] = []

    def write() -> str:
        with psycopg.connect(board.admin) as conn:
            board.app._pg_set_caller_role(conn, "director")
            conn.execute("UPDATE ticket_board.tickets SET source_file_name = source_file_name WHERE id = %s", (ticket,))
            conn.rollback()
        return "written"

    def mid_send() -> None:
        for call in (write, lambda: make.ticket("made behind a waiting write")):
            calls.append(Call(call))
            waited.append(waits_for_lock(board, calls[-1], len(calls)))

    board.during_send = [mid_send]
    failed = ""
    try:
        sent = board.one_pass()
    except psycopg.Error as exc:
        sent, failed = [], repr(exc)[:200]
    check(waited == [True, True], f"the write waits for the send, and the creation for the write: {calls}")
    check(not failed and held.about(sent, "ops", ticket) and "listener_ack" in events(board, ticket),
          f"the listener's pass delivers, records it, and waits for neither: {failed or sent}")
    check(all(c.done() for c in calls) and calls[0].answer and calls[1].answer, f"and both then land: {calls}")
    check(board.act(ticket, "cancel", "director") == "ok", f"{ticket} is done with")
    board.one_pass()


def at_the_same_moment(board: held.Board, make: Creations) -> None:
    ways = {"create_ticket": make.ticket, "file_bug": make.bug, "file_report": make.report}
    for what, way in ways.items():
        conn, first = make.open("SELECT ticket_board.create_ticket(%s, %s)", f"first, beside {what}", "b")
        second = Call(lambda: way(f"second, by {what}"))
        waited = waits_for_lock(board, second)
        conn.commit()
        conn.close()
        check(second.done() and waited and not second.error, f"{what} waits for a creation in progress: {second}")
        check(int(str(second.answer).split("-")[1]) == int(first.split("-")[1]) + 1,
              f"and takes the next number: {first}, then {second.answer}")
    conn, _first = make.open("SELECT ticket_board.create_ticket(%s, %s)", "held open", "b")
    impatient = make.transaction()
    impatient.execute("SET LOCAL lock_timeout = '300ms'")
    gave_up = Call(lambda: impatient.execute("SELECT ticket_board.create_ticket('impatient', 'b')"))
    check(gave_up.done(8) and "LockNotAvailable" in gave_up.error, f"a caller's own lock_timeout ends its wait: {gave_up}")
    impatient.rollback()
    impatient.close()
    conn.commit()
    conn.close()
    calls = [Call(lambda way=way, i=i: way(f"together {i}")) for i in range(4) for way in ways.values()]
    check(all(c.done() for c in calls) and not any(c.error for c in calls), f"twelve creations together all land: {calls}")
    check(len({c.answer for c in calls}) == 12, f"each with a number of its own: {sorted(str(c.answer) for c in calls)}")


RESOLVED = ("SELECT string_agg(resolved::text, ',') FROM ticket_board.ticket_blockers "
            "WHERE ticket_id = '{0}' AND blocker_ticket_id = '{1}';")


CANCEL = "SELECT ticket_board.perform_workflow_action(%s, 'cancel', '{}'::jsonb)"


def closes_first(board, make: Creations, what: str, way, blocker: str, close: str = CANCEL) -> None:
    """`close` has closed `blocker`, uncommitted, when `way` makes a ticket that waits on it."""
    conn = make.transaction()
    conn.execute(close, (blocker,))
    made = Call(lambda: way("waits on closing work", blocked_by=[blocker], blocked_reason="waits"))
    waited = waits_for_lock(board, made)
    conn.commit()
    conn.close()
    check(made.done() and waited and made.answer, f"{what} waits for its blocker's close to land: {made}")
    check(board.sql(RESOLVED.format(made.answer, blocker)) == "true",
          f"{what}: a blocker closed as the ticket was made is resolved, not waited on for ever")


def row_held_first(board, make: Creations, what: str, way, first: str, blocker: str) -> None:
    """A close holds `blocker`'s row and has changed nothing yet, when `way` makes a ticket that waits on it and on
    `first`, which waits on it too, so that the close goes on to update `first`."""
    check(board.act(first, "set_blockers", "director", blocked_by=[blocker], blocked_reason="w") == "ok", f"{first} waits")
    holder = make.transaction_after(f"SELECT 1 FROM ticket_board.tickets WHERE id = '{blocker}' FOR UPDATE")
    made = Call(lambda: way("waits on both", blocked_by=[first, blocker], blocked_reason="waits"))
    waited = waits_for_lock(board, made)
    others = Call(lambda: make.ticket("waits on nothing"))
    check(others.done() and others.answer and others.took < PROMPT,
          f"{what} waiting for its blocker's row does not hold up the next creation: {others}")
    closed = Call(lambda: holder.execute(CANCEL, (blocker,)))
    check(closed.done() and not closed.error, f"{what}: the close goes on, and does not deadlock: {closed}")
    holder.commit()
    holder.close()
    check(made.done() and waited and made.answer, f"{what} waits for the close, and is then made: {made}")
    check(board.sql(RESOLVED.format(made.answer, blocker)) == "true"
          and board.sql(RESOLVED.format(made.answer, first)) == "false", f"{what}: only the closed blocker is resolved")


def blocker_closes(board, make: Creations) -> None:
    closes_first(board, make, "a creation", make.ticket, "PGU-710")
    closes_first(board, make, "a filed bug", make.bug, "PGU-711")
    row_held_first(board, make, "a creation", make.ticket, "PGU-714", "PGU-715")
    row_held_first(board, make, "a filed bug", make.bug, "PGU-716", "PGU-717")

    conn, made = make.open("SELECT ticket_board.create_ticket('waits', 'b', 'analysis', ARRAY['PGU-712'], 'waits')")
    close = Call(lambda: board.act("PGU-712", "cancel", "director"))
    waited = waits_for_lock(board, close)
    conn.commit()
    conn.close()
    check(close.done() and waited and close.answer == "ok", f"a close waits for a ticket being made to wait on it: {close}")
    check(board.sql(RESOLVED.format(made, "PGU-712")) == "true", "and resolves the new ticket's blocker")


def straight_to_an_implementer(cluster, admin: str) -> None:
    """On a board with a Router (the database `routed`), where naming an implementer creates the ticket in
    Implementation."""
    with mock.patch.object(router, "build_board", lambda *_args, **_kwargs: admin):
        board = router.Board(cluster, "routed", router.example(router=True))
    try:
        make = Creations(board)
        board.one_pass()

        def to_main(title: str) -> dict:
            fixture.TEST_WRITE_TOKEN = board.server.write_token
            return fixture.post_json(board.base, "/api/tickets/actions/create_ticket",
                                     {"title": title, "body": "b", "assignee": "main"}, caller="director", expect=201)["ticket"]

        def told_main(ticket: str) -> list[str]:
            for _ in range(4):
                board.busy.clear()
                board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                          "WHERE dead_lettered_at IS NULL;")
                board.one_pass()
            return [m for t, m in board.sent if t == "pgu-main:0.0" and f"{ticket} -- " in m and "entered Implementation" in m]

        active = to_main("main's active ticket")["id"]
        check(board.where(active) == ["in_progress", "main"] and len(told_main(active)) == 1, "main is handed its work")
        conn = make.transaction()
        conn.execute(CANCEL, (active,))
        made = Call(lambda: to_main("made while that is closed")["id"])
        waited = waits_for_lock(board, made)
        conn.commit()
        conn.close()
        check(made.done() and waited and board.where(str(made.answer)) == ["in_progress", "main"],
              f"a ticket made straight to main waits for the close of main's active one: {made}")
        told = told_main(str(made.answer))
        check(len(told) == 1, f"and main, whose slot it takes, is handed it once: {told}")

        # A write that has taken main's assignment lock before it changes any ticket, as set_blockers can.
        main_lock = "SELECT pg_advisory_xact_lock(ticket_board.implementer_assignment_lock_key('main'))"
        conn = make.transaction_after(main_lock)
        queued = Call(lambda: to_main("made while main is being settled")["id"])
        waited = waits_for_lock(board, queued)
        close = Call(lambda: conn.execute(CANCEL, (made.answer,)))
        check(close.done() and not close.error, f"a creation waiting for main's lock does not deadlock its holder: {close}")
        conn.commit()
        conn.close()
        check(queued.done() and waited and queued.answer, f"and is made once that is free: {queued}")
        told = told_main(str(queued.answer))
        check(len(told) == 1, f"and main is handed it once: {told}")

        # While it waits for main's lock another write changes a ticket, and then needs main's lock too.
        other = fixture.post_json(board.base, "/api/tickets/actions/create_ticket",
                                  {"title": "in triage", "body": "b", "state": "analysis"}, caller="director", expect=201)
        settling = make.transaction_after(main_lock)
        last = Call(lambda: to_main("made while main is settled and closed")["id"])
        waited = [waits_for_lock(board, last)]
        writer = make.transaction()
        writer.execute(CANCEL, (other["ticket"]["id"],))
        settling.commit()
        settling.close()
        waited.append(waits_for_lock(board, last))
        close = Call(lambda: writer.execute(CANCEL, (queued.answer,)))
        check(close.done() and not close.error and waited == [True, True],
              f"a creation waiting for that write holds nothing it needs, not what it waited for before either: {close}")
        writer.commit()
        writer.close()
        check(last.done() and last.answer and len(told_main(str(last.answer))) == 1, f"it is then made and handed over: {last}")
    finally:
        board.close()


def copy_board(cluster, source: str, name: str) -> str:
    """A second board as the first was built, without building it again; nothing may be connected to `source`."""
    fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T", source, name])
    return fixture.conninfo(cluster.socket_dir, cluster.port, name)


def on_the_shipped_workflow(cluster) -> None:
    """On the database `board`."""
    board = held.Board(cluster, fixture.conninfo(cluster.socket_dir, cluster.port, "board"))
    try:
        for number in (*range(700, 706), *range(710, 718)):
            fixture.seed_postgres_ticket(board.admin, f"PGU-{number}", title=f"t{number}", state="analysis",
                                         assignee="director", commit_exempt=True)
        make = Creations(board)
        # A board that declares no workflow cancels with an update that does not lock the row first.
        closes_first(board, make, "a creation, no workflow declared", make.ticket, "PGU-713",
                     "SELECT ticket_board.cancel(%s, 'no longer needed')")
        board.app.apply_workflow(held.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
        board.one_pass()
        during_a_send(board, make)
        behind_a_write_that_waits(board, make)
        at_the_same_moment(board, make)
        blocker_closes(board, make)
    finally:
        board.server.shutdown()
        board.server.server_close()


def main() -> int:
    with temporary_cluster(prefix="syrd1149-", shutdown="immediate") as cluster:
        held.build_board(fixture, cluster, ROOT, "board")
        routed = copy_board(cluster, "board", "routed")
        on_the_shipped_workflow(cluster)
        straight_to_an_implementer(cluster, routed)
    schema_function_drift.assert_no_drift("next_ticket_id", "lock_board_for_new_ticket", "create_ticket", "file_bug")
    print(f"create_during_delivery_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
