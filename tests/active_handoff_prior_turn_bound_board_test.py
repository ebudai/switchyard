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
SWEEP_SECONDS = 300
SWEEP = (
    f"exec {sys.executable} -c 'import subprocess,sys,time\n"
    f"end=time.time()+{SWEEP_SECONDS}\n"
    "while time.time()<end:\n"
    "  p=subprocess.Popen([sys.executable,\"-c\",\"import time; e=time.time()+5\\nwhile time.time()<e: pass\"],start_new_session=True)\n"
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


def _wait_for_lease(rig) -> None:
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        rig.listener.__dict__.pop("_execution_leases_seen", None)
        rig.passes()
        rows = rig.sql(
            "SELECT count(*) FROM ticket_board.execution_leases WHERE ended_at IS NULL AND ticket_id = 'PGU-700';"
        )
        if int(rows.strip() or "0") > 0:
            return
        time.sleep(0.5)
    raise AssertionError("execution lease for PGU-700 was not recorded in time")


def _wait_for_b_bound(rig, mark: int, *, timeout: float = 35.0) -> list[str]:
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
        msgs = _wait_for_b_bound(rig, mark, timeout=45.0)
        assert any(B in m for m in msgs), f"active B must deliver past A's nested-session sweep: {msgs}; traces={_traces(rig, B)}"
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


CASES = [
    swapped_active_ticket_delivered_past_bound,
    told_before_unblocked_delivered_past_bound,
    unblocked_same_slot_delivered_past_bound,
    rerouted_same_slot_delivered_past_bound,
    level_switch_keeps_model_past_bound,
    nested_session_sweep_bounded,
    active_turn_and_notice_about_a_hold,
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
