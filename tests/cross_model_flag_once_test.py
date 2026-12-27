#!/usr/bin/env python3
"""SYRD-1157: the Director gets one cross-model review flag for one fallback switch.

On a disposable Postgres board, with main's fallback of the reviewer's (claude) family:
* one active and five queued tickets switch: one flag, on the active ticket, and none for a later ticket of that switch;
* the usual model of the reviewer's family too: none;
* a flag whose ticket was reassigned, or whose role left the fallback, is dropped before it is sent, and a flag that was
  dropped told nobody: the next ticket the role takes up raises it;
* a ticket submitted to its review before the flag is sent keeps it, through the later reviews too, until they are over;
* a flag raised without a switch (a model picked by complexity) is raised again when it was dropped;
* the reviewer's own switch is told once, and a complexity pick on a fallback is part of the switch;
* a notice the queue gave up on told nobody; one sent without confirmation did.
The ticket's own record of which model built it is as before.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)

import psycopg  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
CLAUDE = "claude-sonnet-5-6"
GEMINI = "gemini-4-neon-high"


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, f"FAILED CHECK: {msg}"
    CHECKS += 1


def _text(value: Any) -> Any:
    return value.decode() if isinstance(value, (bytes, bytearray, memoryview)) else value


def _json(value: Any) -> Any:
    value = _text(value)
    return json.loads(value) if isinstance(value, str) else value


class Board:
    def __init__(self, base: str, admin: Any, lconn: Any, listener: Any) -> None:
        self.base, self.admin, self.lconn, self.listener = base, admin, lconn, listener

    def act(self, ticket: str, operation: str, actor: str, **body: Any) -> None:
        fixture.post_json(self.base, f"/api/tickets/{ticket}/actions/{operation}", body, caller=actor)

    def ticket(self, title: str, implementer: str = "main", **flags: Any) -> str:
        created = fixture.post_json(
            self.base, "/api/tickets/actions/create_ticket",
            {"title": title, "body": "SYRD-1157", "assignee": "director", "needs_audit": True, **flags},
            caller="director", expect=201,
        )
        tid = created["ticket"]["id"] if "ticket" in created else created["id"]
        self.act(tid, "route", "director", assignee=implementer)
        return tid

    def switch(self, primary: tuple[str, str], fallback: tuple[str, str] = ("claude", CLAUDE), role: str = "main") -> list[str]:
        result = _json(self.lconn.execute(
            "SELECT ticket_board.record_role_fallback_switch(%s, 1, %s, %s, %s, %s, %s, %s, 'high', NULL, NULL, 'test')",
            (role, *primary, *primary, *fallback),
        ).fetchone()[0])
        return result["handoff_tickets"]

    def returns(self, role: str = "main") -> None:
        self.lconn.execute("SELECT ticket_board.end_role_fallback(%s, 'test', false)", (role,))

    def takes_up(self, ticket: str, role: str = "main") -> None:
        """What the listener records when it gives a role its ticket."""
        self.lconn.execute("SELECT ticket_board.record_role_session_clear(%s, %s)", (ticket, role))
        self.lconn.execute("SELECT ticket_board.note_ticket_role_session(%s, %s, '', '', '', 1, NULL)", (ticket, role))

    def queued_flags(self) -> list[tuple[int, str, str, dict[str, Any]]]:
        return [(int(r[0]), _text(r[1]), _text(r[2]), _json(r[3])) for r in self.admin.execute(
            "SELECT id, ticket_id, message, payload FROM ticket_board.ticket_notification_queue "
            "WHERE target_role = 'director' AND payload->>'kind' LIKE 'cross_model%%' AND dead_lettered_at IS NULL "
            "ORDER BY id").fetchall()]

    def send(self, event: str = "send") -> list[str]:
        """Each queued flag as the listener treats it: dropped if it no longer holds, else sent. The tickets sent."""
        sent = []
        for nid, tid, _message, payload in self.queued_flags():
            raw = json.dumps(payload)
            if self.listener.eligibility.drop_if_stale(
                    self.lconn, notification_id=nid, ticket_id=tid, target_role="director", kind="ticket_update",
                    payload=raw, phase="pre_send_recheck"):
                continue
            self.admin.execute(
                "SELECT ticket_board.record_notification_trace(%s, %s, 'director', 'ticket_update', %s)", (tid, nid, event))
            self.admin.execute("DELETE FROM ticket_board.ticket_notification_queue WHERE id = %s", (nid,))
            sent.append(tid)
        return sent

    def where(self, ticket: str) -> tuple[str, str]:
        row = self.admin.execute("SELECT state, assignee FROM ticket_board.tickets WHERE id = %s", (ticket,)).fetchone()
        return _text(row[0]), _text(row[1])

    def told(self, ticket: str) -> list[bool]:
        """The ticket's flag rows: whether each says the Director was told."""
        return [r[0] for r in self.admin.execute(
            "SELECT notified_director FROM ticket_board.ticket_cross_model_flags WHERE ticket_id = %s ORDER BY id",
            (ticket,)).fetchall()]

    def picks(self, ticket: str, runtime: str, model: str, usual_family: str, role: str = "main") -> None:
        """What the listener records when a model is picked for the ticket by its complexity."""
        self.lconn.execute(
            "SELECT ticket_board.note_ticket_complexity_applied(%s, %s, %s, %s, 'high', 2, true, '', false, NULL, %s)",
            (ticket, role, runtime, model, usual_family))

    def runs_on(self, role: str, runtime: str) -> None:
        self.admin.execute(
            "UPDATE ticket_board.workflow_roles SET definition = jsonb_set(definition, '{runtime}', to_jsonb(%s::text)) "
            "WHERE name = %s", (runtime, role))

    def flag_rows(self, ticket: str) -> int:
        return int(self.admin.execute(
            "SELECT count(*) FROM ticket_board.ticket_cross_model_flags WHERE ticket_id = %s", (ticket,)).fetchone()[0])

    def fallback_sessions(self, ticket: str) -> int:
        return int(self.admin.execute(
            "SELECT count(*) FROM ticket_board.ticket_role_sessions WHERE ticket_id = %s AND provider_mode = 'fallback'",
            (ticket,)).fetchone()[0])

    def clear(self, *tickets: str) -> None:
        for tid in tickets:
            self.act(tid, "defer", "director", reason="out of the way")


