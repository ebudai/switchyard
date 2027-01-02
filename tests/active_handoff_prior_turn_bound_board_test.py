#!/usr/bin/env python3
"""SYRD-1295 real-board integration tests: real PostgreSQL board, listener, gate, lease pass, and processes."""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import kickback_background_bypass_board_test as kb
import open_ticket_hold_test as rigs
from open_ticket_hold_test import alive, document, fixture, nl, rig_board
from returned_ticket_clear_test import CONFIGURED, POOL, settle
from scripts.ticket_board import claude_background_session as cbs

A, B, C = kb.A, kb.B, kb.C
BOUND_SECONDS = 8.0
LEASE_HANG_GUARD_SECONDS = 120.0  # a hang guard, not a time limit: ends as soon as the lease is recorded
BOUND_HANG_GUARD_SECONDS = 120.0  # a hang guard, not a time limit: ends as soon as B is delivered
SWEEP_SECONDS = 300
# Same duty cycle as kb.BUSY: > DEFAULT_CHILD_WORK_CPU_TICKS (2) ticks per
# DEFAULT_CHILD_WORK_SAMPLE_DELAY_SECONDS (0.6 s), i.e., >= 3 ticks (5% of a core),
# using kb.BUSY_WORK_SECONDS / kb.BUSY_SLEEP_SECONDS (~12.5% of a core).
SWEEP = (
    f"exec {sys.executable} -c 'import subprocess,sys,time\n"
    f"end=time.time()+{SWEEP_SECONDS}\n"
    "while time.time()<end:\n"
    f"  p=subprocess.Popen([sys.executable,\"-c\",\"import time; e=time.time()+5\\nwhile time.time()<e:\\n  t=time.process_time()\\n  while time.process_time()-t<{kb.BUSY_WORK_SECONDS}: sum(range(200))\\n  time.sleep({kb.BUSY_SLEEP_SECONDS})\"],start_new_session=True)\n"
    "  time.sleep(2.5)\n"
    "  p.kill(); p.wait()'"
)


def _configure_bound(rig) -> None:
    rig.gate.LAUNCHER_SEED_SETTLE_SECONDS = 0.0
    rig.listener.activity_hold.prior_turn_hold_max_seconds = BOUND_SECONDS


def _spawn_job(rig, *, body: str = kb.BUSY, deadline: str = "3h", ticket: str = "") -> int:
    script = Path(rig.ctl).parent / f"syrd1295_job{len(rig.jobs)}.sh"
    script.write_text(body + "\n", encoding="utf-8")
    dl_flag = f"--deadline {deadline} " if deadline else ""
    ticket_flag = f"--ticket {ticket} " if ticket else ""
    cmd = (
        f"cd /; env TICKET_BOARD_PANE_STATE_DIR={rig.store.state_dir} "
        f"PGU_TICKET_BOARD_PANE_STATE_DIR={rig.store.state_dir} "
        f"{sys.executable} {ROOT}/scripts/switchyard-bounded --expect 90m {dl_flag}{ticket_flag}-- bash {script}; true"
    )
    pid = rig.spawn(cmd)
    time.sleep(2.2)
    return pid


def _wait_for_lease(rig, ticket_id: str = A, *, timeout: float = LEASE_HANG_GUARD_SECONDS) -> None:
    started = time.monotonic()
    deadline = started + timeout
    passes = 0
    while time.monotonic() < deadline:
        rig.listener.__dict__.pop("_execution_lease_seen", None)
        rig.passes()
        passes += 1
        rows = rig.sql(
            f"SELECT count(*) FROM ticket_board.execution_leases WHERE ended_at IS NULL AND ticket_id = '{ticket_id}';"
        )
        if int(rows.strip() or "0") > 0:
            return
        time.sleep(0.5)
    recorded = rig.sql(
        "SELECT coalesce(string_agg("
        "role || ':' || coalesce(ticket_id, '<none>') || ':' || coalesce(state, '<none>') "
        "|| ':' || CASE WHEN ended_at IS NULL THEN 'open' ELSE 'ended' END || ':' || child, "
        "', ' ORDER BY id), '<none>') "
        "FROM ticket_board.execution_leases;"
    ).strip()
    raise AssertionError(
        f"execution lease for {ticket_id} was not recorded after {passes} passes "
        f"({time.monotonic() - started:.1f}s); board leases={recorded}"
    )


