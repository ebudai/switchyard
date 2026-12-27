#!/usr/bin/env python3
"""SYRD-1195: a ticket created (or bug filed) while the blocker it names is being closed is handed over once.

`create_ticket` and `file_bug` suppressed the creation notice whenever `blocker_count > 0`, even after
`lock_board_for_new_ticket` waited for every named blocker's close to commit. The new ticket then held the
implementer's slot (or Router's queue) with its blocker already resolved, and nobody was told.

On a real PostgreSQL cluster with a Router and the real board server and listener:

* `create_ticket` straight to a free implementer while its blocker is being closed (`cancelled` and `done`), in both
  commit orders: handed over to the implementer exactly once;
* `create_ticket` straight to an implementer whose own active ticket is the closing blocker: handed over once;
* `create_ticket` straight to a busy implementer while an unrelated blocker closes: queued silently behind the active
  ticket, then handed over once when that active ticket closes;
* `create_ticket` with two blockers where one is closing and the other is still open, and with a closing blocker plus
  an external blocker: stays unannounced until the remaining blocker resolves/releases;
* `file_bug` while its blocker is being closed (both Router-placed default and implementer-placed when `analysis`
  allows implementers), in both commit orders, and when the blocker stays open: handed over once when unblocked, and
  silent while still blocked;
* `schema_function_drift` verifies `create_ticket` and `file_bug` match between `schema.sql` and migrations.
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
import route_during_close_test as routing  # noqa: E402
import router_role_board_test as router  # noqa: E402
import schema_function_drift  # noqa: E402
import set_blockers_during_close_test as blockers_close  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

fixture = router.fixture
Call = creation.Call
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def file_bug(board: router.Board, caller: str, source_ticket_id: str, title: str, **more) -> str:
    fixture.TEST_WRITE_TOKEN = board.server.write_token
    made = fixture.post_json(
        board.base,
        "/api/tickets/actions/file_bug",
        {"title": title, "body": "b", "source_ticket_id": source_ticket_id, **more},
        caller=caller,
        expect=201,
    )
    return made["ticket"]["id"]


def notices_for(board: router.Board, role: str, ticket: str) -> list[str]:
    return [m for m in router.to(board.sent, role) if m.startswith(f"{ticket} -- ")]


def create_to_free_implementer(moves: routing.Moves, kind: str) -> None:
    """`create_ticket` straight to a free implementer while its blocker closes (`cancelled` or `done`), both orders."""
    board = moves.board
    for order in ("close commits first", "create commits first"):
        if kind == "done":
            blocker = blockers_close.prepare_for_done(moves, f"done blocker ({order})", assignee="ops")
            close_step = lambda conn, b=blocker: blockers_close.close_to_done(conn, b)
        else:
            blocker = moves.triage(f"cancelled blocker ({order})")
            close_step = lambda conn, b=blocker: moves.cancel(conn, b)
            moves.deliver()

        if order.startswith("close"):
            conn = moves.transaction()
            close_step(conn)
            call = Call(lambda b=blocker, o=order: moves.create(
                f"created during {kind} ({o})", assignee="app", blocked_by=[b], blocked_reason="waits"
            ))
            waited = creation.waits_for_lock(board, call)
            moves.end(conn)
            check(call.done() and waited and not call.error and call.answer,
                  f"{kind}, {order}: creation waited for close and landed: {call}")
            created = str(call.answer)
        else:
            conn = moves.transaction()
            conn.execute("SELECT set_config('ticket_board.new_ticket_placement', 'assignee:app', true);")
            raw_created = conn.execute(
                "SELECT ticket_board.create_ticket(%s, 'b', 'analysis', 'app', %s, 'waits', false, true)",
                (f"created before {kind} ({order})", [blocker]),
            ).fetchone()[0]
            created = raw_created.decode() if isinstance(raw_created, bytes) else str(raw_created)
            close_call = moves.committed(close_step)
            waited = creation.waits_for_lock(board, close_call)
            moves.end(conn)
            check(close_call.done() and waited and not close_call.error,
                  f"{kind}, {order}: close waited for creation and landed: {close_call}")

        check(board.where(blocker)[0] == kind, f"{kind}, {order}: blocker is {kind}: {board.where(blocker)}")
        check(board.where(created) == ["in_progress", "app"],
              f"{kind}, {order}: created is in_progress/app: {board.where(created)}")
        check(blockers_close.blocker_state(board, created) == {blocker: True},
              f"{kind}, {order}: blocker row resolved: {blockers_close.blocker_state(board, created)}")
        moves.handed_once(f"create_ticket {kind} ({order})", "app", created)
        moves.finish(created)


def create_blocking_on_own_active_ticket(moves: routing.Moves) -> None:
    """Blocker closing is the implementer's own active ticket: new ticket takes the freed slot and is handed once."""
    board = moves.board
    active = moves.active("app", "app active ticket being closed")
    conn = moves.transaction()
    moves.cancel(conn, active)
    call = Call(lambda: moves.create(
        "waits on app active ticket", assignee="app", blocked_by=[active], blocked_reason="after active"
    ))
    waited = creation.waits_for_lock(board, call)
    moves.end(conn)
    check(call.done() and waited and not call.error and call.answer,
          f"creation waiting on active ticket waited and landed: {call}")
    created = str(call.answer)
    check(blockers_close.blocker_state(board, created) == {active: True},
          f"active blocker resolved: {blockers_close.blocker_state(board, created)}")
    moves.handed_once("blocking on own active ticket", "app", created)
    moves.finish(created)


