#!/usr/bin/env python3
"""SYRD-1175: the listener's claim of a notice does not deadlock with a write to a ticket.

Every ticket write locks the ticket row first (FOR UPDATE or FOR NO KEY UPDATE) and then touches
ticket_notification_queue. Previously claim_notification locked the queue row FOR UPDATE SKIP LOCKED first and then
called record_notification_trace, whose INSERT into notification_trace took FOR KEY SHARE on tickets(id) via the
foreign key -- the opposite lock order. notification_delivery_superseded (ack_notification / discard_notification),
dead_letter_notification, and dismiss_notification_by_key had the same reversed order.

On a real PostgreSQL cluster with the production-built board and listener:

* Order 1 (writer locks the ticket first, before touching the queue; listener calls claim_notification while the write
  is open):
  - with FOR UPDATE and a non-retiring write (director_edit): claim_notification skips the locked ticket without waiting
    or locking its queue row (claiming another ticket's due notice if one exists), the write commits without deadlock,
    and the next pass delivers the notice once;
  - with FOR UPDATE and a retiring write (cancel): claim_notification skips the locked ticket, cancel commits without
    deadlock, and the retired notice is not delivered;
  - with FOR NO KEY UPDATE (a bare UPDATE on tickets): when the queue row is free, claim_notification takes it
    without blocking or deadlocking (FOR KEY SHARE is compatible with FOR NO KEY UPDATE); when the UPDATE's trigger
    has already locked the queue row, claim_notification skips it without blocking or deadlocking, the write commits,
    and the next pass delivers the notice once;
* Order 2 (claim_notification locks first and holds its transaction open; writer runs concurrently):
  - with a non-retiring write (director_edit): writer waits briefly until claim_notification commits, succeeds without
    deadlock, and the notice is delivered once;
  - with a retiring write (cancel): writer waits briefly until claim_notification commits, succeeds without deadlock,
    and the listener drops the stale notice without delivering it;
* discard_notification, dead_letter_notification, and dismiss_notification_by_key lock tickets before
  ticket_notification_queue, so none deadlocks with a concurrent ticket write that locks the ticket FOR UPDATE and
  then touches the queue;
* ack_notification under hold_for_delivery (FOR SHARE on a second connection) completes without blocking even when a
  ticket write is already waiting for FOR UPDATE on the same ticket;
* database deadlocks count is 0 across the whole run, and schema.sql matches the latest migration for all four updated
  functions.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import held_notice_revalidation_test as held  # noqa: E402  (isolates the tmux bus as it loads)
import psycopg  # noqa: E402
import schema_function_drift  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

fixture = held.fixture
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Call:
    def __init__(self, fn) -> None:
        self.answer: object = None
        self.error = ""
        self.thread = threading.Thread(target=self._run, args=(fn,), daemon=True)
        self.thread.start()

    def _run(self, fn) -> None:
        try:
            self.answer = fn()
        except Exception as exc:  # noqa: BLE001
            self.error = repr(exc)[:400]

    def done(self, seconds: float = 15.0) -> bool:
        self.thread.join(seconds)
        return not self.thread.is_alive()

    def __repr__(self) -> str:
        return f"<{self.answer!r} err={self.error!r}>"


def waits_for_lock(board: held.Board, call: Call) -> bool:
    for _ in range(100):
        if call.done(0.05):
            return False
        if int(board.sql("SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted;")) >= 1:
            return True
    return False


def writer_conn(board: held.Board) -> psycopg.Connection:
    conn = psycopg.connect(board.app.database_url)
    board.app._pg_set_caller_role(conn, "director")
    return conn


def admin_writer_conn(board: held.Board) -> psycopg.Connection:
    """An open transaction as superuser (to place deterministic locks or bare table updates) with director caller role."""
    conn = psycopg.connect(board.admin)
    board.app._pg_set_caller_role(conn, "director")
    return conn


def listener_conn(board: held.Board, *, autocommit: bool = True) -> psycopg.Connection:
    return psycopg.connect(board.listener.conninfo, autocommit=autocommit)


def text(value: object) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def ops_messages(board: held.Board, sent: list[tuple[str, str]], ticket_id: str) -> list[str]:
    ops_target = board.listener.role_targets["ops"]
    return [m for target, m in sent if target == ops_target and ticket_id in m]


def clear_ticket(board: held.Board, ticket_id: str) -> None:
    """Cancel a ticket and drain any resulting notices so the next scenario starts with a free serial slot."""
    board.act(ticket_id, "cancel", "director")
    board.one_pass()


def queue_id(board: held.Board, ticket_id: str) -> int:
    raw = board.sql(
        f"SELECT id FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket_id}' ORDER BY id LIMIT 1;"
    ).strip()
    check(bool(raw), f"expected queued notice for {ticket_id}")
    return int(raw)


def order1_writer_locks_first_non_retiring(board: held.Board) -> None:
    """Writer holds FOR UPDATE on ticket A; claim_notification skips A (claims B instead), write succeeds, A delivered once."""
    check(board.act("PGU-801", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-801 routed")
    check(board.act("PGU-802", "route", "director", state="in_progress", assignee="app") == "ok", "PGU-802 routed")
    qid_a = queue_id(board, "PGU-801")

    w = admin_writer_conn(board)
    try:
        # Hold FOR UPDATE on PGU-801 before touching ticket_notification_queue.
        w.execute("SELECT 1 FROM ticket_board.tickets WHERE id = 'PGU-801' FOR UPDATE").fetchone()

        # Listener runs claim_notification while PGU-801 is locked: must NOT block and must skip PGU-801,
        # claiming PGU-802 instead; a second claim returns None (PGU-801 is still skipped).
        claim1 = Call(lambda: listener_conn(board, autocommit=True).execute(
            "SELECT ticket_id FROM ticket_board.claim_notification()"
        ).fetchone())
        check(claim1.done(5.0) and not claim1.error, f"first claim did not block or error: {claim1}")
        check(claim1.answer is not None and text(claim1.answer[0]) == "PGU-802",
              f"first claim skipped locked PGU-801 and claimed PGU-802: {claim1}")

        claim2 = Call(lambda: listener_conn(board, autocommit=True).execute(
            "SELECT ticket_id FROM ticket_board.claim_notification()"
        ).fetchone())
        check(claim2.done(5.0) and not claim2.error, f"second claim did not block or error: {claim2}")
        check(claim2.answer is None, f"second claim skipped locked PGU-801 and returned None: {claim2}")

        # Now writer touches PGU-801's queue row (simulating a dedupe refresh / update) and performs director_edit.
        w.execute("UPDATE ticket_board.ticket_notification_queue SET updated_at = clock_timestamp() WHERE id = %s",
                  (qid_a,))
        w.execute(f"SET LOCAL SESSION AUTHORIZATION {fixture.SERVICE_ROLE}")
        w.execute("SELECT ticket_board.director_edit('PGU-801', '{\"title\": \"t801 updated\"}'::jsonb, 'clarify')")
        w.commit()
    finally:
        w.close()

    # Release PGU-802's test claim and run the real listener pass: PGU-801's transition notice is delivered once.
    board.sql("UPDATE ticket_board.ticket_notification_queue SET claimed_at = NULL WHERE ticket_id = 'PGU-802';")
    sent = board.one_pass()
    ops_801 = ops_messages(board, sent, "PGU-801")
    check(len(ops_801) == 1, f"PGU-801 delivered exactly once after writer committed: {ops_801}")
    # A second pass must not deliver PGU-801 again.
    again = ops_messages(board, board.one_pass(), "PGU-801")
    check(len(again) == 0, f"PGU-801 not delivered a second time: {again}")
    clear_ticket(board, "PGU-801")
    clear_ticket(board, "PGU-802")


def order1_writer_locks_first_cancel(board: held.Board) -> None:
    """Writer holds FOR UPDATE on ticket A, listener runs claim_notification, writer then cancels A: no deadlock."""
    check(board.act("PGU-803", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-803 routed")
    qid = queue_id(board, "PGU-803")

    w = admin_writer_conn(board)
    try:
        w.execute("SELECT 1 FROM ticket_board.tickets WHERE id = 'PGU-803' FOR UPDATE").fetchone()

        claim = Call(lambda: listener_conn(board, autocommit=True).execute(
            "SELECT ticket_id FROM ticket_board.claim_notification()"
        ).fetchone())
        check(claim.done(5.0) and not claim.error and claim.answer is None,
              f"claim skipped locked PGU-803 without blocking: {claim}")

        # Writer now touches PGU-803's queue row and cancels PGU-803, then commits.
        w.execute("UPDATE ticket_board.ticket_notification_queue SET updated_at = clock_timestamp() WHERE id = %s",
                  (qid,))
        w.execute(f"SET LOCAL SESSION AUTHORIZATION {fixture.SERVICE_ROLE}")
        w.execute("SELECT ticket_board.perform_workflow_action('PGU-803', 'cancel', '{}'::jsonb)")
        w.commit()
    finally:
        w.close()

    check(board.sql("SELECT state FROM ticket_board.tickets WHERE id = 'PGU-803';").strip() == "cancelled",
          "PGU-803 cancel succeeded")
    sent = ops_messages(board, board.one_pass(), "PGU-803")
    impl_sent = [m for m in sent if "entered Implementation" in m]
    check(len(impl_sent) == 0, f"cancelled PGU-803 implementation notice was not delivered: {sent}")
    cancel_sent = [m for m in sent if "entered Cancelled" in m]
    check(len(cancel_sent) == 1, f"cancelled PGU-803 cancellation notice delivered once: {sent}")


def order1_bare_update_for_no_key_update(board: held.Board) -> None:
    """Writer holds FOR NO KEY UPDATE (bare UPDATE on tickets) and touches queue; claim_notification does not deadlock."""
    check(board.act("PGU-804", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-804 routed")
    qid = queue_id(board, "PGU-804")

    # 1. Ticket locked FOR NO KEY UPDATE before queue is touched: FOR KEY SHARE is compatible with FOR NO KEY UPDATE,
    # so claim_notification succeeds without blocking or deadlocking, and the writer can still update q and commit.
    w = admin_writer_conn(board)
    try:
        w.execute("SELECT 1 FROM ticket_board.tickets WHERE id = 'PGU-804' FOR NO KEY UPDATE").fetchone()
        claim = Call(lambda: listener_conn(board, autocommit=True).execute(
            "SELECT ticket_id FROM ticket_board.claim_notification()"
        ).fetchone())
        check(claim.done(5.0) and not claim.error and claim.answer is not None and text(claim.answer[0]) == "PGU-804",
              f"claim succeeded under FOR NO KEY UPDATE without blocking or deadlocking: {claim}")
        w.execute("UPDATE ticket_board.ticket_notification_queue SET updated_at = clock_timestamp() WHERE id = %s",
                  (qid,))
        w.commit()
    finally:
        w.close()

    # 2. Bare UPDATE whose trigger also touches the queue row: FOR UPDATE OF q SKIP LOCKED skips the locked queue row
    # without blocking or deadlocking; once the writer commits, the next pass delivers once.
    board.sql("UPDATE ticket_board.ticket_notification_queue SET claimed_at = NULL WHERE ticket_id = 'PGU-804';")
    w = admin_writer_conn(board)
    try:
        w.execute("UPDATE ticket_board.tickets SET title = 't804 bare' WHERE id = 'PGU-804'")
        claim2 = Call(lambda: listener_conn(board, autocommit=True).execute(
            "SELECT ticket_id FROM ticket_board.claim_notification()"
        ).fetchone())
        check(claim2.done(5.0) and not claim2.error,
              f"claim did not block or deadlock during bare UPDATE: {claim2}")
        w.commit()
    finally:
        w.close()

    board.sql("UPDATE ticket_board.ticket_notification_queue SET claimed_at = NULL WHERE ticket_id = 'PGU-804';")
    sent = ops_messages(board, board.one_pass(), "PGU-804")
    impl_sent = [m for m in sent if "entered Implementation" in m]
    check(len(impl_sent) == 1, f"PGU-804 hand-off delivered exactly once after bare UPDATE committed: {sent}")
    clear_ticket(board, "PGU-804")


def order2_claim_locks_first_non_retiring(board: held.Board) -> None:
    """claim_notification locks first and stays open; concurrent director_edit waits, succeeds, and notice is delivered once."""
    check(board.act("PGU-805", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-805 routed")

    lconn = listener_conn(board, autocommit=False)
    try:
        row = lconn.execute("SELECT notification_id, ticket_id FROM ticket_board.claim_notification()").fetchone()
        check(row is not None and text(row[1]) == "PGU-805", f"listener claimed PGU-805: {row}")

        def do_edit() -> str:
            with writer_conn(board) as w:
                w.execute("SELECT ticket_board.director_edit('PGU-805', '{\"title\": \"t805 edited\"}'::jsonb, 'clarify')")
                w.commit()
            return "ok"

        edit_call = Call(do_edit)
        waited = waits_for_lock(board, edit_call)
        lconn.commit()
        check(edit_call.done(10.0) and not edit_call.error and edit_call.answer == "ok",
              f"director_edit succeeded after claim committed (waited={waited}): {edit_call}")
        check(waited, "director_edit waited on tickets row lock held by open claim_notification")
    finally:
        lconn.close()

    # Clear the manual claim so the real listener pass delivers it once (and also verify the ticket title updated).
    check(board.sql("SELECT title FROM ticket_board.tickets WHERE id = 'PGU-805';").strip() == "t805 edited",
          "PGU-805 edit persisted")
    board.sql("UPDATE ticket_board.ticket_notification_queue SET claimed_at = NULL WHERE ticket_id = 'PGU-805';")
    sent = ops_messages(board, board.one_pass(), "PGU-805")
    check(len(sent) == 1, f"PGU-805 delivered exactly once: {sent}")
    again = ops_messages(board, board.one_pass(), "PGU-805")
    check(len(again) == 0, f"PGU-805 not delivered a second time: {again}")
    clear_ticket(board, "PGU-805")


def order2_claim_locks_first_cancel(board: held.Board) -> None:
    """claim_notification locks first and stays open; concurrent cancel waits, succeeds, and notice is dropped as stale."""
    check(board.act("PGU-806", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-806 routed")

    lconn = listener_conn(board, autocommit=False)
    try:
        row = lconn.execute("SELECT notification_id, ticket_id FROM ticket_board.claim_notification()").fetchone()
        check(row is not None and text(row[1]) == "PGU-806", f"listener claimed PGU-806: {row}")

        def do_cancel() -> str:
            with writer_conn(board) as w:
                w.execute("SELECT ticket_board.perform_workflow_action('PGU-806', 'cancel', '{}'::jsonb)")
                w.commit()
            return "ok"

        cancel_call = Call(do_cancel)
        waited = waits_for_lock(board, cancel_call)
        lconn.commit()
        check(cancel_call.done(10.0) and not cancel_call.error and cancel_call.answer == "ok",
              f"cancel succeeded after claim committed (waited={waited}): {cancel_call}")
        check(waited, "cancel waited on tickets row lock held by open claim_notification")
    finally:
        lconn.close()

    check(board.sql("SELECT state FROM ticket_board.tickets WHERE id = 'PGU-806';").strip() == "cancelled",
          "PGU-806 cancel persisted")
    board.sql("UPDATE ticket_board.ticket_notification_queue SET claimed_at = NULL WHERE ticket_id = 'PGU-806';")
    sent = ops_messages(board, board.one_pass(), "PGU-806")
    impl_sent = [m for m in sent if "entered Implementation" in m]
    check(len(impl_sent) == 0, f"cancelled PGU-806 implementation notice dropped, not delivered: {sent}")
    cancel_sent = [m for m in sent if "entered Cancelled" in m]
    check(len(cancel_sent) == 1, f"cancelled PGU-806 cancellation notice delivered once: {sent}")


def discard_and_ack_lock_order(board: held.Board) -> None:
    """discard_notification waits on tickets before locking queue; ack_notification does not block under hold_for_delivery."""
    check(board.act("PGU-807", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-807 routed")
    qid = queue_id(board, "PGU-807")

    # 1. Writer holds FOR UPDATE on PGU-807; discard_notification waits on tickets(PGU-807) BEFORE locking queue,
    # so writer can freely touch queue row and commit without deadlocking.
    w = admin_writer_conn(board)
    try:
        w.execute("SELECT 1 FROM ticket_board.tickets WHERE id = 'PGU-807' FOR UPDATE").fetchone()
        discard_call = Call(lambda: listener_conn(board, autocommit=True).execute(
            "SELECT ticket_board.discard_notification(%s, 'stale_test')", (qid,)
        ))
        waited = waits_for_lock(board, discard_call)
        check(waited, "discard_notification waited on tickets row lock")
        # Writer touches queue row while discard_notification is waiting: must not deadlock!
        w.execute("UPDATE ticket_board.ticket_notification_queue SET updated_at = clock_timestamp() WHERE id = %s",
                  (qid,))
        w.commit()
        check(discard_call.done(10.0) and not discard_call.error,
              f"discard_notification completed without deadlock: {discard_call}")
    finally:
        w.close()

    # 2. ack_notification while hold_for_delivery holds FOR SHARE on a second connection AND a third connection is
    # waiting for FOR UPDATE on the same ticket: ack_notification must succeed immediately without blocking.
    clear_ticket(board, "PGU-807")
    check(board.act("PGU-808", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-808 routed")
    qid8 = queue_id(board, "PGU-808")
    hold_conn = listener_conn(board, autocommit=False)
    try:
        held_ok = hold_conn.execute("SELECT ticket_board.hold_for_delivery('PGU-808', 'ops')").fetchone()[0]
        check(held_ok is True, "hold_for_delivery acquired FOR SHARE on PGU-808")

        def blocked_cancel() -> str:
            with writer_conn(board) as wc:
                wc.execute("SELECT ticket_board.perform_workflow_action('PGU-808', 'cancel', '{}'::jsonb)")
                wc.commit()
            return "ok"

        cancel_waiter = Call(blocked_cancel)
        check(waits_for_lock(board, cancel_waiter), "cancel is waiting behind hold_for_delivery")

        ack_call = Call(lambda: listener_conn(board, autocommit=True).execute(
            "SELECT ticket_board.ack_notification(%s)", (qid8,)
        ))
        check(ack_call.done(5.0) and not ack_call.error,
              f"ack_notification succeeded while cancel waited behind hold_for_delivery: {ack_call}")
        hold_conn.rollback()
        check(cancel_waiter.done(10.0) and not cancel_waiter.error,
              f"cancel completed once delivery hold released: {cancel_waiter}")
    finally:
        hold_conn.close()


def dead_letter_and_dismiss_by_key_lock_order(board: held.Board) -> None:
    """dead_letter_notification and dismiss_notification_by_key wait on tickets before locking queue."""
    # 1. dead_letter_notification: writer holds FOR UPDATE on PGU-809, dead_letter_notification starts and waits on
    # tickets(PGU-809) before locking the queue row, writer touches the queue row and commits -- no deadlock.
    check(board.act("PGU-809", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-809 routed")
    qid9 = queue_id(board, "PGU-809")
    w = admin_writer_conn(board)
    try:
        w.execute("SELECT 1 FROM ticket_board.tickets WHERE id = 'PGU-809' FOR UPDATE").fetchone()
        dl_call = Call(lambda: listener_conn(board, autocommit=True).execute(
            "SELECT ticket_board.dead_letter_notification(%s, 'dead_letter_test')", (qid9,)
        ))
        waited = waits_for_lock(board, dl_call)
        check(waited, "dead_letter_notification waited on tickets row lock")
        w.execute("UPDATE ticket_board.ticket_notification_queue SET updated_at = clock_timestamp() WHERE id = %s",
                  (qid9,))
        w.commit()
        check(dl_call.done(10.0) and not dl_call.error,
              f"dead_letter_notification completed without deadlock: {dl_call}")
    finally:
        w.close()
    dead_at = board.sql(f"SELECT dead_lettered_at IS NOT NULL FROM ticket_board.ticket_notification_queue WHERE id = {qid9};").strip()
    check(dead_at == "t", f"PGU-809 queue row was dead-lettered: {dead_at}")
    clear_ticket(board, "PGU-809")

    # 2. dismiss_notification_by_key: writer holds FOR UPDATE on PGU-810, dismiss_notification_by_key starts and waits
    # on tickets(PGU-810) before locking the queue row, writer touches the queue row and commits -- no deadlock.
    check(board.act("PGU-810", "route", "director", state="in_progress", assignee="ops") == "ok", "PGU-810 routed")
    qid10 = queue_id(board, "PGU-810")
    w = admin_writer_conn(board)
    try:
        w.execute("SELECT 1 FROM ticket_board.tickets WHERE id = 'PGU-810' FOR UPDATE").fetchone()

        def do_dismiss() -> int:
            with writer_conn(board) as dc:
                row = dc.execute(
                    "SELECT ticket_board.dismiss_notification_by_key('PGU-810', 'ops', 'transition', 'dismiss_test')"
                ).fetchone()
                dc.commit()
                return int(row[0])

        dismiss_call = Call(do_dismiss)
        waited = waits_for_lock(board, dismiss_call)
        check(waited, "dismiss_notification_by_key waited on tickets row lock")
        w.execute("UPDATE ticket_board.ticket_notification_queue SET updated_at = clock_timestamp() WHERE id = %s",
                  (qid10,))
        w.commit()
        check(dismiss_call.done(10.0) and not dismiss_call.error and dismiss_call.answer == qid10,
              f"dismiss_notification_by_key completed without deadlock: {dismiss_call}")
    finally:
        w.close()
    remaining = int(board.sql(f"SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE id = {qid10};").strip())
    check(remaining == 0, f"PGU-810 queue row was dismissed: remaining={remaining}")
    clear_ticket(board, "PGU-810")


def main() -> int:
    with temporary_cluster(prefix="syrd1175-", shutdown="immediate") as cluster:
        held.build_board(fixture, cluster, ROOT, "board")
        board = held.Board(cluster, fixture.conninfo(cluster.socket_dir, cluster.port, "board"))
        try:
            for number in range(801, 811):
                fixture.seed_postgres_ticket(
                    board.admin, f"PGU-{number}", title=f"t{number}", state="analysis",
                    assignee="director", commit_exempt=True,
                )
            board.app.apply_workflow(held.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
            board.one_pass()

            order1_writer_locks_first_non_retiring(board)
            order1_writer_locks_first_cancel(board)
            order1_bare_update_for_no_key_update(board)
            order2_claim_locks_first_non_retiring(board)
            order2_claim_locks_first_cancel(board)
            discard_and_ack_lock_order(board)
            dead_letter_and_dismiss_by_key_lock_order(board)

            deadlocks = int(board.sql("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database();").strip())
            check(deadlocks == 0, f"expected 0 deadlocks in database, saw {deadlocks}")
        finally:
            board.server.shutdown()
            board.server.server_close()

    schema_function_drift.assert_no_drift(
        "claim_notification",
        "notification_delivery_superseded",
        "dead_letter_notification",
        "dismiss_notification_by_key",
    )
    print(f"claim_notification_lock_order_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
