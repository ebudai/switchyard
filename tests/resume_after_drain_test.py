#!/usr/bin/env python3
"""SYRD-951: a resume tells every role holding active, runnable work to carry on, once; and an idle-stall nudge
reaches the Director instead of being dropped as stale.

2026-12-01: syrd was drained for a reboot. At the resume main's pane came back idle holding SYRD-940 and nothing told it
to continue; the idle-stall nudges that followed were queued for the Director and dropped as stale_notification. On a
real board, with the real server and listener (a stand-in sender):
* a drain: resume tells the idle owner of an active ticket exactly once, on that ticket; a role whose only work is
  blocked is told nothing; a role queued behind its own active ticket is told of the active one alone;
* a stop: a role it interrupted is told exactly once (not again by the new rule), and a role it never touched that holds
  active work is told too;
* the idle-stall nudge for an idle owner of runnable work is delivered to the Director.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def scenario() -> dict:
    import psycopg
    import user_review_serial_release_test as urs
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from temporary_cluster import temporary_cluster

    seen: dict = {}
    with temporary_cluster(prefix="s951", shutdown="immediate") as cluster:
        admin = urs.build_board(fixture, cluster, ROOT, "board")
        board = urs.Board(fixture, cluster, admin, "board", "a")
        service = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        listener = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        try:
            board.app.apply_workflow(urs.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")

            def as_role(role: str, statement: str, url: str = service):
                try:
                    with psycopg.connect(url) as conn:
                        conn.execute("SELECT set_config('ticket_board.caller_role', %s, true)", (role,))
                        return conn.execute(statement).fetchone()[0]
                except psycopg.Error as exc:
                    return f"ERROR {exc}"

            def resumed_notices() -> list:
                return json.loads(board.sql(
                    "SELECT coalesce(json_agg(json_build_array(target_role, ticket_id, payload->>'pause') ORDER BY id), "
                    "'[]')::text FROM ticket_board.ticket_notification_queue WHERE payload->>'kind' = 'work_resumed';"))

            def ticket(tid: str, state: str, assignee: str) -> None:
                fixture.seed_postgres_ticket(admin, tid, title=tid, state=state, assignee=assignee, commit_exempt=True)

            # main holds PGU-1 active; app's only work is blocked on PGU-9 (not done); a second ticket for main
            # waits queued behind PGU-1.
            ticket("PGU-1", "analysis", "director")
            board.one_pass()
            board.act("PGU-1", "route", "director", state="in_progress", assignee="main")  # main's slot, reserved
            board.one_pass()
            ticket("PGU-9", "analysis", "director")
            ticket("PGU-8", "analysis", "director")  # the Director's own triage work: it is never sent a resume notice
            ticket("PGU-2", "in_progress", "app")
            board.sql("INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) "
                      "VALUES ('PGU-2', 'PGU-9', 0);")
            board.sql("BEGIN; SELECT set_config('ticket_board.caller_role', 'director', true); "
                      "UPDATE ticket_board.tickets SET manually_controlled = true WHERE id = 'PGU-9'; COMMIT;")
            ticket("PGU-3", "analysis", "director")
            routed = board.act("PGU-3", "route", "director", state="in_progress", assignee="main")
            # The queued ticket is the newer: only its being queued keeps it from being the one main is told of.
            board.sql("BEGIN; SET LOCAL session_replication_role = replica; UPDATE ticket_board.tickets SET updated_at = "
                      "clock_timestamp() + interval '1 hour' WHERE id = 'PGU-3'; COMMIT;")
            seen["queued"] = [board.waiting("PGU-3"), board.reservation("main")]
            seen["routed"] = str(routed)[:200]
            # inspector's only work is blocked too, in a stage no serial queue covers.
            ticket("PGU-7", "inspection", "inspector")
            board.sql("INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) "
                      "VALUES ('PGU-7', 'PGU-9', 0);")
            seen["inspector's blocked work not serial-waiting"] = board.waiting("PGU-7")
            # audit's only work is under the Director's manual control.
            ticket("PGU-5", "audit", "audit")
            board.sql("BEGIN; SELECT set_config('ticket_board.caller_role', 'director', true); "
                      "UPDATE ticket_board.tickets SET manually_controlled = true WHERE id = 'PGU-5'; COMMIT;")
            # ops's only work waits on the Director.
            ticket("PGU-6", "in_progress", "ops")
            board.sql("UPDATE ticket_board.ticket_notification_state SET awaiting_role = 'director', "
                      "awaiting_since_at = clock_timestamp() WHERE ticket_id = 'PGU-6';")
            seen["waiting on the Director"] = board.sql(
                "SELECT ticket_board.ticket_awaiting_role_is_active(awaiting_role, awaiting_since_at, clock_timestamp()) "
                "FROM ticket_board.ticket_notification_state WHERE ticket_id = 'PGU-6';")
            # SYRD-961: app also holds PGU-10, parked in backlog, a stage that notifies nobody; and inspector also holds
            # PGU-11, outside any serial queue, blocked on a person (operator:eric) -- no local ticket behind it.
            ticket("PGU-10", "backlog", "app")
            ticket("PGU-11", "inspection", "inspector")
            board.sql("INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) "
                      "VALUES ('PGU-11', 'operator:eric', 0);")
            seen["parked and person-blocked"] = board.sql(
                "SELECT coalesce(ticket_board.transition_target_role('backlog', 'app'), '<none>') || ' ' || "
                "ticket_board.ticket_has_unresolved_blockers('PGU-11')::text || ' ' || "
                "ticket_board.ticket_serial_waiting('PGU-11')::text;")
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")

            # A drain, then its resume.
            drain = as_role("director", "SELECT ticket_board.pause_work('drain', 'reboot')")
            resume = as_role("director", "SELECT ticket_board.resume_work('back')")
            seen["drain"] = (str(drain)[:120], resume if isinstance(resume, dict) else str(resume)[:300],
                             resumed_notices())
            sent = board.one_pass()
            seen["drain delivered"] = [(t, m[:160]) for t, m in sent if "WORK RESUMED" in m]

            # A stop: main interrupted by it (as the listener records), audit holds active work it never touched.
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            ticket("PGU-4", "audit", "audit")
            stop = as_role("director", "SELECT ticket_board.pause_work('stop', 'urgent')")
            pause_id = board.sql("SELECT id FROM ticket_board.work_pauses WHERE ended_at IS NULL;")
            interrupted = as_role("listener", f"SELECT ticket_board.note_work_pause_interrupt({pause_id}, 'main', "
                                              f"'claude', {time.time()}, '{{}}'::jsonb)", listener)
            resume = as_role("director", "SELECT ticket_board.resume_work('done')")
            seen["stop"] = (str(stop)[:80], interrupted, resume if isinstance(resume, dict) else str(resume)[:300],
                            [n for n in resumed_notices() if n[2] == pause_id])

            # 2026-12-01's idle stall: main idle on PGU-1 past the grace. The nudge is the Director's, and is delivered.
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = clock_timestamp() "
                      "- interval '2 hours', last_nudged_at = NULL, nudge_count = 0 WHERE ticket_id = 'PGU-1';")
            idle_since = json.dumps({"main": "2026-01-01T00:00:00Z"})
            queued = as_role("listener", f"SELECT ticket_board.notify_idle_stall_nudges('{idle_since}'::jsonb)", listener)
            seen["nudge queued"] = (queued, json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id)), '[]')::text "
                "FROM ticket_board.ticket_notification_queue;")))
            sent = board.one_pass()
            seen["nudge delivered"] = [(t, m[:120]) for t, m in sent if "NUDGE" in m]
            seen["nudge dropped"] = json.loads(board.sql(
                "SELECT coalesce(json_agg(detail->>'reason'), '[]')::text FROM ticket_board.notification_trace "
                "WHERE kind = 'nudge' AND event = 'drop';"))
            # A nudge about the ticket as it was -- another assignee -- is not current: dropped, nobody misled.
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("SELECT ticket_board.enqueue_notification('PGU-1', 'nudge', 'director', 'NUDGE PGU-1 -- as it was', "
                      "jsonb_build_object('kind', 'nudge', 'id', 'PGU-1', 'title', 'PGU-1', 'state', 'in_progress', "
                      "'assignee', 'app', 'target_role', 'director', 'message', 'NUDGE PGU-1 -- as it was'), "
                      "'nudge:PGU-1:director');")
            sent = board.one_pass()
            seen["moved nudge"] = [m for t, m in sent if "NUDGE" in m]

            # SYRD-961: a Director nudge, still current, queued; then its ticket put under manual control, or blocked.
            # The holds stand above the Director's bypass: the nudge is dropped, not delivered. (Unheld, it goes.)
            def nudge_then(label: str, hold: str, undo: str) -> list:
                board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
                board.sql("SELECT ticket_board.enqueue_notification('PGU-1', 'nudge', 'director', 'NUDGE PGU-1 -- "
                          f"{label}', jsonb_build_object('kind', 'nudge', 'id', 'PGU-1', 'title', 'PGU-1', "
                          "'state', 'in_progress', 'assignee', 'main', 'target_role', 'director', 'message', "
                          f"'NUDGE PGU-1'), 'nudge:PGU-1:director:{label}');")
                if hold:
                    board.sql(hold)
                drops = int(board.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE kind = 'nudge' "
                                      "AND event = 'drop';"))
                sent = board.one_pass()
                after = int(board.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE kind = 'nudge' "
                                      "AND event = 'drop';"))
                left = board.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE kind = 'nudge';")
                if undo:
                    board.sql(undo)
                return [[t for t, m in sent if "NUDGE" in m], after - drops, left]

            seen["nudge, unheld"] = nudge_then("unheld", "", "")
            seen["nudge, then manual"] = nudge_then("manual",
                "BEGIN; SELECT set_config('ticket_board.caller_role', 'director', true); UPDATE ticket_board.tickets "
                "SET manually_controlled = true WHERE id = 'PGU-1'; COMMIT;",
                "BEGIN; SELECT set_config('ticket_board.caller_role', 'director', true); UPDATE ticket_board.tickets "
                "SET manually_controlled = false WHERE id = 'PGU-1'; COMMIT;")
            seen["nudge, then blocked"] = nudge_then("blocked",
                "INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) "
                "VALUES ('PGU-1', 'operator:eric', 0);",
                "DELETE FROM ticket_board.ticket_blockers WHERE ticket_id = 'PGU-1';")

        finally:
            board.close()
    return seen


def main() -> int:
    got = scenario()
    check(got["queued"] == ["t", "PGU-1"], f"PGU-3 waits behind main's active PGU-1, which holds its slot: {got['queued']} "
                                            f"{got['routed']}")
    blocked_key = "inspector's blocked work not serial-waiting"
    check(got[blocked_key] == "f", f"PGU-7 is blocked outside any serial queue: {got[blocked_key]}")
    check(got["waiting on the Director"] == "t", f"PGU-6 waits on the Director: {got['waiting on the Director']}")
    check(got["parked and person-blocked"] == "<none> true false",
          f"backlog notifies nobody; PGU-11's person blocker is unresolved, and it waits in no serial queue: "
          f"{got['parked and person-blocked']}")
    drain, resume, notices = got["drain"]
    check(isinstance(resume, dict) and resume.get("mode") == "drain" and resume.get("told") == ["main"]
          and notices == [["main", "PGU-1", str(resume["pause"])]],
          f"a drain's resume tells main, idle owner of PGU-1, once, on PGU-1; not app (blocked only), not ops (waiting on "
          f"the Director), not audit (its PGU-5 under manual control), not the Director, not about the queued PGU-3: {resume} {notices}")
    check(not any(n[1] in ("PGU-10", "PGU-11") for n in notices) and "app" not in resume.get("told", [])
          and "inspector" not in resume.get("told", []),
          f"SYRD-961: not app for its parked backlog PGU-10, not inspector for PGU-11 blocked on a person: {resume} "
          f"{notices}")
    check(len(got["drain delivered"]) == 1 and got["drain delivered"][0][0] == "pgu-main:0.0"
          and "Carry on with PGU-1" in got["drain delivered"][0][1],
          f"and it is delivered to main's pane: {got['drain delivered']}")
    stop, interrupted, resume, notices = got["stop"]
    roles = sorted(n[0] for n in notices)
    check(interrupted is True and isinstance(resume, dict) and roles == ["audit", "main"]
          and sorted(resume.get("told", [])) == ["audit", "main"],
          f"a stop's resume: main, which it interrupted, once; audit, which it never touched but holds PGU-4, once: "
          f"{resume} {notices}")
    queued, rows = got["nudge queued"]
    check(queued == 1 and rows == [["nudge", "director", "PGU-1"]],
          f"the idle-stall nudge for main idle on PGU-1 is the Director's: {got['nudge queued']}")
    check(len(got["nudge delivered"]) == 1 and got["nudge delivered"][0][0] == "pgu-director:0.0"
          and got["nudge dropped"] == [],
          f"and the Director is told, not the nudge dropped as stale: {got['nudge delivered']} {got['nudge dropped']}")
    check(got["moved nudge"] == [], f"once the ticket is someone else's, that nudge is not current: {got['moved nudge']}")
    check(got["nudge, unheld"] == [["pgu-director:0.0"], 0, "0"],
          f"SYRD-961: a current Director nudge, unheld, is delivered: {got['nudge, unheld']}")
    for hold in ("manual", "blocked"):
        held = got[f"nudge, then {hold}"]
        check(held == [[], 1, "0"],
              f"SYRD-961: queued, then its ticket {'put under manual control' if hold == 'manual' else 'blocked'}: "
              f"the nudge is dropped, not delivered: {held}")
    print(f"resume_after_drain_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
