#!/usr/bin/env python3
"""SYRD-976: a decision only the User makes is taken only from the User's own desktop session or tailnet login.

Over HTTP every request acts as the User, and the page hands its write token to any loopback request (SYRD-718), so a
role's pane could sign off a User Review, mark the project complete or answer an operator wait as the User. On a real
board with the shipped workflow and the real HTTP server (identity read through ui_user_identity, the kernel's answer
stood in by the suites' seam, tests/board_ui_user_record.py):

* each in-scope action -- user_sign_off, user_send_to_director, set_project_completed, pause_work and resume_work, the
  User's comment on an operator-blocked ticket or a wait on the User, and (SYRD-977) ask_director, hold_provider_account,
  clear_provider_account_hold, the legacy user_reopen, and a custom workflow's move shared between the User and another
  role -- asked by a role pane's connection with the page's write token, or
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
        document = example(router=False)
        # A custom workflow's move shared between the User and another role (SYRD-977): asked as the User over HTTP, it
        # is the User's decision as much as a move only the User makes.
        document["transitions"].append({
            "from": "user_review", "to": "user_feedback", "action": "shared_send_back", "label": "Send back (shared)",
            "actors": ["user", "director"], "primitive": "move", "owner_scoped": False, "require_commit": False,
            "require_reason": True, "clear_signoffs": [], "allow_no_code": False})
        board = Board(cluster, "authority", document)
        saved_trust = ui_delegation.TRUST_HEADER_ROLES
        try:
            trust_board_ui_users(Path(tmp) / "registry", [{"account": "eric", "uid": DESKTOP, "tailnet_login": LOGIN}],
                                 accounts={"eric": DESKTOP})
            identity.tcp_peer_uid = lambda connection, tables=None: who["uid"]  # the kernel's answer, stood in
            identity.TAILNET_PROXY_UIDS = frozenset({PROXY})
            for tid in ("PGU-1", "PGU-2", "PGU-3", "PGU-4", "PGU-10", "PGU-11", "PGU-12", "PGU-13", "PGU-14"):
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
            target = {"port": board.server.server_port, "token": board.server.write_token}  # which board's server
            ui_delegation.TRUST_HEADER_ROLES = False  # production: only the User over HTTP, and now only the User's own

            def post(path: str, payload: dict, mode: str) -> tuple[int, str]:
                who["uid"] = {"pane": PANE, "orphaned": None, "desktop": DESKTOP, "tailnet": PROXY,
                              "pane as tailnet": PANE}[mode]
                headers = {"Content-Type": "application/json", "X-Ticket-Board-Caller-Role": "user",
                           "X-Ticket-Board-Write-Token": target["token"]}
                if mode in ("tailnet", "pane as tailnet"):  # the latter: a local account sending the proxy's headers
                    headers.update({"Host": "board.example.ts.net", "X-Forwarded-Proto": "https",
                                    "Tailscale-User-Login": LOGIN})
                conn = http.client.HTTPConnection("127.0.0.1", target["port"], timeout=30)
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

            def questions(tid: str) -> str:
                return board.sql(f"SELECT count(*) FROM ticket_board.ticket_uat_questions WHERE ticket_id = '{tid}';")

            def held() -> str:
                return board.sql("SELECT count(*) FROM ticket_board.provider_account_holds WHERE runtime = 'codex' "
                                 "AND cleared_at IS NULL;")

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
                ("ask_director", "/api/tickets/{}/actions/ask_director", {"question": "Is this the right schedule?"},
                 questions, ("PGU-10", "PGU-11")),
                ("a move shared by the User and the Director", "/api/tickets/{}/actions/shared_send_back",
                 {"reason": "not yet"}, state, ("PGU-12", "PGU-13")),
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

            # A provider account's safety hold: the User holds and clears it from their own connection; a pane, never.
            hold, clear = "/api/tickets/actions/hold_provider_account", "/api/tickets/actions/clear_provider_account_hold"
            refused_hold = {m: post(hold, {"runtime": "codex", "reason": "a pane says so"}, m) for m in ("pane", "orphaned")}
            after_refused_hold = held()
            desktop_hold = post(hold, {"runtime": "codex", "reason": "the User suspects it"}, "desktop")[0]
            after_desktop_hold = held()
            refused_clear = {m: post(clear, {"runtime": "codex", "reason": "a pane says it is fine"}, m)
                             for m in ("pane", "orphaned")}
            after_refused_clear = held()
            seen["provider account hold"] = {
                "refused hold": {m: (s, b[:400]) for m, (s, b) in refused_hold.items()}, "after": after_refused_hold,
                "desktop hold": desktop_hold, "after desktop": after_desktop_hold,
                "refused clear": {m: (s, b[:400]) for m, (s, b) in refused_clear.items()}, "after clear refused": after_refused_clear,
                "tailnet clear": post(clear, {"runtime": "codex", "reason": "the User confirmed it"}, "tailnet")[0],
                "after tailnet": held()}

            # The legacy board's reopen: no declared transition admits it here, so only the gate is the question --
            # the pane is refused by it, the User's desktop passes it to the board's own answer.
            before = state("PGU-14")
            refused = post("/api/tickets/PGU-14/actions/user_reopen", {"reason": "a pane"}, "pane")
            seen["user_reopen"] = {"pane": (refused[0], refused[1][:400]), "unchanged": state("PGU-14") == before,
                                   "desktop": post("/api/tickets/PGU-14/actions/user_reopen", {"reason": "the User"},
                                                   "desktop")}

            # And on a legacy board, where the User's reopen is a real move: the pane is refused, the desktop reopens.
            from tests.ticket_board_ui_harness import BoardHarness, ticket_payload
            legacy = [ticket_payload(tid, tid, state="user_review", assignee="director", needs_user_signoff=True)
                      for tid in ("PGU-20", "PGU-21")]
            with BoardHarness(legacy) as harness:
                saved = dict(target)
                target.update(port=harness.server.server_port, token=harness.server.write_token)
                try:
                    pane = post("/api/tickets/PGU-20/actions/user_reopen", {"reason": "a pane"}, "pane")
                    after_pane = harness.ticket("PGU-20")["state"]
                    desktop = post("/api/tickets/PGU-20/actions/user_reopen", {"reason": "the User"}, "desktop")[0]
                    tailnet = post("/api/tickets/PGU-21/actions/user_reopen", {"reason": "the User"}, "tailnet")[0]
                    seen["legacy user_reopen"] = {"pane": (pane[0], pane[1][:400]), "after pane": after_pane,
                                                  "desktop": desktop, "tailnet": tailnet,
                                                  "after": [harness.ticket(t)["state"] for t in ("PGU-20", "PGU-21")]}
                finally:
                    target.update(saved)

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
                 "add_comment on a wait on the User", "ask_director", "a move shared by the User and the Director"):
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
    hold = got["provider account hold"]
    check(all(s == 403 and why in b for s, b in hold["refused hold"].values()) and hold["after"] == "0"
          and hold["desktop hold"] == 200 and hold["after desktop"] == "1",
          f"hold_provider_account: refused for the pane and the orphaned socket; the User holds it from the desktop: {hold}")
    check(all(s == 403 and why in b for s, b in hold["refused clear"].values()) and hold["after clear refused"] == "1"
          and hold["tailnet clear"] == 200 and hold["after tailnet"] == "0",
          f"clear_provider_account_hold: a pane never clears the safety hold; the User clears it from the phone: {hold}")
    legacy = got["legacy user_reopen"]
    check(legacy["pane"][0] == 403 and why in legacy["pane"][1] and legacy["after pane"] == "user_review"
          and legacy["desktop"] == 200 and legacy["tailnet"] == 200 and legacy["after"] == ["analysis", "analysis"],
          f"legacy board: a pane's user_reopen is refused, nothing changed; the User reopens from the desktop and the phone: {legacy}")
    reopen = got["user_reopen"]
    check(reopen["pane"][0] == 403 and why in reopen["pane"][1] and reopen["unchanged"]
          and why not in reopen["desktop"][1],
          f"user_reopen: the pane is refused by the gate, nothing changed; the User's desktop passes it: {reopen}")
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
