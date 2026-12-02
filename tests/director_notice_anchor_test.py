#!/usr/bin/env python3
"""SYRD-953: Director notices about the project, not a ticket, reach the Director with no ticket waiting on it.

With the Router the default assignee (SYRD-941), a quiet board's open tickets all sit with the Router, and none waits
on the Director: note_release_available answered 'no_anchor' and told nobody (SYRD-940's VM proof). On a real board
with an active Router and the real listener (a stand-in pane):
* a release installed: exactly one Director release_available, delivered; a second install of it tells nothing more;
* a tenant's report closed upstream: told, once;
* the work-pause background report, for a role with no ticket of its own: told;
* the completion notice and the stall digest, the same no-Director-ticket case: each still reaches the Director;
* a board with no ticket at all still answers no_anchor, and records nothing.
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

import router_role_board_test as rig  # noqa: E402
from router_role_board_test import Board, example, fixture  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
NEW, CURRENT = "a" * 40, "b" * 40


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def queued(board: Board, kind: str) -> list:
    return json.loads(board.sql(
        "SELECT coalesce(json_agg(json_build_array(target_role, ticket_id) ORDER BY id), '[]')::text "
        f"FROM ticket_board.ticket_notification_queue WHERE payload->>'kind' = '{kind}';"))


def scenario() -> dict:
    from scripts.ticket_board import release_notice_currency as cur

    seen: dict = {}
    with temporary_cluster(prefix="s953", shutdown="immediate") as cluster:
        board = Board(cluster, "routed", example(router=True))
        empty = Board(cluster, "empty", example(router=True))
        saved = cur.running_release
        try:
            cur.running_release = lambda: CURRENT
            board.one_pass()
            fixture.TEST_WRITE_TOKEN = board.server.write_token
            made = [fixture.post_json(board.base, "/api/tickets/actions/create_ticket", {"title": f"t{n}", "body": "b"},
                                      caller="director", expect=201)["ticket"] for n in range(2)]
            seen["placed"] = [(t["state"], t["assignee"]) for t in made]
            seen["director's anchor"] = board.sql("SELECT coalesce(ticket_board.provider_hold_anchor('director'), 'none');")
            for _ in range(5):
                board.busy.clear()
                if not board.one_pass():
                    break
            board.sent.clear()
            board.busy.clear()
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            # A finished ticket, newer than the open ones: the notice still hangs on an open ticket.
            fixture.seed_postgres_ticket(board.admin, "PGU-60", title="finished", state="done", assignee="unassigned",
                                         commit_exempt=True)
            board.sql("BEGIN; SET LOCAL session_replication_role = replica; UPDATE ticket_board.tickets SET updated_at = "
                      "clock_timestamp() + interval '1 hour' WHERE id = 'PGU-60'; COMMIT;")

            def tell() -> str:
                return board.sql(f"SELECT ticket_board.note_release_available('{NEW}', '{CURRENT}', "
                                 f"'Release {NEW} is installed on this host and ready for pgu, which runs {CURRENT}.');")
            seen["release told"] = tell()
            seen["release queued"] = queued(board, "release_available")
            seen["release again"] = tell()
            seen["release queued again"] = queued(board, "release_available")
            sent = board.one_pass()
            seen["release delivered"] = [(t, m[:60]) for t, m in sent if "is installed on this host" in m]
            board.busy.clear()
            seen["anchor"] = board.sql(f"SELECT anchor_ticket FROM ticket_board.release_notices WHERE commit = '{NEW}';")
            seen["ids"] = [t["id"] for t in made]

            seen["report told"] = board.sql(
                "SELECT ticket_board.note_report_closed('syrd', 'SYRD-1', 'done#1', 'done', 'abcdef1', "
                "'Your report SYRD-1 was closed done upstream.', true);", board.listener_url)
            seen["report queued"] = queued(board, "report_closed")

            # The work-pause background report: a role whose own commands name no ticket and who holds none.
            seen["pause"] = board.as_role_sql("director", "SELECT ticket_board.pause_work('stop', 'test')")
            pause_id = board.sql("SELECT id FROM ticket_board.work_pauses WHERE ended_at IS NULL;")
            board.sql(f"SELECT ticket_board.note_work_pause_interrupt({pause_id}, 'app', 'claude', {time.time()}, "
                      "'{}'::jsonb);", board.listener_url)
            seen["background"] = board.sql(
                f"SELECT coalesce(ticket_board.report_work_pause_background({pause_id}, 'app', "
                "'[{\"pid\": 7001, \"command\": \"sleep 600\", \"ticket\": \"\"}]'::jsonb)::text, 'none');",
                board.listener_url)
            seen["background queued"] = queued(board, "work_pause_background")
            board.as_role_sql("director", "SELECT ticket_board.resume_work('done')")

            # The stall digest: runnable work, nobody on it, past the threshold -- with no ticket on the Director.
            fixture.seed_postgres_ticket(board.admin, "PGU-50", title="work for main", state="in_progress", assignee="main",
                                         commit_exempt=True)
            seen["director's anchor, with main's work"] = board.sql(
                "SELECT coalesce(ticket_board.provider_hold_anchor('director'), 'none');")
            board.sql("SELECT ticket_board.note_board_stall('{}'::jsonb, 60, clock_timestamp());", board.listener_url)
            stall = board.sql("SELECT ticket_board.note_board_stall('{}'::jsonb, 60, clock_timestamp() + "
                              "interval '2 hours')::text;", board.listener_url)
            seen["stall"] = json.loads(stall)
            seen["stall queued"] = queued(board, "board_stall")

            # A board with no ticket at all: nothing to carry it, so nothing is recorded and a later install tells it.
            seen["empty told"] = empty.sql(f"SELECT ticket_board.note_release_available('{NEW}', '{CURRENT}', 'x');")
            seen["empty recorded"] = empty.sql("SELECT count(*) FROM ticket_board.release_notices;")
        finally:
            cur.running_release = saved
            board.close()
            empty.close()
    return seen


def completion_scenario() -> dict:
    """SYRD-924's notice, the same case: no work set up, and no ticket waiting on the Director."""
    seen: dict = {}
    with temporary_cluster(prefix="s953c", shutdown="immediate") as cluster:
        board = Board(cluster, "done", example(router=True))
        try:
            board.one_pass()
            fixture.seed_postgres_ticket(board.admin, "PGU-1", title="finished", state="done", assignee="unassigned",
                                         commit_exempt=True)
            seen["director's anchor"] = board.sql("SELECT coalesce(ticket_board.provider_hold_anchor('director'), 'none');")
            idle = lambda: json.loads(board.sql("SELECT ticket_board.note_project_idle(60, 1800)::text;",  # noqa: E731
                                                board.listener_url))
            idle()
            board.sql("UPDATE ticket_board.project_idle_state SET empty_since = empty_since - interval '5 minutes';"
                      "UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = "
                      "entered_current_state_at - interval '5 minutes';")
            seen["idle"] = idle()
            seen["queued"] = queued(board, "project_incomplete")
        finally:
            board.close()
    return seen


