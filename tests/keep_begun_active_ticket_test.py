#!/usr/bin/env python3
"""SYRD-1279: a role keeps the ticket it has begun when an older one of its tickets comes free.

Through the real board server and real notify listener on production-built boards:

1. Begun ticket stays active: role is told of ticket 10; older ticket 5 comes free (via blocker close and via
   set_blockers); 10 stays active across serial_focus, serial_queue, `queue <role>`, stall monitor, and
   role_current_tickets; no notice for 5 is typed; 10 submits cleanly; once 10 leaves review, 5 is handed over.
2. Production incident (system -> review -> done): role's earlier ticket 3 moves past audit into a non-holding
   system stage, freeing the role to begin 10; 3 then enters dat (a review stage) without stealing serial_focus
   from begun 10; 3 closes and unblocks older 5; 10 still stays active and submits cleanly, then 5 is handed over.
3. DAT kick-back (both earlier and later ticket numbers): ticket 3 (or 20) moves system -> dat while app has
   begun 10 (without stealing); director_dat_kick_back returns 3 (or 20) to in_progress -> takes slot back,
   hand-off is delivered to app, and 3 (or 20) submits cleanly.
4. In-flight typing race & unsubmitted delivery:
   - Unblocking 5 while 10's transition notice is claimed and being typed keeps 10 active and 5 silent.
   - A send_unsubmitted / open notification_proofs row keeps 10 active when 5 unblocks.
5. Un-notified ticket yields: role was NOT told of 10 yet when 5 comes free -> 5 wins first and is handed over,
   while 10's queued notice is dropped as waiting.
6. Normal changes & edge clauses: kick-back from audit, blocker on 10, reassignment of 10, session restart,
   `queue audit` ordering unaffected by author slots, time-window reset on defer/re-route, `ticket_blocked`
   trace exclusion, pull-board self-claim (`via = 'self'`), and `lifecycle` board return from `analysis`.
7. Upgrade & fresh parity: pre-migration board with un-notified 10 and free 5 behind it settles AND delivers 5
   on upgrade; RBAC grants and function-body parity (schema.sql == upgraded) for every touched function.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import psycopg  # noqa: E402
import router_role_board_test as router  # noqa: E402
import schema_function_drift  # noqa: E402
from scripts.ticket_board import read_client  # noqa: E402
from scripts.ticket_board.notify_listener import TicketBoardNotifyListener  # noqa: E402
from scripts.ticket_board.peer_identity import read_process  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

fixture = router.fixture
MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1169_syrd1279_keep_begun_active_ticket.sql"
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def create_ticket(board: router.Board, title: str, **extra) -> str:
    fixture.TEST_WRITE_TOKEN = board.server.write_token
    return fixture.post_json(
        board.base, "/api/tickets/actions/create_ticket",
        {"title": title, "body": "body", "state": "analysis", **extra},
        caller="director", expect=201,
    )["ticket"]["id"]


def deliver_all(board: router.Board, *, max_passes: int = 20) -> list[tuple[str, str]]:
    """Run the real listener until no more due notices remain, returning messages sent in this call."""
    start = len(board.sent)
    with psycopg.connect(board.listener_url, autocommit=True) as conn:
        for _ in range(max_passes):
            board.busy.clear()
            before = len(board.sent)
            board.listener.refresh_workflow(conn)
            board.listener.process_due_notifications(conn)
            if board.busy:
                board.sql(
                    "UPDATE ticket_board.ticket_notification_queue "
                    "SET next_attempt_at = clock_timestamp() "
                    "WHERE dead_lettered_at IS NULL AND last_error LIKE '%busy%';"
                )
            if len(board.sent) == before:
                break
    return board.sent[start:]


def run_one_pass(board: router.Board, *, sender=None, activity_gate=None) -> list[tuple[str, str]]:
    start = len(board.sent)
    orig_sender = board.listener.sender
    orig_gate = board.listener.activity_gate
    if sender is not None:
        board.listener.sender = sender
    if activity_gate is not None:
        board.listener.activity_gate = activity_gate
    try:
        with psycopg.connect(board.listener_url, autocommit=True) as conn:
            board.busy.clear()
            board.listener.refresh_workflow(conn)
            board.listener.process_due_notifications(conn)
    finally:
        board.listener.sender = orig_sender
        board.listener.activity_gate = orig_gate
    return board.sent[start:]


def sent_for(messages: list[tuple[str, str]], role: str, ticket_id: str) -> list[str]:
    target = f"pgu-{role}:0.0"
    return [msg for tgt, msg in messages if tgt == target and ticket_id in msg]


def reserved(board: router.Board, role: str) -> str:
    return board.sql(f"SELECT coalesce(ticket_board.ticket_current_reserved_ticket('{role}'), '');")


def focus_row(board: router.Board, role: str) -> str:
    return board.sql(f"SELECT coalesce((SELECT ticket_id FROM ticket_board.serial_focus WHERE implementer = '{role}'), '');")


def get_board_json(board: router.Board) -> dict:
    with urllib.request.urlopen(board.base + "/api/board") as resp:
        return json.loads(resp.read())


def stall_why(board: router.Board, ticket_id: str) -> str:
    return board.sql(
        f"SELECT coalesce(why_not, '') FROM ticket_board.board_stall_runnable(clock_timestamp()) WHERE ticket_id = '{ticket_id}';",
        board.listener_url,
    )


def role_current(board: router.Board, role: str) -> list[tuple[str, bool]]:
    with psycopg.connect(board.listener_url, autocommit=True) as conn:
        rows = conn.execute("SELECT ticket_id::text, begun FROM ticket_board.role_current_tickets(%s)", (role,)).fetchall()
    return [(r[0].decode() if isinstance(r[0], (bytes, bytearray)) else str(r[0]), bool(r[1])) for r in rows]


def scenario_begun_keeps_slot(board: router.Board) -> None:
    """Acceptance #1: role is told of 10; 5 comes free -> 10 stays active, 5 silent, 10 submits, then 5 handed over."""
    blocker = create_ticket(board, "Blocker for 5")
    t5 = create_ticket(board, "Older ticket 5", blocked_by=[blocker], blocked_reason="waits on blocker")
    t10 = create_ticket(board, "Newer ticket 10")

    check("ok" in board.act(t5, "route", "director", state="in_progress", assignee="main"), "route 5")
    check("ok" in board.act(t10, "route", "director", state="in_progress", assignee="main"), "route 10")
    batch1 = deliver_all(board)
    check(len(sent_for(batch1, "main", t10)) == 1, f"main told of 10 once: {batch1}")
    check(len(sent_for(batch1, "main", t5)) == 0, f"main not told of blocked 5: {batch1}")

    # 5 comes free via blocker closing.
    check("ok" in board.act(blocker, "cancel", "director", reason="done"), "cancel blocker")
    batch2 = deliver_all(board)
    check(reserved(board, "main") == t10, f"10 stays reserved when 5 unblocks: {reserved(board, 'main')}")
    check(focus_row(board, "main") == t10, f"serial_focus stays on 10: {focus_row(board, 'main')}")
    check(len(sent_for(batch2, "main", t5)) == 0, f"no notice for 5 typed: {batch2}")

    # Queue CLI ordering, serial_queue, stall monitor, and role_current_tickets all agree 10 is active.
    q_ids = [t["id"] for t in read_client.queue_payload(get_board_json(board), "main")["main"]]
    check(q_ids[:2] == [t10, t5], f"queue main lists active 10 before waiting 5: {q_ids}")
    check(stall_why(board, t10) == "", f"10 is runnable in stall monitor: {stall_why(board, t10)!r}")
    check(f"waiting behind main's current {t10}" in stall_why(board, t5),
          f"stall monitor says 5 waits behind 10: {stall_why(board, t5)!r}")
    check(role_current(board, "main") == [(t10, True)], f"role_current_tickets sees begun 10: {role_current(board, 'main')}")

    # 10 can be submitted; 5 still cannot while 10 is in audit.
    sub10 = board.act(t10, "submit_to_audit_without_commit", "main", reason="finished")
    check("ok" in sub10, f"10 submits cleanly: {sub10}")
    sub5 = board.act(t5, "submit_to_audit_without_commit", "main", reason="too early")
    check("refused" in sub5, f"5 still refused while 10 in audit: {sub5}")
    check(reserved(board, "main") == t10, f"10 holds slot in audit: {reserved(board, 'main')}")

    # Once 10 finishes, 5 becomes active and is handed over once.
    check("ok" in board.act(t10, "audit_sign_off", "audit", text="Audited."), "approve 10 audit")
    check("ok" in board.act(t10, "mark_done", "director"), "close 10")
    batch3 = deliver_all(board)
    check(reserved(board, "main") == t5, f"5 becomes active after 10 finishes: {reserved(board, 'main')}")
    check(len(sent_for(batch3, "main", t5)) == 1, f"5 handed over once: {batch3}")

    check("ok" in board.act(t5, "cancel", "director", reason="cleanup"), "cleanup 5")
    deliver_all(board)


