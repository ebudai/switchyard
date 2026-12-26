#!/usr/bin/env python3
"""SYRD-1176: a blocker set while its ticket is being closed is resolved, and the upgrade repairs rows left behind.

`set_blockers` on an existing ticket did not wait for a local blocker that was being closed at the same moment. The
blocker was recorded as unresolved although its ticket was done or cancelled, and nothing resolved it later.

On a real PostgreSQL cluster with a Router and the real board server and listener:

* both orders (close commits first, set_blockers commits first) for a cancelled blocker and for a done blocker;
* two blockers of which one is closing, in both orders, and when the open blocker itself waits on the closing one;
* no deadlock between set_blockers, a close, a creation and a route on the same implementer, nor between two opposite
  set_blockers calls;
* a close that has its ticket's row and not yet the rest (another blocker, the slot, the next ticket in the queue) goes
  on while set_blockers waits: neither waits for the other in a circle;
* set_blockers does not wait for a listener's delivery hold (FOR SHARE) on a blocker ticket;
* the pgu1126 upgrade resolves local blockers left unresolved on done and cancelled tickets, refreshes source_json,
  notifies unblocked owners once (respecting manual control, other unresolved blockers and serial-focus queues), and
  leaves external and operator: blockers untouched.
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
from temporary_cluster import temporary_cluster  # noqa: E402

fixture = router.fixture
Call = creation.Call
MIGRATION = ROOT / "scripts" / "ticket_board" / "migrations" / "pgu1126_syrd1176_set_blockers_during_close.sql"
COMMIT = "a" * 40
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def blocker_state(board: router.Board, ticket: str) -> dict[str, bool]:
    raw = board.sql(
        "SELECT coalesce(jsonb_object_agg(blocker_ticket_id, resolved), '{}'::jsonb)::text "
        f"FROM ticket_board.ticket_blockers WHERE ticket_id = '{ticket}';"
    )
    return json.loads(raw)


def prepare_for_done(moves: routing.Moves, title: str, assignee: str = "app") -> str:
    """Create a ticket and advance it to director_review so `mark_done` closes it to `done`."""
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


def set_blockers(conn: psycopg.Connection, ticket: str, blockers: list[str], reason: str = "waits") -> None:
    conn.execute("SELECT ticket_board.set_blockers(%s, %s, %s)", (ticket, blockers, reason))


def both_orders_for_close(moves: routing.Moves, kind: str) -> None:
    """Both commit orders between closing a blocker (`cancelled` or `done`) and `set_blockers`."""
    board = moves.board
    for order in ("close commits first", "set_blockers commits first"):
        if kind == "done":
            blocker = prepare_for_done(moves, f"done blocker ({order})")
            close_step = lambda conn, b=blocker: close_to_done(conn, b)
        else:
            blocker = moves.triage(f"cancelled blocker ({order})")
            close_step = lambda conn, b=blocker: moves.cancel(conn, b)

        dependent = moves.active("main", f"waits on {kind} ({order})")
        before_sent = len(router.to(board.sent, "main"))

        if order.startswith("close"):
            first = close_step
            second = lambda conn, t=dependent, b=blocker: set_blockers(conn, t, [b])
        else:
            first = lambda conn, t=dependent, b=blocker: set_blockers(conn, t, [b])
            second = close_step

        moves.beside(f"{kind}, {order}", first, second)
        check(board.where(blocker)[0] == kind, f"{kind}, {order}: blocker is {kind}: {board.where(blocker)}")
        check(blocker_state(board, dependent) == {blocker: True},
              f"{kind}, {order}: blocker row is resolved: {blocker_state(board, dependent)}")
        check(board.sql(f"SELECT ticket_board.ticket_has_unresolved_blockers('{dependent}');") == "f",
              f"{kind}, {order}: dependent has no unresolved blockers")
        moves.deliver()
        if order.startswith("set_blockers"):
            unblock_notices = [m for m in router.to(board.sent, "main")[before_sent:] if dependent in m and "unblocked" in m]
            check(len(unblock_notices) == 1,
                  f"{kind}, {order}: owner receives one unblock notice: {unblock_notices}")
        moves.finish(dependent)


def two_blockers_one_closing(moves: routing.Moves) -> None:
    """Two blockers of which one is closing, in both orders, and when the open blocker waits on the closing one."""
    board = moves.board
    for order in ("close commits first", "set_blockers commits first"):
        open_blocker = moves.triage(f"stays open ({order})")
        closing = moves.triage(f"closing ({order})")
        dependent = moves.triage(f"waits on two ({order})")

        if order.startswith("close"):
            first = lambda conn, b=closing: moves.cancel(conn, b)
            second = lambda conn, t=dependent, b1=open_blocker, b2=closing: set_blockers(conn, t, [b1, b2])
        else:
            first = lambda conn, t=dependent, b1=open_blocker, b2=closing: set_blockers(conn, t, [b1, b2])
            second = lambda conn, b=closing: moves.cancel(conn, b)

        moves.beside(f"two blockers, {order}", first, second)
        check(blocker_state(board, dependent) == {open_blocker: False, closing: True},
              f"two blockers, {order}: only the closing one is resolved: {blocker_state(board, dependent)}")
        check(board.sql(f"SELECT ticket_board.ticket_has_unresolved_blockers('{dependent}');") == "t",
              f"two blockers, {order}: dependent still waits on the open blocker")
        moves.finish(open_blocker)
        check(blocker_state(board, dependent) == {open_blocker: True, closing: True},
              f"two blockers, {order}: closing the second resolves both")
        moves.finish(dependent)

    # Linked blockers: open_blocker already waits on closing, so close(closing) updates open_blocker.
    open_blocker = moves.triage("linked open blocker")
    closing = moves.triage("linked closing blocker")
    dependent = moves.triage("waits on both linked")
    check("ok" in board.act(open_blocker, "set_blockers", "director", blocked_by=[closing], blocked_reason="chain"),
          "open_blocker waits on closing")
    moves.beside(
        "linked blockers",
        lambda conn: moves.cancel(conn, closing),
        lambda conn: set_blockers(conn, dependent, [open_blocker, closing]),
    )
    check(blocker_state(board, open_blocker) == {closing: True}, "linked: open_blocker's blocker resolved")
    check(blocker_state(board, dependent) == {open_blocker: False, closing: True},
          f"linked: dependent sees closing resolved and open_blocker unresolved: {blocker_state(board, dependent)}")
    moves.finish(open_blocker, dependent)


def no_deadlock_with_close_create_route(moves: routing.Moves) -> None:
    """set_blockers, a close, a creation and a route on one implementer all land without deadlock."""
    board = moves.board
    old = moves.active("main", "active, closed beside set_blockers + create + route")
    queued = moves.create("queued on main, blocked on old and other", assignee="main")
    routed = moves.triage("routed to main beside them")
    other = moves.triage("other open blocker")

    conn = moves.transaction()
    moves.cancel(conn, old)

    calls = []
    for number, start in enumerate((
        lambda: moves.committed(set_blockers, queued, [old, other]),
        lambda: Call(lambda: moves.create("created waiting on old", assignee="main", blocked_by=[old], blocked_reason="w")),
        lambda: moves.committed(moves.route, routed, "main"),
    ), start=1):
        calls.append(start())
        check(creation.waits_for_lock(board, calls[-1], number), f"concurrent writer {number} waits for close: {calls[-1]}")

    moves.end(conn)
    check(all(c.done() and not c.error and c.answer for c in calls),
          f"set_blockers, create and route beside a close all land without deadlock: {calls}")
    created = str(calls[1].answer)
    check(blocker_state(board, queued) == {old: True, other: False},
          f"queued sees old resolved and other unresolved: {blocker_state(board, queued)}")
    check(blocker_state(board, created) == {old: True},
          f"created sees old resolved: {blocker_state(board, created)}")
    moves.finish(other, queued, created, routed)

    # Opposite set_blockers calls (Y -> [X] vs X -> [Y]): no deadlock; one lands and the other sees a cycle.
    x = moves.triage("opposite X")
    y = moves.triage("opposite Y")
    tx1 = moves.transaction()
    set_blockers(tx1, y, [x])
    tx2 = moves.committed(set_blockers, x, [y])
    waited = creation.waits_for_lock(board, tx2)
    moves.end(tx1)
    check(tx2.done() and waited, f"opposite set_blockers waits rather than deadlocking: {tx2}")
    check("cycle" in tx2.error.lower(), f"opposite set_blockers reports a cycle, not a deadlock: {tx2.error}")
    check(blocker_state(board, y) == {x: False}, "first set_blockers landed cleanly")
    moves.finish(x, y)

    # Delivery hold (FOR SHARE) on a blocker does not block set_blockers.
    held_blocker = moves.triage("held for delivery")
    target = moves.triage("blocked on held ticket")
    hold = moves.transaction(f"SELECT 1 FROM ticket_board.tickets WHERE id = '{held_blocker}' FOR SHARE")
    call = moves.committed(set_blockers, target, [held_blocker])
    check(call.done(5.0) and call.answer and not call.error,
          f"set_blockers does not wait for a FOR SHARE delivery hold on the blocker: {call}")
    moves.end(hold)
    check(blocker_state(board, target) == {held_blocker: False}, "blocker recorded during delivery hold")
    moves.finish(held_blocker, target)


def row(ticket: str, mode: str = "UPDATE") -> str:
    return f"SELECT 1 FROM ticket_board.tickets WHERE id = '{ticket}' FOR {mode}"


def goes_on(moves: routing.Moves, what: str, held: psycopg.Connection, ticket: str, blockers: list[str], then) -> None:
    """`set_blockers` waits for `held`, a write part of the way through; `held` then does the rest, and both land."""
    call = moves.committed(set_blockers, ticket, blockers)
    check(creation.waits_for_lock(moves.board, call), f"{what}: set_blockers waits: {call}")
    rest = Call(lambda: then(held) or "done")
    check(rest.done() and rest.answer and not rest.error, f"{what}: what it waits for goes on: {rest}")
    moves.end(held)
    check(call.done() and call.answer and not call.error, f"{what}: set_blockers lands: {call}")


def waits_with_nothing_held(moves: routing.Moves) -> None:
    """A close takes its ticket's row first, and the slot and the waiting tickets later. Each case stops one in between."""
    board = moves.board

    # The close goes on to the ticket that waits on it.
    closing, other, waits = (moves.triage(f"mid-close: {n}") for n in ("closing", "other", "waits"))
    set_first = moves.committed(set_blockers, waits, [closing])
    check(set_first.done() and set_first.answer, f"{waits} waits on {closing}: {set_first}")
    goes_on(moves, "a blocker's row", moves.transaction(row(closing)), waits, [closing, other],
            lambda conn: moves.cancel(conn, closing))
    check(blocker_state(board, waits) == {closing: True, other: False}, f"both blockers: {blocker_state(board, waits)}")
    moves.finish(other, waits)

    # The same for a blocker that set_blockers is taking away: the close already has the row between the two.
    closing, other, waits = (moves.triage(f"taken away: {n}") for n in ("closing", "other", "waits"))
    set_first = moves.committed(set_blockers, waits, [closing])
    check(set_first.done() and set_first.answer, f"{waits} waits on {closing}: {set_first}")
    goes_on(moves, "a blocker taken away", moves.transaction(
        row(closing), f"SELECT 1 FROM ticket_board.ticket_blockers WHERE ticket_id = '{waits}' FOR UPDATE"),
        waits, [other], lambda conn: moves.cancel(conn, closing))
    check(blocker_state(board, waits) == {other: False}, f"the other blocker alone: {blocker_state(board, waits)}")
    moves.finish(other, waits)

    # The close has the slot, and hands it to the ticket that set_blockers is for.
    active, queued = moves.active("main", "has the slot"), moves.create("next on main", assignee="main")
    blocker = moves.triage("blocks the next one")
    goes_on(moves, "the slot", moves.transaction(routing.LOCK.format("main")), queued, [blocker],
            lambda conn: moves.cancel(conn, active))
    check(blocker_state(board, queued) == {blocker: False}, f"{queued} is blocked: {blocker_state(board, queued)}")
    moves.finish(blocker, queued)

    # set_blockers takes the slot from the active ticket, and the ticket it would pass to is being closed.
    active, queued = moves.active("main", "gives up the slot"), moves.create("next, being closed", assignee="main")
    last, blocker = moves.create("after that one", assignee="main"), moves.triage("blocks the active one")
    goes_on(moves, "the next ticket", moves.transaction(row(queued)), active, [blocker],
            lambda conn: moves.cancel(conn, queued))
    check(board.where(queued)[0] == "cancelled", f"{queued} is closed: {board.where(queued)}")
    moves.handed_once("the next ticket was being closed", "main", last)
    moves.finish(last, blocker, active)

    # Once one lock is free, set_blockers lets go of it again before it waits for the next.
    active, target = moves.active("main", "has the slot"), moves.create("waits for two locks", assignee="main")
    blocker = moves.triage("the first lock")
    first, second = moves.transaction(row(blocker)), moves.transaction(routing.LOCK.format("main"))
    call = moves.committed(set_blockers, target, [blocker])
    check(creation.waits_for_lock(board, call), f"two locks: set_blockers waits for the blocker: {call}")
    moves.end(first)
    for _ in range(100):
        if board.sql("SELECT count(*) FROM pg_locks WHERE NOT granted AND locktype = 'advisory';") == "1":
            break
        call.done(0.05)
    else:
        raise AssertionError(f"FAILED CHECK: two locks: set_blockers goes on to wait for the slot: {call}")
    rest = Call(lambda: moves.cancel(second, blocker) or "done")
    check(rest.done() and rest.answer and not rest.error, f"two locks: the blocker is free to be closed: {rest}")
    moves.end(second)
    check(call.done() and call.answer and not call.error, f"two locks: set_blockers lands: {call}")
    check(blocker_state(board, target) == {blocker: True}, f"two locks: resolved: {blocker_state(board, target)}")
    moves.finish(active, target)

    # A ticket in review holds its last implementer's slot, not only its reviewer's. The close has that slot and goes on to
    # the ticket set_blockers names, which waits on the one being closed.
    review, closing = moves.active("app", "in review"), moves.triage("closed beside a review")
    answer = board.act(review, "submit_to_audit_without_commit", "app", reason="ok", text="ok")
    check(board.where(review) == ["audit", "audit"], f"{review} is with Audit: {answer}")
    named = moves.create("app's, waits on the one being closed", assignee="app")
    set_first = moves.committed(set_blockers, named, [closing])
    check(set_first.done() and set_first.answer, f"{named} waits on {closing}: {set_first}")
    goes_on(moves, "the author's slot of a ticket in review", moves.transaction(routing.LOCK.format("app")), review, [named],
            lambda conn: moves.cancel(conn, closing))
    check(blocker_state(board, review) == {named: False} and blocker_state(board, named) == {closing: True},
          f"a ticket in review: {blocker_state(board, review)}, {blocker_state(board, named)}")
    moves.finish(named)
    answer = board.act(review, "audit_kick_back", "audit", reason="again", text="again", problems=1, review_effort="normal")
    check(board.where(review) == ["in_progress", "app"], f"{review} comes back, to be closed: {answer}")
    moves.finish(review)

    # A blocker named in lower case is the same ticket.
    closing, target = moves.triage("named in lower case"), moves.triage("waits on the lower-case one")
    goes_on(moves, "a lower-case name", moves.transaction(row(closing)), target, [closing.lower()],
            lambda conn: moves.cancel(conn, closing))
    check(blocker_state(board, target) == {closing: True}, f"a lower-case name: {blocker_state(board, target)}")
    moves.finish(target)

    # A write to the blocker that changes no key, as the plain UPDATE of a close, is waited for as well.
    blocker, target = moves.triage("being updated"), moves.triage("waits on the updated one")
    goes_on(moves, "a plain update", moves.transaction(row(blocker, "NO KEY UPDATE")), target, [blocker],
            lambda conn: moves.cancel(conn, blocker))
    check(blocker_state(board, target) == {blocker: True}, f"a plain update: {blocker_state(board, target)}")
    moves.finish(target)