def scenarios(board: Board) -> None:
    # One active and five queued tickets; main usually runs on Gemini and falls back to Claude, like its reviewer.
    active, *queued = [board.ticket(f"work {n}") for n in range(6)]
    board.takes_up(active)
    check(not board.queued_flags(), "no flag while main is on its usual provider")
    handed = board.switch(("agy", GEMINI))
    check(handed == [active], f"only the active ticket moves: {handed}")
    flags = board.queued_flags()
    check([f[1] for f in flags] == [active], f"one flag, on the active ticket: {[(f[1], f[2]) for f in flags]}")
    check("every ticket main takes up" in flags[0][2] and "audit" in flags[0][2], f"the flag says what it covers: {flags[0][2]}")
    check(board.flag_rows(active) == 1 and board.fallback_sessions(active) == 1, "the ticket keeps its record")
    # A queued ticket recorded while it still waits is not what main is working on, and a flag is queued already.
    board.takes_up(queued[0])
    check(len(board.queued_flags()) == 1, f"a queued ticket adds no flag: {board.queued_flags()}")
    check(board.send() == [active], "the flag is sent")
    board.takes_up(active)
    check(not board.queued_flags(), "a sent flag is not raised again")
    # main's one slot is free when its ticket is done; then it takes up the next.
    board.act(active, "submit_to_audit_without_commit", "main", reason="done")
    board.clear(active)
    board.takes_up(queued[0])
    check(not board.queued_flags(), f"a later ticket of the same switch is covered: {board.queued_flags()}")
    check(board.fallback_sessions(queued[0]) >= 1, "and still records which model built it")
    # A return and a second switch is another switch: told once more.
    board.returns()
    check(board.switch(("agy", GEMINI)) == [queued[0]], "the second switch moves the ticket main is on")
    check([f[1] for f in board.queued_flags()] == [queued[0]], f"one flag for the new switch: {board.queued_flags()}")

    # The role is back on its own provider before the flag is sent.
    board.returns()
    check(board.send() == [], "a flag for a switch that ended is dropped")
    check(not board.queued_flags(), "and leaves the queue")

    # Reassigned before delivery. The one that was dropped told nobody, so main's next ticket raises the flag.
    board.switch(("agy", GEMINI))
    check([f[1] for f in board.queued_flags()] == [queued[0]], f"flag queued: {board.queued_flags()}")
    board.act(queued[0], "reassign", "director", assignee="app", reason="rebalance")
    check(board.send() == [], "a flag for a reassigned ticket is dropped")
    board.takes_up(queued[1])
    check([f[1] for f in board.queued_flags()] == [queued[1]], f"the next ticket raises it: {board.queued_flags()}")

    # Submitted to its review before delivery: the review is what the flag is about.
    board.act(queued[1], "submit_to_audit_without_commit", "main", reason="done")
    check(board.send() == [queued[1]], "a flag for a ticket now in its review is sent")
    board.clear(queued[1])
    board.takes_up(queued[2])
    check(not board.queued_flags(), "and covers what follows")
    board.returns()
    board.clear(queued[0], *queued[2:])

    # Usual model and fallback both of the reviewer's family: the switch changed nothing about the review.
    same = board.ticket("same family")
    board.takes_up(same)
    check(board.switch(("claude-sdk", CLAUDE)) == [same], "the ticket moves")
    check(not board.queued_flags(), f"no flag for claude to claude: {board.queued_flags()}")
    check(board.flag_rows(same) == 0, "and no flag on the ticket")
    check(board.fallback_sessions(same) == 1, "which still records which model built it")
    board.returns()

    # Usual model of another family, fallback not of the reviewer's: none either.
    board.switch(("agy", GEMINI), ("codex", "gpt-6.1-sol"))
    check(not board.queued_flags(), f"no flag for a fallback of a third family: {board.queued_flags()}")
    board.returns()
    board.clear(same)

    # A flag still waiting to be sent: a blocked ticket frees main's slot, and the ticket it takes up is covered. Once the
    # waiting flag's ticket is no longer main's, it tells nobody, so the next one raises it at once.
    first, second, third = board.ticket("blocked"), board.ticket("after it"), board.ticket("and then")
    board.takes_up(first)
    board.switch(("agy", GEMINI))
    check([f[1] for f in board.queued_flags()] == [first], f"flag queued: {board.queued_flags()}")
    blocker = fixture.post_json(
        board.base, "/api/tickets/actions/create_ticket",
        {"title": "the blocker", "body": "SYRD-1157", "assignee": "director"}, caller="director", expect=201)
    blocker = blocker["ticket"]["id"] if "ticket" in blocker else blocker["id"]
    board.act(first, "set_blockers", "director", blocked_by=[blocker], blocked_reason="waits")
    board.takes_up(second)
    check([f[1] for f in board.queued_flags()] == [first], f"one waiting flag is enough: {board.queued_flags()}")
    board.act(first, "set_blockers", "director", blocked_by=[], blocked_reason="")  # main's again
    board.act(first, "reassign", "director", assignee="app", reason="rebalance")
    board.takes_up(second)
    check(second in [f[1] for f in board.queued_flags()], f"a stale waiting flag tells nobody: {board.queued_flags()}")
    check(board.send() == [second], "and only the current one is sent")
    board.returns()
    board.clear(first, second, third)

    # main's ticket is in review, its slot still held: a switch moves nothing, and a ticket that waits behind is not told of.
    reviewed, waiting = board.ticket("in review"), board.ticket("waiting")
    board.takes_up(reviewed)
    board.act(reviewed, "submit_to_audit_without_commit", "main", reason="done")
    check(board.switch(("agy", GEMINI)) == [], "nothing moves with main")
    board.takes_up(waiting)
    check(not board.queued_flags(), f"no flag for a ticket that only waits: {board.queued_flags()}")
    board.returns()
    board.clear(reviewed, waiting)


