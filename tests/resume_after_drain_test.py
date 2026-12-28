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
* the idle-stall nudge for an idle owner of runnable work is delivered to that owner (SYRD-962, the User's decision);
  the Director gets the PRIORITY escalation once the nudges go unanswered, and no nudge of its own.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
import fixture_processes  # SYRD-1252: the stand-ins are started through it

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

            # SYRD-967: PGU-1 waits on main, its own owner (`await-role PGU-1 --role main`: the next action is main's).
            # A wait naming the owner itself is no wait on another role: main is still told.
            board.sql("UPDATE ticket_board.ticket_notification_state SET awaiting_role = 'main', "
                      "awaiting_since_at = clock_timestamp() WHERE ticket_id = 'PGU-1';")
            seen["PGU-1 waits on its owner"] = board.sql(
                "SELECT ticket_board.ticket_awaiting_role_is_active(awaiting_role, awaiting_since_at, clock_timestamp()) "
                "|| ' ' || awaiting_role FROM ticket_board.ticket_notification_state WHERE ticket_id = 'PGU-1';")
            # A drain, then its resume.
            drain = as_role("director", "SELECT ticket_board.pause_work('drain', 'reboot')")
            resume = as_role("director", "SELECT ticket_board.resume_work('back')")
            seen["drain"] = (str(drain)[:120], resume if isinstance(resume, dict) else str(resume)[:300],
                             resumed_notices())
            drain_result = resume if isinstance(resume, dict) else {}
            sent = board.one_pass()
            seen["drain delivered"] = [(t, m[:160]) for t, m in sent if "WORK RESUMED" in m]
            # The wait cleared before the cases after: an awaited ticket is not nudged, and the stop's case is its own.
            board.sql("UPDATE ticket_board.ticket_notification_state SET awaiting_role = '', awaiting_since_at = NULL "
                      "WHERE ticket_id = 'PGU-1';")

            # SYRD-1151: main's active PGU-1 moves to review, another role's; its PGU-3 (and the blocked PGU-13) stay
            # queued behind it. The drain's resume cannot start main, and tells the Director so, once.
            seen["not started when all were told"] = drain_result.get("not_started")
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("BEGIN; SET LOCAL session_replication_role = replica; "
                      "UPDATE ticket_board.tickets SET state = 'audit', assignee = 'audit' WHERE id = 'PGU-1'; COMMIT;")
            ticket("PGU-13", "in_progress", "main")
            board.sql("INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) "
                      "VALUES ('PGU-13', 'PGU-9', 0);")
            for number in range(14, 20):  # a long queue: the notice names five and counts the rest
                ticket(f"PGU-{number}", "in_progress", "main")
            # PGU-14's blocker is done, and PGU-15 waits on main itself (SYRD-967): both still count.
            ticket("PGU-23", "done", "unassigned")
            board.sql("INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) "
                      "VALUES ('PGU-14', 'PGU-23', 0);")
            board.sql("UPDATE ticket_board.ticket_notification_state SET awaiting_role = 'main', "
                      "awaiting_since_at = clock_timestamp() WHERE ticket_id = 'PGU-15';")
            # PGU-20, queued too, waits on the Director: not work to start. ops's PGU-22 is queued behind its own PGU-6,
            # which waits on the Director: ops is not started either, and the notice says why.
            ticket("PGU-20", "in_progress", "main")
            ticket("PGU-22", "in_progress", "ops")
            board.sql("UPDATE ticket_board.ticket_notification_state SET awaiting_role = 'director', "
                      "awaiting_since_at = clock_timestamp() WHERE ticket_id = 'PGU-20';")
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            as_role("director", "SELECT ticket_board.pause_work('drain', 'reboot again')")
            resume = as_role("director", "SELECT ticket_board.resume_work('back')")
            queued_rows = json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(target_role, ticket_id, message) ORDER BY id), '[]')::text "
                "FROM ticket_board.ticket_notification_queue WHERE payload->>'kind' = 'work_resume_not_started';"))
            current = ("SELECT bool_and(ticket_board.work_pause_notice_is_current(payload))::text FROM (SELECT "
                       f"'{{\"kind\": \"work_resume_not_started\", \"pause\": {resume['pause']}}}'::jsonb AS payload) p;")
            was_current = board.sql(current)
            sent = board.one_pass()
            sent += board.one_pass()
            seen["not started"] = (board.reservation("main"), board.waiting("PGU-3"), resume, queued_rows,
                                   [(target, m) for target, m in sent if "not started, though open" in m],
                                   [m for target, m in sent if target == "pgu-main:0.0" and "WORK RESUMED" in m])
            as_role("director", "SELECT ticket_board.pause_work('stop', 'and again')")
            again = as_role("director", "SELECT ticket_board.resume_work('back')")
            seen["not started after a stop"] = (again.get("not_started") if isinstance(again, dict) else str(again)[:300],
                                                board.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue "
                                                          "WHERE payload->>'kind' = 'work_resume_not_started';"))
            seen["not-started list, its resume then a later one"] = (was_current, board.sql(current))
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("BEGIN; SET LOCAL session_replication_role = replica; UPDATE ticket_board.tickets SET state = "
                      "'cancelled', assignee = 'unassigned' WHERE id IN ('PGU-14', 'PGU-15', 'PGU-16', 'PGU-17', "
                      "'PGU-18', 'PGU-19', 'PGU-20', 'PGU-22'); COMMIT;")
            board.sql("BEGIN; SET LOCAL session_replication_role = replica; "
                      "UPDATE ticket_board.tickets SET state = 'in_progress', assignee = 'main' WHERE id = 'PGU-1'; "
                      "DELETE FROM ticket_board.ticket_blockers WHERE ticket_id = 'PGU-13'; "
                      "UPDATE ticket_board.tickets SET state = 'cancelled', assignee = 'unassigned' WHERE id = 'PGU-13'; "
                      "COMMIT;")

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

            # 2026-12-01's idle stall: main idle on PGU-1 past the grace. The nudge is main's own (SYRD-962), and is delivered.
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = clock_timestamp() "
                      "- interval '2 hours', last_nudged_at = NULL, nudge_count = 0 WHERE ticket_id = 'PGU-1';")
            idle_since = json.dumps({"main": "2026-01-01T00:00:00Z"})
            # SYRD-962: main was told to carry on at the resume; within a cadence of that it is not nudged. SYRD-968: five
            # minutes on -- past the 45 s grace, inside the 30-minute cadence -- by neither producer.
            board.sql("UPDATE ticket_board.work_pause_roles SET resumed_notice_at = resumed_notice_at - interval '5 minutes' "
                      "WHERE resumed_notice_at IS NOT NULL;")
            # SYRD-972: the bar is the told role's alone. PGU-21, the inspector's in inspection two hours, and the
            # inspector was told nothing at the resume.
            ticket("PGU-21", "inspection", "inspector")
            board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = clock_timestamp() "
                      "- interval '2 hours', last_nudged_at = NULL, nudge_count = 0 WHERE ticket_id = 'PGU-21';")
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")  # its own hand-off notice, not a nudge
            seen["the inspector was told at a resume"] = board.sql(
                "SELECT count(*) FROM ticket_board.work_pause_roles WHERE role = 'inspector' AND resumed_notice_at IS NOT NULL;")
            queued = as_role("listener", f"SELECT ticket_board.notify_idle_stall_nudges('{idle_since}'::jsonb)", listener)
            seen["nudge after the resume notice"] = (queued, json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id)), '[]')::text "
                "FROM ticket_board.ticket_notification_queue;")))
            inspector_idle = json.dumps({"inspector": "2026-01-01T00:00:00Z"})
            as_role("listener", f"SELECT ticket_board.notify_idle_stall_nudges('{inspector_idle}'::jsonb)", listener)
            seen["another owner, idle-stall"] = json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id)), '[]')::text "
                "FROM ticket_board.ticket_notification_queue;"))
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("UPDATE ticket_board.ticket_notification_state SET last_nudged_at = NULL, nudge_count = 0 "
                      "WHERE ticket_id = 'PGU-21';")
            board.sql("SELECT ticket_board.notify_due_nudges();")
            seen["backstop after the resume notice"] = json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id)), '[]')::text "
                "FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-1';"))
            seen["another owner, backstop"] = json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id)), '[]')::text "
                "FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-21';"))
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("SET session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'cancelled', "
                      "assignee = 'unassigned' WHERE id = 'PGU-21';")  # put down: the later cases are as they were
            board.sql("UPDATE ticket_board.ticket_notification_state SET last_nudged_at = NULL, nudge_count = 0 "
                      "WHERE ticket_id = 'PGU-1';")
            board.sql("UPDATE ticket_board.work_pause_roles SET resumed_notice_at = resumed_notice_at - interval '26 minutes' "
                      "WHERE resumed_notice_at IS NOT NULL;")
            queued = as_role("listener", f"SELECT ticket_board.notify_idle_stall_nudges('{idle_since}'::jsonb)", listener)
            seen["nudge queued"] = (queued, json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id, message)), '[]')::text "
                "FROM ticket_board.ticket_notification_queue;")))
            sent = board.one_pass()
            seen["nudge delivered"] = [(t, m[:120]) for t, m in sent if "NUDGE" in m]
            seen["nudge dropped"] = json.loads(board.sql(
                "SELECT coalesce(json_agg(detail->>'reason'), '[]')::text FROM ticket_board.notification_trace "
                "WHERE kind = 'nudge' AND event = 'drop';"))
            # SYRD-962 (Audit's kick-back): pg_cron's backstop, notify_due_nudges, on PGU-1 two hours in its stage: its
            # nudge reaches main, the owner -- not the Director, where it was dropped with nobody told -- and nothing is
            # dropped; the idle-stall producer right after adds nothing (one clock, one dedupe).
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = clock_timestamp(), "
                      "last_nudged_at = NULL, nudge_count = 0;")
            board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = clock_timestamp() "
                      "- interval '2 hours' WHERE ticket_id = 'PGU-1';")
            drops_before = int(board.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE kind = 'nudge' "
                                         "AND event = 'drop';"))
            board.sql("SELECT ticket_board.notify_due_nudges();")
            due_rows = json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id, message)), '[]')::text "
                "FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-1';"))
            sent = board.one_pass()
            again = as_role("listener", f"SELECT ticket_board.notify_idle_stall_nudges('{idle_since}'::jsonb)", listener)
            seen["due nudge"] = (due_rows, [(t, m[:60]) for t, m in sent if "NUDGE PGU-1" in m],
                                 int(board.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE kind = 'nudge' "
                                               "AND event = 'drop';")) - drops_before, again)

            # SYRD-962: the nudges go unanswered -- two sent, nothing done since -- and the Director gets the PRIORITY
            # escalation, not a nudge.
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("UPDATE ticket_board.ticket_notification_state SET nudge_count = 2, last_nudged_at = clock_timestamp() "
                      "- interval '31 minutes', last_activity_at = clock_timestamp() - interval '3 hours' "
                      "WHERE ticket_id = 'PGU-1';")
            queued = as_role("listener", f"SELECT ticket_board.notify_idle_stall_nudges('{idle_since}'::jsonb)", listener)
            rows = json.loads(board.sql("SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id)), '[]')::text "
                                        "FROM ticket_board.ticket_notification_queue;"))
            sent = board.one_pass()
            seen["unanswered"] = (queued, rows, [(t, m[:80]) for t, m in sent if "PRIORITY" in m or "NUDGE" in m])

            # SYRD-962: work no one can do now nudges nobody: app's PGU-2 (blocked) and PGU-10 (parked in backlog),
            # ops's PGU-12 (manual control; its PGU-6 waits on the Director), inspector's PGU-7 and PGU-11 (blocked).
            # audit's PGU-4, active, is nudged: the control. (One nudge per owner: audit's manual PGU-5 hides behind it.)
            ticket("PGU-12", "in_progress", "ops")
            board.sql("BEGIN; SELECT set_config('ticket_board.caller_role', 'director', true); "
                      "UPDATE ticket_board.tickets SET manually_controlled = true WHERE id = 'PGU-12'; COMMIT;")
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = clock_timestamp() "
                      "- interval '2 hours', last_nudged_at = NULL, nudge_count = 0;")
            idle_all = json.dumps({role: "2026-01-01T00:00:00Z" for role in ("app", "audit", "inspector", "ops")})
            as_role("listener", f"SELECT ticket_board.notify_idle_stall_nudges('{idle_all}'::jsonb)", listener)
            seen["held work nudges nobody"] = json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(kind, target_role, ticket_id) ORDER BY ticket_id), '[]')::text "
                "FROM ticket_board.ticket_notification_queue;"))

            # A nudge about the ticket as it was -- another assignee -- is not current: dropped, nobody misled.
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("SELECT ticket_board.enqueue_notification('PGU-1', 'nudge', 'app', 'NUDGE PGU-1 -- as it was', "
                      "jsonb_build_object('kind', 'nudge', 'id', 'PGU-1', 'title', 'PGU-1', 'state', 'in_progress', "
                      "'assignee', 'app', 'target_role', 'app', 'message', 'NUDGE PGU-1 -- as it was'), "
                      "'nudge:PGU-1:app');")
            sent = board.one_pass()
            seen["moved nudge"] = [m for t, m in sent if "NUDGE" in m]

            # SYRD-961, moved to the owner by SYRD-962: an owner's nudge, still current, queued; then its ticket put under
            # manual control, or blocked. The holds stand: the nudge is dropped, not delivered. (Unheld, it goes.)
            def nudge_then(label: str, hold: str, undo: str) -> list:
                board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
                board.sql("SELECT ticket_board.enqueue_notification('PGU-1', 'nudge', 'main', 'NUDGE PGU-1 -- "
                          f"{label}', jsonb_build_object('kind', 'nudge', 'id', 'PGU-1', 'title', 'PGU-1', "
                          "'state', 'in_progress', 'assignee', 'main', 'target_role', 'main', 'message', "
                          f"'NUDGE PGU-1'), 'nudge:PGU-1:main:{label}');")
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
            # SYRD-962: a nudge addressed to the Director about main's ticket (as notify_due_nudges, pg_cron's backstop,
            # queues it) is no longer the Director's: dropped.
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sql("SELECT ticket_board.enqueue_notification('PGU-1', 'nudge', 'director', 'NUDGE PGU-1 -- the timer', "
                      "jsonb_build_object('kind', 'nudge', 'id', 'PGU-1', 'title', 'PGU-1', 'state', 'in_progress', "
                      "'assignee', 'main', 'target_role', 'director', 'message', 'NUDGE PGU-1 -- the timer'), "
                      "'nudge:PGU-1:director');")
            sent = board.one_pass()
            seen["a Director nudge about main's ticket"] = [t for t, m in sent if "NUDGE" in m]
            seen["nudge, then blocked"] = nudge_then("blocked",
                "INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) "
                "VALUES ('PGU-1', 'operator:eric', 0);",
                "DELETE FROM ticket_board.ticket_blockers WHERE ticket_id = 'PGU-1';")


            # SYRD-974: an owner's nudge waits out its provider hold -- neither producer nudges a role under a quota
            # hold (standing, past its deadline but not yet released, released or ended within ten minutes) or an
            # account hold; ended eleven minutes ago, it is nudged again (the control).
            import os
            import subprocess
            import sys

            runtime = board.sql("SELECT r->>'runtime' FROM jsonb_array_elements(ticket_board.declared_workflow()->'roles') r "
                                "WHERE r->>'name' = 'main';") or "claude"
            sleeper = fixture_processes.standin([sys.executable, "-c", "import time; time.sleep(3600)"])
            try:
                ticks = int(Path(f"/proc/{sleeper.pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
                row = board.app.register_runtime_assignment(
                    role="main", runtime=runtime, target="pgu-main:0.0", worktree="/tmp/w", session_dir="/tmp/s",
                    process_pid=sleeper.pid, process_start_time=ticks, process_uid=os.getuid(), expected_generation=0)
                generation = int(row["generation"])
                # The ticket main's serial slot holds now (the held-nudge cases above moved it from PGU-1).
                focus = board.reservation("main")
                seen["focus"] = focus
                board.sql("UPDATE ticket_board.work_pause_roles SET resumed_notice_at = resumed_notice_at - interval '2 hours' "
                          "WHERE resumed_notice_at IS NOT NULL;")

                def nudged() -> list:
                    out = []
                    for producer in ("idle", "due"):
                        board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
                        board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = "
                                  "clock_timestamp() - interval '2 hours', last_nudged_at = NULL, nudge_count = 0 "
                                  f"WHERE ticket_id = '{focus}';")
                        if producer == "idle":
                            as_role("listener", f"SELECT ticket_board.notify_idle_stall_nudges('{idle_since}'::jsonb)", listener)
                        else:
                            board.sql("SELECT ticket_board.notify_due_nudges();")
                        out.append(json.loads(board.sql(
                            "SELECT coalesce(json_agg(json_build_array(kind, target_role)), '[]')::text "
                            f"FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{focus}';")))
                    return out

                def quota(state: str, deadline: str, released: str = "NULL", ended: str = "NULL") -> list:
                    board.sql("DELETE FROM ticket_board.provider_quota_holds;")
                    board.sql("INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, evidence, "
                              "evidence_at, deadline, released_at, ended_at, end_reason) VALUES ('main', "
                              f"'{runtime}', {generation}, '{state}', '{{}}'::jsonb, clock_timestamp() - interval '1 hour', "
                              f"{deadline}, {released}, {ended}, {'NULL' if ended == 'NULL' else chr(39) + 'new_session' + chr(39)});")
                    return nudged()

                now = "clock_timestamp()"
                seen["held"] = {
                    "standing": quota("held", f"{now} + interval '30 minutes'"),
                    "past its deadline, unreleased": quota("held", f"{now} - interval '1 minute'"),
                    "released 5 minutes ago": quota("released", f"{now} - interval '6 minutes'", f"{now} - interval '5 minutes'"),
                    "ended 5 minutes ago": quota("ended", f"{now} - interval '6 minutes'", ended=f"{now} - interval '5 minutes'"),
                    "ended 11 minutes ago": quota("ended", f"{now} - interval '12 minutes'", ended=f"{now} - interval '11 minutes'"),
                }
                board.sql("DELETE FROM ticket_board.provider_quota_holds;")
                held = as_role("director", f"SELECT ticket_board.hold_provider_account('{runtime}', 'a suspected account')::text")
                seen["held"]["account hold"] = nudged()
                seen["account hold made"] = str(held)[:200]
            finally:
                sleeper.kill()
                sleeper.wait()
        finally:
            board.close()
    return seen


def autonomous_scenario() -> dict:
    """SYRD-1151: the resume's autonomous releases hand main its next ticket, so main is not listed as not started."""
    import psycopg
    import user_review_serial_release_test as urs
    import ticket_board_write_api_test as fixture
    from temporary_cluster import temporary_cluster

    with temporary_cluster(prefix="s1151", shutdown="immediate") as cluster:
        admin = urs.build_board(fixture, cluster, ROOT, "board")
        board = urs.Board(fixture, cluster, admin, "board", "a")
        service = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        try:
            board.app.apply_workflow(urs.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")

            def as_director(statement: str):
                with psycopg.connect(service) as conn:
                    conn.execute("SELECT set_config('ticket_board.caller_role', 'director', true)")
                    return conn.execute(statement).fetchone()[0]

            for tid in ("PGU-1", "PGU-2", "PGU-3"):
                fixture.seed_postgres_ticket(admin, tid, title=tid, state="analysis", assignee="director",
                                             commit_exempt=True)
                board.act(tid, "route", "director", state="in_progress", assignee="main")
                board.one_pass()
            # PGU-1 reaches the Director's own review, still holding main's slot; PGU-2 and PGU-3 wait behind it.
            board.sql("BEGIN; SET LOCAL session_replication_role = replica; "
                      "UPDATE ticket_board.tickets SET state = 'dat', assignee = 'director' WHERE id = 'PGU-1'; COMMIT;")
            before = (board.reservation("main"), board.waiting("PGU-2"), board.waiting("PGU-3"))
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            as_director("SELECT ticket_board.pause_work('drain', 'reboot')")
            as_director("SELECT ticket_board.set_autonomous_mode(true, 'out of quota')")
            resume = as_director("SELECT ticket_board.resume_work('back')")
            sent = board.one_pass()
            sent += board.one_pass()
            return {"before": before, "after": board.reservation("main"), "resume": resume,
                    "director": [m for target, m in sent if "not started, though open" in m],
                    "main": [m for target, m in sent if target == "pgu-main:0.0" and "PGU-2" in m]}
        finally:
            board.close()


def main() -> int:
    got = scenario()
    autonomous = autonomous_scenario()
    check(autonomous["before"] == ("PGU-1", "t", "t") and autonomous["after"] == "PGU-2",
          f"PGU-2 and PGU-3 wait behind PGU-1 in dat; the resume's release hands main PGU-2: {autonomous}")
    check(autonomous["resume"].get("not_started") == [] and autonomous["director"] == [] and autonomous["main"],
          f"SYRD-1151: main was just started on PGU-2, so nothing says it was not: {autonomous}")
    check(got["queued"] == ["t", "PGU-1"], f"PGU-3 waits behind main's active PGU-1, which holds its slot: {got['queued']} "
                                            f"{got['routed']}")
    blocked_key = "inspector's blocked work not serial-waiting"
    check(got[blocked_key] == "f", f"PGU-7 is blocked outside any serial queue: {got[blocked_key]}")
    check(got["waiting on the Director"] == "t", f"PGU-6 waits on the Director: {got['waiting on the Director']}")
    check(got["parked and person-blocked"] == "<none> true false",
          f"backlog notifies nobody; PGU-11's person blocker is unresolved, and it waits in no serial queue: "
          f"{got['parked and person-blocked']}")
    check(got["PGU-1 waits on its owner"] == "true main",
          f"SYRD-967: PGU-1's active wait names main, its own owner: {got['PGU-1 waits on its owner']}")
    drain, resume, notices = got["drain"]
    check(isinstance(resume, dict) and resume.get("mode") == "drain" and resume.get("told") == ["main"]
          and notices == [["main", "PGU-1", str(resume["pause"])]],
          f"a drain's resume tells main, idle owner of PGU-1, once, on PGU-1; not app (blocked only), not ops (waiting on "
          f"the Director), not audit (its PGU-5 under manual control), not the Director, not about the queued PGU-3; PGU-1, waiting on main itself, still main's (SYRD-967): {resume} {notices}")
    check(not any(n[1] in ("PGU-10", "PGU-11") for n in notices) and "app" not in resume.get("told", [])
          and "inspector" not in resume.get("told", []),
          f"SYRD-961: not app for its parked backlog PGU-10, not inspector for PGU-11 blocked on a person: {resume} "
          f"{notices}")
    check(len(got["drain delivered"]) == 1 and got["drain delivered"][0][0] == "pgu-main:0.0"
          and "Carry on with PGU-1" in got["drain delivered"][0][1],
          f"and it is delivered to main's pane: {got['drain delivered']}")
    check(got["not started when all were told"] == [],
          f"SYRD-1151: PGU-3 queued behind the active PGU-1 main was told of is no role left unstarted: "
          f"{got['not started when all were told']}")
    reserved, waiting, resume, rows, told_director, told_main = got["not started"]
    check(reserved == "PGU-1" and waiting == "t", f"main's slot is PGU-1, in review, and PGU-3 waits: {reserved} {waiting}")
    check(isinstance(resume, dict) and resume.get("not_started") == ["main", "ops"] and "main" not in resume.get("told", []),
          f"SYRD-1151: main is not started, and the resume says so: {resume}")
    check([r[:2] for r in rows] == [["director", "PGU-3"]]
          and "main: PGU-3, PGU-14, PGU-15, PGU-16, PGU-17 and 2 more queued behind PGU-1 (audit, with audit)." in rows[0][2]
          and "ops: PGU-22 queued behind PGU-6 (in_progress, with ops, waiting on director)." in rows[0][2]
          and "PGU-13" not in rows[0][2],
          f"one notice: each role, its queued tickets and behind what; neither the blocked PGU-13 nor the waiting PGU-20 "
          f"counted: {rows}")
    check(got["not-started list, its resume then a later one"] == ("true", "false"),
          f"the list is current until a later pause: {got['not-started list, its resume then a later one']}")
    check(len(told_director) == 1 and told_director[0][0] == "pgu-director:0.0" and told_main == [],
          f"delivered once, to the Director alone: {told_director} {told_main}")
    check(got["not started after a stop"] == (["main", "ops"], "1"),
          f"a stop's resume says it too: {got['not started after a stop']}")
    stop, interrupted, resume, notices = got["stop"]
    roles = sorted(n[0] for n in notices)
    check(interrupted is True and isinstance(resume, dict) and roles == ["audit", "main"]
          and sorted(resume.get("told", [])) == ["audit", "main"],
          f"a stop's resume: main, which it interrupted, once; audit, which it never touched but holds PGU-4, once: "
          f"{resume} {notices}")
    check(got["nudge after the resume notice"] == (0, []),
          f"SYRD-962/968: main, told to carry on at the resume five minutes ago (past the grace, inside the cadence), "
          f"is not nudged as well: {got['nudge after the resume notice']}")
    check(got["the inspector was told at a resume"] == "0"
          and got["another owner, idle-stall"] == [["nudge", "inspector", "PGU-21"]]
          and got["another owner, backstop"] == [["nudge", "inspector", "PGU-21"]],
          f"SYRD-972: the bar is the told role's alone -- the inspector, told nothing, idle on PGU-21 two hours, is "
          f"nudged by each producer meanwhile: {got['another owner, idle-stall']} {got['another owner, backstop']}")
    check(got["backstop after the resume notice"] == [],
          f"SYRD-968: nor by pg_cron's backstop, PGU-1 two hours in its stage: {got['backstop after the resume notice']}")
    queued, rows = got["nudge queued"]
    check(queued == 1 and [r[:3] for r in rows] == [["nudge", "main", "PGU-1"]]
          and rows[0][3].startswith("NUDGE PGU-1 -- PGU-1: it is yours in in_progress and your pane has been idle on it.")
          and "Carry on from where you last recorded it on the ticket, or record on the ticket why you cannot." in rows[0][3],
          f"SYRD-962: past that, the idle-stall nudge for main idle on PGU-1 is main's own, naming its ticket and what to "
          f"do: {got['nudge queued']}")
    check(len(got["nudge delivered"]) == 1 and got["nudge delivered"][0][0] == "pgu-main:0.0"
          and got["nudge dropped"] == [],
          f"and main's pane is told, the nudge not dropped: {got['nudge delivered']} {got['nudge dropped']}")
    check(got["moved nudge"] == [], f"once the ticket is someone else's, that nudge is not current: {got['moved nudge']}")
    check(got["nudge, unheld"] == [["pgu-main:0.0"], 0, "0"],
          f"SYRD-961/962: a current owner's nudge, unheld, is delivered to the owner: {got['nudge, unheld']}")
    timer_key = "a Director nudge about main's ticket"
    check(got[timer_key] == [], f"SYRD-962: a nudge addressed to the Director about main's ticket is not delivered: "
                                f"{got[timer_key]}")
    for hold in ("manual", "blocked"):
        held = got[f"nudge, then {hold}"]
        check(held == [[], 1, "0"],
              f"SYRD-961: queued, then its ticket {'put under manual control' if hold == 'manual' else 'blocked'}: "
              f"the nudge is dropped, not delivered: {held}")
    due_rows, due_sent, due_drops, again = got["due nudge"]
    check([r[:3] for r in due_rows] == [["nudge", "main", "PGU-1"]]
          and due_rows[0][3].startswith("NUDGE PGU-1 -- PGU-1: it is yours in in_progress") and len(due_sent) == 1
          and due_sent[0][0] == "pgu-main:0.0" and due_drops == 0 and again == 0,
          f"SYRD-962: pg_cron's backstop nudges main, the owner, in its own pane; nothing dropped with nobody told; the "
          f"idle-stall producer adds nothing on top: {got['due nudge']}")
    queued, rows, sent = got["unanswered"]
    check(queued == 1 and rows == [["escalation", "director", "PGU-1"]] and len(sent) == 1
          and sent[0][0] == "pgu-director:0.0" and sent[0][1].startswith("PRIORITY PGU-1 -- PGU-1 appears stuck for main"),
          f"SYRD-962: the nudges unanswered, the Director gets the PRIORITY escalation, and no nudge: {got['unanswered']}")
    check(got["held work nudges nobody"] == [["nudge", "audit", "PGU-4"]],
          f"SYRD-962: blocked, parked and manual work nudges nobody; active work is nudged to its owner: "
          f"{got['held work nudges nobody']}")
    nudge = [["nudge", "main"]]
    check(got["held"] == {"standing": [[], []], "past its deadline, unreleased": [[], []],
                          "released 5 minutes ago": [[], []], "ended 5 minutes ago": [[], []],
                          "ended 11 minutes ago": [nudge, nudge], "account hold": [[], []]},
          f"SYRD-974: neither producer nudges an owner under a provider hold -- quota (standing, past its deadline, "
          f"released or ended within ten minutes) or account -- and, its hold long over, it is nudged: {got['held']} "
          f"{got.get('account hold made')} focus={got.get('focus')}")
    print(f"resume_after_drain_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
