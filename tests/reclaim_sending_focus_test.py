#!/usr/bin/env python3
"""SYRD-1312: settle serial_focus when reclaiming a transition notification after a killed send."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

import psycopg
import router_role_board_test as router
from keep_begun_active_ticket_test import (
    check,
    create_ticket,
    deliver_all,
    focus_row,
    reserved,
    run_one_pass,
    sent_for,
)
from temporary_cluster import temporary_cluster


class _SimulatedKill(RuntimeError):
    pass


def main() -> int:
    doc = router.example(router=False)
    with temporary_cluster(prefix="syrd1312.") as cluster:
        board = router.Board(cluster, "p1312", doc)
        try:
            orig_settle_aborted = board.listener.dispatch.settle_after_aborted_send

            # 1. killed_mid_send: listener dies while typing 10 (after mark_notification_sending,
            # before recording or settling); 5 unblocks before the claim times out. When the claim
            # is taken again, the listener settles serial_focus in its own statement so 5 is active,
            # handed over once, and submits cleanly.
            km_b = create_ticket(board, "Killed-mid-send blocker")
            km5 = create_ticket(board, "Killed-mid-send older 5", blocked_by=[km_b], blocked_reason="blocked")
            km10 = create_ticket(board, "Killed-mid-send newer 10")
            check("ok" in board.act(km5, "route", "director", state="in_progress", assignee="main"), "km: route 5")
            check("ok" in board.act(km10, "route", "director", state="in_progress", assignee="main"), "km: route 10")

            def sender_die_mid_send(target: str, message: str) -> None:
                if target == "pgu-main:0.0" and km10 in message:
                    raise _SimulatedKill("listener killed mid-send")
                board.sent.append((target, message))

            board.listener.dispatch.settle_after_aborted_send = lambda conn, role: None  # type: ignore[method-assign]
            try:
                try:
                    run_one_pass(board, sender=sender_die_mid_send)
                except _SimulatedKill:
                    pass
            finally:
                board.listener.dispatch.settle_after_aborted_send = orig_settle_aborted  # type: ignore[method-assign]

            check(
                board.sql(
                    f"SELECT count(*) FROM ticket_board.ticket_notification_queue "
                    f"WHERE ticket_id = '{km10}' AND claimed_at IS NOT NULL AND sending_at IS NOT NULL;"
                ) == "1",
                "km: 10 left claimed and marked sending after simulated kill",
            )
            check("ok" in board.act(km_b, "cancel", "director", reason="unblock 5 while claim stands"), "km: unblock 5")
            check(reserved(board, "main") == km10, f"km: 10 stays active while sending_at stands: {reserved(board, 'main')}")
            check(focus_row(board, "main") == km10, f"km: serial_focus on 10 while sending_at stands: {focus_row(board, 'main')}")
            board.sql(
                f"UPDATE ticket_board.ticket_notification_queue "
                f"SET claimed_at = claimed_at - interval '3 minutes' "
                f"WHERE ticket_id = '{km10}' AND claimed_at IS NOT NULL;"
            )
            km_after = deliver_all(board)
            check(reserved(board, "main") == km5, f"km: 5 is active after reclaim settle: {reserved(board, 'main')}")
            check(focus_row(board, "main") == km5, f"km: serial_focus moved to 5: {focus_row(board, 'main')}")
            check(len(sent_for(km_after, "main", km5)) == 1, f"km: main told of 5 once: {km_after}")
            check(len(sent_for(km_after, "main", km10)) == 0, f"km: 10 not handed over: {km_after}")
            check("ok" in board.act(km5, "submit_to_audit_without_commit", "main", reason="done"), "km: 5 submits cleanly")
            check("ok" in board.act(km5, "audit_sign_off", "audit", text="Audited."), "km: audit 5")
            check("ok" in board.act(km5, "mark_done", "director"), "km: close 5")
            check("ok" in board.act(km10, "cancel", "director", reason="cleanup"), "km: cleanup 10")
            deliver_all(board)

            # 2. killed_after_typed_unrecorded: 10's notice was typed already, but the listener
            # died before recording the send or acking; 5 unblocks before the claim times out.
            # After reclaim, 5 is active, serial_focus is 5, main is told of 5 once (10 is not
            # typed again), and 5 submits.
            kt_b = create_ticket(board, "Killed-after-typed blocker")
            kt5 = create_ticket(board, "Killed-after-typed older 5", blocked_by=[kt_b], blocked_reason="blocked")
            kt10 = create_ticket(board, "Killed-after-typed newer 10")
            check("ok" in board.act(kt5, "route", "director", state="in_progress", assignee="main"), "kt: route 5")
            check("ok" in board.act(kt10, "route", "director", state="in_progress", assignee="main"), "kt: route 10")
            kt_typed: list[tuple[str, str]] = []

            def sender_die_after_typing(target: str, message: str) -> None:
                if target == "pgu-main:0.0" and kt10 in message:
                    kt_typed.append((target, message))
                    raise _SimulatedKill("listener killed after typing before recording")
                board.sent.append((target, message))

            board.listener.dispatch.settle_after_aborted_send = lambda conn, role: None  # type: ignore[method-assign]
            try:
                try:
                    run_one_pass(board, sender=sender_die_after_typing)
                except _SimulatedKill:
                    pass
            finally:
                board.listener.dispatch.settle_after_aborted_send = orig_settle_aborted  # type: ignore[method-assign]

            check(len(kt_typed) == 1, f"kt: 10 was typed once before kill: {kt_typed}")
            check(
                board.sql(
                    f"SELECT count(*) FROM ticket_board.notification_trace "
                    f"WHERE ticket_id = '{kt10}' AND event = 'send';"
                ) == "0",
                "kt: send was not recorded before kill",
            )
            check("ok" in board.act(kt_b, "cancel", "director", reason="unblock 5 while claim stands"), "kt: unblock 5")
            board.sql(
                f"UPDATE ticket_board.ticket_notification_queue "
                f"SET claimed_at = claimed_at - interval '3 minutes' "
                f"WHERE ticket_id = '{kt10}' AND claimed_at IS NOT NULL;"
            )
            kt_after = deliver_all(board)
            check(reserved(board, "main") == kt5, f"kt: 5 is active after reclaim settle: {reserved(board, 'main')}")
            check(focus_row(board, "main") == kt5, f"kt: serial_focus moved to 5: {focus_row(board, 'main')}")
            check(len(sent_for(kt_after, "main", kt5)) == 1, f"kt: main told of 5 once: {kt_after}")
            check(len(sent_for(kt_after, "main", kt10)) == 0, f"kt: 10 not typed a second time: {kt_after}")
            check("ok" in board.act(kt5, "submit_to_audit_without_commit", "main", reason="done"), "kt: 5 submits cleanly")
            check("ok" in board.act(kt5, "audit_sign_off", "audit", text="Audited."), "kt: audit 5")
            check("ok" in board.act(kt5, "mark_done", "director"), "kt: close 5")
            check("ok" in board.act(kt10, "cancel", "director", reason="cleanup"), "kt: cleanup 10")
            deliver_all(board)

            # 3. reclaim_clears_sending_at: directly exercise the NEW.claimed_at IS DISTINCT FROM
            # OLD.claimed_at branch of clear_notification_sending_on_unclaim (where claimed_at
            # transitions from one non-NULL timestamp to another via claim_notification on an
            # expired claim).
            rc_b = create_ticket(board, "Reclaim-clear blocker")
            rc5 = create_ticket(board, "Reclaim-clear older 5", blocked_by=[rc_b], blocked_reason="blocked")
            rc10 = create_ticket(board, "Reclaim-clear newer 10")
            check("ok" in board.act(rc5, "route", "director", state="in_progress", assignee="main"), "rc: route 5")
            check("ok" in board.act(rc10, "route", "director", state="in_progress", assignee="main"), "rc: route 10")
            rc_nid = int(
                board.sql(
                    f"SELECT id FROM ticket_board.ticket_notification_queue "
                    f"WHERE ticket_id = '{rc10}' AND kind = 'transition';"
                )
            )
            with psycopg.connect(board.listener_url, autocommit=True) as lconn:
                claimed_row = None
                for _ in range(10):
                    row = lconn.execute("SELECT notification_id FROM ticket_board.claim_notification()").fetchone()
                    if row is None:
                        break
                    if int(row[0]) == rc_nid:
                        claimed_row = row
                        break
                    lconn.execute("SELECT ticket_board.ack_notification(%s::bigint)", (int(row[0]),))
                check(claimed_row is not None and int(claimed_row[0]) == rc_nid, f"rc: first claim took 10: {claimed_row}")
                lconn.execute("SELECT ticket_board.mark_notification_sending(%s::bigint)", (rc_nid,))
            check(
                board.sql(
                    f"SELECT count(*) FROM ticket_board.ticket_notification_queue "
                    f"WHERE id = {rc_nid} AND claimed_at IS NOT NULL AND sending_at IS NOT NULL;"
                ) == "1",
                "rc: 10 has non-NULL claimed_at and sending_at",
            )
            check("ok" in board.act(rc_b, "cancel", "director", reason="unblock 5 while claim stands"), "rc: unblock 5")
            check(reserved(board, "main") == rc10, f"rc: 10 stays active before reclaim: {reserved(board, 'main')}")
            with psycopg.connect(board.listener_url, autocommit=True) as lconn:
                reclaimed_row = None
                for _ in range(10):
                    row = lconn.execute(
                        "SELECT notification_id, attempts FROM ticket_board.claim_notification(clock_timestamp() + interval '3 minutes')"
                    ).fetchone()
                    if row is None:
                        break
                    if int(row[0]) == rc_nid:
                        reclaimed_row = row
                        break
                    lconn.execute("SELECT ticket_board.ack_notification(%s::bigint)", (int(row[0]),))
            check(
                reclaimed_row is not None and int(reclaimed_row[0]) == rc_nid and int(reclaimed_row[1]) == 2,
                f"rc: expired claim reclaimed with non-NULL->non-NULL claimed_at: {reclaimed_row}",
            )
            check(
                board.sql(
                    f"SELECT count(*) FROM ticket_board.ticket_notification_queue "
                    f"WHERE id = {rc_nid} AND sending_at IS NULL;"
                ) == "1",
                "rc: clear_notification_sending_on_unclaim cleared sending_at on reclaim (NEW.claimed_at IS DISTINCT FROM OLD.claimed_at)",
            )
            check(reserved(board, "main") == rc5, f"rc: 5 is active once reclaim cleared sending_at: {reserved(board, 'main')}")
            for tid in (rc5, rc10):
                board.act(tid, "cancel", "director", reason="cleanup")
            deliver_all(board)

            print("reclaim_sending_focus_test: ok")
            return 0
        finally:
            board.server.shutdown()
            for sleeper in board.sleepers:
                sleeper.terminate()


if __name__ == "__main__":
    raise SystemExit(main())