def scenario_publication_dat_incident(board: router.Board) -> None:
    """Production incident (SYRD-1265/SYRD-1112): earlier ticket moves system -> dat (review) -> done while 10 is begun."""
    t3 = create_ticket(board, "Earlier ticket 3")
    t5 = create_ticket(board, "Blocked older ticket 5", blocked_by=[t3], blocked_reason="waits on 3")
    t10 = create_ticket(board, "Begun newer ticket 10")

    check("ok" in board.act(t3, "route", "director", state="in_progress", assignee="app"), "route 3 to app")
    check("ok" in board.act(t5, "route", "director", state="in_progress", assignee="app"), "route blocked 5 to app")
    deliver_all(board)
    check("ok" in board.act(t3, "submit_to_audit_without_commit", "app", reason="finished"), "submit 3")
    check("ok" in board.act(t3, "audit_sign_off", "audit", text="Audited."), "audit signs off 3")
    check("ok" in board.act(t3, "director_edit", "director", patch={"state": "user_feedback", "assignee": "director"},
                            reason="publish"), "move 3 to system stage")
    check("ok" in board.act(t10, "route", "director", state="in_progress", assignee="app"), "route 10 to app")
    batch1 = deliver_all(board)
    check(len(sent_for(batch1, "app", t10)) == 1, f"app told of 10: {batch1}")
    check(focus_row(board, "app") == t10, f"app focus is 10: {focus_row(board, 'app')}")

    # 3 now enters dat (kind='review'): MUST NOT steal serial_focus from begun 10!
    check("ok" in board.act(t3, "director_edit", "director", patch={"state": "dat", "assignee": "director"},
                            reason="dat"), "move 3 into dat")
    check(reserved(board, "app") == t10, f"dat did not steal slot from begun 10: {reserved(board, 'app')}")
    check(focus_row(board, "app") == t10, f"serial_focus stayed on begun 10: {focus_row(board, 'app')}")

    # 3 closes (done) and unblocks 5: 10 STILL stays active, no notice for 5, 10 submits cleanly.
    res3 = board.act(t3, "director_edit", "director", patch={"state": "done", "assignee": "director"}, reason="done")
    check("ok" in res3, f"close 3: {res3}")
    batch2 = deliver_all(board)
    check(reserved(board, "app") == t10, f"10 stays active after 3 closes and unblocks 5: {reserved(board, 'app')}")
    check(len(sent_for(batch2, "app", t5)) == 0, f"no notice for 5: {batch2}")
    check("ok" in board.act(t10, "submit_to_audit_without_commit", "app", reason="finished"), "10 submits cleanly")

    check("ok" in board.act(t10, "audit_sign_off", "audit", text="Audited."), "approve 10")
    check("ok" in board.act(t10, "mark_done", "director"), "close 10")
    batch3 = deliver_all(board)
    check(reserved(board, "app") == t5, f"5 active after 10 done: {reserved(board, 'app')}")
    check(len(sent_for(batch3, "app", t5)) == 1, f"5 handed over once: {batch3}")

    check("ok" in board.act(t5, "cancel", "director", reason="cleanup"), "cleanup 5")
    deliver_all(board)


def scenario_dat_kick_back(board: router.Board) -> None:
    """DAT kick-back (both lower and higher ticket numbers than begun 10) takes the slot back and delivers."""
    for label, higher_dat in (("dat_return", False), ("dat_return_low", True)):
        if higher_dat:
            t_begun = create_ticket(board, f"{label}: begun lower ticket")
            t_dat = create_ticket(board, f"{label}: higher DAT ticket")
        else:
            t_dat = create_ticket(board, f"{label}: earlier DAT ticket")
            t_begun = create_ticket(board, f"{label}: begun higher ticket")

        check("ok" in board.act(t_dat, "route", "director", state="in_progress", assignee="app"), f"{label}: route dat")
        deliver_all(board)
        check("ok" in board.act(t_dat, "submit_to_audit_without_commit", "app", reason="done"), f"{label}: submit dat")
        check("ok" in board.act(t_dat, "audit_sign_off", "audit", text="Audited."), f"{label}: audit dat")
        check("ok" in board.act(t_dat, "director_edit", "director",
                                patch={"state": "user_feedback", "assignee": "director"}, reason="publish"),
              f"{label}: move dat to system stage")

        check("ok" in board.act(t_begun, "route", "director", state="in_progress", assignee="app"), f"{label}: route begun")
        b1 = deliver_all(board)
        check(len(sent_for(b1, "app", t_begun)) == 1, f"{label}: app told of begun: {b1}")

        # Entering dat still does not steal the slot from begun.
        check("ok" in board.act(t_dat, "director_edit", "director",
                                patch={"state": "dat", "assignee": "director"}, reason="dat"), f"{label}: enter dat")
        check(reserved(board, "app") == t_begun, f"{label}: entering dat keeps begun active: {reserved(board, 'app')}")

        # Kicking back from dat takes the slot back, delivers to app, and lets t_dat submit cleanly.
        kb = board.act(t_dat, "director_dat_kick_back", "director", reason="defect in dat")
        check("ok" in kb, f"{label}: dat kick-back: {kb}")
        check(reserved(board, "app") == t_dat, f"{label}: dat kick-back takes slot: {reserved(board, 'app')}")
        check(focus_row(board, "app") == t_dat, f"{label}: serial_focus moved to returned dat: {focus_row(board, 'app')}")
        b2 = deliver_all(board)
        check(len(sent_for(b2, "app", t_dat)) == 1, f"{label}: returned dat handed over once: {b2}")
        sub = board.act(t_dat, "submit_to_audit_without_commit", "app", reason="fixed")
        check("ok" in sub, f"{label}: returned dat submits cleanly: {sub}")

        check("ok" in board.act(t_dat, "audit_sign_off", "audit", text="Audited."), f"{label}: approve dat")
        check("ok" in board.act(t_dat, "mark_done", "director"), f"{label}: close dat")
        check("ok" in board.act(t_begun, "cancel", "director", reason="cleanup"), f"{label}: cleanup begun")
        deliver_all(board)