def _wait_for_b_bound(rig, mark: int, *, timeout: float = BOUND_HANG_GUARD_SECONDS) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rig.passes()
        msgs = kb._got(rig, mark)
        if any(B in m for m in msgs):
            return msgs
        time.sleep(1.0)
    return kb._got(rig, mark)


def _traces(rig, ticket_id: str) -> str:
    return rig.sql(
        "SELECT coalesce(string_agg(event||':'||coalesce(busy_reason,''),', ' ORDER BY id), '') "
        f"FROM ticket_board.notification_trace WHERE ticket_id='{ticket_id}' AND target_role='app';"
    )


def _assert_bypass_note(body: str, other_ticket: str, active_ticket: str) -> None:
    assert other_ticket in body, body
    assert "not stopped" in body, body
    assert "Do not work in its worktree" in body, body
    assert f"waiting in your queue behind {active_ticket}" in body, body
    assert "can be submitted once it is the active ticket again" in body, body


def _assert_no_bypass_note(body: str) -> None:
    assert "not stopped" not in body, f"unexpected bypass note: {body!r}"
    assert "Do not work in its worktree" not in body, f"unexpected bypass note: {body!r}"
    assert "waiting in your queue behind" not in body, f"unexpected bypass note: {body!r}"


def swapped_active_ticket_delivered_past_bound(rig) -> None:
    """Point 1 (swapped): B handed over earlier, A put first, then B put first again -> delivered after bound."""
    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(B, "in_progress", "app")
    settle(rig)
    rig.seed(A, "in_progress", "app")
    rig.do(B, "set_blockers", "director", blocked_by=[A], blocked_reason="A first")
    settle(rig)

    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="3h")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        mark = len(rig.typed)
        rig.do(B, "set_blockers", "director", blocked_by=[], blocked_reason="")
        kb._make_active(rig)
        msgs = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in msgs), f"swapped active B must be delivered after bound: {msgs}; traces={_traces(rig, B)}"
        _assert_bypass_note(next(m for m in msgs if B in m), A, B)
        assert "owner_already_acted" not in _traces(rig, B), f"must not drop as owner_already_acted: {_traces(rig, B)}"
        assert "gate_escalate:orphaned_prior_turn_waiter" in _traces(rig, B), _traces(rig, B)
        assert alive(pid), "A's background run must keep running untouched"
    finally:
        kb._kill_job(pid)


def told_before_unblocked_delivered_past_bound(rig) -> None:
    """Point 1 (told_before) + no deadline: B handed over, blocked by C, A runs without deadline, C done -> B delivered."""
    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(B, "in_progress", "app")
    settle(rig)
    rig.do(B, "set_blockers", "director", blocked_by=[C], blocked_reason="needs C")
    rig.seed(A, "in_progress", "app")
    settle(rig)

    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        rig.do(A, "set_blockers", "director", blocked_by=["operator:someone"], blocked_reason="quiet host")
        rig.passes()
        mark = len(rig.typed)
        rig.do(C, "force_move", "director", state="done", assignee="unassigned")
        msgs = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in msgs), f"unblocked B must be delivered after bound: {msgs}; traces={_traces(rig, B)}"
        _assert_bypass_note(next(m for m in msgs if B in m), A, B)
        assert "owner_already_acted" not in _traces(rig, B), _traces(rig, B)
        assert alive(pid), "A's run without deadline must keep running untouched"
    finally:
        kb._kill_job(pid)


