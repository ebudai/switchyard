#!/usr/bin/env python3
"""SYRD-1082: a board from before the migration, upgraded.

Its past tickets show what the board's record of its own notices proves, marked as past, and nothing else.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import schema_function_drift  # noqa: E402
from review_trial_board import MIGRATION, Repo, check, fixture, rrt, run  # noqa: E402
from scripts.ticket_board import review_comparison  # noqa: E402


def upgrade(cluster, root: Path) -> None:
    """The board of the release before, with finished work and work under way, upgraded by this tree's migration."""
    with mock.patch.object(rrt, "MIGRATION", MIGRATION):
        before = rrt.before_tree(root / "before")
    repo = Repo(root / "past")
    old = {"admin": rrt.build_board(cluster, "past", before=before)}
    psql = lambda text, url=None: fixture.psql(url or old["admin"], text).strip()  # noqa: E731
    trace = ("INSERT INTO ticket_board.notification_trace (ts, ticket_id, target_role, kind, event, ticket_state_at_event, "
             "ticket_assignee_at_event, detail) VALUES ")

    def move(ticket: str, minute: int, was: str, now: str, target: str, times: int = 1) -> str:
        detail = json.dumps({"dedupe_key": f"transition:{ticket}:{was}:{now}:{minute}", "payload": {"old_state": was, "new_state": now}})
        row = f"(timestamptz '2026-12-01 00:00+00' + interval '{minute} minutes', '{ticket}', '{target}', 'transition', 'enqueue', '{now}', '{target}', '{detail}')"
        return trace + ", ".join([row] * times) + ";"

    def sent(ticket: str, minute: int, state: str, target: str) -> str:
        return trace + (f"(timestamptz '2026-12-01 00:00+00' + interval '{minute} minutes', '{ticket}', '{target}', 'transition', 'send', "
                        f"'{state}', '{target}', '{{}}');")

    commit = repo.commit("past", repo.main[0], {"p.txt": "p\n"})
    seed = lambda ticket, state, role, made, **more: (  # noqa: E731
        fixture.seed_postgres_ticket(old["admin"], ticket, title=ticket, state=state, assignee=role, **more),
        psql(f"UPDATE ticket_board.tickets SET created_at = timestamptz '{made}' WHERE id = '{ticket}';"))
    done = {"commit_hash": commit, "audit_signoff": True}
    seed("PGU-20", "done", "director", "2026-11-01 00:00+00", **done)       # older than the board's record
    seed("PGU-21", "done", "director", "2026-12-01 00:00+00", **done)       # two reviews; worked 30 and 10 minutes
    seed("PGU-22", "done", "director", "2026-12-01 00:00+00", **done)       # approved, and the record does not show it
    seed("PGU-23", "in_progress", "app", "2026-12-01 00:00+00")             # its first implementation is under way
    seed("PGU-24", "audit", "audit", "2026-12-01 00:00+00", commit_hash=commit)  # in its second review now
    seed("PGU-25", "done", "director", "2026-12-01 00:00+00", **done)       # one hand-over is not in the record
    seed("PGU-26", "analysis", "director", "2026-12-01 00:00+00")           # not started
    seed("PGU-28", "done", "director", "2026-11-10 00:00+00", **done)       # the record has only the end of its story
    psql("DELETE FROM ticket_board.notification_trace;" + trace
         + "(timestamptz '2026-11-15 00:00+00', NULL, 'app', 'nudge', 'send', NULL, NULL, '{}');")
    psql(sent("PGU-21", 10, "in_progress", "app") + sent("PGU-21", 12, "in_progress", "app")  # told twice; the first is the start
         + move("PGU-21", 40, "in_progress", "audit", "audit", times=2)  # one move, queued again: still one
         + move("PGU-21", 60, "audit", "in_progress", "app") + sent("PGU-21", 100, "in_progress", "app")
         + move("PGU-21", 110, "in_progress", "audit", "audit") + move("PGU-21", 115, "audit", "audit", "audit"))
    psql(sent("PGU-28", 1, "in_progress", "app") + move("PGU-28", 5, "in_progress", "audit", "audit"))
    psql(move("PGU-24", 10, "in_progress", "audit", "audit") + move("PGU-24", 30, "in_progress", "audit", "audit"))
    psql(move("PGU-25", 10, "in_progress", "audit", "audit") + sent("PGU-25", 20, "in_progress", "app") + move("PGU-25", 50, "in_progress", "audit", "audit"))
    psql("UPDATE ticket_board.ticket_notification_state SET current_assignment_at = timestamptz '2026-12-01 01:00+00' WHERE ticket_id = 'PGU-23';"
         + sent("PGU-23", 61, "in_progress", "app"))
    psql("INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) SELECT id, 1, 'x', 'director' FROM ticket_board.tickets;")
    check(psql("SELECT to_regclass('ticket_board.review_trials') IS NULL;") == "t", "the board before has none of it")
    documents = "SELECT json_agg(t ORDER BY t.id)::text FROM ticket_board.tickets t;"
    was = psql(documents)
    rrt.migrate(old["admin"])
    check(psql(documents) == was, "the upgrade leaves every ticket as it was")
    past = dict(line.split("|", 1) for line in psql(
        "SELECT ticket_id, coalesce(reviews::text, '-') || ' ' || coalesce(implementation_seconds::text, '-') "
        "FROM ticket_board.ticket_measure_past ORDER BY 1;").splitlines())
    check(past == {"PGU-20": "- -", "PGU-21": "2 2400", "PGU-22": "- -", "PGU-23": "0 0", "PGU-24": "1 -", "PGU-25": "2 -", "PGU-26": "0 0", "PGU-28": "- -"}, past)
    open_now = psql("SELECT string_agg(ticket_id || ' ' || kind || ' ' || role || ' ' || coalesce(extract(epoch FROM handed_at - "
                    "timestamptz '2026-12-01 00:00+00')::int::text, '-'), ',' ORDER BY ticket_id) FROM ticket_board.ticket_stage_periods;")
    check(open_now == "PGU-23 implementation app 3660,PGU-24 review audit -", open_now)
    psql(MIGRATION.read_text())  # again, by hand: what is past was settled the first time
    fixture.seed_postgres_ticket(old["admin"], "PGU-27", title="new", state="analysis", assignee="director")
    psql(MIGRATION.read_text())
    check(psql("SELECT count(*) FROM ticket_board.ticket_measure_past;") == "8", "a ticket made after it is never past")
    facts = json.loads(psql("SET ROLE ticket_board_service; SELECT set_config('ticket_board.caller_role', 'director', false); "
                            "SELECT ticket_board.review_trial_facts()::text;").splitlines()[-1])
    level, = review_comparison.baseline(facts)["levels"]
    group = level["groups"]["others"]
    check((group["tickets"], group["past"]) == (5, 5), group)
    known = {k: (f["median"], f["tickets"]) for k, f in group["figures"].items() if f["tickets"]}
    check(known == {"visits": (2, 2), "implementation_seconds": (2400, 1)}, known)
    check("5 tickets (5 from before the board measured)" in review_comparison.describe_baseline(review_comparison.baseline(facts)), "marked as past")


def copies(_cluster, _root: Path) -> None:
    text = MIGRATION.read_text()
    schema_function_drift.assert_no_drift(*re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", text))
    carried = schema_function_drift.as_schema_carries(MIGRATION, text)
    check(carried in schema_function_drift.SCHEMA.read_text(), "schema.sql carries the migration as it is")  # and later ones after it


if __name__ == "__main__":
    raise SystemExit(run("review_measures_upgrade_test", copies, upgrade))