def scenario_in_flight_and_unsubmitted(board: router.Board) -> None:
    """In-flight claimed typing race and send_unsubmitted/open proof both count as begun."""
    # 1. In-flight typing race: 5 unblocks while 10's transition notice is claimed and being typed.
    blocker = create_ticket(board, "Typed-race blocker")
    t5 = create_ticket(board, "Typed-race older 5", blocked_by=[blocker], blocked_reason="blocked")
    t10 = create_ticket(board, "Typed-race newer 10")
    check("ok" in board.act(t5, "route", "director", state="in_progress", assignee="main"), "typed_race: route 5")
    check("ok" in board.act(t10, "route", "director", state="in_progress", assignee="main"), "typed_race: route 10")

    unblocked = []
    orig_sender = board.listener.sender

    def racing_sender(target: str, message: str) -> None:
        if target == "pgu-main:0.0" and t10 in message and not unblocked:
            unblocked.append(board.act(blocker, "cancel", "director", reason="unblock mid-typing"))
        orig_sender(target, message)

    board.listener.sender = racing_sender
    try:
        batch = deliver_all(board)
    finally:
        board.listener.sender = orig_sender

    check(len(unblocked) == 1 and "ok" in unblocked[0], f"typed_race: 5 unblocked during typing of 10: {unblocked}")
    check(reserved(board, "main") == t10, f"typed_race: 10 stayed active when 5 unblocked mid-typing: {reserved(board, 'main')}")
    check(len(sent_for(batch, "main", t10)) == 1, f"typed_race: 10 typed once: {batch}")
    check(len(sent_for(batch, "main", t5)) == 0, f"typed_race: 5 not typed: {batch}")
    check("ok" in board.act(t10, "submit_to_audit_without_commit", "main", reason="done"), "typed_race: 10 submits")

    check("ok" in board.act(t10, "audit_sign_off", "audit", text="Audited."), "typed_race: approve 10")
    check("ok" in board.act(t10, "mark_done", "director"), "typed_race: close 10")
    check("ok" in board.act(t5, "cancel", "director", reason="cleanup"), "typed_race: cleanup 5")
    deliver_all(board)

    # 2. send_unsubmitted / open notification_proofs row keeps 10 active when 5 unblocks.
    b2 = create_ticket(board, "Unsubmitted blocker")
    u5 = create_ticket(board, "Unsubmitted older 5", blocked_by=[b2], blocked_reason="blocked")
    u10 = create_ticket(board, "Unsubmitted newer 10")
    check("ok" in board.act(u5, "route", "director", state="in_progress", assignee="main"), "unsub: route 5")
    check("ok" in board.act(u10, "route", "director", state="in_progress", assignee="main"), "unsub: route 10")

    orig_witness = board.listener.submission_witness
    board.listener.submission_witness = lambda _target, _since: False
    try:
        with psycopg.connect(board.listener_url, autocommit=True) as conn:
            board.busy.clear()
            board.listener.refresh_workflow(conn)
            board.listener.process_due_notifications(conn)
    finally:
        board.listener.submission_witness = orig_witness

    unconf_events = board.sql(
        f"SELECT count(*) FROM ticket_board.notification_trace WHERE ticket_id = '{u10}' AND event = 'send_unconfirmed';"
    )
    check(int(unconf_events) >= 1, f"unconf: recorded send_unconfirmed trace: {unconf_events}")
    check("ok" in board.act(b2, "cancel", "director", reason="unblock after unconfirmed"), "unconf: unblock 5")
    check(reserved(board, "main") == u10, f"unconf: u10 stays active after send_unconfirmed: {reserved(board, 'main')}")
    check(focus_row(board, "main") == u10, f"unconf: focus stays on u10: {focus_row(board, 'main')}")

    for tid in (u10, u5):
        board.act(tid, "cancel", "director", reason="cleanup")
    board.sql(f"DELETE FROM ticket_board.notification_proofs WHERE ticket_id IN ('{b2}', '{u10}', '{u5}');")
    board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id IN ('{b2}', '{u10}', '{u5}');")
    deliver_all(board)

    # 3. send_unsubmitted trace (without any 'send' or 'send_unconfirmed') keeps 10 active when 5 unblocks.
    b3 = create_ticket(board, "Unsubmitted trace blocker")
    s5 = create_ticket(board, "Unsubmitted trace older 5", blocked_by=[b3], blocked_reason="blocked")
    s10 = create_ticket(board, "Unsubmitted trace newer 10")
    check("ok" in board.act(s5, "route", "director", state="in_progress", assignee="main"), "unsub_trace: route 5")
    check("ok" in board.act(s10, "route", "director", state="in_progress", assignee="main"), "unsub_trace: route 10")
    board.sql(
        f"INSERT INTO ticket_board.notification_trace (notification_id, ticket_id, target_role, kind, event, detail) "
        f"VALUES (NULL, '{s10}', 'main', 'transition', 'send_unsubmitted', '{{}}'::jsonb);"
    )
    check("ok" in board.act(b3, "cancel", "director", reason="unblock 5"), "unsub_trace: unblock 5")
    check(reserved(board, "main") == s10, f"unsub_trace: s10 stays active: {reserved(board, 'main')}")
    for tid in (s10, s5):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)

    # 4. claimed_then_busy: 5 unblocks while 10's transition notice is claimed, then gate says busy.
    # requeue_notification clears claimed_at and re-settles the slot immediately so 5 becomes active
    # (no serial_focus vs reserved contradiction) and the next free pass types 5, not 10.
    b4 = create_ticket(board, "Claimed-then-busy blocker")
    cb5 = create_ticket(board, "Claimed-then-busy older 5", blocked_by=[b4], blocked_reason="blocked")
    cb10 = create_ticket(board, "Claimed-then-busy newer 10")
    check("ok" in board.act(cb5, "route", "director", state="in_progress", assignee="main"), "ctb: route 5")
    check("ok" in board.act(cb10, "route", "director", state="in_progress", assignee="main"), "ctb: route 10")

    unblocked_cb = []
    orig_gate = board.listener.activity_gate

    def busy_after_claim(target: str) -> bool:
        if target == "pgu-main:0.0" and not unblocked_cb:
            unblocked_cb.append(board.act(b4, "cancel", "director", reason="unblock during claim"))
            return True
        return orig_gate(target)

    board.listener.activity_gate = busy_after_claim
    try:
        with psycopg.connect(board.listener_url, autocommit=True) as conn:
            board.busy.clear()
            board.listener.refresh_workflow(conn)
            board.listener.process_due_notifications(conn)
    finally:
        board.listener.activity_gate = orig_gate

    check(len(unblocked_cb) == 1 and "ok" in unblocked_cb[0], f"ctb: 5 unblocked during claim: {unblocked_cb}")
    check(reserved(board, "main") == cb5, f"ctb: reserved moved to 5 on busy requeue: {reserved(board, 'main')}")
    check(focus_row(board, "main") == cb5, f"ctb: serial_focus agrees with reserved (5): {focus_row(board, 'main')}")
    # Simulate the busy pane becoming idle (backoff expires / reset for idle role) before the next free pass.
    board.sql(
        "UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
        "WHERE target_role = 'main' AND dead_lettered_at IS NULL;"
    )
    cb_msgs = deliver_all(board)
    check(len(sent_for(cb_msgs, "main", cb5)) == 1, f"ctb: next free pass types 5 once: {cb_msgs}")
    check(len(sent_for(cb_msgs, "main", cb10)) == 0, f"ctb: 10 not typed: {cb_msgs}")

    for tid in (cb5, cb10):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)

    # 5. Two-connection concurrency: requeue_notification beside a real defer of the same ticket
    # must never deadlock (requeue_notification never takes the serial slot lock).
    d10 = create_ticket(board, "Concurrent requeue vs defer 10")
    check("ok" in board.act(d10, "route", "director", state="in_progress", assignee="main"), "conc: route d10")
    nid = int(board.sql(
        f"SELECT id FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{d10}' "
        f"AND kind = 'transition' AND target_role = 'main' ORDER BY id DESC LIMIT 1;"
    ))
    board.sql(f"UPDATE ticket_board.ticket_notification_queue SET claimed_at = clock_timestamp() WHERE id = {nid};")

    errors: list[str] = []
    barrier = threading.Barrier(2)

    def requeue_worker() -> None:
        try:
            with psycopg.connect(board.listener_url, autocommit=True) as conn:
                barrier.wait(timeout=5)
                for _ in range(15):
                    conn.execute("SELECT ticket_board.requeue_notification(%s::bigint, '1 second'::interval, 'pane busy')", (nid,))
                    conn.execute("SELECT ticket_board.settle_aborted_sending_focus('main')")
        except Exception as exc:
            errors.append(f"requeue: {exc}")

    def defer_worker() -> None:
        try:
            barrier.wait(timeout=5)
            res = board.act(d10, "defer", "director")
            if "ok" not in res:
                errors.append(f"defer: {res}")
        except Exception as exc:
            errors.append(f"defer_exc: {exc}")

    t_req = threading.Thread(target=requeue_worker)
    t_def = threading.Thread(target=defer_worker)
    t_req.start()
    t_def.start()
    t_req.join(timeout=15)
    t_def.join(timeout=15)
    check(not errors, f"conc: requeue+settle beside defer on 10 had no deadlock/error: {errors}")
    board.act(d10, "cancel", "director", reason="cleanup")
    deliver_all(board)

    # Also test requeue+settle beside a real defer on older ticket 5 (the ticket settle hands over to).
    d5_b = create_ticket(board, "Concurrent 5 blocker")
    d5 = create_ticket(board, "Concurrent older 5", blocked_by=[d5_b], blocked_reason="blocked")
    d10b = create_ticket(board, "Concurrent newer 10b")
    check("ok" in board.act(d5, "route", "director", state="in_progress", assignee="main"), "conc5: route 5")
    check("ok" in board.act(d10b, "route", "director", state="in_progress", assignee="main"), "conc5: route 10b")
    nid2 = int(board.sql(
        f"SELECT id FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{d10b}' "
        f"AND kind = 'transition' AND target_role = 'main' ORDER BY id DESC LIMIT 1;"
    ))
    board.sql(
        f"UPDATE ticket_board.ticket_notification_queue SET claimed_at = clock_timestamp() WHERE id = {nid2}; "
        f"UPDATE ticket_board.ticket_notification_queue SET sending_at = clock_timestamp() WHERE id = {nid2};"
    )
    check("ok" in board.act(d5_b, "cancel", "director", reason="unblock 5"), "conc5: unblock 5")
    errors5: list[str] = []
    barrier5 = threading.Barrier(2)

    def requeue_worker5() -> None:
        try:
            with psycopg.connect(board.listener_url, autocommit=True) as conn:
                barrier5.wait(timeout=5)
                for _ in range(15):
                    conn.execute("SELECT ticket_board.requeue_notification(%s::bigint, '1 second'::interval, 'pane busy')", (nid2,))
                    conn.execute("SELECT ticket_board.settle_aborted_sending_focus('main')")
        except Exception as exc:
            errors5.append(f"requeue5: {exc}")

    def defer_worker5() -> None:
        try:
            barrier5.wait(timeout=5)
            res = board.act(d5, "defer", "director")
            if "ok" not in res:
                errors5.append(f"defer5: {res}")
        except Exception as exc:
            errors5.append(f"defer5_exc: {exc}")

    t_req5 = threading.Thread(target=requeue_worker5)
    t_def5 = threading.Thread(target=defer_worker5)
    t_req5.start()
    t_def5.start()
    t_req5.join(timeout=15)
    t_def5.join(timeout=15)
    check(not errors5, f"conc5: requeue+settle beside defer on 5 had no deadlock/error: {errors5}")
    for tid in (d5, d10b):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)

    # 5. sender_held (exit 75), sender_dead (can't find pane), stale_mark, and before_mark:
    # 5a. sender_held: 5 unblocks while directorctl runs for 10 and exits 75 (draft held).
    sh_b = create_ticket(board, "Sender-held blocker")
    sh5 = create_ticket(board, "Sender-held older 5", blocked_by=[sh_b], blocked_reason="blocked")
    sh10 = create_ticket(board, "Sender-held newer 10")
    check("ok" in board.act(sh5, "route", "director", state="in_progress", assignee="main"), "sh: route 5")
    check("ok" in board.act(sh10, "route", "director", state="in_progress", assignee="main"), "sh: route 10")
    sh_sent: list[tuple[str, str]] = []

    def sender_exit_75(target: str, message: str) -> None:
        if target == "pgu-main:0.0" and sh10 in message:
            check("ok" in board.act(sh_b, "cancel", "director", reason="unblock 5 mid-send"), "sh: unblock 5")
            raise subprocess.CalledProcessError(75, ["directorctl", "send", target, message], output="", stderr="draft held")
        board.sent.append((target, message))

    sh_pass = run_one_pass(board, sender=sender_exit_75)
    check(reserved(board, "main") == sh5, f"sh: 5 is active after exit 75: {reserved(board, 'main')}")
    check(focus_row(board, "main") == sh5, f"sh: serial_focus moved to 5: {focus_row(board, 'main')}")
    check(
        board.sql(f"SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{sh10}' AND sending_at IS NOT NULL;") == "0",
        "sh: sending_at cleared on requeue",
    )
    sh_after = sh_pass + deliver_all(board)
    check(len(sent_for(sh_after, "main", sh5)) == 1, f"sh: 5 handed over: {sh_after}")
    check(len(sent_for(sh_after, "main", sh10)) == 0, f"sh: 10 not handed over behind 5: {sh_after}")
    check("ok" in board.act(sh5, "submit_to_audit_without_commit", "main", reason="done"), "sh: 5 submits cleanly")
    check("ok" in board.act(sh5, "audit_sign_off", "audit", text="Audited."), "sh: audit 5")
    check("ok" in board.act(sh5, "mark_done", "director"), "sh: close 5")
    check("ok" in board.act(sh10, "cancel", "director", reason="cleanup"), "sh: cleanup 10")
    deliver_all(board)

    # 5b. sender_dead: 5 unblocks while directorctl runs for 10 and fails with can't find pane (dead-letter).
    sd_b = create_ticket(board, "Sender-dead blocker")
    sd5 = create_ticket(board, "Sender-dead older 5", blocked_by=[sd_b], blocked_reason="blocked")
    sd10 = create_ticket(board, "Sender-dead newer 10")
    check("ok" in board.act(sd5, "route", "director", state="in_progress", assignee="main"), "sd: route 5")
    check("ok" in board.act(sd10, "route", "director", state="in_progress", assignee="main"), "sd: route 10")

    def sender_dead_pane(target: str, message: str) -> None:
        if target == "pgu-main:0.0" and sd10 in message:
            check("ok" in board.act(sd_b, "cancel", "director", reason="unblock 5 mid-dead"), "sd: unblock 5")
            raise subprocess.CalledProcessError(1, ["directorctl", "send", target, message], output="", stderr="can't find pane: pgu-main:0.0\n")
        board.sent.append((target, message))

    sd_pass = run_one_pass(board, sender=sender_dead_pane)
    check(reserved(board, "main") == sd5, f"sd: 5 is active after dead-letter: {reserved(board, 'main')}")
    check(focus_row(board, "main") == sd5, f"sd: serial_focus moved to 5: {focus_row(board, 'main')}")
    check(
        board.sql(f"SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{sd10}' AND sending_at IS NOT NULL;") == "0",
        "sd: sending_at cleared on dead-letter",
    )
    sd_after = sd_pass + deliver_all(board)
    check(len(sent_for(sd_after, "main", sd5)) == 1, f"sd: 5 handed over once pane returns: {sd_after}")
    check(len(sent_for(sd_after, "main", sd10)) == 0, f"sd: 10 not handed over behind 5: {sd_after}")
    check("ok" in board.act(sd5, "submit_to_audit_without_commit", "main", reason="done"), "sd: 5 submits cleanly")
    check("ok" in board.act(sd5, "audit_sign_off", "audit", text="Audited."), "sd: audit 5")
    check("ok" in board.act(sd5, "mark_done", "director"), "sd: close 5")
    check("ok" in board.act(sd10, "cancel", "director", reason="cleanup"), "sd: cleanup 10")
    deliver_all(board)

    # 5c. stale_mark: exit 75 clears sending_at so a subsequent busy claim does NOT keep 10 active when 5 unblocks.
    sm_b = create_ticket(board, "Stale-mark blocker")
    sm5 = create_ticket(board, "Stale-mark older 5", blocked_by=[sm_b], blocked_reason="blocked")
    sm10 = create_ticket(board, "Stale-mark newer 10")
    check("ok" in board.act(sm5, "route", "director", state="in_progress", assignee="main"), "sm: route 5")
    check("ok" in board.act(sm10, "route", "director", state="in_progress", assignee="main"), "sm: route 10")

    def sender_exit_75_once(target: str, message: str) -> None:
        if target == "pgu-main:0.0" and sm10 in message:
            raise subprocess.CalledProcessError(75, ["directorctl", "send", target, message], output="", stderr="draft held")
        board.sent.append((target, message))

    run_one_pass(board, sender=sender_exit_75_once)
    check(
        board.sql(f"SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{sm10}' AND sending_at IS NOT NULL;") == "0",
        "sm: sending_at cleared after exit 75",
    )
    board.sql(f"UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() WHERE ticket_id = '{sm10}';")

    unblocked_sm = []

    def busy_after_stale_claim(target: str) -> bool:
        if target == "pgu-main:0.0" and not unblocked_sm:
            unblocked_sm.append(board.act(sm_b, "cancel", "director", reason="unblock 5 on second claim"))
            return True
        return False

    sm_pass = run_one_pass(board, activity_gate=busy_after_stale_claim)
    check(len(unblocked_sm) == 1 and "ok" in unblocked_sm[0], f"sm: 5 unblocked on second claim: {unblocked_sm}")
    check(reserved(board, "main") == sm5, f"sm: 5 takes slot on second busy claim: {reserved(board, 'main')}")
    check(focus_row(board, "main") == sm5, f"sm: serial_focus on 5: {focus_row(board, 'main')}")
    board.sql(
        "UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
        "WHERE target_role = 'main' AND dead_lettered_at IS NULL;"
    )
    sm_after = sm_pass + deliver_all(board)
    check(len(sent_for(sm_after, "main", sm5)) == 1, f"sm: 5 handed over: {sm_after}")
    check(len(sent_for(sm_after, "main", sm10)) == 0, f"sm: 10 stays waiting: {sm_after}")
    for tid in (sm5, sm10):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)

    # 5d. before_mark: 5 unblocking right after held_recheck (before sender runs) cannot steal 10 because
    # mark_notification_sending already committed before held_recheck.
    bm_b = create_ticket(board, "Before-mark blocker")
    bm5 = create_ticket(board, "Before-mark older 5", blocked_by=[bm_b], blocked_reason="blocked")
    bm10 = create_ticket(board, "Before-mark newer 10")
    check("ok" in board.act(bm5, "route", "director", state="in_progress", assignee="main"), "bm: route 5")
    check("ok" in board.act(bm10, "route", "director", state="in_progress", assignee="main"), "bm: route 10")
    orig_delivered_text = board.listener.eligibility.delivered_text
    unblocked_bm = False

    def unblock_after_held_recheck(kind, payload, message, **kwargs):
        nonlocal unblocked_bm
        if not unblocked_bm and kind == "transition" and bm10 in message:
            unblocked_bm = True
            check("ok" in board.act(bm_b, "cancel", "director", reason="unblock 5 after held_recheck"), "bm: unblock 5")
        return orig_delivered_text(kind, payload, message, **kwargs)

    board.listener.eligibility.delivered_text = unblock_after_held_recheck  # type: ignore[method-assign]
    try:
        bm_sent = run_one_pass(board)
    finally:
        board.listener.eligibility.delivered_text = orig_delivered_text  # type: ignore[method-assign]
    check(unblocked_bm, "bm: unblock ran after held_recheck")
    check(reserved(board, "main") == bm10, f"bm: 10 stayed active when 5 unblocked after held_recheck: {reserved(board, 'main')}")
    check(focus_row(board, "main") == bm10, f"bm: serial_focus stayed on 10: {focus_row(board, 'main')}")
    check(len(sent_for(bm_sent, "main", bm10)) == 1, f"bm: main told of 10: {bm_sent}")
    check(len(sent_for(bm_sent, "main", bm5)) == 0, f"bm: main NOT told of 5: {bm_sent}")
    check("ok" in board.act(bm10, "submit_to_audit_without_commit", "main", reason="done"), "bm: 10 submits cleanly")
    check("ok" in board.act(bm10, "audit_sign_off", "audit", text="Audited."), "bm: audit 10")
    check("ok" in board.act(bm10, "mark_done", "director"), "bm: close 10")
    check("ok" in board.act(bm5, "cancel", "director", reason="cleanup"), "bm: cleanup 5")
    deliver_all(board)


