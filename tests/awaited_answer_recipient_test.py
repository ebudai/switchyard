#!/usr/bin/env python3
"""SYRD-1282: a wait's reminder names the role a comment by the awaited role tells, and that is the role the answer
tells -- one rule, ticket_board.awaited_answer_recipient, for both.

Against a real PostgreSQL board built from schema.sql: for each case the reminder's wording is read from the queue,
the awaited role answers with a comment, and the owner notice (or its absence) is read back. Where the reminder names
a reader, the answer must go to that reader; where it names none, no answer may be sent. Skipped without PostgreSQL.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ticket_board_awaiting_role_survives_comment_test as fixture  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "scripts" / "ticket_board" / "schema.sql"

psql = fixture.psql
insert_ticket = fixture.insert_ticket
as_role = fixture.as_role

# (ticket, state, assignee, awaited role, caller, the reader the reminder and the answer must name -- None: nobody)
CASES = [
    ("PGU-1", "in_progress", "app", "director", "app", "app"),
    ("PGU-2", "user_review", "user", "director", "app", None),
    ("PGU-3", "user_review", "user", "ops", "app", "director"),
    ("PGU-4", "in_progress", "ops", "ops", "app", "director"),
]


def check(condition: object, detail: object) -> None:
    assert condition, f"FAILED CHECK: {detail}"


def reminder(admin: str, ticket: str) -> str:
    return psql(admin, f"""
SELECT message FROM ticket_board.ticket_notification_queue
WHERE ticket_id = '{ticket}' AND kind = 'awaiting_role' AND (payload->>'step')::integer = 1;
""").strip()


def mark_told(admin: str, ticket: str) -> None:
    """The reminder is delivered: a send is recorded for its enqueue, as the listener records it."""
    psql(admin, f"""
INSERT INTO ticket_board.notification_trace (ticket_id, notification_id, target_role, kind, event)
SELECT q.ticket_id, q.id, q.target_role, q.kind, 'send'
FROM ticket_board.ticket_notification_queue q
WHERE q.ticket_id = '{ticket}' AND q.kind = 'awaiting_role' AND (q.payload->>'step')::integer = 1;
""")


def answered_to(admin: str, ticket: str) -> list[str]:
    return [r for r in psql(admin, f"""
SELECT target_role FROM ticket_board.ticket_notification_queue
WHERE ticket_id = '{ticket}' AND payload ? 'wait_answered' ORDER BY id;
""").split() if r]


def run_checks(svc: str, admin: str) -> None:
    # The rule itself, for the states and assignees the cases name.
    rule = {
        ("in_progress", "app", "director"): "app",
        ("analysis", "", "director"): None,
        ("in_progress", "", "director"): None,
        ("analysis", "unassigned", "director"): None,
        ("user_review", "user", "director"): None,
        ("user_review", "user", "ops"): "director",
        ("in_progress", "ops", "ops"): "director",
    }
    for (state, assignee, awaited), want in rule.items():
        got = psql(admin, f"SELECT coalesce(ticket_board.awaited_answer_recipient('{state}', '{assignee}', '{awaited}'), 'NULL');").strip()
        check(got == (want or "NULL"), f"rule for {state}/{assignee}/{awaited}: {got} != {want}")

    for ticket, state, assignee, awaited, caller, reader in CASES:
        insert_ticket(admin, ticket, state=state, assignee=assignee)
        as_role(svc, caller, f"SELECT ticket_board.set_awaiting_role('{ticket}', '{awaited}');")
        words = reminder(admin, ticket)
        check(words, f"{ticket}: no reminder queued")
        if reader is None:
            check(words.endswith("comment: these reminders stop."),
                  f"{ticket}: the reminder must promise no notice to anybody: {words}")
        else:
            check(f"these reminders stop and {reader} is told." in words,
                  f"{ticket}: the reminder must name {reader}: {words}")
        mark_told(admin, ticket)
        as_role(svc, awaited, f"SELECT ticket_board.add_comment('{ticket}', 'Answered.');")
        got = answered_to(admin, ticket)
        want = [] if reader is None else [reader]
        check(got == want, f"{ticket}: the answer goes to {got}, the reminder named {want}")


def main() -> int:
    for tool in ("initdb", "pg_ctl", "createdb", "psql"):
        if not fixture.shutil.which(tool):
            print(f"awaited_answer_recipient_test: skipped - missing {tool}; install PostgreSQL client and server")
            return 0
    with temporary_cluster(prefix="ticket-board-answer-recipient.", initdb_args=()) as cluster:
        dbname = "pgu_answer_recipient_test"
        admin = f"host={cluster.socket_dir} port={cluster.port} dbname={dbname}"
        svc = f"{admin} user=ticket_board_service"
        fixture.subprocess.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), dbname],
                               check=True, capture_output=True)
        psql(admin, "CREATE ROLE ticket_board_listener LOGIN;")
        psql(admin, "CREATE ROLE ticket_board_service LOGIN;")
        psql(admin, SCHEMA_PATH.read_text(encoding="utf-8"))
        psql(admin, """
GRANT USAGE ON SCHEMA ticket_board TO ticket_board_service;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ticket_board TO ticket_board_service;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ticket_board TO ticket_board_service;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA ticket_board TO ticket_board_service;
""")
        run_checks(svc, admin)
    print("awaited_answer_recipient_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