def later_reviews(board: Board) -> None:
    submit = "submit_to_audit_without_commit"

    def flagged(title: str, **flags: Any) -> str:
        tid = board.ticket(title, **flags)
        board.takes_up(tid)
        board.switch(("agy", GEMINI))
        check([f[1] for f in board.queued_flags()] == [tid], f"flag queued for {title}: {board.queued_flags()}")
        return tid

    def done(tid: str) -> None:
        board.returns()
        board.clear(tid)

    # The flag names the audit; the ticket waits in an inspection of another family.
    board.runs_on("inspector", "codex")
    t = flagged("inspected by codex", needs_inspection=True)
    board.act(t, submit, "main", reason="done")
    check(board.where(t)[0] == "inspection", f"in inspection: {board.where(t)}")
    check(board.queued_flags()[0][3]["review_role"] == "audit", "the flag names the audit")
    check(board.send() == [t], "the audit is still ahead: sent")
    done(t)

    # The review the flag is about is no longer asked for.
    t = flagged("audit switched off", needs_inspection=True)
    board.act(t, submit, "main", reason="done")
    with board.admin.transaction():
        board.admin.execute("SELECT set_config('ticket_board.caller_role', 'director', true)")
        board.admin.execute("UPDATE ticket_board.tickets SET needs_audit = false WHERE id = %s", (t,))
    check(board.send() == [], f"a flag for a review that will not happen is dropped: {board.where(t)}")
    done(t)

    # The flag names the inspection; the ticket has passed on into the audit, of the same family.
    board.runs_on("inspector", "claude")
    t = flagged("inspected by claude", needs_inspection=True)
    check(board.queued_flags()[0][3]["review_role"] == "inspector", "the flag names the inspection")
    board.act(t, submit, "main", reason="done")
    board.act(t, "inspector_sign_off", "inspector")
    check(board.where(t)[0] == "audit", f"in audit: {board.where(t)}")
    check(board.send() == [t], "the audit is under way: sent")
    done(t)

    # The reviews are over.
    t = flagged("passed audit")
    board.act(t, submit, "main", reason="done")
    board.act(t, "audit_sign_off", "audit")
    check(board.where(t)[0] not in ("in_progress", "audit", "done"), f"past the audit: {board.where(t)}")
    check(board.send() == [], f"a flag for reviews that are over is dropped: {board.where(t)}")
    done(t)

    # Back with the Director from a review.
    t = flagged("returned")
    board.act(t, submit, "main", reason="done")
    board.act(t, "defer", "director", reason="later")
    check(board.send() == [], f"a flag for a ticket the Director took back is dropped: {board.where(t)}")
    done_state = board.where(t)
    check(done_state[1] != "main", f"not main's: {done_state}")
    board.returns()

    # Cancelled while still in main's name.
    t = flagged("cancelled")
    board.act(t, "cancel", "director")
    check(board.send() == [], f"a flag for a finished ticket is dropped: {board.where(t)}")
    board.returns()

    # Somebody else's work by the time it is in review.
    t = flagged("handed to app")
    board.act(t, "reassign", "director", assignee="app", reason="rebalance")
    board.lconn.execute("SELECT ticket_board.note_ticket_role_session(%s, 'app', 'claude', %s, '', 1, NULL)", (t, CLAUDE))
    board.act(t, submit, "app", reason="done")
    check(board.where(t)[0] == "audit", f"in audit: {board.where(t)}")
    check(board.send() == [], "a flag about main is dropped once app did the work")
    done(t)