def scenario_return_reassigned(board: router.Board) -> None:
    """A reviewed ticket (in dat or audit) built by app and moved to main must NOT steal main's begun ticket."""
    for label, review_stage in (("return_reassigned", "dat"), ("return_reassigned_audit", "audit")):
        t3 = create_ticket(board, f"{label}: app-built ticket 3")
        t10 = create_ticket(board, f"{label}: main-begun ticket 10")

        check("ok" in board.act(t3, "route", "director", state="in_progress", assignee="app"), f"{label}: route 3 to app")
        deliver_all(board)
        check("ok" in board.act(t3, "submit_to_audit_without_commit", "app", reason="done"), f"{label}: submit 3")
        if review_stage == "dat":
            check("ok" in board.act(t3, "audit_sign_off", "audit", text="Audited."), f"{label}: audit 3")
            check("ok" in board.act(t3, "director_edit", "director",
                                    patch={"state": "dat", "assignee": "director"}, reason="dat"), f"{label}: move 3 to dat")

        check("ok" in board.act(t10, "route", "director", state="in_progress", assignee="main"), f"{label}: route 10 to main")
        b1 = deliver_all(board)
        check(len(sent_for(b1, "main", t10)) == 1, f"{label}: main told of 10: {b1}")

        # Director moves app's reviewed ticket 3 to in_progress with assignee main.
        check("ok" in board.act(t3, "director_edit", "director",
                                patch={"state": "in_progress", "assignee": "main"}, reason="reassign from review"),
              f"{label}: reassign 3 from {review_stage} to main")
        b2 = deliver_all(board)
        check(reserved(board, "main") == t10, f"{label}: main keeps begun 10: {reserved(board, 'main')}")
        check(focus_row(board, "main") == t10, f"{label}: main serial_focus stays on 10: {focus_row(board, 'main')}")
        check(len(sent_for(b2, "main", t3)) == 0, f"{label}: main not told of 3: {b2}")
        check("ok" in board.act(t10, "submit_to_audit_without_commit", "main", reason="done"), f"{label}: 10 submits cleanly")

        check("ok" in board.act(t10, "audit_sign_off", "audit", text="Audited."), f"{label}: approve 10")
        check("ok" in board.act(t10, "mark_done", "director"), f"{label}: close 10")
        check("ok" in board.act(t3, "cancel", "director", reason="cleanup"), f"{label}: cleanup 3")
        deliver_all(board)


