#!/usr/bin/env python3
"""SYRD-1174: a ticket routed to an implementer while its active ticket is being closed is handed over, once.

A move into Implementation asked whether the ticket waits in its implementer's queue before it held that implementer's
assignment lock. While a close was in progress the old ticket still looked active, so nothing was sent; the new ticket
then got the slot, and the implementer was never told.

On a production-built board with a Router and the real server and listener, each case holds one transaction open while
the other waits for it:

* a route beside a cancel, and beside a blocker set on the active ticket, whichever commits first: one hand-over;
* a kick-back from Audit in the same window: one hand-over;
* two routes to one free implementer at once: one is handed over, and the other when it gets the slot;
* two returns that each concern the same two implementers, in opposite directions, do not deadlock;
* a route of a ticket that waits on the one being closed does not deadlock with the close;
* a route, a creation and set_blockers that wait for one close all land, without a deadlock.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import create_during_delivery_test as creation  # noqa: E402  (isolates the tmux bus as it loads)
import psycopg  # noqa: E402
import router_role_board_test as router  # noqa: E402
import schema_function_drift  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

fixture = router.fixture
Call = creation.Call
CHECKS = 0

ACTION = "SELECT ticket_board.perform_workflow_action(%s, %s, %s::jsonb)"
LOCK = "SELECT pg_advisory_xact_lock(ticket_board.implementer_assignment_lock_key('{0}'))"


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Moves:
    """Board writes as open transactions, and what each implementer has been handed."""

    def __init__(self, board: router.Board) -> None:
        self.board = board
        self.connections: list[psycopg.Connection] = []

    def transaction(self, *locks: str) -> psycopg.Connection:
        """A transaction of the board service's for the Director, holding `locks`, which only board functions take."""
        conn = psycopg.connect(self.board.admin)
        self.connections.append(conn)
        for lock in locks:
            conn.execute(lock)
        conn.execute(f"SET SESSION AUTHORIZATION {fixture.SERVICE_ROLE}")
        self.board.app._pg_set_caller_role(conn, "director")
        return conn

    def end(self, conn: psycopg.Connection) -> None:
        conn.commit()
        conn.close()

    def route(self, conn, ticket: str, assignee: str) -> None:
        conn.execute(ACTION, (ticket, "route", f'{{"target": "in_progress", "assignee": "{assignee}"}}'))

    def cancel(self, conn, ticket: str) -> None:
        conn.execute(ACTION, (ticket, "cancel", "{}"))

    def block(self, conn, ticket: str, blocker: str) -> None:
        conn.execute("SELECT ticket_board.set_blockers(%s, %s, 'waits')", (ticket, [blocker]))

    def committed(self, move, *args) -> Call:
        """`move` in a transaction of its own, committed, in a thread."""
        def run() -> str:
            conn = self.transaction()
            try:
                move(conn, *args)
                conn.commit()
            finally:
                conn.close()
            return "done"
        return Call(run)

    def create(self, title: str, **more) -> str:
        fixture.TEST_WRITE_TOKEN = self.board.server.write_token
        return fixture.post_json(self.board.base, "/api/tickets/actions/create_ticket",
                                 {"title": title, "body": "b", **more}, caller="director", expect=201)["ticket"]["id"]

    def triage(self, title: str) -> str:
        return self.create(title, state="analysis")

    def deliver(self) -> None:
        for _ in range(4):
            self.board.busy.clear()
            self.board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                           "WHERE dead_lettered_at IS NULL;")
            self.board.one_pass()

    def told(self, role: str, ticket: str) -> list[str]:
        """Every hand-over of `ticket` that has reached `role`'s pane, once what is due has been delivered."""
        self.deliver()
        return [m for m in router.to(self.board.sent, role) if m.startswith(f"{ticket} -- ") and "entered Implementation" in m]

    def queued(self, role: str, ticket: str) -> int:
        return int(self.board.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE kind = 'transition' "
                                  f"AND ticket_id = '{ticket}' AND target_role = '{role}';"))

    def holder(self, role: str) -> str:
        return self.board.sql(f"SELECT ticket_board.ticket_current_reserved_ticket('{role}');")

    def active(self, role: str, title: str, **more) -> str:
        """A ticket `role` has been handed and works on."""
        ticket = self.create(title, assignee=role, **more)
        check(self.holder(role) == ticket and len(self.told(role, ticket)) == 1, f"{role} is handed {title}")
        return ticket

    def finish(self, *tickets: str) -> None:
        for ticket in tickets:
            answer = self.board.act(ticket, "cancel", "director")
            check("ok" in answer, f"{ticket} is done with: {answer}")
        self.deliver()

    def beside(self, what: str, first, second) -> None:
        """`second` starts while `first` has done its work and has not committed; both land."""
        conn = self.transaction()
        first(conn)
        later = self.committed(second)
        waited = creation.waits_for_lock(self.board, later)
        self.end(conn)
        check(later.done() and waited and later.answer, f"{what}: the second waits for the first and then lands: {later}")

    def handed_once(self, what: str, role: str, ticket: str) -> None:
        check(self.holder(role) == ticket, f"{what}: {ticket} takes {role}'s slot, not {self.holder(role)}")
        told = self.told(role, ticket)
        check(len(told) == 1, f"{what}: {role} is handed {ticket} exactly once: {told}")