def without_a_switch(board: Board) -> None:
    t = board.ticket("picked by complexity")
    board.takes_up(t)
    board.picks(t, "claude", CLAUDE, "gemini")
    board.picks(t, "claude", CLAUDE, "gemini")
    check([f[1] for f in board.queued_flags()] == [t], f"one flag while it waits: {board.queued_flags()}")
    check(board.told(t) == [False], "nobody is told yet")
    board.act(t, "reassign", "director", assignee="app", reason="rebalance")
    check(board.send() == [], "dropped")
    check(board.told(t) == [False], "and the ticket does not say the Director was told")
    board.act(t, "reassign", "director", assignee="main", reason="back")
    board.takes_up(t)
    board.picks(t, "claude", CLAUDE, "gemini")
    check([f[1] for f in board.queued_flags()] == [t], f"raised again: {board.queued_flags()}")
    check(board.send() == [t] and board.told(t) == [True], f"sent, and the ticket says so: {board.told(t)}")
    board.picks(t, "claude", CLAUDE, "gemini")
    check(not board.queued_flags(), "a sent flag is not raised again")
    # A row marked before notices were tracked counts as told.
    board.admin.execute("UPDATE ticket_board.ticket_cross_model_flags SET notification_id = NULL WHERE ticket_id = %s", (t,))
    board.picks(t, "claude", CLAUDE, "gemini")
    check(not board.queued_flags(), f"an older mark stands: {board.queued_flags()}")
    board.clear(t)


