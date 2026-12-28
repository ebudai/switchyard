#!/usr/bin/env python3
"""SYRD-1235: the review balancer does not move a review whose reviewer is already
working on it -- holding a live execution lease for the ticket, or having written
a comment or field edit on it since it was assigned.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from review_pane_rig import review_board  # noqa: E402

CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def balance(sql, to_role: str = "audit-2") -> dict:
    return json.loads(sql(
        "SET ROLE ticket_board_listener; "
        f"SELECT ticket_board.balance_review_stage_skipping('audit', '{to_role}', clock_timestamp(), '{{}}'::text[])::text;"
    ).splitlines()[-1])


def clear(sql, tid: str) -> None:
    sql(f"DELETE FROM ticket_board.tickets WHERE id = '{tid}';")


def main() -> int:
    with review_board(ROOT, "s1235") as rig:
        sql, to_audit, seeded, where = rig.sql, rig.to_audit, rig.seeded, rig.where

        # PGU-1 is audit's current review (delivered and active).
        seeded("PGU-1", "app")
        to_audit("PGU-1", "app")
        rig.settle()
        rig.busy("audit")

        # 1. Live execution lease for PGU-2 keeps PGU-2 with audit; PGU-3 (no lease) is balanced to audit-2.
        seeded("PGU-2", "audit", state="audit")
        seeded("PGU-3", "audit", state="audit")
        sql(
            "SET ROLE ticket_board_listener; "
            "SELECT ticket_board.observe_execution_lease("
            "'audit', 'pgid:4242:100', 4242, 4242, 100, clock_timestamp(), "
            "'switchyard-bounded --ticket PGU-2', 'PGU-2', clock_timestamp(), "
            "clock_timestamp() + interval '40 minutes', 'declared', false, '{}'::jsonb)"
        )
        res = balance(sql)
        check(res.get("moved") is True and res.get("ticket") == "PGU-3",
              f"live lease on PGU-2 must skip PGU-2 and balance PGU-3 instead: {res}")
        check(where("PGU-2") == "audit/audit", f"PGU-2 stays with audit: {where('PGU-2')}")
        check(where("PGU-3") == "audit/audit-2", f"PGU-3 moved to audit-2: {where('PGU-3')}")

        # Clear audit-2 so it can receive the next balanced review.
        clear(sql, "PGU-3")

        # With only PGU-2 waiting and its lease still live, nothing moves.
        res = balance(sql)
        check(res.get("moved") is False, f"PGU-2 with live lease must not move: {res}")

        # 1b. An expired lease that has not ended (ended_at IS NULL) still holds the review.
        sql(
            "UPDATE ticket_board.execution_leases SET state = 'expired' "
            "WHERE role = 'audit' AND ticket_id = 'PGU-2' AND ended_at IS NULL"
        )
        res = balance(sql)
        check(res.get("moved") is False, f"PGU-2 with expired but still-open lease must not move: {res}")

        # 2. Once PGU-2's lease ends, PGU-2 is eligible and moves to audit-2.
        sql(
            "UPDATE ticket_board.execution_leases "
            "SET state = 'exited', ended_at = clock_timestamp(), end_reason = 'exited' "
            "WHERE role = 'audit' AND ticket_id = 'PGU-2' AND ended_at IS NULL"
        )
        res = balance(sql)
        check(res.get("moved") is True and res.get("ticket") == "PGU-2",
              f"ended lease on PGU-2 no longer blocks balancing: {res}")
        clear(sql, "PGU-2")

        # 2b. A live lease of another role (e.g. app) for the same ticket does not hold audit's review.
        seeded("PGU-10", "audit", state="audit")
        sql(
            "SET ROLE ticket_board_listener; "
            "SELECT ticket_board.observe_execution_lease("
            "'app', 'pgid:4444:300', 4444, 4444, 300, clock_timestamp(), "
            "'switchyard-bounded --ticket PGU-10', 'PGU-10', clock_timestamp(), "
            "clock_timestamp() + interval '40 minutes', 'declared', false, '{}'::jsonb)"
        )
        res = balance(sql)
        check(res.get("moved") is True and res.get("ticket") == "PGU-10",
              f"live lease of another role for PGU-10 must not block balancing: {res}")
        clear(sql, "PGU-10")

        # 2c. A live lease of audit with no ticket (ticket_id IS NULL) does not block balancing a waiting review.
        seeded("PGU-11", "audit", state="audit")
        sql(
            "SET ROLE ticket_board_listener; "
            "SELECT ticket_board.observe_execution_lease("
            "'audit', 'pgid:4545:400', 4545, 4545, 400, clock_timestamp(), "
            "'switchyard-bounded --deadline 40m -- ./probe.sh', NULL, clock_timestamp(), "
            "clock_timestamp() + interval '40 minutes', 'declared', false, '{}'::jsonb)"
        )
        res = balance(sql)
        check(res.get("moved") is True and res.get("ticket") == "PGU-11",
              f"live lease of audit with no ticket must not block balancing PGU-11: {res}")
        clear(sql, "PGU-11")

        # 3. A live lease for a different ticket (PGU-1) does not block balancing PGU-4.
        seeded("PGU-4", "audit", state="audit")
        sql(
            "SET ROLE ticket_board_listener; "
            "SELECT ticket_board.observe_execution_lease("
            "'audit', 'pgid:4343:200', 4343, 4343, 200, clock_timestamp(), "
            "'switchyard-bounded --ticket PGU-1', 'PGU-1', clock_timestamp(), "
            "clock_timestamp() + interval '40 minutes', 'declared', false, '{}'::jsonb)"
        )
        res = balance(sql)
        check(res.get("moved") is True and res.get("ticket") == "PGU-4",
              f"live lease on PGU-1 must not block balancing PGU-4: {res}")
        clear(sql, "PGU-4")

        # 4. Comment by audit since assignment blocks balancing; comment by director or before assignment does not.
        seeded("PGU-5", "audit", state="audit")
        sql("SELECT ticket_board.append_ticket_comment('PGU-5', 'audit', 'Starting review of PGU-5')")
        res = balance(sql)
        check(res.get("moved") is False, f"comment by audit since assignment must block balancing PGU-5: {res}")
        clear(sql, "PGU-5")

        seeded("PGU-6", "audit", state="audit")
        sql("SELECT ticket_board.append_ticket_comment('PGU-6', 'director', 'Director note')")
        res = balance(sql)
        check(res.get("moved") is True and res.get("ticket") == "PGU-6",
              f"comment by director must not block balancing PGU-6: {res}")
        clear(sql, "PGU-6")

        seeded("PGU-7", "audit", state="audit")
        sql("SELECT ticket_board.append_ticket_comment('PGU-7', 'audit', 'Earlier comment before assignment')")
        sql(
            "UPDATE ticket_board.ticket_comments "
            "SET ts = (SELECT current_assignment_at - interval '1 second' "
            "          FROM ticket_board.ticket_notification_state WHERE ticket_id = 'PGU-7') "
            "WHERE ticket_id = 'PGU-7' AND who = 'audit'"
        )
        res = balance(sql)
        check(res.get("moved") is True and res.get("ticket") == "PGU-7",
              f"comment by audit before current_assignment_at must not block balancing PGU-7: {res}")
        clear(sql, "PGU-7")

        # 5. Field edit by audit since assignment blocks balancing; field edit by director or before assignment does not.
        seeded("PGU-8", "audit", state="audit")
        sql(
            "INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value, ts) "
            "VALUES ('PGU-8', 'audit', 'reviewer note', 'blocked_reason', '\"\"'::jsonb, '\"checking\"'::jsonb, clock_timestamp())"
        )
        res = balance(sql)
        check(res.get("moved") is False, f"field edit by audit since assignment must block balancing PGU-8: {res}")
        clear(sql, "PGU-8")

        seeded("PGU-9", "audit", state="audit")
        sql(
            "INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value, ts) "
            "VALUES ('PGU-9', 'director', 'director edit', 'blocked_reason', '\"\"'::jsonb, '\"\"'::jsonb, clock_timestamp())"
        )
        sql(
            "INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value, ts) "
            "VALUES ('PGU-9', 'audit', 'earlier edit', 'blocked_reason', '\"\"'::jsonb, '\"\"'::jsonb, "
            "(SELECT current_assignment_at - interval '1 second' FROM ticket_board.ticket_notification_state WHERE ticket_id = 'PGU-9'))"
        )
        res = balance(sql)
        check(res.get("moved") is True and res.get("ticket") == "PGU-9",
              f"field edit by director or by audit before assignment must not block balancing PGU-9: {res}")

        # 6. Migration applies cleanly on top of schema.sql.
        mig = (ROOT / "scripts/ticket_board/migrations/pgu1143_syrd1235_review_balance_active_work.sql").read_text()
        sql(mig)
        check(True, "pgu1143 migration applies cleanly")

    print(f"review_balance_active_work_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
