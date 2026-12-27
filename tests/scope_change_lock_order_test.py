#!/usr/bin/env python3
"""SYRD-1213: request_scope_change and set_blockers on one implementer's tickets do not deadlock.

Previously, request_scope_change locked its target ticket row (FOR UPDATE), then created a plan ticket
(SHARE ROW EXCLUSIVE on ticket_board.tickets), routed it to the plan owner, and finally called set_blockers on the
target ticket (needing the target's implementer assignment lock). Meanwhile set_blockers on another ticket of the
same implementer took row locks and that implementer's assignment lock before acquiring ROW EXCLUSIVE on
ticket_board.tickets in UPDATE, so it queued behind request_scope_change's table lock while holding the assignment
lock request_scope_change later waited on.

On a real PostgreSQL cluster with a Router and the real board server and listener on a plan-gated board, this suite
forces:

* request_scope_change on a queued ticket of `app` beside set_blockers (and cancel) on `app`'s active ticket behind
  an open write on an unrelated ticket (fails on f1b909e0 with a PostgreSQL deadlock);
* request_scope_change waiting on `app`'s assignment lock while the holder runs set_blockers on `app`'s active ticket
  (proving request_scope_change does not hold SHARE ROW EXCLUSIVE while waiting for the slot);
* request_scope_change reusing an existing open plan ticket beside set_blockers on `app`'s active ticket;
* request_scope_change on `app`'s active ticket (handing the slot to the next queued ticket) while that next queued
  ticket's row is held and cancelled;
* crossings for every remaining lock in lock_for_scope_change: unresolved local blocker row, resolved local blocker
  row (both creating a plan ticket and reusing an open one), reused open plan ticket row, plan owner's slot, and
  last implementer's slot (ticket in Audit whose author is `app`);
* a listener's FOR SHARE delivery hold on `app`'s next queued ticket does not block request_scope_change;
* migration pgu1135 matches schema.sql with no drift.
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

Call = creation.Call
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def deadlocks(board: router.Board) -> int:
    return int(board.sql("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database();"))


def row(ticket: str, mode: str = "UPDATE") -> str:
    return f"SELECT 1 FROM ticket_board.tickets WHERE id = '{ticket}' FOR {mode}"


def cleanup_open(moves: routing.Moves) -> None:
    board = moves.board
    for _ in range(4):
        open_ids = board.sql(
            "SELECT id FROM ticket_board.tickets WHERE state NOT IN ('done', 'cancelled') ORDER BY ticket_number DESC;"
        ).split()
        if not open_ids:
            break
        for tid in open_ids:
            answer = board.act(tid, "cancel", "director")
            if "ok" not in answer:
                board.act(tid, "defer", "director")
    remaining = board.sql("SELECT id FROM ticket_board.tickets WHERE state NOT IN ('done', 'cancelled');").split()
    check(not remaining, f"cleanup left open tickets: {remaining}")
    moves.deliver()


def scope_change_beside_set_blockers_and_cancel(moves: routing.Moves) -> None:
    """Force request_scope_change on app's queued ticket beside set_blockers/cancel on app's active ticket."""
    board = moves.board
    for how in ("set_blockers", "cancel"):
        active = moves.active("app", f"A {how}")
        _next_q = moves.create(f"N {how}", assignee="app")
        target = moves.create(f"T {how}", assignee="app")
        unrelated = moves.triage(f"Z {how}")
        blocker = moves.triage(f"Y {how}")

        holder = moves.transaction()
        moves.cancel(holder, unrelated)

        scope = Call(lambda t=target: board.act(t, "request_scope_change", "director", reason="missing"))
        waited_scope = creation.waits_for_lock(board, scope)
        if how == "set_blockers":
            other = Call(lambda a=active, y=blocker: board.act(
                a, "set_blockers", "director", blocked_by=[y], blocked_reason="waiting on Y"))
        else:
            other = Call(lambda a=active: board.act(a, "cancel", "director"))
        waited_other = creation.waits_for_lock(board, other)

        moves.end(holder)
        check(scope.done(15.0) and other.done(15.0),
              f"{how}: both writes finish: scope={scope}, other={other}")
        check(waited_scope and waited_other,
              f"{how}: both waited on the open write: scope={waited_scope}, other={waited_other}")
        check(isinstance(scope.answer, dict) and "ok" in scope.answer and not scope.error,
              f"{how}: request_scope_change landed: {scope}")
        check(isinstance(other.answer, dict) and "ok" in other.answer and not other.error,
              f"{how}: {how} landed without deadlock: {other}")

        plan_id = scope.answer["ok"]["plan"]["plan_ticket"]
        check(scope.answer["ok"]["plan"]["created"] is True, f"{how}: new plan ticket created: {scope.answer}")
        check(plan_id in board.ticket(target)["blocked_by"],
              f"{how}: {target} blocked on {plan_id}: {board.ticket(target)['blocked_by']}")
        if how == "set_blockers":
            check(blocker in board.ticket(active)["blocked_by"],
                  f"{how}: {active} blocked on {blocker}: {board.ticket(active)['blocked_by']}")
        else:
            check(board.where(active)[0] == "cancelled", f"{how}: {active} cancelled: {board.where(active)}")

        cleanup_open(moves)


def scope_change_releases_table_lock_while_waiting_for_slot(moves: routing.Moves) -> None:
    """While app's slot is held, request_scope_change waits with nothing held so set_blockers in the holder lands."""
    board = moves.board
    active = moves.active("app", "A slot-held")
    target = moves.create("T slot-held", assignee="app")
    blocker = moves.triage("Y slot-held")

    holder = moves.transaction(routing.LOCK.format("app"))
    scope = Call(lambda: board.act(target, "request_scope_change", "director", reason="missing"))
    check(creation.waits_for_lock(board, scope), f"slot-held: scope change waits on app slot: {scope}")

    def run_set_blockers(conn: psycopg.Connection) -> str:
        conn.execute("SELECT ticket_board.set_blockers(%s, %s, %s);", (active, [blocker], "waiting"))
        return "done"

    holder_write = Call(lambda: run_set_blockers(holder))
    check(holder_write.done(10.0) and holder_write.answer == "done" and not holder_write.error,
          f"slot-held: set_blockers in holder finishes without waiting on table lock: {holder_write}")
    moves.end(holder)

    check(scope.done(15.0) and isinstance(scope.answer, dict) and "ok" in scope.answer and not scope.error,
          f"slot-held: request_scope_change lands after holder commits: {scope}")
    plan_id = scope.answer["ok"]["plan"]["plan_ticket"]
    check(plan_id in board.ticket(target)["blocked_by"],
          f"slot-held: {target} blocked on {plan_id}")
    check(blocker in board.ticket(active)["blocked_by"],
          f"slot-held: {active} blocked on {blocker}")

    cleanup_open(moves)


