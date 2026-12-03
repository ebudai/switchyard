#!/usr/bin/env python3
"""SYRD-976: a decision only the User makes is taken only from the User's own desktop session or tailnet login.

Over HTTP every request acts as the User, and the page hands its write token to any loopback request (SYRD-718), so a
role's pane could sign off a User Review, mark the project complete or answer an operator wait as the User. On a real
board with the shipped workflow and the real HTTP server (identity read through ui_user_identity, the kernel's answer
stood in by the suites' seam, tests/board_ui_user_record.py):

* each in-scope action -- user_sign_off, user_send_to_director, set_project_completed, pause_work and resume_work, and
  the User's comment on an operator-blocked ticket -- asked by a role pane's connection with the page's write token, or
  by a closed client's orphaned socket (the kernel names nobody, SYRD-921), is refused, saying why, and nothing changes;
* the User's desktop connection, and the User's own tailnet login through Tailscale Serve, are admitted;
* an action any role may take (a comment on a ticket with no operator wait) is unchanged.
"""
from __future__ import annotations

import http.client
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from router_role_board_test import Board, example, fixture  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
DESKTOP, PROXY, PANE = 61001, 61002, 61003
LOGIN = "eric@example.com"


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def scenario() -> dict:
    from board_ui_user_record import trust_board_ui_users
    from scripts.ticket_board import ui_delegation, ui_user_identity as identity

    seen: dict = {}
    who = {"uid": None}
    with temporary_cluster(prefix="s976", shutdown="immediate") as cluster, tempfile.TemporaryDirectory() as tmp:
        board = Board(cluster, "authority", example(router=False))
        saved_trust = ui_delegation.TRUST_HEADER_ROLES
        try:
            trust_board_ui_users(Path(tmp) / "registry", [{"account": "eric", "uid": DESKTOP, "tailnet_login": LOGIN}],
                                 accounts={"eric": DESKTOP})
            identity.tcp_peer_uid = lambda connection, tables=None: who["uid"]  # the kernel's answer, stood in
            identity.TAILNET_PROXY_UIDS = frozenset({PROXY})
            for tid in ("PGU-1", "PGU-2", "PGU-3", "PGU-4"):
                fixture.seed_postgres_ticket(board.admin, tid, title=tid, state="user_review", assignee="user",
                                             commit_exempt=True)
            for tid in ("PGU-5", "PGU-6", "PGU-7", "PGU-8", "PGU-9"):
                fixture.seed_postgres_ticket(board.admin, tid, title=tid, state="in_progress", assignee="main",
                                             commit_exempt=True)
            for tid in ("PGU-5", "PGU-6"):
                board.sql("INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) "
                          f"VALUES ('{tid}', 'operator:eric', 0);")
            for tid in ("PGU-8", "PGU-9"):  # waiting on the User (a recorded wait, as board_stall_user_wait_test's legacy one)
                board.sql("ALTER TABLE ticket_board.ticket_notification_state DISABLE TRIGGER "
                          "ticket_notification_state_user_wait_guard; UPDATE ticket_board.ticket_notification_state SET "
                          f"awaiting_role = 'user', awaiting_since_at = clock_timestamp() WHERE ticket_id = '{tid}'; "
                          "ALTER TABLE ticket_board.ticket_notification_state ENABLE TRIGGER "
                          "ticket_notification_state_user_wait_guard;")
            port = board.server.server_port
            ui_delegation.TRUST_HEADER_ROLES = False  # production: only the User over HTTP, and now only the User's own

            def post(path: str, payload: dict, mode: str) -> tuple[int, str]:
                who["uid"] = {"pane": PANE, "orphaned": None, "desktop": DESKTOP, "tailnet": PROXY,
                              "pane as tailnet": PANE}[mode]
                headers = {"Content-Type": "application/json", "X-Ticket-Board-Caller-Role": "user",
                           "X-Ticket-Board-Write-Token": board.server.write_token}
                if mode in ("tailnet", "pane as tailnet"):  # the latter: a local account sending the proxy's headers
                    headers.update({"Host": "board.example.ts.net", "X-Forwarded-Proto": "https",
                                    "Tailscale-User-Login": LOGIN})
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                try:
                    body = json.dumps(payload)
                    conn.request("POST", path, body=body, headers={**headers, "Content-Length": str(len(body))})
                    response = conn.getresponse()
                    return response.status, response.read().decode("utf-8", "replace")
                finally:
                    conn.close()

            def state(tid: str) -> str:
                return board.sql(f"SELECT state FROM ticket_board.tickets WHERE id = '{tid}';")

            def comments(tid: str) -> str:
                return board.sql(f"SELECT count(*) FROM ticket_board.ticket_comments WHERE ticket_id = '{tid}';")

            def completed() -> str:
                return board.sql("SELECT coalesce((SELECT completed::text FROM ticket_board.project_completion), 'none');")

            def paused() -> str:
                return board.sql("SELECT count(*) FROM ticket_board.work_pauses WHERE ended_at IS NULL;")

            # (name, path, payload, what it changes, a ticket per admitted path)
            ticket_actions = (
                ("user_sign_off", "/api/tickets/{}/actions/user_sign_off", {}, state, ("PGU-1", "PGU-2")),
                ("user_send_to_director", "/api/tickets/{}/actions/user_send_to_director",
                 {"reason": "not what I asked for"}, state, ("PGU-3", "PGU-4")),
                ("add_comment on an operator wait", "/api/tickets/{}/actions/add_comment",
                 {"text": "approved, and now is a good time"}, comments, ("PGU-5", "PGU-6")),
                ("add_comment on a wait on the User", "/api/tickets/{}/actions/add_comment",
                 {"text": "here is my answer"}, comments, ("PGU-8", "PGU-9")),
            )
            for name, path, payload, measure, (first, second) in ticket_actions:
                before = measure(first)
                refused = {mode: post(path.format(first), payload, mode) for mode in ("pane", "orphaned", "pane as tailnet")}
                after_refusals = measure(first)
                admitted = {"desktop": post(path.format(first), payload, "desktop"),
                            "tailnet": post(path.format(second), payload, "tailnet")}
                seen[name] = {"refused": {m: (s, b[:400]) for m, (s, b) in refused.items()},
                              "unchanged": before == after_refusals,
                              "admitted": {m: s for m, (s, _b) in admitted.items()},
                              "changed": (measure(first) != before, measure(second) != before)}

            project = "/api/tickets/actions/set_project_completed"
            refused = {m: post(project, {"completed": True, "reason": "a pane says so"}, m) for m in ("pane", "orphaned")}
            seen["set_project_completed"] = {
                "refused": {m: (s, b[:400]) for m, (s, b) in refused.items()}, "after refusals": completed(),
                "desktop": post(project, {"completed": True, "reason": "the User marks it"}, "desktop")[0],
                "after desktop": completed(),
                "tailnet": post(project, {"completed": False, "reason": "the User reopens it"}, "tailnet")[0],
                "after tailnet": completed()}

            refused = {m: post("/api/tickets/actions/pause_work", {"mode": "stop", "reason": "a pane"}, m)
                       for m in ("pane", "orphaned")}
            seen["pause_work"] = {
                "refused": {m: (s, b[:400]) for m, (s, b) in refused.items()}, "after refusals": paused(),
                "desktop": post("/api/tickets/actions/pause_work", {"mode": "stop", "reason": "the User"}, "desktop")[0],
                "after desktop": paused(),
                "pane resumes": post("/api/tickets/actions/resume_work", {"reason": "a pane"}, "pane")[0],
                "tailnet resumes": post("/api/tickets/actions/resume_work", {"reason": "the User"}, "tailnet")[0],
                "after tailnet": paused()}

            # Unchanged: a comment on a ticket with no operator wait is anyone's to make, as before.
            before = comments("PGU-7")
            seen["plain comment"] = (post("/api/tickets/PGU-7/actions/add_comment", {"text": "a note"},
                                          "pane")[0], comments("PGU-7") != before)
        finally:
            ui_delegation.TRUST_HEADER_ROLES = saved_trust
            board.close()
    return seen