def beside_a_close(moves: Moves) -> None:
    for order in ("the close commits first", "the route commits first"):
        old, new = moves.active("main", f"active, {order}"), moves.triage(f"routed, {order}")
        steps = [lambda conn, t=old: moves.cancel(conn, t), lambda conn, t=new: moves.route(conn, t, "main")]
        moves.beside(order, *(steps if order.startswith("the close") else reversed(steps)))
        moves.handed_once(order, "main", new)
        moves.finish(new)


def beside_a_blocker(moves: Moves) -> None:
    """The active ticket stops holding its implementer by getting a blocker, not by ending."""
    for order in ("the blocker commits first", "the route commits first, then the blocker"):
        old, new = moves.active("ops", f"active, {order}"), moves.triage(f"routed, {order}")
        other = moves.triage(f"in the way, {order}")
        steps = [lambda conn, t=old, b=other: moves.block(conn, t, b), lambda conn, t=new: moves.route(conn, t, "ops")]
        moves.beside(order, *(steps if order.startswith("the blocker") else reversed(steps)))
        moves.handed_once(order, "ops", new)
        moves.finish(new, other, old)


def a_return(moves: Moves) -> None:
    """Rework comes back to its author while the ticket the author took meanwhile is being closed."""
    board = moves.board
    rework = moves.active("app", "goes to Audit and back")
    answer = board.act(rework, "submit_to_audit_without_commit", "app", reason="nothing to commit", text="nothing to commit")
    check(board.where(rework) == ["audit", "audit"], f"it is with Audit: {answer}")
    # A review holds its author; blocked, it does not, and stays released once the blocker is gone.
    in_the_way = moves.triage("in Audit's way")
    check("ok" in board.act(rework, "set_blockers", "director", blocked_by=[in_the_way], blocked_reason="w"), "and blocked")
    meanwhile = moves.active("app", "taken meanwhile")
    moves.finish(in_the_way)
    before = len(router.to(board.sent, "app"))
    conn = moves.transaction()
    moves.cancel(conn, meanwhile)
    back = Call(lambda: board.act(rework, "audit_kick_back", "audit", reason="again", text="again", problems=1,
                                  review_effort="normal"))
    waited = creation.waits_for_lock(board, back)
    moves.end(conn)
    check(back.done() and waited and "ok" in (back.answer or {}), f"the return waits for the close and lands: {back}")
    check(board.where(rework) == ["in_progress", "app"] and moves.holder("app") == rework, "it is app's active ticket")
    moves.deliver()
    told = [m for m in router.to(board.sent, "app")[before:] if m.startswith(f"{rework} -- ")]
    check(len(told) == 1, f"app is told of the return exactly once: {told}")
    moves.finish(rework)


def two_routes(moves: Moves) -> None:
    first, second = moves.triage("routed first"), moves.triage("routed beside it")
    moves.beside("two routes", lambda conn: moves.route(conn, first, "main"), lambda conn: moves.route(conn, second, "main"))
    check(moves.queued("main", second) == 0, "a ticket routed behind one being routed has no notice")
    moves.handed_once("two routes", "main", first)
    check(moves.told("main", second) == [], f"{second} waits in main's queue")
    moves.finish(first)
    moves.handed_once("two routes, the first closed", "main", second)
    moves.finish(second)


def crossing(moves: Moves) -> None:
    """main and app review each other's work, and both send it back at once: each return concerns both. Whichever lock is
    taken, both ask for app's first, so neither holds what the other waits for."""
    board = moves.board
    for taken in ("app", "main"):
        tickets = {}
        for author, reviewer in (("main", "app"), ("app", "main")):
            ticket = tickets[author] = moves.active(author, f"{author}'s, reviewed by {reviewer}, {taken} taken",
                                                      needs_inspection=True)
            for operation, actor, more in (("submit_to_audit_without_commit", author, {}),
                                           ("reassign", "director", {"assignee": reviewer})):
                answer = {} if board.where(ticket) == ["inspection", reviewer] else board.act(
                    ticket, operation, actor, reason="r", text="r", **more)
                check("refused" not in answer, f"{ticket}: {operation}: {answer}")
            check(board.where(ticket) == ["inspection", reviewer], f"{ticket} is with {reviewer}: {board.where(ticket)}")
        gate = moves.transaction(LOCK.format(taken))
        calls = []
        for number, (author, reviewer) in enumerate((("main", "app"), ("app", "main")), start=1):
            calls.append(Call(lambda t=tickets[author], r=reviewer: board.act(t, "inspector_kick_back", r, reason="r", text="r")))
            check(creation.waits_for_lock(board, calls[-1], number), f"return {number} of two that cross waits: {calls[-1]}")
        moves.end(gate)
        check(all(c.done() and "ok" in (c.answer or {}) for c in calls), f"returns that cross, {taken} taken: {calls}")
        for author in ("main", "app"):
            check(board.where(tickets[author]) == ["in_progress", author], f"{author} has its own back")
        moves.finish(*tickets.values())