def level_switch_keeps_model_past_bound(rig) -> None:
    """Point 2: when B needs another model, the pane keeps its current model and delivers B on the first bound."""
    _configure_bound(rig)
    kb._adopt(rig)
    clearer = rig.listener.session_clear
    calls: list[tuple[str, bool]] = []
    running = {"app": CONFIGURED}

    def switcher(**kw):
        table = list(rig.gate.process_table_reader())
        sample = nl.descendant_work_sample(rig.pids[rig.targets["app"]], table)
        _, other = cbs.partition_detached(sample, table=table, proc_root=Path("/proc"))
        calls.append((kw["model"], bool(other)))
        if other:
            return {"status": "refused", "role": "app", "transient": True, "detail": "detached child work running under pane"}
        running["app"] = (kw["model"], kw["effort"])
        return {"status": "applied", **kw}

    clearer.complexity_switcher = switcher
    clearer.complexity_running_lookup = lambda _g, role: running.get(role, CONFIGURED)
    clearer.complexity_configured_lookup = lambda _r: CONFIGURED
    clearer.complexity_available_models = list(POOL)

    rig.seed(C, "analysis", "director")
    rig.seed(A, "in_progress", "app")
    settle(rig)
    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="3h")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        mark = len(rig.typed)
        rig.seed(B, "in_progress", "app")
        rig.do(B, "set_complexity", "director", complexity=1, reason="Small.")
        kb._make_active(rig)
        msgs = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in msgs), f"B needing another model must deliver after bound: {msgs}; calls={calls}"
        _assert_bypass_note(next(m for m in msgs if B in m), A, B)
        assert calls == [], f"switcher must not be called while A's detached command runs: {calls}"
        assert alive(pid), "A's run must remain alive"
    finally:
        kb._kill_job(pid)


def nested_session_sweep_bounded(rig) -> None:
    """Point 3: a finished turn's run spawning new sessions after turn-end (`pane_child_work`) is bounded for active B."""
    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(A, "in_progress", "app")
    settle(rig)
    rig.in_a_turn("app")
    pid = _spawn_job(rig, body=SWEEP, deadline="3h")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        mark = len(rig.typed)
        rig.seed(B, "in_progress", "app")
        rig.passes()
        kb._make_active(rig)
        msgs = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in msgs), f"active B must deliver past A's nested-session sweep: {msgs}; traces={_traces(rig, B)}"
        _assert_bypass_note(next(m for m in msgs if B in m), A, B)
        assert "gate_escalate:orphaned_prior_turn_waiter" in _traces(rig, B), _traces(rig, B)
        assert alive(pid), "A's sweep must remain alive"
    finally:
        kb._kill_job(pid)


def unblocked_same_slot_delivered_past_bound(rig) -> None:
    """Round 2 Point 1 (unblocked_same / one_run): B keeps serial_focus while blocked by C, then C completes -> delivered."""
    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(A, "in_progress", "app")
    settle(rig)
    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="3h")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        mark = len(rig.typed)
        rig.seed(B, "in_progress", "app")
        rig.passes()
        kb._make_active(rig)
        first = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in first), f"initial handoff of B must deliver after bound: {first}"
        _assert_bypass_note(next(m for m in first if B in m), A, B)
        kb._end_turn(rig)

        # B is blocked by C; A is still blocked by B, so B keeps its serial_focus row.
        rig.do(B, "set_blockers", "director", blocked_by=[C], blocked_reason="needs C")
        rig.passes()
        mark2 = len(rig.typed)
        rig.do(C, "force_move", "director", state="done", assignee="unassigned")
        second = _wait_for_b_bound(rig, mark2)
        assert any(B in m and "unblocked" in m for m in second), (
            f"unblocked B (same serial_focus slot) must deliver after bound: {second}; traces={_traces(rig, B)}"
        )
        _assert_bypass_note(next(m for m in second if B in m and "unblocked" in m), A, B)
        assert "owner_already_acted" not in _traces(rig, B), _traces(rig, B)
        assert alive(pid), "A's background run must keep running untouched"
    finally:
        kb._kill_job(pid)