def scenario_user_review_and_held_return(board: router.Board) -> None:
    """Returning from a user_review_releases stage or a manually_controlled ticket must NOT disturb begun work."""
    # 1. user_review_releases guard: ticket released in user_review and returned queues behind begun 10.
    t_ur = create_ticket(board, "User-review released ticket", needs_user_signoff=True)
    t_begun = create_ticket(board, "Begun ticket during user_review")
    check("ok" in board.act(t_ur, "route", "director", state="in_progress", assignee="app"), "ur: route t_ur")
    deliver_all(board)
    check("ok" in board.act(t_ur, "submit_to_audit_without_commit", "app", reason="done"), "ur: submit t_ur")
    check("ok" in board.act(t_ur, "audit_sign_off", "audit", text="Audited."), "ur: audit t_ur")
    check("ok" in board.act(t_ur, "set_uat_instructions", "director",
                            do_this="Verify.", you_should_see="Expected."), "ur: set uat")
    check("ok" in board.act(t_ur, "director_dat_sign_off", "director"), "ur: enter user_review")

    check("ok" in board.act(t_begun, "route", "director", state="in_progress", assignee="app"), "ur: route t_begun")
    b1 = deliver_all(board)
    check(len(sent_for(b1, "app", t_begun)) == 1, f"ur: app told of t_begun: {b1}")

    check("ok" in board.act(t_ur, "director_edit", "director",
                            patch={"state": "in_progress", "assignee": "app"}, reason="user requested change"), "ur: return t_ur")
    b2 = deliver_all(board)
    check(reserved(board, "app") == t_begun, f"ur: begun ticket keeps slot over user_review return: {reserved(board, 'app')}")
    check(focus_row(board, "app") == t_begun, f"ur: serial_focus stays on begun: {focus_row(board, 'app')}")
    check(len(sent_for(b2, "app", t_ur)) == 0, f"ur: returned t_ur silent: {b2}")

    # 2. manually_controlled guard: a held ticket returning from dat must NOT move serial_focus or re-notify app.
    t_held = create_ticket(board, "Held DAT ticket")
    check("ok" in board.act(t_held, "route", "director", state="in_progress", assignee="app"), "held: route")
    check("ok" in board.act(t_held, "director_edit", "director",
                            patch={"state": "dat", "assignee": "director"}, reason="move to dat"), "held: to dat")
    # Ensure last_implementer_assignee is app so only NEW.manually_controlled blocks the trigger.
    board.sql(f"UPDATE ticket_board.ticket_notification_state SET last_implementer_assignee = 'app' WHERE ticket_id = '{t_held}';")
    check("ok" in board.act(t_held, "director_edit", "director",
                            patch={"manually_controlled": True}, reason="hold"), "held: set manually_controlled")
    check("ok" in board.act(t_held, "director_edit", "director",
                            patch={"state": "in_progress", "assignee": "app"}, reason="held return"), "held: return to in_progress")
    b3 = deliver_all(board)
    check(reserved(board, "app") == t_begun, f"held: begun ticket stays reserved: {reserved(board, 'app')}")
    check(focus_row(board, "app") == t_begun, f"held: serial_focus stays on begun: {focus_row(board, 'app')}")
    check(len(sent_for(b3, "app", t_begun)) == 0, f"held: no duplicate hand-off of begun: {b3}")

    for tid in (t_ur, t_begun, t_held):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)


def scenario_unnotified_yields(board: router.Board) -> None:
    """Acceptance #2: role NOT told of 10 yet -> 5 comes free -> 5 wins first (both blocker close & set_blockers)."""
    blocker = create_ticket(board, "Blocker for unnotified 5")
    t5 = create_ticket(board, "Unnotified older 5", blocked_by=[blocker], blocked_reason="blocked")
    t10 = create_ticket(board, "Unnotified newer 10")

    check("ok" in board.act(t5, "route", "director", state="in_progress", assignee="ops"), "route blocked 5")
    check("ok" in board.act(t10, "route", "director", state="in_progress", assignee="ops"), "route 10 (no deliver)")
    check("ok" in board.act(blocker, "cancel", "director", reason="unblock"), "cancel blocker")
    check(reserved(board, "ops") == t5, f"5 wins over un-notified 10: {reserved(board, 'ops')}")
    check(focus_row(board, "ops") == t5, f"focus moved to 5: {focus_row(board, 'ops')}")

    batch = deliver_all(board)
    check(len(sent_for(batch, "ops", t5)) == 1, f"ops handed 5 first: {batch}")
    check(len(sent_for(batch, "ops", t10)) == 0, f"ops not handed 10: {batch}")

    check("ok" in board.act(t5, "cancel", "director", reason="cleanup"), "cleanup 5")
    check("ok" in board.act(t10, "cancel", "director", reason="cleanup"), "cleanup 10")
    deliver_all(board)

    b2 = create_ticket(board, "Blocker 2")
    u5 = create_ticket(board, "Unnotified set_blockers 5", blocked_by=[b2], blocked_reason="blocked")
    u10 = create_ticket(board, "Unnotified set_blockers 10")
    check("ok" in board.act(u5, "route", "director", state="in_progress", assignee="ops"), "route u5")
    check("ok" in board.act(u10, "route", "director", state="in_progress", assignee="ops"), "route u10")
    check("ok" in board.act(u5, "set_blockers", "director", blocked_by=[], blocked_reason=""), "clear u5 blocker")
    check(reserved(board, "ops") == u5, f"u5 wins via set_blockers over un-notified u10: {reserved(board, 'ops')}")
    batch2 = deliver_all(board)
    check(len(sent_for(batch2, "ops", u5)) >= 1 and len(sent_for(batch2, "ops", u10)) == 0,
          f"u5 handed over and u10 silent: {batch2}")

    for tid in (b2, u5, u10):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)


