#!/usr/bin/env python3
"""SYRD-1247 real-board integration tests: real PostgreSQL board, listener, gate, lease pass, and processes."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import fixture_processes
import open_ticket_hold_test as rigs
from open_ticket_hold_test import alive, document, fixture, nl, rig_board
from returned_ticket_clear_test import CONFIGURED, POOL, settle
from scripts.ticket_board import claude_background_session as cbs

A, B, C = "PGU-700", "PGU-710", "PGU-900"
BUSY_SECONDS = 300  # an end of its own, for a run that is killed with nothing left to stop it (SYRD-1270)
# scripts/ticket_board/pane_activity_gate.py marks a child busy when its CPU
# advances strictly > DEFAULT_CHILD_WORK_CPU_TICKS (2) ticks across
# DEFAULT_CHILD_WORK_SAMPLE_DELAY_SECONDS (0.6 s). At 100 Hz (10 ms/tick) that
# is >= 3 ticks (30 ms / 0.6 s = 5% of one core). Burn 10 ms of CPU via
# process_time() (so preemption cannot collapse a burst to 0 ticks) and sleep
# 70 ms: ~12.5% of a core (~7-8 ticks per 0.6 s window, >= 2x margin).
BUSY_WORK_SECONDS = 0.01
BUSY_SLEEP_SECONDS = 0.07
BUSY = (
    f"exec {sys.executable} -c 'import time\n"
    "end=time.time()+" f"{BUSY_SECONDS}\n"
    "while time.time()<end:\n"
    "  t=time.process_time()\n"
    f"  while time.process_time()-t<{BUSY_WORK_SECONDS}: sum(range(200))\n"
    f"  time.sleep({BUSY_SLEEP_SECONDS})'"
)


def _adopt(rig) -> None:
    """Attach the live spawned provider process to `app` instead of `audit`."""
    q = "SELECT process_pid||' '||process_start_time FROM ticket_board.role_runtime_assignments WHERE role='%s';"
    row, old = rig.sql(q % "audit").split(), rig.sql(q % "app").split()
    up = "UPDATE ticket_board.role_runtime_assignments SET process_pid=%s, process_start_time=%s WHERE role='%s';"
    rig.sql(up % (999999999, 1, "audit"))
    rig.sql(up % (row[0], row[1], "app"))
    rig.sql(up % (old[0], old[1], "audit"))
    rig.pids[rig.targets["app"]], rig.pids[rig.targets["audit"]] = int(row[0]), int(old[0])
    # A test provider spawns its first job within a few seconds (faster in sweep's own pid namespace,
    # --unshare-pid, which hides the host's process list); do not filter it out as launcher startup
    # furniture under the 10s production settle window.
    rig.gate.LAUNCHER_SEED_SETTLE_SECONDS = 0.0


def _worktree(rig, name: str) -> Path:
    base = Path(rig.ctl).parent
    repo = base / "repo"
    wt = base / name
    if not repo.exists():
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
            check=True,
        )
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(wt)], check=True)
    return wt


def _job(rig, *, cwd: str = "/", ticket: str = "", bounded: bool = True) -> int:
    script = Path(rig.ctl).parent / f"job{len(rig.jobs)}.sh"
    script.write_text(BUSY + "\n", encoding="utf-8")
    if bounded:
        tflag = f"--ticket {ticket} " if ticket else ""
        cmd = (
            f"cd {cwd}; env TICKET_BOARD_PANE_STATE_DIR={rig.store.state_dir} "
            f"PGU_TICKET_BOARD_PANE_STATE_DIR={rig.store.state_dir} "
            f"{sys.executable} {ROOT}/scripts/switchyard-bounded --expect 90m --deadline 3h {tflag}-- bash {script}; true"
        )
    else:
        cmd = f"cd {cwd}; bash {script}; true"
    pid = rig.spawn(cmd)
    time.sleep(2.2)
    return pid


def _got(rig, mark: int) -> list[str]:
    return [x for r, x in rig.typed[mark:] if r == "app"]


def _end_turn(rig) -> None:
    rig.turn_ends("app")
    time.sleep(1.3)


def _with_b_away(rig) -> None:
    """B was built by `app`, submitted to Audit, and released; A is `app`'s active ticket."""
    _adopt(rig)
    rig.seed(C, "analysis", "director")
    rig.seed(B, "in_progress", "app")
    settle(rig)
    rig.sql(f"SET ticket_board.caller_role='director'; UPDATE ticket_board.tickets SET commit_exempt=true WHERE id='{B}';")
    rig.do(B, "submit_to_audit", "app")
    settle(rig)
    rig.sql(
        f"INSERT INTO ticket_board.user_review_releases(ticket_id,stage) VALUES('{B}','user_review') ON CONFLICT DO NOTHING; "
        "SELECT ticket_board.settle_serial_focus('app');"
    )
    rig.seed(A, "in_progress", "app")
    settle(rig)