def rerouted_same_slot_delivered_past_bound(rig) -> None:
    """Round 2 Point 1 (rerouted_same): B handed over, moved away and back while keeping serial_focus -> delivered."""
    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(A, "in_progress", "app")
    settle(rig)
    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="3h")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        mark = len(rig.typed)
        rig.seed(B, "in_progress", "app")
        rig.passes()
        kb._make_active(rig)
        first = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in first), f"initial handoff of B must deliver after bound: {first}"
        _assert_bypass_note(next(m for m in first if B in m), A, B)
        kb._end_turn(rig)

        # B moves to Director and back to app; A is still blocked by B, so serial_focus stays on B.
        rig.do(B, "force_move", "director", state="analysis", assignee="director")
        rig.passes()
        mark2 = len(rig.typed)
        rig.do(B, "force_move", "director", state="in_progress", assignee="app")
        second = _wait_for_b_bound(rig, mark2)
        assert any(B in m for m in second), (
            f"rerouted B (same serial_focus slot) must deliver after bound: {second}; traces={_traces(rig, B)}"
        )
        _assert_bypass_note(next(m for m in second if B in m), A, B)
        assert "owner_already_acted" not in _traces(rig, B), _traces(rig, B)
        assert alive(pid), "A's background run must keep running untouched"
    finally:
        kb._kill_job(pid)


def active_turn_and_notice_about_a_hold(rig) -> None:
    """Negative cases: an active turn holds B, and a notice about A stays held past the bound."""
    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(A, "in_progress", "app")
    settle(rig)
    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="3h")
    try:
        _wait_for_lease(rig)
        # 1. Turn under way: B made active -> must stay held past 2x bound.
        mark = len(rig.typed)
        rig.seed(B, "in_progress", "app")
        rig.passes()
        kb._make_active(rig)
        msgs = _wait_for_b_bound(rig, mark, timeout=BOUND_SECONDS * 2.2)
        assert not any(B in m for m in msgs), f"active turn must keep holding B: {msgs}"
        assert alive(pid), "A's run must remain alive"

        # 2. Idle pane, notice about A (the ticket whose own run goes on) -> must stay held past 2x bound.
        rig.do(B, "force_move", "director", state="done", assignee="unassigned")
        rig.do(A, "set_blockers", "director", blocked_by=[C], blocked_reason="needs C")
        rig.passes()
        kb._end_turn(rig)
        mark_a = len(rig.typed)
        rig.do(C, "force_move", "director", state="done", assignee="unassigned")
        deadline = time.monotonic() + BOUND_SECONDS * 2.2
        while time.monotonic() < deadline:
            rig.passes()
            if any(A in m for m in kb._got(rig, mark_a)):
                break
            time.sleep(1.0)
        a_msgs = kb._got(rig, mark_a)
        assert not any(A in m for m in a_msgs), f"notice about A must stay held behind A's own run: {a_msgs}"
        assert alive(pid), "A's run must remain alive"
    finally:
        kb._kill_job(pid)


def kicked_back_ticket_delivered_past_lapsed_child_run(rig) -> None:
    """SYRD-1299: a kicked-back ticket is delivered past a lapsed child, and current_assignment_at bounds _owner_already_notified_at.

    When an earlier ticket's finished-turn background command is now lapsed (the
    other ticket was moved away), `_release_prior_turn_hold` checks
    `_owner_already_notified_at`. Sends from before this ticket last entered the
    stage for this owner (round 1 before Audit kick-back, or before same-stage
    reassignment) must not count.
    """
    import psycopg

    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(B, "in_progress", "app")
    settle(rig)
    # Round 1: B was delivered to app, then submitted to audit.
    rig.do(B, "force_move", "director", state="audit", assignee="audit")
    rig.passes()

    # app starts a background command for A, then A leaves app's hands (lapsed lease).
    rig.seed(A, "in_progress", "app")
    settle(rig)
    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="3h")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        rig.do(A, "force_move", "director", state="done", assignee="unassigned")
        rig.passes()

        # Round 2: Audit kicks B back to in_progress/app while A's lapsed child still runs.
        mark = len(rig.typed)
        rig.do(B, "force_move", "director", state="in_progress", assignee="app")
        msgs = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in msgs), (
            f"kicked-back B must be delivered past A's lapsed child: {msgs}; traces={_traces(rig, B)}"
        )
        _assert_no_bypass_note(next(m for m in msgs if B in m))
        assert "owner_already_acted" not in _traces(rig, B), (
            f"earlier round send must not drop round 2 as owner_already_acted: {_traces(rig, B)}"
        )
        kb._end_turn(rig)

        # Direct check of the current_assignment_at bound in _owner_already_notified_at
        # (with since=""): before reassignment, round 2's transition send is found; after
        # same-stage reassignment (in_progress/app -> in_progress/main -> in_progress/app),
        # entered_current_state_at stays unchanged while current_assignment_at advances, so
        # the earlier assignment's transition send must no longer count.
        with psycopg.connect(rig.listener_url) as conn:
            before_reassign = rig.listener.activity_hold._owner_already_notified_at(conn, B, "app")
        assert before_reassign, "round 2 transition send must be found before same-stage reassignment"

        rig.do(B, "force_move", "director", state="in_progress", assignee="main")
        rig.passes()
        rig.do(B, "force_move", "director", state="in_progress", assignee="app")
        rig.passes()
        with psycopg.connect(rig.listener_url) as conn:
            after_reassign = rig.listener.activity_hold._owner_already_notified_at(conn, B, "app")
        assert after_reassign == "", (
            f"earlier assignment's send must not count after same-stage reassignment: {after_reassign!r}"
        )
        assert alive(pid), "A's lapsed child must remain untouched"
    finally:
        kb._kill_job(pid)