def scope_change_reusing_open_plan_beside_set_blockers(moves: routing.Moves) -> None:
    """request_scope_change reusing an existing open plan ticket crosses cleanly with set_blockers on app."""
    board = moves.board
    seed = moves.triage("seed scope change")
    first = board.act(seed, "request_scope_change", "director", reason="first gap")
    check("ok" in first, f"seed scope change failed: {first}")
    existing_plan = first["ok"]["plan"]["plan_ticket"]

    active = moves.active("app", "A reuse")
    target = moves.create("T reuse", assignee="app")
    unrelated = moves.triage("Z reuse")
    blocker = moves.triage("Y reuse")

    holder = moves.transaction()
    moves.cancel(holder, unrelated)

    scope = Call(lambda: board.act(target, "request_scope_change", "director", reason="second gap"))
    waited_scope = creation.waits_for_lock(board, scope)
    other = Call(lambda: board.act(active, "set_blockers", "director", blocked_by=[blocker], blocked_reason="w"))
    waited_other = creation.waits_for_lock(board, other)

    moves.end(holder)
    check(scope.done(15.0) and other.done(15.0), f"reuse: both finish: scope={scope}, other={other}")
    check(waited_scope and waited_other, f"reuse: both waited: scope={waited_scope}, other={waited_other}")
    check(isinstance(scope.answer, dict) and "ok" in scope.answer and not scope.error, f"reuse: scope ok: {scope}")
    check(isinstance(other.answer, dict) and "ok" in other.answer and not other.error, f"reuse: other ok: {other}")
    check(scope.answer["ok"]["plan"]["created"] is False, f"reuse: reused existing plan: {scope.answer}")
    check(scope.answer["ok"]["plan"]["plan_ticket"] == existing_plan,
          f"reuse: pointed at {existing_plan}: {scope.answer}")
    check(existing_plan in board.ticket(target)["blocked_by"], f"reuse: {target} blocked on {existing_plan}")

    cleanup_open(moves)