def scenario_normal_changes_and_restart(board: router.Board) -> None:
    """Acceptance #3: kick-back, blocker on 10, reassignment of 10, and session restart in between."""
    b_kick = create_ticket(board, "Kick blocker")
    k5 = create_ticket(board, "Waiting 5 behind kickback", blocked_by=[b_kick], blocked_reason="blocked")
    k10 = create_ticket(board, "Kickback 10")
    check("ok" in board.act(k5, "route", "director", state="in_progress", assignee="main"), "route k5")
    check("ok" in board.act(k10, "route", "director", state="in_progress", assignee="main"), "route k10")
    deliver_all(board)
    check("ok" in board.act(k10, "submit_to_audit_without_commit", "main", reason="finished"), "submit k10")
    check("ok" in board.act(b_kick, "cancel", "director", reason="unblock k5"), "unblock k5 while k10 in audit")
    deliver_all(board)
    check(reserved(board, "main") == k10, f"k10 holds slot in audit over unblocked k5: {reserved(board, 'main')}")
    check("ok" in board.act(k10, "audit_kick_back", "audit", text="needs fix"), "audit kicks k10 back")
    check(reserved(board, "main") == k10, f"k10 keeps slot on kick-back before delivery: {reserved(board, 'main')}")
    kick_msgs = deliver_all(board)
    check(len(sent_for(kick_msgs, "main", k10)) == 1 and len(sent_for(kick_msgs, "main", k5)) == 0,
          f"kick-back delivered for k10, k5 silent: {kick_msgs}")

    b10 = create_ticket(board, "Blocker for k10")
    check("ok" in board.act(k10, "set_blockers", "director", blocked_by=[b10], blocked_reason="blocked"), "block k10")
    block_msgs = deliver_all(board)
    check(reserved(board, "main") == k5, f"blocking k10 activates k5: {reserved(board, 'main')}")
    check(len(sent_for(block_msgs, "main", k5)) == 1, f"k5 handed over: {block_msgs}")
    check("ok" in board.act(k10, "set_blockers", "director", blocked_by=[], blocked_reason=""), "unblock k10")
    unblock_msgs = deliver_all(board)
    check(reserved(board, "main") == k5, f"unblocking k10 keeps begun k5 active: {reserved(board, 'main')}")
    check(len(sent_for(unblock_msgs, "main", k10)) == 0, f"k10 silent while k5 active: {unblock_msgs}")

    check("ok" in board.act(k5, "reassign", "director", assignee="ops", reason="move"), "reassign k5 to ops")
    reassign_msgs = deliver_all(board)
    check(reserved(board, "main") == k10, f"reassigning k5 activates k10 for main: {reserved(board, 'main')}")
    check(len(sent_for(reassign_msgs, "main", k10)) == 1, f"k10 handed over to main: {reassign_msgs}")

    for tid in (b10, k5, k10):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)

    b_rst = create_ticket(board, "Restart blocker")
    r5 = create_ticket(board, "Restart older 5", blocked_by=[b_rst], blocked_reason="blocked")
    r10 = create_ticket(board, "Restart begun 10")
    check("ok" in board.act(r5, "route", "director", state="in_progress", assignee="main"), "route r5")
    check("ok" in board.act(r10, "route", "director", state="in_progress", assignee="main"), "route r10")
    r_msgs = deliver_all(board)
    check(len(sent_for(r_msgs, "main", r10)) == 1, f"r10 handed over before restart: {r_msgs}")
    check(focus_row(board, "main") == r10, f"r10 active before restart: {focus_row(board, 'main')}")

    board.sql("UPDATE ticket_board.role_runtime_assignments SET session_dir = '/s/main-restarted' WHERE role = 'main';")
    board.sql("DELETE FROM ticket_board.ticket_role_contexts WHERE role = 'main';")
    board.listener = TicketBoardNotifyListener(
        conninfo=board.listener_url,
        sender=lambda target, msg: (board.sent.append((target, msg)), board.busy.add(target)),
        activity_gate=lambda target: target in board.busy,
        target_exists=lambda _target: True,
        submission_witness=lambda target, _since: any(t == target for t, _m in board.sent),
        poll_seconds=0, project="pgu",
    )

    check("ok" in board.act(b_rst, "cancel", "director", reason="unblock after restart"), "unblock r5 after restart")
    restart_msgs = deliver_all(board)
    check(reserved(board, "main") == r10, f"begun r10 keeps slot after session restart: {reserved(board, 'main')}")
    check(len(sent_for(restart_msgs, "main", r5)) == 0, f"r5 silent after restart: {restart_msgs}")
    check("ok" in board.act(r10, "submit_to_audit_without_commit", "main", reason="finished"), "r10 submits after restart")
    check("ok" in board.act(r10, "audit_sign_off", "audit", text="Audited."), "approve r10")
    check("ok" in board.act(r10, "mark_done", "director"), "close r10")
    check("ok" in board.act(r5, "cancel", "director", reason="cleanup"), "cleanup r5")
    deliver_all(board)


def scenario_audit_queue_order(board: router.Board) -> None:
    """queue audit stays ordered by ticket_number regardless of whether a ticket's author slot was released."""
    t_low = create_ticket(board, "Audit lower ticket")
    t_high = create_ticket(board, "Audit higher ticket")
    b_rel = create_ticket(board, "Audit release blocker")

    check("ok" in board.act(t_low, "route", "director", state="in_progress", assignee="main"), "audit_q: route low")
    deliver_all(board)
    check("ok" in board.act(t_low, "submit_to_audit_without_commit", "main", reason="done"), "audit_q: submit low")
    # Block t_low in audit so its author slot is released (serial_queue absent on t_low).
    check("ok" in board.act(t_low, "set_blockers", "director", blocked_by=[b_rel], blocked_reason="released"), "audit_q: block low")
    check("ok" in board.act(t_low, "set_blockers", "director", blocked_by=[], blocked_reason=""), "audit_q: unblock low")

    # Now main submits higher-numbered t_high, which holds main's active slot (serial_queue.active = true).
    check("ok" in board.act(t_high, "route", "director", state="in_progress", assignee="main"), "audit_q: route high")
    deliver_all(board)
    check("ok" in board.act(t_high, "submit_to_audit_without_commit", "main", reason="done"), "audit_q: submit high")

    board_json = get_board_json(board)
    audit_tickets = read_client.queue_payload(board_json, "audit")["audit"]
    audit_ids = [t["id"] for t in audit_tickets]
    check(audit_ids.index(t_low) < audit_ids.index(t_high),
          f"queue audit orders lower ticket before higher ticket: {audit_ids}")
    generic_ids = [t["id"] for t in read_client.sort_queue_tickets(audit_tickets, workflow=board_json.get("workflow"))]
    check(generic_ids.index(t_low) < generic_ids.index(t_high),
          f"sort_queue_tickets on audit tickets keeps ticket_number order: {generic_ids}")

    for tid in (t_low, t_high):
        board.act(tid, "audit_sign_off", "audit", text="Audited.")
        board.act(tid, "mark_done", "director")
    board.act(b_rel, "cancel", "director", reason="cleanup")
    deliver_all(board)