def unblocked_ticket_delivered_and_real_drop_visible_past_lapsed_child(rig) -> None:
    """SYRD-1299 + SYRD-1295: unblock within the same visit delivers past a lapsed child, and a real listener drop reads 'dropped'.

    1. B is handed to app, then blocked by C; app works on A and A leaves app's
       hands (lapsed child); C finishes so B is unblocked -> B's unblock handoff
       is delivered, not dropped as owner_already_acted.
    2. A SYRD-212 duplicate (queued first while app is busy, then a send occurs
       while it waits) is dropped by the real listener as owner_already_acted,
       and TicketBoardApp.get_ticket(B)['active_work_delivery'] reads 'dropped'
       with reason='owner_already_acted' until app comments on B.
    """
    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(B, "in_progress", "app")
    settle(rig)
    rig.do(B, "set_blockers", "director", blocked_by=[C], blocked_reason="needs C")
    rig.seed(A, "in_progress", "app")
    settle(rig)

    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="3h")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        rig.do(A, "force_move", "director", state="done", assignee="unassigned")
        rig.passes()

        # 1. C finishes -> B is unblocked within the same visit while A's lapsed child runs.
        mark = len(rig.typed)
        rig.do(C, "force_move", "director", state="done", assignee="unassigned")
        msgs = _wait_for_b_bound(rig, mark)
        assert any(B in m and "unblocked" in m for m in msgs), (
            f"unblocked B must be delivered past A's lapsed child: {msgs}; traces={_traces(rig, B)}"
        )
        _assert_no_bypass_note(next(m for m in msgs if B in m and "unblocked" in m))
        assert "owner_already_acted" not in _traces(rig, B), (
            f"unblock handoff must not be dropped as owner_already_acted: {_traces(rig, B)}"
        )
        assert rig.app.get_ticket(B)["active_work_delivery"]["state"] == "delivered", (
            f"unblocked B should read delivered: {rig.app.get_ticket(B)['active_work_delivery']}"
        )

        # 2. Real-listener SYRD-212 duplicate: queued first while app is busy,
        # then a send happens while it waits; when app's turn ends, the listener
        # drops the duplicate as owner_already_acted and active_work_delivery
        # reads "dropped" (not "delivered" from the earlier send) until app comments.
        rig.in_a_turn("app")
        rig.sql(
            "INSERT INTO ticket_board.ticket_notification_queue "
            "  (ticket_id, kind, target_role, message, payload, dedupe_key) "
            f"VALUES ('{B}', 'transition', 'app', '{B} queued duplicate', "
            f"  jsonb_build_object('kind','transition','id','{B}','new_state','in_progress','target_role','app'), "
            f"  'syrd1299:syrd212-dup:{B}');"
        )
        # Owner is told while the queued notice waits behind app's active turn.
        rig.sql(
            "INSERT INTO ticket_board.notification_trace "
            "  (ts, ticket_id, target_role, kind, event, ticket_state_at_event, ticket_assignee_at_event, "
            "   pane_busy_determination, busy_reason) "
            f"VALUES (clock_timestamp() + interval '1 millisecond', '{B}', 'app', 'transition', 'send', "
            f"        'in_progress', 'app', 'idle', 'idle');"
        )
        kb._end_turn(rig)
        mark_dup = len(rig.typed)
        rig.passes()
        assert not any(B in m for m in kb._got(rig, mark_dup)), (
            f"SYRD-212 duplicate must be dropped, not redelivered: {kb._got(rig, mark_dup)}"
        )
        assert "drop:owner_already_acted" in _traces(rig, B), (
            f"SYRD-212 duplicate must be traced drop:owner_already_acted: {_traces(rig, B)}"
        )
        delivery_after_drop = rig.app.get_ticket(B)["active_work_delivery"]
        assert delivery_after_drop["state"] == "dropped" and delivery_after_drop["reason"] == "owner_already_acted", (
            f"real listener drop later than last send must read dropped: {delivery_after_drop}"
        )

        # Once app acts (comments on B), active_work_delivery clears to delivered.
        rig.app.update_ticket(B, {"comment": {"who": "app", "text": "working on B"}}, caller_role="app")
        delivery_after_comment = rig.app.get_ticket(B)["active_work_delivery"]
        assert (
            delivery_after_comment["state"] == "delivered"
            and delivery_after_comment.get("confirmed_by") == "owner_comment"
        ), f"owner comment after real listener drop must clear dropped: {delivery_after_comment}"
        assert alive(pid), "A's lapsed child must remain untouched"
    finally:
        kb._kill_job(pid)