def scope_change_on_active_ticket_beside_cancel_next(moves: routing.Moves) -> None:
    """Scope change on app's active ticket (releasing slot to next) beside cancelling that next ticket."""
    board = moves.board
    active = moves.active("app", "A active scope")
    queued = moves.create("N cancelled beside active scope", assignee="app")
    third = moves.create("Third takes app slot", assignee="app")

    holder = moves.transaction(row(queued))
    scope = Call(lambda: board.act(active, "request_scope_change", "director", reason="missing active"))
    check(creation.waits_for_lock(board, scope), f"active/next: scope waits on queued row: {scope}")

    cancel_next = Call(lambda: moves.cancel(holder, queued) or "done")
    check(cancel_next.done(10.0) and cancel_next.answer == "done" and not cancel_next.error,
          f"active/next: cancel(queued) finishes without deadlock: {cancel_next}")
    moves.end(holder)

    check(scope.done(15.0) and isinstance(scope.answer, dict) and "ok" in scope.answer and not scope.error,
          f"active/next: scope change lands: {scope}")
    check(board.where(queued)[0] == "cancelled", f"active/next: {queued} cancelled")
    moves.handed_once("active/next handoff", "app", third)

    cleanup_open(moves)


def scope_change_every_lock_crossing(moves: routing.Moves) -> None:
    """Exercise every lock of lock_for_scope_change against a holder that later updates tickets (add_comment)."""
    board = moves.board

    def cross(what: str, target: str, held_sql: str, touch_ticket: str, *, expect_created: bool) -> None:
        holder = moves.transaction(held_sql)
        scope = Call(lambda: board.act(target, "request_scope_change", "director", reason=f"missing ({what})"))
        check(creation.waits_for_lock(board, scope), f"{what}: scope change waits on held lock: {scope}")

        def comment_in_holder(conn: psycopg.Connection) -> str:
            conn.execute("SELECT ticket_board.add_comment(%s, %s, false);", (touch_ticket, f"late ({what})"))
            return "done"

        other = Call(lambda: comment_in_holder(holder))
        check(other.done(10.0) and other.answer == "done" and not other.error,
              f"{what}: holder add_comment finishes without deadlock: {other}")
        moves.end(holder)

        check(scope.done(15.0) and isinstance(scope.answer, dict) and "ok" in scope.answer and not scope.error,
              f"{what}: request_scope_change lands without deadlock: {scope}")
        check(scope.answer["ok"]["plan"]["created"] is expect_created,
              f"{what}: created={expect_created}: {scope.answer}")
        plan_id = scope.answer["ok"]["plan"]["plan_ticket"]
        check(plan_id in board.ticket(target)["blocked_by"],
              f"{what}: {target} blocked on {plan_id}: {board.ticket(target)['blocked_by']}")
        cleanup_open(moves)

    # 1. Unresolved local blocker row (FOR SHARE loop).
    blocker = moves.triage("unresolved blocker R")
    target = moves.create("T blocked on unresolved R", assignee="app")
    check("ok" in board.act(target, "set_blockers", "director", blocked_by=[blocker], blocked_reason="w"),
          "set unresolved blocker")
    cross("unresolved blocker row", target, row(blocker, "NO KEY UPDATE"), blocker, expect_created=True)

    # 2a. Resolved local blocker row (new plan ticket).
    blocker = moves.triage("resolved blocker R (new plan)")
    target = moves.create("T with resolved R (new plan)", assignee="app")
    check("ok" in board.act(target, "set_blockers", "director", blocked_by=[blocker], blocked_reason="w"),
          "set blocker before resolving")
    check("ok" in board.act(blocker, "cancel", "director"), "resolve blocker")
    cross("resolved blocker row (new plan)", target, row(blocker, "NO KEY UPDATE"), blocker, expect_created=True)

    # 2b. Resolved local blocker row (reusing an open plan ticket).
    seed = moves.triage("seed for resolved reuse")
    check("ok" in board.act(seed, "request_scope_change", "director", reason="open plan"), "seed open plan")
    blocker = moves.triage("resolved blocker R (reuse plan)")
    target = moves.create("T with resolved R (reuse plan)", assignee="app")
    check("ok" in board.act(target, "set_blockers", "director", blocked_by=[blocker], blocked_reason="w"),
          "set blocker before resolving (reuse)")
    check("ok" in board.act(blocker, "cancel", "director"), "resolve blocker (reuse)")
    cross("resolved blocker row (reuse plan)", target, row(blocker, "NO KEY UPDATE"), blocker, expect_created=False)

    # 3. Reused open plan ticket's row.
    seed = moves.triage("seed for open plan row")
    first = board.act(seed, "request_scope_change", "director", reason="open plan")
    check("ok" in first, f"seed open plan row: {first}")
    open_plan = first["ok"]["plan"]["plan_ticket"]
    target = moves.create("T reusing open plan", assignee="app")
    cross("reused open plan row", target, row(open_plan, "NO KEY UPDATE"), open_plan, expect_created=False)

    # 4. Plan owner's slot (main).
    active_owner = moves.active("main", "A plan owner slot")
    target = moves.triage("T needing plan owner slot")
    cross("plan owner slot", target, routing.LOCK.format("main"), active_owner, expect_created=True)

    # 5. Last implementer's slot (ticket in Audit whose last_implementer_assignee is app).
    in_audit = moves.active("app", "T in audit (last impl app)")
    submitted = board.act(in_audit, "submit_to_audit_without_commit", "app", reason="done", text="done")
    check("ok" in submitted and board.where(in_audit)[0] == "audit",
          f"submitted to audit: {submitted} {board.where(in_audit)}")
    unrelated = moves.triage("X touched by app slot holder")
    cross("last implementer slot", in_audit, routing.LOCK.format("app"), unrelated, expect_created=True)