def scenario_time_window_and_blocked_trace(board: router.Board) -> None:
    """Defer/re-route resets the begun window, and a ticket_blocked notice never marks a ticket begun."""
    # 1. Time window: 10 begun, deferred to backlog, re-routed to main (not yet delivered) -> unblocked 5 wins.
    b1 = create_ticket(board, "Window blocker")
    t5 = create_ticket(board, "Window older 5", blocked_by=[b1], blocked_reason="blocked")
    t10 = create_ticket(board, "Window newer 10")
    check("ok" in board.act(t5, "route", "director", state="in_progress", assignee="main"), "win: route 5")
    check("ok" in board.act(t10, "route", "director", state="in_progress", assignee="main"), "win: route 10")
    deliver_all(board)
    check(reserved(board, "main") == t10, "win: 10 begun")

    # Defer 10 back to analysis and re-route to main without delivering yet.
    check("ok" in board.act(t10, "director_edit", "director", patch={"state": "analysis", "assignee": "director"},
                            reason="defer"), "win: defer 10")
    check("ok" in board.act(t10, "route", "director", state="in_progress", assignee="main"), "win: re-route 10")
    check("ok" in board.act(b1, "cancel", "director", reason="unblock 5"), "win: unblock 5 before re-routed 10 delivered")
    check(reserved(board, "main") == t5, f"win: 5 beats un-delivered re-routed 10: {reserved(board, 'main')}")
    for tid in (t5, t10):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)

    # 2. ticket_blocked exclusion: a trace whose detail has ticket_blocked=true does not count as begun.
    b2 = create_ticket(board, "Blocked-trace blocker")
    c5 = create_ticket(board, "Blocked-trace older 5", blocked_by=[b2], blocked_reason="blocked")
    c10 = create_ticket(board, "Blocked-trace newer 10")
    check("ok" in board.act(c5, "route", "director", state="in_progress", assignee="main"), "btrace: route 5")
    check("ok" in board.act(c10, "route", "director", state="in_progress", assignee="main"), "btrace: route 10")
    board.sql(
        f"INSERT INTO ticket_board.notification_trace (notification_id, ticket_id, target_role, kind, event, detail) "
        f"VALUES (NULL, '{c10}', 'main', 'transition', 'send', '{{\"ticket_blocked\": true}}'::jsonb);"
    )
    check("ok" in board.act(b2, "cancel", "director", reason="unblock 5"), "btrace: unblock 5")
    check(reserved(board, "main") == c5, f"btrace: ticket_blocked trace does not count as begun: {reserved(board, 'main')}")
    for tid in (c5, c10):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)

    # 3. Stale sending_at earlier than entered_current_state_at does NOT count as begun.
    b3 = create_ticket(board, "Stale-send blocker")
    q5 = create_ticket(board, "Stale-send older 5", blocked_by=[b3], blocked_reason="blocked")
    q10 = create_ticket(board, "Stale-send newer 10")
    check("ok" in board.act(q5, "route", "director", state="in_progress", assignee="main"), "ssend: route 5")
    check("ok" in board.act(q10, "route", "director", state="in_progress", assignee="main"), "ssend: route 10")
    board.sql(
        f"UPDATE ticket_board.ticket_notification_queue q "
        f"SET sending_at = ns.entered_current_state_at - interval '1 minute' "
        f"FROM ticket_board.ticket_notification_state ns "
        f"WHERE q.ticket_id = '{q10}' AND ns.ticket_id = q.ticket_id AND q.kind = 'transition' AND q.target_role = 'main';"
    )
    check("ok" in board.act(b3, "cancel", "director", reason="unblock 5"), "ssend: unblock 5")
    check(reserved(board, "main") == q5, f"ssend: stale sending_at does not count as begun: {reserved(board, 'main')}")
    for tid in (q5, q10):
        board.act(tid, "cancel", "director", reason="cleanup")
    deliver_all(board)


def scenario_pull_self_claim(cluster) -> None:
    """On a pull board, a self-claimed ticket (pull_claims.via = 'self') counts as begun and keeps its slot."""
    from pull_scheduling_policy_test import pull_document

    doc = pull_document()
    doc["project"] = "pgu"
    for role in doc["roles"]:
        if isinstance(role.get("target"), str):
            role["target"] = role["target"].replace("cerulean-", "pgu-")
    board = router.Board(cluster, "pull1279", doc)
    try:
        blocker = create_ticket(board, "Pull blocker")
        p5 = create_ticket(board, "Pull older 5")
        p10 = create_ticket(board, "Pull newer 10")
        check("ok" in board.act(p5, "admit", "director"), "pull: admit 5")
        check("ok" in board.as_role_sql("main", "SELECT ticket_board.claim_ready_ticket('main')"), "pull: claim 5")
        check("ok" in board.act(p5, "set_blockers", "director", blocked_by=[blocker], blocked_reason="blocked"), "pull: block 5")
        check("ok" in board.act(p10, "admit", "director"), "pull: admit 10 to ready")

        # main self-claims 10 without any listener delivery.
        claim = board.as_role_sql("main", "SELECT ticket_board.claim_ready_ticket('main')")
        check("ok" in claim, f"pull: main self-claims 10: {claim}")
        check(board.where(p10) == ["in_progress", "main"], f"pull: 10 claimed by main: {board.where(p10)}")
        via = board.sql(f"SELECT via FROM ticket_board.pull_claims WHERE ticket_id = '{p10}' ORDER BY claimed_at DESC LIMIT 1;")
        check(via == "self", f"pull: pull_claims.via is self: {via!r}")

        # Now older 5 unblocks: self-claimed 10 MUST stay active without any notification_trace row!
        check("ok" in board.act(blocker, "cancel", "director", reason="unblock 5"), "pull: unblock 5")
        check(reserved(board, "main") == p10, f"pull: self-claimed 10 stays active when 5 unblocks: {reserved(board, 'main')}")
        check(focus_row(board, "main") == p10, f"pull: focus stays on 10: {focus_row(board, 'main')}")

        # Clean up p5/p10, then test pull_return (pull_releases guard in note_review_return_serial_focus):
        # 3 is approved in audit (pull_releases frees main), main claims 10, then 3 returns directly
        # from review to in_progress -> pull_releases guard keeps 10 active!
        check("ok" in board.act(p5, "cancel", "director", reason="cleanup"), "pull: cleanup 5")
        check("ok" in board.act(p10, "cancel", "director", reason="cleanup"), "pull: cleanup 10")
        pr3 = create_ticket(board, "Pull released ticket 3")
        pr10 = create_ticket(board, "Pull claimed ticket 10")
        check("ok" in board.act(pr3, "admit", "director"), "pull_ret: admit 3")
        check("ok" in board.as_role_sql("main", "SELECT ticket_board.claim_ready_ticket('main')"), "pull_ret: claim 3")
        check("ok" in board.act(pr3, "submit_to_audit_without_commit", "main", reason="done"), "pull_ret: submit 3")
        check("ok" in board.act(pr3, "audit_sign_off", "audit", text="Audited."), "pull_ret: audit 3 (pull_releases)")
        check(
            board.sql(f"SELECT count(*) FROM ticket_board.pull_releases WHERE ticket_id = '{pr3}';") == "1",
            "pull_ret: pull_releases row exists for 3",
        )
        check("ok" in board.act(pr10, "admit", "director"), "pull_ret: admit 10")
        check("ok" in board.as_role_sql("main", "SELECT ticket_board.claim_ready_ticket('main')"), "pull_ret: claim 10")
        check(board.where(pr10) == ["in_progress", "main"], f"pull_ret: 10 claimed by main: {board.where(pr10)}")
        board.sql(
            f"SET ticket_board.caller_role = 'director'; "
            f"SELECT set_config('ticket_board.force_move', 'on', false); "
            f"UPDATE ticket_board.tickets SET state = 'in_progress', assignee = 'main' WHERE id = '{pr3}';"
        )
        check(board.where(pr3) == ["in_progress", "main"], f"pull_ret: 3 returned directly to in_progress: {board.where(pr3)}")
        check(reserved(board, "main") == pr10, f"pull_ret: 10 stays active over pull-released 3: {reserved(board, 'main')}")
        check(focus_row(board, "main") == pr10, f"pull_ret: serial_focus stays on 10: {focus_row(board, 'main')}")
        check("ok" in board.act(pr10, "submit_to_audit_without_commit", "main", reason="done"), "pull_ret: 10 submits cleanly")
    finally:
        board.server.shutdown()
        for sleeper in board.sleepers:
            sleeper.terminate()


def scenario_lifecycle_return(cluster) -> None:
    """Under reservation='lifecycle', a ticket returning from analysis keeps its slot via f.activated_at < entered."""
    doc = copy.deepcopy(router.example(router=False))
    doc["reservation"] = "lifecycle"
    board = router.Board(cluster, "life1279", doc)
    try:
        blocker = create_ticket(board, "Lifecycle blocker")
        l5 = create_ticket(board, "Lifecycle older 5", blocked_by=[blocker], blocked_reason="blocked")
        l10 = create_ticket(board, "Lifecycle newer 10")
        check("ok" in board.act(l5, "route", "director", state="in_progress", assignee="main"), "life: route blocked 5")
        check("ok" in board.act(l10, "route", "director", state="in_progress", assignee="main"), "life: route 10")
        deliver_all(board)

        # Move 10 to analysis (non-review system stage): under lifecycle, 10 keeps holding main's slot.
        check("ok" in board.act(l10, "director_edit", "director", patch={"state": "analysis", "assignee": "director"},
                                reason="reopen"), "life: move 10 to analysis")
        check("ok" in board.act(blocker, "cancel", "director", reason="unblock 5"), "life: unblock 5 while 10 in analysis")
        check(reserved(board, "main") == l10, f"life: 10 holds slot in analysis: {reserved(board, 'main')}")
        check(focus_row(board, "main") == l10, f"life: focus stays on 10 in analysis: {focus_row(board, 'main')}")

        # Return 10 from analysis -> in_progress (previous_state is 'analysis', NOT a review stage!).
        # Before delivery, focus_returned (f.activated_at < ns.entered_current_state_at) keeps 10 ahead of unbegun 5.
        check("ok" in board.act(l10, "route", "director", state="in_progress", assignee="main"), "life: return 10")
        check(reserved(board, "main") == l10, f"life: returning 10 keeps slot over unbegun 5: {reserved(board, 'main')}")
    finally:
        board.server.shutdown()
        for sleeper in board.sleepers:
            sleeper.terminate()