def finished_board_scenario() -> dict:
    """SYRD-963: a board whose every ticket is finished (a completed project): the anchor's last fallback, the newest
    ticket, carries the release, and the listener delivers it on that done carrier."""
    from scripts.ticket_board import release_notice_currency as cur

    seen: dict = {}
    with temporary_cluster(prefix="s963", shutdown="immediate") as cluster:
        board = Board(cluster, "finished", example(router=True))
        saved = cur.running_release
        try:
            cur.running_release = lambda: CURRENT
            board.one_pass()
            for tid in ("PGU-1", "PGU-2"):
                fixture.seed_postgres_ticket(board.admin, tid, title=f"finished {tid}", state="done",
                                             assignee="unassigned", commit_exempt=True)
            board.sql("BEGIN; SET LOCAL session_replication_role = replica; UPDATE ticket_board.tickets SET updated_at = "
                      "clock_timestamp() + interval '1 hour' WHERE id = 'PGU-2'; COMMIT;")
            seen["open tickets"] = board.sql(
                "SELECT count(*) FROM ticket_board.tickets t WHERE NOT ticket_board.ticket_turn_terminal(t.id);")
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            board.sent.clear()
            board.busy.clear()

            def tell() -> str:
                return board.sql(f"SELECT ticket_board.note_release_available('{NEW}', '{CURRENT}', "
                                 f"'Release {NEW} is installed on this host and ready for pgu, which runs {CURRENT}.');")
            seen["told"] = tell()
            seen["queued"] = queued(board, "release_available")
            drops = int(board.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE event = 'drop';"))
            sent = board.one_pass()
            seen["delivered"] = [(t, m[:60]) for t, m in sent if "is installed on this host" in m]
            seen["dropped"] = int(board.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE event = 'drop';")) - drops
            seen["again"] = tell()
            seen["queued again"] = queued(board, "release_available")
        finally:
            cur.running_release = saved
            board.close()
    return seen


def main() -> int:
    got = scenario()
    anchor_key = "director's anchor"
    check(all(assignee == "router" for _state, assignee in got["placed"]) and got[anchor_key] == "none",
          f"every open ticket is with the Router, none waits on the Director: {got['placed']} {got[anchor_key]}")
    check(got["release told"] == "told" and len(got["release queued"]) == 1 and got["release queued"][0][0] == "director"
          and got["release queued"][0][1] in got["ids"] and got["anchor"] in got["ids"],
          f"a release installed: told, one Director notice, on an open ticket: {got['release told']} "
          f"{got['release queued']} {got['anchor']}")
    check(got["release again"] == "already" and got["release queued again"] == got["release queued"],
          f"a second install of it tells nothing more: {got['release again']} {got['release queued again']}")
    check(len(got["release delivered"]) == 1 and got["release delivered"][0][0] == "pgu-director:0.0",
          f"and the Director's pane is handed it: {got['release delivered']}")
    check(got["report told"] == "told" and [r[0] for r in got["report queued"]] == ["director"],
          f"a report closed upstream: told, to the Director: {got['report told']} {got['report queued']}")
    check(got["background"] != "none" and [r[0] for r in got["background queued"]] == ["director"],
          f"the pause's background report for a role with no ticket: told, to the Director: {got['background']} "
          f"{got['background queued']}")
    check(got["director's anchor, with main's work"] == "none" and [r[0] for r in got["stall queued"]] == ["director"]
          and got["stall"].get("episode"),
          f"the stall digest, the same case: the Director told: {got['stall']} {got['stall queued']}")
    check(got["empty told"] == "no_anchor" and got["empty recorded"] == "0",
          f"a board with no ticket at all: no_anchor, nothing recorded: {got['empty told']} {got['empty recorded']}")
    done = completion_scenario()
    check(done[anchor_key] == "none" and done["idle"].get("notification") and done["queued"]
          and done["queued"][0] == ["director", "PGU-1"],
          f"the completion notice, the same case: the Director told, on the board's ticket: {done}")
    finished = finished_board_scenario()
    check(finished["open tickets"] == "0" and finished["told"] == "told" and finished["queued"] == [["director", "PGU-2"]],
          f"SYRD-963: a board whose every ticket is finished: told, one Director release_available, on the newest "
          f"finished ticket: {finished}")
    check(len(finished["delivered"]) == 1 and finished["delivered"][0][0] == "pgu-director:0.0" and finished["dropped"] == 0,
          f"delivered to the Director's pane on that done carrier, nothing dropped: {finished}")
    check(finished["again"] == "already" and finished["queued again"] == [],
          f"and a second tell of it is already, nothing queued: {finished}")
    print(f"director_notice_anchor_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