def delivery_hold_does_not_block_scope_change(moves: routing.Moves) -> None:
    """A listener's FOR SHARE delivery hold on app's next queued ticket does not block request_scope_change."""
    board = moves.board
    active = moves.active("app", "A delivery hold")
    queued = moves.create("N held FOR SHARE", assignee="app")
    hold = moves.transaction(row(queued, "SHARE"))
    call = Call(lambda: board.act(active, "request_scope_change", "director", reason="missing during hold"))
    check(call.done(5.0) and isinstance(call.answer, dict) and "ok" in call.answer and not call.error,
          f"delivery hold: request_scope_change did not block on FOR SHARE: {call}")
    moves.end(hold)
    cleanup_open(moves)


def main() -> int:
    with temporary_cluster(prefix="s1213", shutdown="immediate") as cluster:
        board = router.Board(cluster, "planned", plan_gate.with_plan_gate(router.example(router=True), owner="main"))
        moves = routing.Moves(board)
        try:
            board.sql("ALTER SYSTEM SET deadlock_timeout = '20ms';")
            board.sql("SELECT pg_reload_conf();")
            board.one_pass()
            scope_change_beside_set_blockers_and_cancel(moves)
            scope_change_releases_table_lock_while_waiting_for_slot(moves)
            scope_change_reusing_open_plan_beside_set_blockers(moves)
            scope_change_on_active_ticket_beside_cancel_next(moves)
            scope_change_every_lock_crossing(moves)
            delivery_hold_does_not_block_scope_change(moves)
            check(deadlocks(board) == 0, f"zero PostgreSQL deadlocks across all crossings: {deadlocks(board)}")
        finally:
            for conn in moves.connections:
                conn.close()
            board.close()
    schema_function_drift.assert_no_drift(
        "lock_tickets_for_set_blockers",
        "lock_for_scope_change",
        "request_scope_change",
    )
    print(f"scope_change_lock_order_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