def clean_handoff_and_long_message_note(rig) -> None:
    """SYRD-1321: no note without a running command; long hand-over message preserves the full note through directorctl."""
    import os
    import subprocess

    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")

    # 1. Clean hand-over with no running command -> no bypass note.
    mark_clean = len(rig.typed)
    rig.seed(B, "in_progress", "app")
    rig.passes()
    clean_msgs = kb._got(rig, mark_clean)
    assert any(B in m for m in clean_msgs), f"clean hand-over of B must deliver: {clean_msgs}"
    _assert_no_bypass_note(next(m for m in clean_msgs if B in m))
    kb._end_turn(rig)

    # 2. Long hand-over message (> 200 chars) past A's running command -> full bypass note delivered & staged.
    rig.seed(A, "in_progress", "app")
    rig.do(B, "set_blockers", "director", blocked_by=[A], blocked_reason="A first")
    settle(rig)
    rig.in_a_turn("app")
    pid = _spawn_job(rig, deadline="3h")
    try:
        _wait_for_lease(rig)
        kb._end_turn(rig)
        mark = len(rig.typed)
        long_title = "A very long active ticket title " + ("detail " * 35)
        rig.sql(f"SET ticket_board.caller_role='director'; UPDATE ticket_board.tickets SET title = '{long_title}' WHERE id = '{B}';")
        rig.do(B, "set_blockers", "director", blocked_by=[], blocked_reason="")
        kb._make_active(rig)
        msgs = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in msgs), f"long active B must be delivered after bound: {msgs}; traces={_traces(rig, B)}"
        body = next(m for m in msgs if B in m)
        assert len(body) > 200, len(body)
        _assert_bypass_note(body, A, B)

        # Confirm scripts/directorctl stages the full message (including the bypass note) without truncation.
        base = Path(rig.ctl).parent / "directorctl_stage_test"
        stage_dir = base / "stage"
        bin_dir = base / "bin"
        stage_dir.mkdir(parents=True, exist_ok=True)
        bin_dir.mkdir(parents=True, exist_ok=True)
        tmux_log = base / "tmux.log"
        capture_count = base / "count"
        capture_count.write_text("0\n", encoding="utf-8")
        tmux_stub = bin_dir / "tmux"
        tmux_stub.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f'LOG="{tmux_log}"\n'
            f'COUNT="{capture_count}"\n'
            'cmd="${1:-}"; shift || true\n'
            'case "$cmd" in\n'
            '  display-message)\n'
            '    if [ "${*: -1}" = "#{pane_in_mode}" ]; then echo 0; exit 0; fi\n'
            '    exit 0 ;;\n'
            '  capture-pane)\n'
            '    c="$(cat "$COUNT")"; c=$((c+1)); printf "%s\\n" "$c" > "$COUNT"\n'
            '    if [ "$c" -lt 2 ]; then printf "old\\n> queued\\n"; else printf "old\\nWorking\\nesc to interrupt\\n"; fi ;;\n'
            '  send-keys)\n'
            '    printf "%s\\n" "$*" >> "$LOG" ;;\n'
            '  has-session) exit 0 ;;\n'
            '  *) exit 0 ;;\n'
            'esac\n',
            encoding="utf-8",
        )
        tmux_stub.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "TMPDIR": str(stage_dir),
            "DIRECTORCTL_ENTER_DELAY": "0",
            "DIRECTORCTL_BOARD_DELIVERY": "1",
        }
        proc = subprocess.run(
            [str(ROOT / "scripts" / "directorctl"), "send", "pgu-app:0.0", body],
            env=env, text=True, capture_output=True, check=True, timeout=15,
        )
        staged = list(stage_dir.glob("directorctl_payload.*.txt"))
        assert len(staged) == 1, f"expected one staged payload file, got {staged}; out={proc.stdout!r} err={proc.stderr!r}"
        staged_text = staged[0].read_text(encoding="utf-8")
        _assert_bypass_note(staged_text, A, B)
        assert staged_text == body, "directorctl must preserve the full message including the bypass note"
        assert alive(pid), "A's background run must keep running untouched"
    finally:
        kb._kill_job(pid)