def _make_active(rig) -> None:
    rig.do(A, "set_blockers", "director", blocked_by=[B], blocked_reason="B first")


def _kick(rig) -> None:
    rig.do(B, "audit_kick_back", "audit", reason="One thing to fix.", problems=1, review_effort="normal")


def _wait_for_b(rig, mark: int, *, passes: int = 5) -> list[str]:
    for _ in range(passes):
        rig.passes()
        msgs = _got(rig, mark)
        if any(B in m for m in msgs):
            return msgs
        time.sleep(1.0)
    return _got(rig, mark)


def _job_processes(pid: int) -> dict[int, int]:
    """`pid` and everything under it, by identity. A bounded command is in a group of its own, out of reach of the
    group of the shell that started it (SYRD-1270)."""
    parents = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            parents[int(entry.name)] = int(stat[stat.rfind(")") + 2:].split()[1])
    found, new = {}, [pid]
    while new:
        each = new.pop()
        start = fixture_processes.start_time(each)
        if start is not None:
            found[each] = start
        new += [child for child, parent in parents.items() if parent == each]
    return found


def _kill_job(pid: int) -> None:
    job = _job_processes(pid)
    for each, start in job.items():
        fixture_processes.signal_identity(each, start, signal.SIGKILL)
    deadline = time.monotonic() + 10
    while (left := [p for p, s in job.items() if fixture_processes.start_time(p) == s]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not left, f"FAILED CHECK: the job {pid} leaves nothing running: {left}"


def first_order_leased(rig) -> None:
    """Reported order: A's leased command runs -> turn ends -> B kicked back -> active -> delivered, A still runs."""
    _with_b_away(rig)
    rig.in_a_turn("app")
    pid = _job(rig)
    try:
        rig.passes()
        _end_turn(rig)
        mark = len(rig.typed)
        _kick(rig)
        rig.passes()
        assert not any(B in m for m in _got(rig, mark)), f"B must hold before becoming active: {_got(rig, mark)}"
        _make_active(rig)
        t0 = time.monotonic()
        msgs = _wait_for_b(rig, mark)
        elapsed = time.monotonic() - t0
        assert any(B in m for m in msgs), f"active kick-back B must be delivered: {msgs}"
        assert elapsed < 60.0, f"delivery took too long: {elapsed:.1f}s"
        assert "/clear" in msgs, f"ephemeral role must receive /clear before B: {msgs}"
        body = next(m for m in msgs if B in m)
        assert A in body and "not stopped" in body and f"waiting in your queue behind {B}" in body, body
        assert "can be submitted once it is the active ticket again" in body, body
        assert alive(pid), "A's leased background command must keep running"
        traces = rig.sql(
            f"SELECT string_agg(event||':'||coalesce(busy_reason,''),',') "
            f"FROM ticket_board.notification_trace WHERE ticket_id='{B}' AND target_role='app';"
        )
        assert "gate_bypass:kickback_other_ticket_child" in traces, traces
    finally:
        _kill_job(pid)


def second_order_with_ticket(rig) -> None:
    """Director 2026-12-28 order: B is active while in a turn; role starts A with --ticket A; turn ends -> B delivers."""
    _with_b_away(rig)
    rig.in_a_turn("app")
    mark = len(rig.typed)
    _kick(rig)
    _make_active(rig)
    rig.passes()
    assert not any(B in m for m in _got(rig, mark)), f"B must wait during active turn: {_got(rig, mark)}"
    pid = _job(rig, ticket=A)
    try:
        rig.passes()
        _end_turn(rig)
        msgs = _wait_for_b(rig, mark)
        assert any(B in m for m in msgs), f"second order with --ticket {A} must deliver: {msgs}"
        assert alive(pid), "A's command must keep running"
    finally:
        _kill_job(pid)


def second_order_clean_clone_without_ticket_holds(rig) -> None:
    """When B is already active, a clean-clone run without --ticket is leased under B and therefore holds B."""
    _with_b_away(rig)
    rig.in_a_turn("app")
    mark = len(rig.typed)
    _kick(rig)
    _make_active(rig)
    rig.passes()
    pid = _job(rig)
    try:
        rig.passes()
        _end_turn(rig)
        msgs = _wait_for_b(rig, mark, passes=3)
        assert not any(B in m for m in msgs), f"lease under B itself must hold: {msgs}"
        lease_ticket = rig.sql("SELECT coalesce(string_agg(ticket_id, ','), '') FROM ticket_board.execution_leases WHERE ended_at IS NULL;")
        assert B in lease_ticket, f"expected lease to be filed under active ticket {B}, got {lease_ticket!r}"
    finally:
        _kill_job(pid)


def level_switch_keeps_model(rig) -> None:
    """Point 1: when B needs another model while A runs, keep the pane's model, send /clear + B, and record why."""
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

    _with_b_away(rig)
    rig.do(B, "set_complexity", "director", complexity=1, reason="Small.")
    rig.in_a_turn("app")
    pid = _job(rig)
    try:
        rig.passes()
        _end_turn(rig)
        mark = len(rig.typed)
        _kick(rig)
        _make_active(rig)
        msgs = _wait_for_b(rig, mark)
        assert any(B in m for m in msgs), f"kick-back needing another model must still deliver: {msgs}"
        assert "/clear" in msgs, f"ephemeral role must still receive /clear: {msgs}"
        assert calls == [], f"model switch must not be attempted during kick-back bypass: {calls}"
        assert running["app"] == CONFIGURED, "pane must stay on its running model"
        assert alive(pid), "A's command must keep running"
        reason = rig.sql(
            f"SELECT coalesce(ignored_reason, '') FROM ticket_board.ticket_complexity_applications "
            f"WHERE ticket_id='{B}' AND role='app' ORDER BY id DESC LIMIT 1;"
        )
        assert A in reason and "kick-back bypass" in reason, f"expected bypass reason recorded, got {reason!r}"
        bypass_count = int(
            rig.sql(
                f"SELECT count(*) FROM ticket_board.notification_trace "
                f"WHERE ticket_id='{B}' AND target_role='app' AND event='gate_bypass';"
            )
        )
        assert bypass_count == 1, f"gate_bypass must be traced exactly once, got {bypass_count}"
    finally:
        _kill_job(pid)


def unblocked_after_kickback_holds(rig) -> None:
    """Point 2: once a kick-back has been handed over, a later unblocked notice waits behind A's run."""
    _with_b_away(rig)
    _kick(rig)
    _make_active(rig)
    settle(rig)
    rig.do(B, "set_blockers", "director", blocked_by=[C], blocked_reason="needs C")
    rig.do(A, "set_blockers", "director", blocked_by=[], blocked_reason="")
    settle(rig)
    rig.in_a_turn("app")
    pid = _job(rig)
    try:
        rig.passes()
        _end_turn(rig)
        rig.do(A, "set_blockers", "director", blocked_by=["operator:someone"], blocked_reason="quiet host")
        rig.passes()
        mark = len(rig.typed)
        rig.do(C, "force_move", "director", state="done", assignee="unassigned")
        msgs = _wait_for_b(rig, mark, passes=3)
        assert not any(B in m for m in msgs), f"unblocked notice after prior kick-back hand-over must hold: {msgs}"
    finally:
        _kill_job(pid)


def ordinary_handoff_holds(rig) -> None:
    """An ordinary hand-off (routed, not sent back) waits behind A's run."""
    _with_b_away(rig)
    rig.in_a_turn("app")
    pid = _job(rig)
    try:
        rig.passes()
        _end_turn(rig)
        mark = len(rig.typed)
        rig.do(B, "force_move", "director", state="analysis", assignee="director")
        rig.do(B, "force_move", "director", state="in_progress", assignee="app")
        _make_active(rig)
        msgs = _wait_for_b(rig, mark, passes=3)
        assert not any(B in m for m in msgs), f"ordinary hand-off must hold: {msgs}"
    finally:
        _kill_job(pid)


CASES = [
    first_order_leased,
    second_order_with_ticket,
    second_order_clean_clone_without_ticket_holds,
    level_switch_keeps_model,
    unblocked_after_kickback_holds,
    ordinary_handoff_holds,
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