def create_to_busy_implementer(moves: routing.Moves) -> None:
    """Implementer already holds another active ticket: new ticket queues silently, then is handed once later."""
    board = moves.board
    active = moves.active("app", "app keeps holding slot")
    unrelated = moves.triage("unrelated closing blocker")
    moves.deliver()

    conn = moves.transaction()
    moves.cancel(conn, unrelated)
    call = Call(lambda: moves.create(
        "queued behind active after blocker closes", assignee="app", blocked_by=[unrelated], blocked_reason="waits"
    ))
    waited = creation.waits_for_lock(board, call)
    moves.end(conn)
    check(call.done() and waited and not call.error and call.answer,
          f"busy-implementer creation waited and landed: {call}")
    created = str(call.answer)
    check(moves.holder("app") == active, f"active still holds app's slot: {moves.holder('app')}")
    check(moves.told("app", created) == [], f"queued ticket is not announced while app is busy: {moves.told('app', created)}")
    check(moves.queued("app", created) == 0, f"no transition notice queued prematurely: {moves.queued('app', created)}")

    moves.finish(active)
    moves.handed_once("busy implementer after active closes", "app", created)
    moves.finish(created)


def open_blocker_stays_unannounced(moves: routing.Moves) -> None:
    """A ticket with an open local blocker (alone or beside a closing one) or an external blocker stays unannounced."""
    board = moves.board

    # Single open blocker: unannounced until closed.
    open_b = moves.triage("still open blocker")
    moves.deliver()
    waiting = moves.create("waits on open blocker", assignee="app", blocked_by=[open_b], blocked_reason="open")
    check(board.where(waiting) == ["in_progress", "app"], f"waiting ticket placed in in_progress/app: {board.where(waiting)}")
    check(moves.holder("app") != waiting, f"blocked ticket does not hold app's slot: {moves.holder('app')}")
    check(moves.queued("app", waiting) == 0,
          f"open-blocked ticket queues no transition notice on creation: {moves.queued('app', waiting)}")
    check(moves.told("app", waiting) == [], f"open-blocked ticket stays unannounced: {moves.told('app', waiting)}")
    moves.finish(open_b)
    moves.handed_once("open blocker closed later", "app", waiting)
    moves.finish(waiting)

    # Two blockers: one closing during creation, one still open.
    closing = moves.triage("closing of pair")
    still_open = moves.triage("open of pair")
    moves.deliver()
    conn = moves.transaction()
    moves.cancel(conn, closing)
    call = Call(lambda: moves.create(
        "waits on closing and open", assignee="app", blocked_by=[closing, still_open], blocked_reason="pair"
    ))
    waited = creation.waits_for_lock(board, call)
    moves.end(conn)
    check(call.done() and waited and not call.error and call.answer, f"two-blocker creation landed: {call}")
    paired = str(call.answer)
    check(blockers_close.blocker_state(board, paired) == {closing: True, still_open: False},
          f"only closing blocker resolved: {blockers_close.blocker_state(board, paired)}")
    check(moves.queued("app", paired) == 0,
          f"still-blocked pair queues no transition notice on creation: {moves.queued('app', paired)}")
    check(moves.told("app", paired) == [], f"still-blocked pair stays unannounced: {moves.told('app', paired)}")
    moves.finish(still_open)
    moves.handed_once("second blocker of pair closed", "app", paired)
    moves.finish(paired)

    # Closing local blocker + external blocker: still unannounced until external blocker is released.
    closing_ext = moves.triage("closing beside external")
    moves.deliver()
    conn = moves.transaction()
    moves.cancel(conn, closing_ext)
    call = Call(lambda: moves.create(
        "waits on closing and external", assignee="app",
        blocked_by=[closing_ext, "operator:eric"], blocked_reason="external"
    ))
    waited = creation.waits_for_lock(board, call)
    moves.end(conn)
    check(call.done() and waited and not call.error and call.answer, f"external+closing creation landed: {call}")
    ext_ticket = str(call.answer)
    check(blockers_close.blocker_state(board, ext_ticket) == {closing_ext: True, "operator:eric": False},
          f"only local blocker resolved beside external: {blockers_close.blocker_state(board, ext_ticket)}")
    check(moves.queued("app", ext_ticket) == 0,
          f"external-blocked ticket queues no transition notice on creation: {moves.queued('app', ext_ticket)}")
    check(moves.told("app", ext_ticket) == [], f"external-blocked ticket stays unannounced: {moves.told('app', ext_ticket)}")
    released = board.act(ext_ticket, "release_external_blocker", "director", ref="operator:eric", reason="approved")
    check("ok" in released, f"external blocker released: {released}")
    moves.handed_once("external blocker released", "app", ext_ticket)
    moves.finish(ext_ticket)