def mixed_live_and_ended_runs_name_only_live_ticket(rig) -> None:
    """SYRD-1321: past a live owned run (A) and an ended ticket's run (D), the note names only A."""
    D = "PGU-720"
    _configure_bound(rig)
    kb._adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(A, "in_progress", "app")
    rig.seed(D, "in_progress", "app")
    settle(rig)

    rig.in_a_turn("app")
    p1 = _spawn_job(rig, deadline="3h", ticket=A)
    p2: int | None = None
    try:
        p2 = _spawn_job(rig, deadline="3h", ticket=D)
        _wait_for_lease(rig, A)
        _wait_for_lease(rig, D)
        kb._end_turn(rig)

        rig.do(D, "force_move", "director", state="done", assignee="unassigned")
        rig.passes()

        mark = len(rig.typed)
        rig.seed(B, "in_progress", "app")
        rig.passes()
        kb._make_active(rig)
        msgs = _wait_for_b_bound(rig, mark)
        assert any(B in m for m in msgs), (
            f"active B must be delivered past bound: {msgs}; traces={_traces(rig, B)}"
        )
        body = next(m for m in msgs if B in m)
        _assert_bypass_note(body, A, B)
        assert D not in body, f"ended ticket {D} must not appear in bypass note: {body!r}"
        assert alive(p1), "A's background run must keep running untouched"
        assert alive(p2), "D's background run must not be killed"
    finally:
        kb._kill_job(p1)
        if p2 is not None:
            kb._kill_job(p2)


CASES = [
    swapped_active_ticket_delivered_past_bound,
    told_before_unblocked_delivered_past_bound,
    unblocked_same_slot_delivered_past_bound,
    rerouted_same_slot_delivered_past_bound,
    level_switch_keeps_model_past_bound,
    nested_session_sweep_bounded,
    active_turn_and_notice_about_a_hold,
    kicked_back_ticket_delivered_past_lapsed_child_run,
    unblocked_ticket_delivered_and_real_drop_visible_past_lapsed_child,
    clean_handoff_and_long_message_note,
    mixed_live_and_ended_runs_name_only_live_ticket,
]
rigs.CASES = {case.__name__: (case, lambda: document(ephemeral=("audit", "app"))) for case in CASES}
rigs.__file__ = __file__


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(
            cluster.socket_dir, cluster.port, dbname
        )
        raise SystemExit(rigs.run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(rigs.main(sys.argv[1:]))