def scenario_upgrade_settle_delivers(cluster, before: Path, doc: dict) -> None:
    """Upgrading a board where un-notified 10 held serial_focus over free 5 settles AND hands over 5."""
    dbname = "upg_never1279"
    admin = router.build_board(cluster, dbname, before=before)
    service = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, fixture.SERVICE_ROLE)
    app = fixture.TicketBoardApp(cluster.root / f"{dbname}-frames", cluster.root / f"{dbname}-assets",
                                 project="pgu", ticket_prefix="PGU", database_url=service)
    server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    sleepers = []
    try:
        app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")
        for role in doc["roles"]:
            if role.get("active") and role.get("runtime") and role.get("target"):
                sleeper = router.fixture_processes.standin(["sleep", "3600"])
                sleepers.append(sleeper)
                fixture.psql(admin, "INSERT INTO ticket_board.role_runtime_assignments "
                             "(role, runtime, actual_target, worktree, session_dir, process_pid, process_start_time, process_uid) "
                             f"VALUES ('{role['name']}', '{role['runtime']}', '{role['target']}', '/w/{role['name']}', "
                             f"'/s/{role['name']}', {sleeper.pid}, {read_process(sleeper.pid).start_time}, {os.getuid()});")

        fixture.TEST_WRITE_TOKEN = server.write_token
        blocker = fixture.post_json(base, "/api/tickets/actions/create_ticket",
                                    {"title": "Upgrade blocker", "body": "b", "state": "analysis"}, caller="director", expect=201)["ticket"]["id"]
        t5 = fixture.post_json(base, "/api/tickets/actions/create_ticket",
                               {"title": "Upgrade older 5", "body": "b", "state": "analysis",
                                "blocked_by": [blocker], "blocked_reason": "blocked"}, caller="director", expect=201)["ticket"]["id"]
        t10 = fixture.post_json(base, "/api/tickets/actions/create_ticket",
                                {"title": "Upgrade newer 10", "body": "b", "state": "analysis"}, caller="director", expect=201)["ticket"]["id"]
        fixture.post_json(base, f"/api/tickets/{t5}/actions/route", {"state": "in_progress", "assignee": "main"}, caller="director")
        fixture.post_json(base, f"/api/tickets/{t10}/actions/route", {"state": "in_progress", "assignee": "main"}, caller="director")
        fixture.post_json(base, f"/api/tickets/{blocker}/actions/cancel", {"reason": "unblock 5"}, caller="director")

        # Before upgrade: un-notified 10 held serial_focus over free 5.
        before_focus = fixture.psql(admin, "SELECT ticket_id FROM ticket_board.serial_focus WHERE implementer = 'main';").strip()
        check(before_focus == t10, f"upg_never: before upgrade focus is un-notified 10: {before_focus!r}")

        # Upgrade with this branch's migrations + rbac.sql.
        router.migrate(admin)

        after_focus = fixture.psql(admin, "SELECT ticket_id FROM ticket_board.serial_focus WHERE implementer = 'main';").strip()
        check(after_focus == t5, f"upg_never: after upgrade focus settled to 5: {after_focus!r}")

        # Listener must deliver 5 (not silently leave it un-notified) and NOT deliver 10.
        sent: list[tuple[str, str]] = []
        busy: set[str] = set()
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, "ticket_board_listener")
        listener = TicketBoardNotifyListener(
            conninfo=listener_url,
            sender=lambda tgt, msg: (sent.append((tgt, msg)), busy.add(tgt)),
            activity_gate=lambda tgt: tgt in busy,
            target_exists=lambda _tgt: True,
            submission_witness=lambda tgt, _since: any(t == tgt for t, _m in sent),
            poll_seconds=0, project="pgu",
        )
        with psycopg.connect(listener_url, autocommit=True) as conn:
            for _ in range(5):
                busy.clear()
                before_len = len(sent)
                listener.refresh_workflow(conn)
                listener.process_due_notifications(conn)
                if len(sent) == before_len:
                    break
        check(len(sent_for(sent, "main", t5)) == 1, f"upg_never: 5 handed over after upgrade settle: {sent}")
        check(len(sent_for(sent, "main", t10)) == 0, f"upg_never: 10 not handed over: {sent}")
    finally:
        server.shutdown()
        for sleeper in sleepers:
            sleeper.terminate()


def check_grants_and_parity(fresh_admin: str, upgraded_admin: str, cluster, dbname: str) -> None:
    """Acceptance #4: RBAC grants on fresh install, and schema.sql == upgraded function definitions."""
    for role in ("ticket_board_service", "ticket_board_listener"):
        url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, role)
        out = fixture.psql(url, "SELECT count(*) FROM ticket_board.serial_queue();").strip()
        check(out.isdigit(), f"{role} can call serial_queue(): {out!r}")
        out2 = fixture.psql(url, "SELECT ticket_board.ticket_active_handed_at('PGU-1', 'main') IS NULL;").strip()
        check(out2 in ("t", "f"), f"{role} can call ticket_active_handed_at: {out2!r}")

    for fn in (
        "ticket_board.ticket_active_handed_at(text, text)",
        "ticket_board.note_review_return_serial_focus()",
        "ticket_board.clear_notification_sending_on_unclaim()",
        "ticket_board.mark_notification_sending(bigint)",
        "ticket_board.settle_aborted_sending_focus(text)",
    ):
        pub_grant = fixture.psql(
            fresh_admin,
            f"SELECT has_function_privilege('public', '{fn}', 'EXECUTE');",
        ).strip()
        check(pub_grant == "f", f"PUBLIC must not execute {fn}: {pub_grant}")

    schema_function_drift.assert_no_drift(
        "ticket_active_handed_at",
        "note_review_return_serial_focus",
        "clear_notification_sending_on_unclaim",
        "mark_notification_sending",
        "settle_aborted_sending_focus",
    )
    for fn in (
        "ticket_board.ticket_active_handed_at(text, text)",
        "ticket_board.note_review_return_serial_focus()",
        "ticket_board.clear_notification_sending_on_unclaim()",
        "ticket_board.mark_notification_sending(bigint)",
        "ticket_board.settle_aborted_sending_focus(text)",
        "ticket_board.ticket_current_reserved_ticket(text, text)",
    ):
        f_def = fixture.psql(fresh_admin, f"SELECT pg_get_functiondef('{fn}'::regprocedure);")
        u_def = fixture.psql(upgraded_admin, f"SELECT pg_get_functiondef('{fn}'::regprocedure);")
        check(f_def == u_def, f"fresh vs upgraded definition matches for {fn}")


def before_tree(into: Path) -> Path:
    """Extract scripts/ from the parent of the commit that added MIGRATION (or origin/main while uncommitted)."""
    rel = str(MIGRATION.relative_to(ROOT))
    adding = subprocess.run(
        ["git", "-C", str(ROOT), "log", "--format=%H", "--diff-filter=A", "--", rel],
        check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    ref = f"{adding[-1]}^" if adding else "origin/main"
    into.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", ref, "scripts"], check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(into)], input=archive.stdout, check=True)
    assert not (into / rel).exists(), f"{ref} already contains {rel}"
    return into


def main() -> int:
    doc = router.example(router=False)
    with temporary_cluster(prefix="syrd1279.") as cluster, tempfile.TemporaryDirectory(prefix="syrd1279-before.") as tmp:
        fresh = router.Board(cluster, "fresh1279", doc)
        try:
            scenario_begun_keeps_slot(fresh)
            scenario_publication_dat_incident(fresh)
            scenario_dat_kick_back(fresh)
            scenario_return_reassigned(fresh)
            scenario_user_review_and_held_return(fresh)
            scenario_in_flight_and_unsubmitted(fresh)
            scenario_unnotified_yields(fresh)
            scenario_normal_changes_and_restart(fresh)
            scenario_audit_queue_order(fresh)
            scenario_time_window_and_blocked_trace(fresh)
        finally:
            fresh.server.shutdown()
            for sleeper in fresh.sleepers:
                sleeper.terminate()

        scenario_pull_self_claim(cluster)
        scenario_lifecycle_return(cluster)

        before = before_tree(Path(tmp) / "before")
        scenario_upgrade_settle_delivers(cluster, before, doc)

        upgraded = router.Board(cluster, "upgrade1279", doc, before=before)
        try:
            scenario_begun_keeps_slot(upgraded)
            scenario_dat_kick_back(upgraded)
            scenario_unnotified_yields(upgraded)
            check_grants_and_parity(fresh.admin, upgraded.admin, cluster, "fresh1279")
        finally:
            upgraded.server.shutdown()
            for sleeper in upgraded.sleepers:
                sleeper.terminate()

    print(f"keep_begun_active_ticket_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