def reviewer_switch(board: Board) -> None:
    mains, apps = board.ticket("by main"), board.ticket("by app", "app")
    board.takes_up(mains)
    board.lconn.execute("SELECT ticket_board.note_ticket_role_session(%s, 'app', 'agy', %s, '', 1, NULL)", (apps, GEMINI))
    for tid, role in ((mains, "main"), (apps, "app")):
        board.act(tid, "submit_to_audit_without_commit", role, reason="done")
    for tid in (mains, apps):
        board.takes_up(tid, "audit")
        # Delivered, so out of the queue: a review left for another one with its hand-off still to come only waits (SYRD-1210).
        board.admin.execute("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = %s AND target_role = 'audit' "
                            "AND kind = 'transition'", (tid,))
    handed = board.switch(("claude", CLAUDE), ("agy", GEMINI), "audit")
    check(sorted(handed) == sorted([mains, apps]), f"audit holds both: {handed}")
    check(len(board.queued_flags()) == 1 and board.queued_flags()[0][3]["role"] == "audit",
          f"audit's switch is told once: {board.queued_flags()}")
    check(len(board.send()) == 1, "sent")
    board.takes_up(mains, "audit")
    board.takes_up(apps, "audit")
    check(not board.queued_flags(), f"and covers both: {board.queued_flags()}")
    board.returns("audit")
    board.switch(("claude-sdk", CLAUDE), ("claude", CLAUDE), "audit")
    check(not board.queued_flags(), f"none for claude to claude: {board.queued_flags()}")
    board.returns("audit")
    board.clear(mains, apps)


def notices(board: Board) -> None:
    first = board.ticket("given up on")
    board.takes_up(first)
    board.switch(("agy", GEMINI))
    board.admin.execute("UPDATE ticket_board.ticket_notification_queue SET dead_lettered_at = clock_timestamp(), "
                        "terminal_reason = 'test' WHERE id = %s", (board.queued_flags()[0][0],))
    board.takes_up(first)
    check([f[1] for f in board.queued_flags()] == [first], f"a notice given up on told nobody: {board.queued_flags()}")
    check(board.send("send_unconfirmed") == [first] and board.told(first) == [True], "sent without confirmation")
    board.takes_up(first)
    check(not board.queued_flags(), f"that told the Director: {board.queued_flags()}")
    # A model picked by complexity on the fallback is part of the switch.
    board.act(first, "submit_to_audit_without_commit", "main", reason="done")
    board.clear(first)
    second = board.ticket("picked on the fallback")
    board.takes_up(second)
    board.picks(second, "claude", CLAUDE, "gemini")
    check(not board.queued_flags(), f"covered by the switch: {board.queued_flags()}")
    board.returns()
    board.clear(second)


def main() -> int:
    with temporary_cluster(prefix="syrd1157-", shutdown="immediate") as cluster:
        admin_url = build_board(fixture, cluster, ROOT, "board")
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=service_url,
        )
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        doc = workflow(ROOT)
        for role in doc["roles"]:
            if role["name"] == "main":
                role.update(runtime="agy", ephemeral=True,
                            fallbacks=[{"runtime": "claude", "model": CLAUDE}, {"runtime": "claude-sdk", "model": CLAUDE},
                                       {"runtime": "codex", "model": "gpt-6.1-sol"}])
            elif role["name"] == "audit":
                role.update(ephemeral=True, fallbacks=[{"runtime": "agy", "model": GEMINI},
                                                       {"runtime": "claude", "model": CLAUDE}])
        app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")
        listener = nl.TicketBoardNotifyListener(
            conninfo=listener_url, sender=lambda _t, _m: None,
            activity_gate=lambda _t: False, target_exists=lambda _t: True,
        )
        try:
            with psycopg.connect(admin_url, autocommit=True) as admin, psycopg.connect(listener_url, autocommit=True) as lconn:
                listener.refresh_workflow(lconn)
                board = Board(f"http://127.0.0.1:{server.server_port}", admin, lconn, listener)
                for scenario in (scenarios, later_reviews, without_a_switch, reviewer_switch, notices):
                    scenario(board)
        finally:
            server.shutdown()
    print(f"OK: SYRD-1157 cross-model flag suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