def main() -> int:
    got = scenario()
    why = "is the User's own decision, taken only from the User's desktop browser or their own tailnet login"
    for name in ("user_sign_off", "user_send_to_director", "add_comment on an operator wait",
                 "add_comment on a wait on the User"):
        case = got[name]
        pane, orphaned = case["refused"]["pane"], case["refused"]["orphaned"]
        posing = case["refused"]["pane as tailnet"]
        check(posing[0] == 403 and "not this host's Tailscale Serve" in posing[1],
              f"{name}: a local account sending the proxy's headers is not the User's tailnet login: {posing}")
        check(pane[0] == 403 and why in pane[1] and f"belongs to uid {PANE}" in pane[1] and "Nothing was changed" in pane[1],
              f"{name}: a role pane's connection with the page's write token is refused, saying why: {pane}")
        check(orphaned[0] == 403 and why in orphaned[1] and case["unchanged"],
              f"{name}: a closed client's orphaned socket is refused too, and nothing changed: {orphaned} {case}")
        check(case["admitted"] == {"desktop": 200, "tailnet": 200} and case["changed"] == (True, True),
              f"{name}: the User's desktop connection and the User's tailnet login are admitted: {case}")
    project = got["set_project_completed"]
    check(all(s == 403 and why in b for s, b in project["refused"].values()) and project["after refusals"] != "true"
          and project["desktop"] == 200 and project["after desktop"] == "true"
          and project["tailnet"] == 200 and project["after tailnet"] == "false",
          f"set_project_completed: refused for the pane and the orphaned socket; the User marks it from the desktop "
          f"and reopens it from the phone: {project}")
    pause = got["pause_work"]
    check(all(s == 403 and why in b for s, b in pause["refused"].values()) and pause["after refusals"] == "0"
          and pause["desktop"] == 200 and pause["after desktop"] == "1" and pause["pane resumes"] == 403
          and pause["tailnet resumes"] == 200 and pause["after tailnet"] == "0",
          f"pause_work and resume_work as the User: only the User's own connection: {pause}")
    check(got["plain comment"] == (200, True),
          f"a comment on a ticket with no operator wait is unchanged -- anyone's to make: {got['plain comment']}")
    print(f"user_authority_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