def file_bug_during_blocker_close(moves: routing.Moves) -> None:
    """`file_bug` while its blocker is being closed: Router-placed default and open-blocker silence."""
    board = moves.board
    source = moves.triage("source ticket for filed bugs")
    moves.deliver()

    # Router-placed filed bug while blocker is cancelled: Router is told once.
    blocker = moves.triage("closing blocker for router bug")
    moves.deliver()
    conn = moves.transaction()
    moves.cancel(conn, blocker)
    call = Call(lambda: file_bug(board, "app", source, "bug during cancel", blocked_by=[blocker], blocked_reason="w"))
    waited = creation.waits_for_lock(board, call)
    moves.end(conn)
    check(call.done() and waited and not call.error and call.answer, f"file_bug waited and landed: {call}")
    bug_id = str(call.answer)
    check(board.where(bug_id) == ["in_progress", "router"], f"filed bug placed with router: {board.where(bug_id)}")
    check(blockers_close.blocker_state(board, bug_id) == {blocker: True},
          f"filed bug blocker resolved: {blockers_close.blocker_state(board, bug_id)}")
    moves.deliver()
    router_notices = notices_for(board, "router", bug_id)
    check(len(router_notices) == 1, f"router handed filed bug once: {router_notices}")
    moves.finish(bug_id)

    # Router-placed filed bug while blocker is marked done: Router is told once.
    done_blocker = blockers_close.prepare_for_done(moves, "done blocker for router bug", assignee="ops")
    conn = moves.transaction()
    blockers_close.close_to_done(conn, done_blocker)
    call = Call(lambda: file_bug(board, "app", source, "bug during done", blocked_by=[done_blocker], blocked_reason="w"))
    waited = creation.waits_for_lock(board, call)
    moves.end(conn)
    check(call.done() and waited and not call.error and call.answer, f"file_bug during done waited and landed: {call}")
    done_bug = str(call.answer)
    check(board.where(done_bug) == ["in_progress", "router"], f"filed bug placed with router: {board.where(done_bug)}")
    moves.deliver()
    router_notices = notices_for(board, "router", done_bug)
    check(len(router_notices) == 1, f"router handed filed bug (done blocker) once: {router_notices}")
    moves.finish(done_bug)

    # Filed bug with a still-open blocker stays unannounced until that blocker closes.
    open_b = moves.triage("open blocker for filed bug")
    moves.deliver()
    waiting_bug = file_bug(board, "app", source, "bug with open blocker", blocked_by=[open_b], blocked_reason="open")
    check(moves.queued("router", waiting_bug) == 0,
          f"open-blocked filed bug queues no transition notice on creation: {moves.queued('router', waiting_bug)}")
    moves.deliver()
    check(notices_for(board, "router", waiting_bug) == [],
          f"open-blocked filed bug stays unannounced: {notices_for(board, 'router', waiting_bug)}")
    moves.finish(open_b)
    moves.deliver()
    check(len(notices_for(board, "router", waiting_bug)) == 1,
          f"router told once open blocker closes: {notices_for(board, 'router', waiting_bug)}")
    moves.finish(waiting_bug)

    # Filed bug directly to a free implementer when `analysis` allows implementer assignees.
    board.sql(
        "UPDATE ticket_board.workflow_stages SET owner_roles = owner_roles || ARRAY['app'] "
        "WHERE name = 'analysis' AND NOT ('app' = ANY(owner_roles));"
    )
    direct_blocker = moves.triage("closing blocker for direct implementer bug")
    moves.deliver()
    conn = moves.transaction()
    moves.cancel(conn, direct_blocker)
    call = Call(lambda: file_bug(
        board, "main", source, "direct implementer bug during cancel",
        assignee="app", blocked_by=[direct_blocker], blocked_reason="w"
    ))
    waited = creation.waits_for_lock(board, call)
    moves.end(conn)
    check(call.done() and waited and not call.error and call.answer,
          f"implementer-assigned file_bug waited and landed: {call}")
    direct_bug = str(call.answer)
    check(board.where(direct_bug) == ["in_progress", "app"],
          f"implementer-assigned file_bug placed in in_progress/app: {board.where(direct_bug)}")
    check(blockers_close.blocker_state(board, direct_bug) == {direct_blocker: True},
          f"direct bug blocker resolved: {blockers_close.blocker_state(board, direct_bug)}")
    moves.handed_once("implementer-assigned file_bug during cancel", "app", direct_bug)
    moves.finish(direct_bug, source)


def main() -> int:
    with temporary_cluster(prefix="syrd1195-", shutdown="immediate") as cluster:
        board = router.Board(cluster, "routed", router.example(router=True))
        try:
            moves = routing.Moves(board)
            board.one_pass()
            create_to_free_implementer(moves, "cancelled")
            create_to_free_implementer(moves, "done")
            create_blocking_on_own_active_ticket(moves)
            create_to_busy_implementer(moves)
            open_blocker_stays_unannounced(moves)
            file_bug_during_blocker_close(moves)
        finally:
            board.close()
    schema_function_drift.assert_no_drift("create_ticket", "file_bug")
    print(f"create_during_blocker_close_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