def a_dependent(moves: Moves) -> None:
    """The ticket routed waits on the one being closed: the close updates its row, which the route holds. So a close must
    not hold the implementer's lock by then."""
    old, waits = moves.active("main", "closed under its dependent"), moves.triage("waits on it")
    answer = moves.board.act(waits, "set_blockers", "director", blocked_by=[old], blocked_reason="w")
    check("ok" in answer, f"{waits} waits on {old}: {answer}")
    route = moves.transaction(f"SELECT 1 FROM ticket_board.tickets WHERE id = '{waits}' FOR UPDATE")
    close = moves.committed(moves.cancel, old)
    waited = creation.waits_for_lock(moves.board, close)
    routed = Call(lambda: moves.route(route, waits, "main"))
    check(routed.done() and not routed.error, f"the route goes on, and does not deadlock with the close: {routed}")
    moves.end(route)
    check(close.done() and waited and close.answer, f"the close waits for it and lands: {close}")
    check(moves.holder("main") == waits, f"{waits} is main's active ticket")
    moves.deliver()
    told = [m for m in router.to(moves.board.sent, "main") if m.startswith(f"{waits} -- ")]
    check(len(told) == 1, f"main is told of it once, when its blocker is gone: {told}")
    moves.finish(waits)


def with_peer_review() -> dict:
    """The example workflow with a Router, and main and app as the owners of its first review stage."""
    document = router.example(router=True)
    next(s for s in document["stages"] if s["name"] == "inspection")["owners"] = ["main", "app"]
    for transition in document["transitions"]:
        if transition["from"] == "inspection" and "inspector" in transition["actors"]:
            transition["actors"] = ["main", "app"]
    return document


def all_at_once(moves: Moves) -> None:
    """A route, a creation and set_blockers for one implementer all wait while its active ticket is closed."""
    board = moves.board
    old = moves.active("main", "active, closed beside three writes")
    blocked = moves.create("main's, about to be blocked", assignee="main")
    routed, blocker = moves.triage("routed beside them"), moves.triage("blocks one")
    conn = moves.transaction()
    moves.cancel(conn, old)
    calls = []
    for number, start in enumerate((lambda: moves.committed(moves.route, routed, "main"),
                                    lambda: moves.committed(moves.block, blocked, blocker),
                                    lambda: Call(lambda: moves.create("made beside them", assignee="main"))), start=1):
        calls.append(start())
        check(creation.waits_for_lock(board, calls[-1], number), f"write {number} waits for the close: {calls[-1]}")
    moves.end(conn)
    check(all(c.done() and c.answer for c in calls), f"a route, set_blockers and a creation beside a close all land: {calls}")
    left = {routed, str(calls[2].answer)}
    while left:
        holder = moves.holder("main")
        check(holder in left, f"main's slot goes to one of {left}, not {holder}")
        moves.handed_once("beside a close", "main", holder)
        moves.finish(holder)
        left.discard(holder)


def main() -> int:
    with temporary_cluster(prefix="syrd1174-", shutdown="immediate") as cluster:
        board = router.Board(cluster, "routed", with_peer_review())
        moves = Moves(board)
        try:
            board.one_pass()
            for case in (beside_a_close, beside_a_blocker, a_return, two_routes, crossing, a_dependent, all_at_once):
                case(moves)
        finally:
            for conn in moves.connections:
                conn.close()
            board.close()
    schema_function_drift.assert_no_drift("slot_implementers", "settle_serial_focus_for_ticket")
    # schema.sql still carries an older notify_ticket_state_transition first; the last one is what a board runs.
    name = "notify_ticket_state_transition"
    text = schema_function_drift.SCHEMA.read_text()
    last = text[text.rindex(f"CREATE OR REPLACE FUNCTION ticket_board.{name}("):]
    check(last[:last.index("\n$$;") + 4] in schema_function_drift.owning_migration(name).read_text(),
          f"schema.sql's last {name} is the newest migration's")
    print(f"route_during_close_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
