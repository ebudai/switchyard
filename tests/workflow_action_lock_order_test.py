#!/usr/bin/env python3
"""SYRD-1197: two closes, a close and a route, or two cancels crossing on the same implementers do not deadlock.

A close previously locked its own ticket row, then resolved each waiting dependent's blocker (taking each dependent's
implementer advisory lock in table order and updating each dependent's row), and finally settled its own implementer's
slot (taking its advisory lock and locking the next queued ticket's row FOR KEY SHARE via the hand-over notice's
foreign key). A concurrent close, route, or cancel on a linked ticket or the next queued ticket took those locks in the
opposite order and deadlocked.

On a real PostgreSQL cluster with a Router and the real board server and listener, this suite forces each crossing:

* two closes crossing on two implementers (both directions, and `done` crossing with `cancel`);
* a close and a route crossing on a dependent ticket (both directions: close holds slot vs route holds ticket row);
* two cancels crossing on the same implementer (active ticket vs next queued ticket, both directions);
* two cancels crossing on a blocker and its dependent;
* `mark_done` on a ticket in review (holding its last implementer's slot) beside cancelling the next queued ticket;
* `request_scope_change` on a plan-gated board beside an open write and a close or submission of the plan owner's
  active ticket;
* a listener delivery hold (`FOR SHARE`) on the next queued ticket does not block closing the active ticket;
* migration `pgu1133` matches `schema.sql` with no drift.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import create_during_delivery_test as creation  # noqa: E402  (isolates the tmux bus as it loads)
import psycopg  # noqa: E402
import route_during_close_test as routing  # noqa: E402
import router_role_board_test as router  # noqa: E402
import schema_function_drift  # noqa: E402
from scripts.ticket_board import plan_gate  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

fixture = router.fixture
Call = creation.Call
MIGRATION = ROOT / "scripts" / "ticket_board" / "migrations" / "pgu1133_syrd1197_workflow_action_lock_order.sql"
COMMIT = "a" * 40
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def row(ticket: str, mode: str = "UPDATE") -> str:
    return f"SELECT 1 FROM ticket_board.tickets WHERE id = '{ticket}' FOR {mode}"


def deadlocks(board: router.Board) -> int:
    return int(board.sql("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database();"))


def blocker_state(board: router.Board, ticket: str) -> dict[str, bool]:
    raw = board.sql(
        "SELECT coalesce(jsonb_object_agg(blocker_ticket_id, resolved), '{}'::jsonb)::text "
        f"FROM ticket_board.ticket_blockers WHERE ticket_id = '{ticket}';"
    )
    return json.loads(raw)


def prepare_for_done(moves: routing.Moves, title: str, assignee: str) -> str:
    board = moves.board
    ticket = moves.create(title, assignee=assignee, needs_audit=False, needs_user_signoff=False)
    moves.deliver()
    answer = board.act(ticket, "submit_to_audit_without_commit", assignee, reason="ok", text="ok")
    check("ok" in answer, f"{ticket} submitted to director_review: {answer}")
    check(board.where(ticket) == ["director_review", "director"], f"{ticket} is in director_review: {board.where(ticket)}")
    moves.deliver()
    return ticket


def close_to_done(conn: psycopg.Connection, ticket: str) -> None:
    conn.execute(routing.ACTION, (ticket, "mark_done", json.dumps({"commit_hash": COMMIT})))


def goes_on(moves: routing.Moves, what: str, held: psycopg.Connection, waiter_move, holder_move) -> None:
    """`waiter_move` waits on `held` with nothing held; `holder_move` finishes in `held` and commits, then waiter lands."""
    call = moves.committed(waiter_move)
    check(creation.waits_for_lock(moves.board, call), f"{what}: second writer waits: {call}")
    rest = Call(lambda: holder_move(held) or "done")
    check(rest.done() and rest.answer and not rest.error, f"{what}: first writer finishes without deadlock: {rest}")
    moves.end(held)
    check(call.done() and call.answer and not call.error, f"{what}: second writer lands without deadlock: {call}")


def two_closes_on_two_implementers(moves: routing.Moves) -> None:
    """Two closes that each concern main and app (own slot + dependent's slot) cross without deadlocking."""
    board = moves.board
    for held_role in ("app", "main"):
        close_a = moves.active("main", f"close_a ({held_role})")
        close_b = moves.active("app", f"close_b ({held_role})")
        dep_b = moves.create(f"dep_b ({held_role})", assignee="app", blocked_by=[close_a], blocked_reason="waits a")
        dep_a = moves.create(f"dep_a ({held_role})", assignee="main", blocked_by=[close_b], blocked_reason="waits b")

        # Hold the dependent's slot so the waiting close must acquire its dependent's slot in the all-or-nothing
        # step (not hold its own slot while waiting on the dependent's slot).
        if held_role == "app":
            waiter = lambda conn, t=close_a: moves.cancel(conn, t)
            holder = lambda conn, t=close_b: moves.cancel(conn, t)
        else:
            waiter = lambda conn, t=close_b: moves.cancel(conn, t)
            holder = lambda conn, t=close_a: moves.cancel(conn, t)

        goes_on(moves, f"two closes crossing (held {held_role})",
                moves.transaction(routing.LOCK.format(held_role)), waiter, holder)

        check(board.where(close_a)[0] == "cancelled" and board.where(close_b)[0] == "cancelled",
              f"two closes ({held_role}): both cancelled: {board.where(close_a)}, {board.where(close_b)}")
        check(blocker_state(board, dep_a) == {close_b: True} and blocker_state(board, dep_b) == {close_a: True},
              f"two closes ({held_role}): both dependents unblocked")
        moves.handed_once(f"two closes ({held_role}) main", "main", dep_a)
        moves.handed_once(f"two closes ({held_role}) app", "app", dep_b)
        moves.finish(dep_a, dep_b)

    # One close is `mark_done` (from director_review, last_implementer_assignee = main) waiting on its dependent's
    # slot (`app`) while `cancel` on `app` finishes and needs `main`.
    done_a = prepare_for_done(moves, "done_a crossing with cancel_b", assignee="main")
    close_b = moves.active("app", "cancel_b crossing with done_a")
    dep_b = moves.create("dep_b waits on done_a", assignee="app", blocked_by=[done_a], blocked_reason="waits done_a")
    dep_a = moves.create("dep_a waits on cancel_b", assignee="main", blocked_by=[close_b], blocked_reason="waits cancel_b")

    goes_on(moves, "done crossing with cancel (held app)",
            moves.transaction(routing.LOCK.format("app")),
            lambda conn: close_to_done(conn, done_a),
            lambda conn: moves.cancel(conn, close_b))

    check(board.where(done_a)[0] == "done" and board.where(close_b)[0] == "cancelled",
          f"done+cancel: states are done and cancelled: {board.where(done_a)}, {board.where(close_b)}")
    check(blocker_state(board, dep_a) == {close_b: True} and blocker_state(board, dep_b) == {done_a: True},
          "done+cancel: both dependents unblocked")
    moves.handed_once("done+cancel main", "main", dep_a)
    moves.handed_once("done+cancel app", "app", dep_b)
    moves.finish(dep_a, dep_b)


def close_crossing_with_route(moves: routing.Moves) -> None:
    """A close and a route on a ticket waiting on the closing one cross in both directions without deadlocking."""
    board = moves.board

    # Direction A: close holds main's slot, route starts and waits with nothing held, close updates routed and commits.
    closing = moves.active("main", "close vs route (slot held)")
    routed = moves.create("routed while blocker closes (slot held)", state="analysis",
                          blocked_by=[closing], blocked_reason="waits")
    goes_on(moves, "close vs route (close holds slot)",
            moves.transaction(routing.LOCK.format("main")),
            lambda conn: moves.route(conn, routed, "main"),
            lambda conn: moves.cancel(conn, closing))
    check(board.where(closing)[0] == "cancelled" and board.where(routed) == ["in_progress", "main"],
          f"close vs route (slot held): {board.where(closing)}, {board.where(routed)}")
    check(blocker_state(board, routed) == {closing: True}, "close vs route (slot held): blocker resolved")
    moves.handed_once("close vs route (slot held)", "main", routed)
    moves.finish(routed)

    # Direction B: route holds routed's row, close starts and waits on routed with nothing held, route takes slot and commits.
    closing = moves.active("main", "close vs route (row held)")
    routed = moves.create("routed while blocker closes (row held)", state="analysis",
                          blocked_by=[closing], blocked_reason="waits")
    goes_on(moves, "close vs route (route holds row)",
            moves.transaction(row(routed)),
            lambda conn: moves.cancel(conn, closing),
            lambda conn: moves.route(conn, routed, "main"))
    check(board.where(closing)[0] == "cancelled" and board.where(routed) == ["in_progress", "main"],
          f"close vs route (row held): {board.where(closing)}, {board.where(routed)}")
    check(blocker_state(board, routed) == {closing: True}, "close vs route (row held): blocker resolved")
    moves.handed_once("close vs route (row held)", "main", routed)
    moves.finish(routed)


def two_cancels_crossing(moves: routing.Moves) -> None:
    """Two cancels at once: active vs next queued ticket on one implementer, and blocker vs dependent (SYRD-1175 note)."""
    board = moves.board

    # 1a. Active ticket vs next queued ticket: cancel(queued) holds queued's row; cancel(active) waits with nothing held.
    active = moves.active("main", "active cancelled beside queued (row held)")
    queued = moves.create("queued cancelled beside active (row held)", assignee="main")
    third = moves.create("third takes slot (row held)", assignee="main")
    goes_on(moves, "two cancels active/queued (queued row held)",
            moves.transaction(row(queued)),
            lambda conn: moves.cancel(conn, active),
            lambda conn: moves.cancel(conn, queued))
    check(board.where(active)[0] == "cancelled" and board.where(queued)[0] == "cancelled",
          f"two cancels (row held): both cancelled: {board.where(active)}, {board.where(queued)}")
    moves.handed_once("two cancels (row held)", "main", third)
    moves.finish(third)

    # 1b. Mirror: cancel(active) holds main's slot; cancel(queued) waits on slot with nothing held.
    active = moves.active("main", "active cancelled beside queued (slot held)")
    queued = moves.create("queued cancelled beside active (slot held)", assignee="main")
    third = moves.create("third takes slot (slot held)", assignee="main")
    goes_on(moves, "two cancels active/queued (slot held)",
            moves.transaction(routing.LOCK.format("main")),
            lambda conn: moves.cancel(conn, queued),
            lambda conn: moves.cancel(conn, active))
    check(board.where(active)[0] == "cancelled" and board.where(queued)[0] == "cancelled",
          f"two cancels (slot held): both cancelled: {board.where(active)}, {board.where(queued)}")
    moves.handed_once("two cancels (slot held)", "main", third)
    moves.finish(third)

    # 2. Blocker vs dependent: cancel(blocker) holds app's slot; cancel(dep) waits on app's slot with nothing held.
    # cancel(blocker) resolves dep's blocker and commits; cancel(dep) then sees dep unblocked and cancels it.
    blocker = moves.active("main", "blocker cancelled beside dep (slot held)")
    dep = moves.create("dep cancelled beside blocker (slot held)", assignee="app",
                       blocked_by=[blocker], blocked_reason="waits")
    goes_on(moves, "two cancels blocker/dep (slot held)",
            moves.transaction(routing.LOCK.format("app")),
            lambda conn: moves.cancel(conn, dep),
            lambda conn: moves.cancel(conn, blocker))
    check(board.where(blocker)[0] == "cancelled" and board.where(dep)[0] == "cancelled",
          f"two cancels blocker/dep (slot held): both cancelled")


def mark_done_in_review_beside_cancel_next(moves: routing.Moves) -> None:
    """`mark_done` on a ticket in review (whose last implementer holds the slot) beside cancelling the next ticket."""
    board = moves.board
    in_review = prepare_for_done(moves, "in review, main is last implementer", assignee="main")
    queued = moves.create("next in main queue beside mark_done", assignee="main")
    third = moves.create("third in main queue after mark_done", assignee="main")

    goes_on(moves, "mark_done in review beside cancel next (next row held)",
            moves.transaction(row(queued)),
            lambda conn: close_to_done(conn, in_review),
            lambda conn: moves.cancel(conn, queued))

    check(board.where(in_review)[0] == "done" and board.where(queued)[0] == "cancelled",
          f"mark_done in review beside cancel next: {board.where(in_review)}, {board.where(queued)}")
    moves.handed_once("mark_done in review beside cancel next", "main", third)
    moves.finish(third)


def scope_change_crossing(cluster) -> None:
    """`request_scope_change` on a plan-gated board beside an open write and a close or submission of the plan owner."""
    board = router.Board(cluster, "planned", plan_gate.with_plan_gate(router.example(router=True), owner="main"))
    moves = routing.Moves(board)
    try:
        board.sql("ALTER SYSTEM SET deadlock_timeout = '20ms';")
        board.sql("SELECT pg_reload_conf();")
        board.one_pass()
        for how in ("cancel", "submit"):
            active = moves.active("main", f"active beside scope change ({how})")
            unrelated = moves.triage(f"unrelated open write ({how})")
            target = moves.triage(f"scope change target ({how})")

            holder = moves.transaction()
            moves.cancel(holder, unrelated)

            scope = Call(lambda t=target: board.act(t, "request_scope_change", "director", reason="missing"))
            waited_scope = creation.waits_for_lock(board, scope)
            if how == "cancel":
                other = Call(lambda a=active: board.act(a, "cancel", "director"))
            else:
                other = Call(lambda a=active: board.act(
                    a, "submit_to_audit_without_commit", "main", reason="done", text="done"))
            waited_other = creation.waits_for_lock(board, other, 2)

            moves.end(holder)
            check(scope.done(15.0) and other.done(15.0),
                  f"scope change ({how}): both finish: scope={scope}, other={other}")
            check(waited_scope and waited_other,
                  f"scope change ({how}): both waited on the open write: scope={waited_scope}, other={waited_other}")
            check("ok" in (scope.answer or "") and not scope.error,
                  f"scope change ({how}): request_scope_change landed: {scope}")
            check("ok" in (other.answer or "") and not other.error,
                  f"scope change ({how}): {how} landed without deadlock: {other}")
            expected_state = "cancelled" if how == "cancel" else "audit"
            check(board.where(active)[0] == expected_state,
                  f"scope change ({how}): active reached {expected_state}: {board.where(active)}")

            for tid in board.sql("SELECT id FROM ticket_board.tickets WHERE state NOT IN ('done', 'cancelled');").split():
                board.act(tid, "cancel", "director")
            moves.deliver()
        check(deadlocks(board) == 0, f"zero deadlocks on plan-gated board: {deadlocks(board)}")
    finally:
        for conn in moves.connections:
            conn.close()
        board.close()


def delivery_hold_does_not_block_close(moves: routing.Moves) -> None:
    """A listener's FOR SHARE delivery hold on the next queued ticket does not block closing the active ticket."""
    board = moves.board
    active = moves.active("ops", "active closed during delivery hold on next")
    queued = moves.create("next held FOR SHARE", assignee="ops")
    hold = moves.transaction(row(queued, "SHARE"))
    call = moves.committed(moves.cancel, active)
    check(call.done(5.0) and call.answer and not call.error,
          f"close does not wait for FOR SHARE delivery hold on next ticket: {call}")
    moves.end(hold)
    check(board.where(active)[0] == "cancelled", f"active is cancelled: {board.where(active)}")
    moves.handed_once("close during delivery hold", "ops", queued)
    moves.finish(queued)


def main() -> int:
    schema_function_drift.assert_no_drift(
        "lock_for_workflow_action",
        "perform_workflow_action_as",
    )
    with temporary_cluster(prefix="s1197", shutdown="immediate") as cluster:
        board = router.Board(cluster, "routed", router.example(router=True))
        moves = routing.Moves(board)
        try:
            board.sql("ALTER SYSTEM SET deadlock_timeout = '20ms';")
            board.sql("SELECT pg_reload_conf();")
            board.one_pass()
            two_closes_on_two_implementers(moves)
            close_crossing_with_route(moves)
            two_cancels_crossing(moves)
            mark_done_in_review_beside_cancel_next(moves)
            delivery_hold_does_not_block_close(moves)
            check(deadlocks(board) == 0, f"zero PostgreSQL deadlocks across all crossings: {deadlocks(board)}")
        finally:
            for conn in moves.connections:
                conn.close()
            board.close()
        scope_change_crossing(cluster)
    print(f"workflow_action_lock_order_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