def upgrade_repairs_stale_rows(moves: routing.Moves) -> None:
    """Running pgu1126 repairs local blockers left unresolved on done/cancelled tickets and tells owners once."""
    board = moves.board

    done_blocker = prepare_for_done(moves, "already done blocker")
    cancelled_blocker = moves.triage("already cancelled blocker")
    open_blocker = moves.triage("still open blocker")

    # 1. Implementer ticket already handed over, left stuck on a done blocker.
    t_impl = moves.active("main", "stuck on done blocker")
    ans = board.act(t_impl, "set_blockers", "director", blocked_by=[done_blocker], blocked_reason="stale")
    check("ok" in ans, f"t_impl blocked on done_blocker: {ans}")
    # 2. Director triage ticket left stuck on a cancelled blocker.
    t_dir = moves.create("stuck on cancelled blocker", state="analysis", assignee="director")
    check("ok" in board.act(t_dir, "set_blockers", "director", blocked_by=[cancelled_blocker], blocked_reason="stale"),
          "t_dir blocked on cancelled_blocker")
    # 3. Ticket with a done local blocker PLUS external and operator: blockers (must NOT be touched or unblocked).
    t_ext = moves.create("has external and operator blockers", state="analysis", assignee="director")
    check("ok" in board.act(
        t_ext, "set_blockers", "director",
        blocked_by=[done_blocker, "otherproject:EXT-1", "operator:alice"],
        blocked_reason="mixed",
    ), "t_ext blocked on done + external + operator")
    # 4. Ticket with a cancelled local blocker PLUS an open local blocker (still blocked by open_blocker).
    t_mixed = moves.create("has cancelled and open blockers", state="analysis", assignee="director")
    check("ok" in board.act(t_mixed, "set_blockers", "director", blocked_by=[cancelled_blocker, open_blocker], blocked_reason="two"),
          "t_mixed blocked on cancelled + open")
    # 5. Manually controlled ticket stuck on a done blocker (resolved, but silent).
    t_manual = moves.create("manually controlled stuck", state="analysis", assignee="director")
    check("ok" in board.act(t_manual, "set_blockers", "director", blocked_by=[done_blocker], blocked_reason="manual"),
          "t_manual blocked on done_blocker")
    check("ok" in board.act(t_manual, "set_manually_controlled", "director", manually_controlled=True),
          "t_manual manually controlled")
    # 6. Queued implementer ticket stuck on a done blocker behind an active ops ticket (resolved, waits in queue).
    ops_active = moves.active("ops", "ops active ticket")
    t_queued = moves.create("ops queued stuck on done", assignee="ops")
    check("ok" in board.act(t_queued, "set_blockers", "director", blocked_by=[done_blocker], blocked_reason="queued"),
          "t_queued blocked on done_blocker")

    # 7. Two queued tickets of an implementer with nothing active: one is handed over, once.
    # The later ticket's row comes first, so the slot goes to the other one while the later one's row is repaired.
    t_next = moves.create("app's next, stuck on done", assignee="app")
    t_later = moves.create("app's later, stuck on done", assignee="app", blocked_by=[done_blocker], blocked_reason="w")
    check("ok" in board.act(t_next, "set_blockers", "director", blocked_by=[done_blocker], blocked_reason="w"),
          "t_next blocked on done_blocker")

    # Now close both blockers, then simulate the pre-fix race by flipping those rows back to resolved = false.
    done_call = moves.committed(close_to_done, done_blocker)
    check(done_call.done() and not done_call.error and board.where(done_blocker)[0] == "done",
          f"done_blocker closed to done: {done_call}")
    check("ok" in board.act(cancelled_blocker, "cancel", "director"), "cancelled_blocker cancelled")

    # Simulate the pre-fix race: flip those closed local blockers back to resolved = false and refresh source_json.
    for t_id, b_id in ((t_later, done_blocker), (t_next, done_blocker), (t_impl, done_blocker), (t_dir, cancelled_blocker), (t_ext, done_blocker),
                       (t_mixed, cancelled_blocker), (t_manual, done_blocker), (t_queued, done_blocker)):
        board.sql(
            f"UPDATE ticket_board.ticket_blockers SET resolved = false WHERE ticket_id = '{t_id}' AND blocker_ticket_id = '{b_id}';"
            "SELECT set_config('ticket_board.workflow_actor', 'test:setup', false);"
            f"SELECT ticket_board.refresh_ticket_source_json('{t_id}');"
        )
        check(blocker_state(board, t_id)[b_id] is False, f"simulated stale unresolved row ({t_id}, {b_id})")

    # app has had other work since, now finished, so the upgrade changes which ticket has its slot.
    moves.finish(moves.active("app", "app's last ticket"))
    moves.deliver()
    # Closing done_blocker announced app's next ticket already; the rows left behind are of tickets nobody announced.
    board.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE kind = 'transition';")
    before_main = len(router.to(board.sent, "main"))
    before_dir = len(router.to(board.sent, "director"))
    before_ops = len(router.to(board.sent, "ops"))

    traced = board.sql("SELECT coalesce(max(id), 0) FROM ticket_board.notification_trace;")
    # Apply the upgrade migration.
    fixture.psql(board.admin, MIGRATION.read_text(encoding="utf-8"))
    # What it queued, from the trace: the board drops a duplicate or a notice that no longer holds from the queue itself.
    queued = {t: int(board.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE event = 'enqueue' "
                               f"AND kind = 'transition' AND id > {traced} AND ticket_id = '{t}';"))
              for t in (t_impl, t_dir, t_next, t_ext, t_mixed, t_manual, t_queued, t_later)}
    check(queued == {t_impl: 1, t_dir: 1, t_next: 1, t_ext: 0, t_mixed: 0, t_manual: 0, t_queued: 0, t_later: 0},
          f"the upgrade queues one notice for each ticket that can go on, and none for the rest: {queued}")
    moves.deliver()

    # Check resolved states and source_json.
    check(blocker_state(board, t_impl) == {done_blocker: True}, f"upgrade resolved t_impl: {blocker_state(board, t_impl)}")
    check(blocker_state(board, t_dir) == {cancelled_blocker: True}, f"upgrade resolved t_dir: {blocker_state(board, t_dir)}")
    check(blocker_state(board, t_ext) == {done_blocker: True, "otherproject:EXT-1": False, "operator:alice": False},
          f"upgrade left external and operator blockers untouched: {blocker_state(board, t_ext)}")
    check(blocker_state(board, t_mixed) == {cancelled_blocker: True, open_blocker: False},
          f"upgrade resolved only cancelled blocker on t_mixed: {blocker_state(board, t_mixed)}")
    check(blocker_state(board, t_manual) == {done_blocker: True},
          f"upgrade resolved t_manual: {blocker_state(board, t_manual)}")
    check(blocker_state(board, t_queued) == {done_blocker: True},
          f"upgrade resolved t_queued: {blocker_state(board, t_queued)}")

    # Verify source_json reflects resolved = true.
    src_impl = json.loads(board.sql(f"SELECT source_json::text FROM ticket_board.tickets WHERE id = '{t_impl}';"))
    check(src_impl.get("blockers") == [{"id": done_blocker, "resolved": True}],
          f"source_json refreshed for t_impl: {src_impl.get('blockers')}")

    # Verify notifications.
    main_new = [m for m in router.to(board.sent, "main")[before_main:] if t_impl in m]
    check(len(main_new) == 1 and "unblocked" in main_new[0], f"main notified once for t_impl: {main_new}")
    dir_new = router.to(board.sent, "director")[before_dir:]
    check(len([m for m in dir_new if t_dir in m]) == 1, f"director notified once for t_dir: {dir_new}")
    check(not any(t_ext in m for m in dir_new), f"t_ext stays blocked, not notified: {dir_new}")
    check(not any(t_mixed in m for m in dir_new), f"t_mixed stays blocked, not notified: {dir_new}")
    check(not any(t_manual in m for m in dir_new), f"t_manual is manually controlled, not notified: {dir_new}")
    ops_new = [m for m in router.to(board.sent, "ops")[before_ops:] if t_queued in m]
    check(ops_new == [], f"t_queued waits behind ops_active, not notified yet: {ops_new}")

    # Closing ops_active now hands t_queued to ops.
    moves.finish(ops_active)
    moves.handed_once("t_queued after ops_active closes", "ops", t_queued)

    # Re-running the migration is idempotent and sends no further notices.
    after_main = len(router.to(board.sent, "main"))
    after_dir = len(router.to(board.sent, "director"))
    fixture.psql(board.admin, MIGRATION.read_text(encoding="utf-8"))
    moves.deliver()
    check(len(router.to(board.sent, "main")) == after_main, "re-running migration sends no duplicate to main")
    check(len(router.to(board.sent, "director")) == after_dir, "re-running migration sends no duplicate to director")

    moves.finish(t_impl, t_dir, open_blocker, t_mixed, t_manual, t_queued, t_next, t_later)


def main() -> int:
    with temporary_cluster(prefix="syrd1176-", shutdown="immediate") as cluster:
        board = router.Board(cluster, "routed", router.example(router=True))
        moves = routing.Moves(board)
        try:
            board.one_pass()
            both_orders_for_close(moves, "cancelled")
            both_orders_for_close(moves, "done")
            two_blockers_one_closing(moves)
            no_deadlock_with_close_create_route(moves)
            waits_with_nothing_held(moves)
            upgrade_repairs_stale_rows(moves)
        finally:
            for conn in moves.connections:
                conn.close()
            board.close()
    schema_function_drift.assert_no_drift("lock_tickets_for_set_blockers", "set_blockers")
    print(f"set_blockers_during_close_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
