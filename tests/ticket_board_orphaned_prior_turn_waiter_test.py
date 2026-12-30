#!/usr/bin/env python3
"""SYRD-212: a finished turn's poll loop may not starve a later handoff.

Routing SYRD-211 to App on 2026-09-18. The transition was enqueued at 21:56 as
notification 2842 and was still undelivered 38 minutes later. App's trusted hook
had said idle at 21:02 and its composer was empty; the only descendant was a
SYRD-210 shell started at 20:49, polling a task-output file every ten seconds
for a marker that was never going to appear.

SYRD-101 had already taught the gate to discount a finished turn's leftovers,
and made one exception: a descendant still making progress is real work whatever
turn started it, so an hour-long sweep keeps its pane quiet. The exception was
tested by asking whether ANY survivor's CPU had risen -- and a poll loop's does.
So the exception swallowed the rule, `pane_child_work` was returned before the
prior-turn classification could run, and the handoff could be starved for ever.
The Director ended it by stopping the process group by hand.

Two things are needed and neither is a command-name allowlist. The probe has to
say WHICH turn a hold comes from, so that a wait behind a finished turn is
visible as such. And the wait itself has to be bounded, because a probe cannot
know how long a build should be allowed to run while the handoff can know how
long it has been waiting.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from scripts.ticket_board.notify_listener import (
    ORPHANED_PRIOR_TURN_WAITER,
    OWNER_ALREADY_ACTED,
    PRIOR_TURN_CHILD_WORK,
    STALE_PRIOR_TURN_CHILD_WORK,
    TicketBoardNotifyListener,
)
from standalone_test_runner import run_module_tests
from ticket_board_notify_listener_test import FakeConnection, queue_row
from ticket_board_stale_prior_turn_child_work_test import (
    Pane,
    TemporaryStateDir,
    build_gate,
)

#: The pids in the incident, kept so the fixture reads as the report does.
POLLING_CHILD = 3351141
SWEEP_CHILD = 6000


def polling_pane(state_dir: Path) -> Pane:
    """App's pane as it stood: turn over, one poll loop still waking.

    The child starts before the turn-end hook and wakes between the gate's two
    samples often enough to spend CPU -- which is exactly what made it look like
    work. Nothing about it is named; it is described by when it started and how
    it spends time.
    """
    pane = Pane(state_dir)
    pane.tree.start(POLLING_CHILD, detached=True, burning=False)
    child = pane.tree.living[POLLING_CHILD]
    pane.advance(60.0)
    pane.turn_ended()
    pane.advance(4200.0)

    reads = {"n": 0}
    underlying = pane.tree.read

    def waking_read():
        reads["n"] += 1
        if reads["n"] % 2 == 0:
            child.cpu += 3
        return underlying()

    pane.tree.read = waking_read
    pane.gate = build_gate(state_dir, pane.target, pane.tree)
    return pane


def test_a_waking_poll_loop_is_no_longer_read_as_this_turns_work() -> None:
    """The regression itself, at the probe.

    Before SYRD-212 this returned `pane_child_work`: the tree-wide CPU sum could
    not say whose ticks it had counted, so a waiter's and a worker's were the
    same number. The hold may still be there -- that is the bound's problem --
    but it must never again be recorded as the CURRENT turn working.
    """
    with TemporaryStateDir() as state_dir:
        pane = polling_pane(state_dir)
        busy, reason = pane.verdict()

    assert reason != "pane_child_work", (
        "a turn that ended an hour ago is not this turn's work: " + reason
    )
    assert reason in {
        PRIOR_TURN_CHILD_WORK,
        ORPHANED_PRIOR_TURN_WAITER,
        STALE_PRIOR_TURN_CHILD_WORK,
    }, reason
    del busy


def test_a_sweep_from_before_the_turn_end_still_holds_and_says_which_turn() -> None:
    """The protection SYRD-101 bought, kept, and now legible.

    A verification run started before the turn-end hook is real work and keeps
    holding. What changed is only that the record says it came from a turn that
    has already finished, which is what lets the wait behind it be bounded
    without interrupting it.
    """
    with TemporaryStateDir() as state_dir:
        pane = Pane(state_dir)
        pane.tree.start(SWEEP_CHILD, detached=True, burning=True)
        pane.advance(60.0)
        pane.turn_ended()
        pane.advance(7200.0)
        busy, reason = pane.verdict()

    assert busy is True, reason
    assert reason == PRIOR_TURN_CHILD_WORK, reason


def test_work_the_current_turn_started_is_still_named_as_such() -> None:
    """The distinction has to cut both ways, or it names nothing."""
    with TemporaryStateDir() as state_dir:
        pane = Pane(state_dir)
        pane.turn_ended()
        pane.advance(10.0)
        pane.tree.start(7000, detached=True, burning=True)
        busy, reason = pane.verdict()

    assert busy is True, reason
    assert reason == "pane_child_work", reason


class HeldPane:
    """A listener whose pane reports one reason, with a clock a test can move."""

    def __init__(self, reason: str, *, busy: bool = True) -> None:
        self.reason = reason
        self.busy = busy
        self.now = 1_000.0
        self.sent: list[tuple[str, str]] = []

    def is_working(self, target: str) -> bool:
        """The seam the listener calls: a bool, with the reason read separately."""
        return self.busy

    def last_trace(self, target: str):
        """Where the listener gets the reason from -- the gate object itself."""
        from scripts.ticket_board.notify_listener import ActivityTrace

        return ActivityTrace(self.busy, self.reason)

    def listener(self, conn: FakeConnection, **kwargs) -> TicketBoardNotifyListener:
        return TicketBoardNotifyListener(
            conninfo="dbname=test",
            sender=lambda target, message: self.sent.append((target, message)),
            activity_gate=self.is_working,
            connector=lambda *args, **more: conn,
            poll_seconds=0,
            monotonic=lambda: self.now,
            **kwargs,
        )


def test_a_handoff_waits_behind_a_finished_turn_only_for_the_bound() -> None:
    """The starvation, ended.

    The pane keeps reporting the same finished-turn hold. Within the bound the
    handoff is requeued, exactly as before. Past it the handoff goes out anyway,
    and the wait is recorded against it rather than disappearing into another
    retry.
    """
    pane = HeldPane(PRIOR_TURN_CHILD_WORK)
    conn = FakeConnection([queue_row(2842, "SYRD-211", target_role="app")])
    listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0)

    listener.listen_once(max_notifications=1)
    assert pane.sent == [], f"inside the bound it still waits: {pane.sent}"
    assert conn.requeued, "and is requeued"

    # A requeued notification is offered again on a later poll; the fake queue
    # hands out each row once, so the next attempt is staged explicitly.
    pane.now += 901.0
    conn.queue_rows = [queue_row(2842, "SYRD-211", target_role="app")]
    listener.listen_once(max_notifications=1)

    assert pane.sent, "past the bound the handoff is delivered rather than retried again"
    escalations = [
        trace for trace in conn.traces
        if trace is not None and ORPHANED_PRIOR_TURN_WAITER in [str(item) for item in trace]
    ]
    assert escalations, f"and the wait is recorded, not silent: {conn.traces}"


def test_the_current_turns_work_is_never_bounded() -> None:
    """A clock may not interrupt the turn that is actually working.

    This is the half SYRD-101 was right about, and the bound must not reach it:
    however long a current turn takes, its own work keeps its pane.
    """
    pane = HeldPane("pane_child_work")
    conn = FakeConnection([queue_row(2843, "SYRD-211", target_role="app")])
    listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0)

    listener.listen_once(max_notifications=1)
    pane.now += 86_400.0
    conn.queue_rows = [queue_row(2843, "SYRD-211", target_role="app")]
    listener.listen_once(max_notifications=1)

    assert pane.sent == [], f"a day of the current turn working still holds: {pane.sent}"


def test_a_handoff_the_owner_already_answered_is_discarded_not_delivered() -> None:
    """What actually happened next: App found SYRD-211 by itself.

    The original notification was still queued. Delivering it once the pane
    freed up would hand the same assignment over a second time, so it is dropped
    with the reason recorded.
    """
    pane = HeldPane(PRIOR_TURN_CHILD_WORK)

    class OwnerActed(FakeConnection):
        def execute(self, statement, params=None):
            text = statement if isinstance(statement, str) else str(statement)
            if "notification_trace" in text and "last_sent_at" in text:
                return _Row("2026-09-18T22:34:00+00:00")
            return super().execute(statement, params)

    class _Row:
        def __init__(self, value: str) -> None:
            self.value = value

        def fetchone(self):
            return (self.value,)

    conn = OwnerActed([queue_row(2842, "SYRD-211", target_role="app")])
    listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0)

    listener.listen_once(max_notifications=1)
    pane.now += 901.0
    conn.queue_rows = [queue_row(2842, "SYRD-211", target_role="app")]
    listener.listen_once(max_notifications=1)

    assert pane.sent == [], f"the duplicate was not delivered: {pane.sent}"
    assert any(reason == OWNER_ALREADY_ACTED for _id, reason in conn.discarded), (
        f"it was discarded, saying why: {conn.discarded}"
    )


def test_director_prior_turn_child_work_does_not_hold_or_escalate() -> None:
    """SYRD-1226: a finished turn's background command does not hold an idle Director pane.

    Starting a long test batch in the background and ending its turn to wait for
    notices is the Director's normal mode. A handoff must deliver immediately
    (0s wait) without starting the 15-minute bound, escalating, or discarding a
    legitimate return to a previously visited state.
    """
    from scripts.ticket_board import background_child, notification_activity_hold as ah

    holder = background_child.Holder(
        session=4200, pgid=4200, pid=4200, started_at=900.0,
        command="python3 tests/sweep.py", cwd="/tmp", finished_turn=True,
    )

    class PreSendPriorTurnGate(HeldPane):
        def __init__(self) -> None:
            super().__init__("hook_idle", busy=False)
            self._last = ah.ActivityTrace(False, "hook_idle")

        def is_working(self, target: str) -> bool:
            self._last = ah.ActivityTrace(self.busy, self.reason)
            return self.busy

        def pre_send_busy(self, target: str) -> bool:
            if self.busy:
                self._last = ah.ActivityTrace(True, self.reason)
                return True
            self._last = ah.ActivityTrace(True, PRIOR_TURN_CHILD_WORK)
            return True

        def last_trace(self, target: str):
            return self._last

        def child_holders(self, target: str):
            return (holder,)

    class PriorSendExists(FakeConnection):
        def execute(self, statement, params=None):
            text = statement if isinstance(statement, str) else str(statement)
            if "notification_trace" in text and "last_sent_at" in text:
                return _Row("2026-12-27T03:00:00+00:00")
            return super().execute(statement, params)

    class _Row:
        def __init__(self, value: str) -> None:
            self.value = value

        def fetchone(self):
            return (self.value,)

    pane = PreSendPriorTurnGate()
    conn = PriorSendExists([queue_row(3001, "RLG-348", target_role="director")])
    listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0)

    listener.listen_once(max_notifications=1)

    assert len(pane.sent) == 1, f"idle Director receives handoff immediately: {pane.sent}"
    assert conn.requeued == [], f"must not defer behind prior_turn_child_work: {conn.requeued}"
    assert conn.discarded == [], f"must not discard via owner_already_acted: {conn.discarded}"
    assert listener.activity_hold._prior_turn_hold_started_at == {}, (
        f"must not start a prior-turn hold timer: {listener.activity_hold._prior_turn_hold_started_at}"
    )
    assert not any(
        trace is not None and "gate_escalate" in [str(item) for item in trace]
        for trace in conn.traces
    ), f"must not record gate_escalate for Director's own background command: {conn.traces}"


def test_director_waits_only_for_active_turn_then_delivers_past_prior_turn_work() -> None:
    """SYRD-1226: a brief Director turn does not start a 15-minute wait for the next notice.

    While the Director is actively in a turn (`hook_busy`), the next notice
    waits. Once that turn ends and only the earlier background command remains
    (`prior_turn_child_work`), the notice delivers on the very next pass.
    """
    pane = HeldPane("hook_busy", busy=True)
    conn = FakeConnection([queue_row(3002, "RLG-326", target_role="director")])
    listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0)

    listener.listen_once(max_notifications=1)
    assert pane.sent == [], f"active Director turn still holds: {pane.sent}"
    assert conn.requeued, "deferred while Director is in a turn"

    # Turn ends 80s later; background command from an earlier turn is still active.
    pane.now += 80.0
    pane.reason = PRIOR_TURN_CHILD_WORK
    pane.busy = True
    conn.queue_rows = [queue_row(3002, "RLG-326", target_role="director")]
    listener.listen_once(max_notifications=1)

    assert len(pane.sent) == 1, f"delivers immediately after active turn ends: {pane.sent}"
    assert listener.activity_hold._prior_turn_hold_started_at == {}


def test_director_current_turn_child_work_still_holds() -> None:
    """SYRD-1226: current-turn child work (`pane_child_work`) still holds the Director."""
    pane = HeldPane("pane_child_work", busy=True)
    conn = FakeConnection([queue_row(3003, "RLG-349", target_role="director")])
    listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0)

    listener.listen_once(max_notifications=1)
    pane.now += 86_400.0
    conn.queue_rows = [queue_row(3003, "RLG-349", target_role="director")]
    listener.listen_once(max_notifications=1)

    assert pane.sent == [], f"current-turn child work still holds Director: {pane.sent}"


def test_real_gate_director_nested_session_sweep_vs_current_work_and_app() -> None:
    """SYRD-1226: real PaneActivityGate + real listener with a nested-session sweep tree.

    `tests/sweep.py` starts each suite in a new session (`start_new_session=True`,
    `bwrap --new-session`), which can spawn further sessions (`postgres`) after
    `trusted_idle_at`.
    - For `director`, those nested sessions under a finished turn's detached
      runner classify as `prior_turn_child_work` and deliver immediately
      (whether burning CPU or quiet).
    - A new command started directly under the Director's provider after
      `trusted_idle_at` still classifies as `pane_child_work` and holds.
    - For `app`, the same nested-session sweep still classifies as
      `pane_child_work` and holds past the 15-minute bound.
    """
    import subprocess
    from scripts.ticket_board.notify_listener import PaneHookStateStore
    from scripts.ticket_board.pane_activity_gate import PaneActivityGate
    from ticket_board_stale_prior_turn_child_work_test import (
        QUIET_PANE,
        constant_cursor_runner,
        targeted_capture_runner,
    )

    def run_case(role: str, *, burning: bool, with_current_cmd: bool = False) -> tuple[str, list[tuple[str, str]]]:
        with TemporaryStateDir() as state_dir:
            now = [1_800_000_000.0]
            probe = PaneActivityGate(state_store=PaneHookStateStore(state_dir))
            target = probe.role_targets[role]
            ticks = [0]

            def read_table():
                if burning:
                    ticks[0] += 5
                rows = [
                    # (pid, ppid, cpu_ticks, session, started_at)
                    (100, 1, 0, 100, 1_800_000_000.0 - 120.0),         # pane shell
                    (101, 100, 0, 100, 1_800_000_000.0 - 110.0),       # provider (same session)
                    (200, 101, 0, 200, 1_800_000_000.0 - 20.0),        # sweep.py (detached, pre-idle)
                    (201, 200, 0, 201, 1_800_000_000.0 + 10.0),        # bwrap --new-session (post-idle)
                    (202, 201, ticks[0], 202, 1_800_000_000.0 + 11.0), # postgres in nested session
                ]
                if with_current_cmd:
                    rows.append((300, 101, ticks[0], 300, 1_800_000_000.0 + 15.0))
                return tuple(rows)

            gate = PaneActivityGate(
                state_store=PaneHookStateStore(state_dir),
                cursor_position_runner=constant_cursor_runner(),
                capture_pane_runner=targeted_capture_runner(target, QUIET_PANE),
                pane_pid_runner=lambda *a, **k: subprocess.CompletedProcess([], 0, stdout="100\n"),
                process_table_reader=read_table,
                child_work_sample_delay_seconds=0.0,
                director_startup_hold_seconds=0.0,
                wall_time=lambda: now[0],
                monotonic=lambda: now[0],
                sleeper=lambda _s: None,
            )
            gate.state_store.write(target, "busy", source="claude.UserPromptSubmit", now=now[0] - 30.0)
            gate.pre_send_busy(target)
            gate.state_store.write(target, "idle", source="claude.Stop", now=now[0])
            now[0] += 30.0

            sent: list[tuple[str, str]] = []
            conn = FakeConnection([queue_row(3010, "RLG-350", target_role=role)])
            listener = TicketBoardNotifyListener(
                conninfo="dbname=test",
                sender=lambda t, m: sent.append((t, m)),
                activity_gate=gate.is_working,
                connector=lambda *a, **k: conn,
                poll_seconds=0,
                pre_send_recheck_delay_seconds=0,
                prior_turn_hold_max_seconds=900.0,
                submission_confirm_seconds=0.0,
                monotonic=lambda: now[0],
            )
            listener.listen_once(max_notifications=1)
            reason = gate.last_trace(target).reason
            if not sent and role != "director":
                # Confirm non-director still holds even past the 15-minute bound.
                now[0] += 901.0
                conn.queue_rows = [queue_row(3010, "RLG-350", target_role=role)]
                listener.listen_once(max_notifications=1)
            return reason, sent

    reason, sent = run_case("director", burning=True)
    assert reason == "pane_child_work", f"raw gate trace is still pane_child_work for nested sessions: {reason}"
    assert len(sent) == 1, f"director busy sweep must deliver on first pass: {sent}"

    reason, sent = run_case("director", burning=False)
    assert reason == "pane_child_work", f"raw gate trace is still pane_child_work for quiet nested sessions: {reason}"
    assert len(sent) == 1, f"director quiet sweep must deliver on first pass: {sent}"

    reason, sent = run_case("director", burning=True, with_current_cmd=True)
    assert reason == "pane_child_work", f"director current-turn cmd must stay pane_child_work: {reason}"
    assert sent == [], f"director current-turn cmd must still hold: {sent}"

    reason, sent = run_case("app", burning=True)
    assert reason == "pane_child_work", f"app nested-session sweep must stay pane_child_work: {reason}"
    assert sent == [], f"app nested-session sweep must still hold past bound: {sent}"


def _owned_lease_connection(
    rows: list,
    *,
    leases: dict[str, tuple[str, str, str]],
    active_by_role: dict[str, str],
    deadlines: dict[str, float] | None = None,
) -> FakeConnection:
    """FakeConnection answering `execution_leases` and `serial_focus` queries (SYRD-1295)."""

    class _Result:
        def __init__(self, data) -> None:
            self._data = data

        def fetchone(self):
            if isinstance(self._data, list):
                return self._data[0] if self._data else None
            return self._data

        def fetchall(self):
            return list(self._data) if isinstance(self._data, list) else []

    class OwnedLeaseConn(FakeConnection):
        def execute(self, statement, params=None):
            text = statement if isinstance(statement, str) else str(statement)
            if "to_regclass('ticket_board.execution_leases')" in text:
                return _Result((True,))
            if "to_regclass('ticket_board.serial_focus')" in text:
                return _Result((True,))
            if "FROM ticket_board.serial_focus" in text:
                role = params[0] if params else ""
                active = active_by_role.get(role)
                if isinstance(active, tuple):
                    return _Result(active)
                return _Result((active, None) if active else None)
            if "FROM ticket_board.execution_leases" in text and "JOIN ticket_board.tickets" in text:
                role = params[0] if params else ""
                keys = set(params[1] or ()) if params and len(params) > 1 else set()
                matched = [
                    (tid, state, assignee)
                    for key, (tid, state, assignee) in leases.items()
                    if key in keys and assignee == role
                ]
                return _Result(matched)
            if "SELECT child, ticket_id FROM ticket_board.execution_leases WHERE child = ANY" in text:
                keys = set(params[0] or ()) if params else set()
                return _Result([(key, tid) for key, (tid, _state, _assignee) in leases.items() if key in keys])
            if "SELECT id, state, assignee FROM ticket_board.tickets WHERE id = ANY" in text:
                wanted = set(params[0] or ()) if params else set()
                seen: dict[str, tuple[str, str, str]] = {}
                for tid, state, assignee in leases.values():
                    if tid in wanted:
                        seen[tid] = (tid, state, assignee)
                return _Result(list(seen.values()))
            if "FROM ticket_board.execution_leases" in text and "deadline" in text:
                keys = set(params[0] or ()) if params else set()
                matched = [(dl,) for key, dl in (deadlines or {}).items() if key in keys]
                return _Result(matched)
            return super().execute(statement, params)

    return OwnedLeaseConn(rows)


class _ChildHoldPane(HeldPane):
    """HeldPane that attaches `ChildHoldTrace` holders (and optionally exercises `pre_send_busy`)."""

    def __init__(self, reason: str, holders: tuple, *, busy: bool = True, pre_send_reason: str | None = None) -> None:
        super().__init__(reason, busy=busy)
        self.holders = holders
        self.pre_send_reason = pre_send_reason
        self._last_busy = busy
        self._last_reason = reason

    def is_working(self, target: str) -> bool:
        self._last_busy = self.busy
        self._last_reason = self.reason
        return self.busy

    def pre_send_busy(self, target: str) -> bool:
        if self.pre_send_reason is not None:
            self._last_busy = False
            self._last_reason = self.pre_send_reason
            return False
        return self.is_working(target)

    def last_trace(self, target: str):
        from scripts.ticket_board.notification_activity_hold import ActivityTrace, ChildHoldTrace

        if self._last_busy and self.holders:
            return ChildHoldTrace(True, self._last_reason, "", self.holders)
        return ActivityTrace(self._last_busy, self._last_reason)

    def child_holders(self, target: str):
        return self.holders


def test_active_ticket_handoff_past_other_owned_ticket_run_with_and_without_deadline() -> None:
    """SYRD-1295: idle role with a finished turn's run of ticket A receives active ticket B after 15 min.

    Applies both with a declared hard deadline on A's run and without one, and
    for both cycling (`prior_turn_child_work`) and quiet (`stale_prior_turn_child_work`
    elevated by `_owned_leftovers`) runs. The running command is untouched.
    """
    from scripts.ticket_board import background_child

    holder_a = background_child.Holder(
        session=5100, pgid=5100, pid=5100, started_at=900.0,
        command="switchyard-bounded --deadline 9h -- tests/sweep.py",
        cwd="/tmp/syrd-100", finished_turn=True,
    )
    for label, deadlines, pre_send_reason in (
        ("with_deadline", {holder_a.key: 1_000.0 + 9 * 3600}, None),
        ("without_deadline", {}, None),
        ("quiet_owned_leftover", {holder_a.key: 1_000.0 + 9 * 3600}, STALE_PRIOR_TURN_CHILD_WORK),
    ):
        pane = _ChildHoldPane(
            "hook_idle" if pre_send_reason else PRIOR_TURN_CHILD_WORK,
            (holder_a,),
            busy=pre_send_reason is None,
            pre_send_reason=pre_send_reason,
        )
        conn = _owned_lease_connection(
            [queue_row(4001, "SYRD-200", target_role="app")],
            leases={holder_a.key: ("SYRD-100", "in_progress", "app")},
            active_by_role={"app": "SYRD-200"},
            deadlines=deadlines,
        )
        listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0, pre_send_recheck_delay_seconds=0)

        # Inside the 15-minute bound: still held and requeued.
        listener.listen_once(max_notifications=1)
        assert pane.sent == [], f"{label}: inside bound must hold: {pane.sent}"
        assert conn.requeued, f"{label}: inside bound must requeue"

        # Past the 15-minute bound: delivered and recorded as orphaned_prior_turn_waiter.
        pane.now += 901.0
        conn.queue_rows = [queue_row(4001, "SYRD-200", target_role="app")]
        listener.listen_once(max_notifications=1)

        assert len(pane.sent) == 1, f"{label}: past bound active ticket B must be delivered: {pane.sent}"
        body = pane.sent[0][1]
        assert "SYRD-100" in body and "not stopped" in body and "Do not work in its worktree" in body, (
            f"{label}: delivered handoff must carry SYRD-1247 note naming SYRD-100: {body!r}"
        )
        assert "waiting in your queue behind SYRD-200" in body, (
            f"{label}: delivered handoff must say SYRD-100 waits behind SYRD-200: {body!r}"
        )
        assert any(
            trace is not None and ORPHANED_PRIOR_TURN_WAITER in [str(item) for item in trace]
            for trace in conn.traces
        ), f"{label}: escalation must record {ORPHANED_PRIOR_TURN_WAITER}: {conn.traces}"


def test_notice_about_running_ticket_or_non_active_or_non_handoff_stays_held() -> None:
    """SYRD-1295 / SYRD-984: notices about A, non-active tickets, non-handoffs, and mixed holders stay held."""
    from scripts.ticket_board import background_child

    holder_a = background_child.Holder(
        session=5200, pgid=5200, pid=5200, started_at=900.0,
        command="python3 tests/sweep.py", cwd="/tmp/syrd-100", finished_turn=True,
    )
    holder_b = background_child.Holder(
        session=5201, pgid=5201, pid=5201, started_at=905.0,
        command="python3 tests/sweep.py", cwd="/tmp/syrd-200", finished_turn=True,
    )
    cases = (
        ("handoff_about_A", "SYRD-100", "app", "transition", (holder_a,), {holder_a.key: ("SYRD-100", "in_progress", "app")}, {"app": "SYRD-100"}),
        ("comment_about_A", "SYRD-100", "app", "ticket_update", (holder_a,), {holder_a.key: ("SYRD-100", "in_progress", "app")}, {"app": "SYRD-200"}),
        ("comment_about_active_B", "SYRD-200", "app", "ticket_update", (holder_a,), {holder_a.key: ("SYRD-100", "in_progress", "app")}, {"app": "SYRD-200"}),
        ("non_active_B_for_implementer", "SYRD-200", "app", "transition", (holder_a,), {holder_a.key: ("SYRD-100", "in_progress", "app")}, {"app": "SYRD-100"}),
        ("reviewer_with_no_serial_focus", "SYRD-200", "audit", "transition", (holder_a,), {holder_a.key: ("SYRD-100", "audit", "audit")}, {}),
        ("mixed_holders_including_active_B", "SYRD-200", "app", "transition", (holder_a, holder_b), {holder_a.key: ("SYRD-100", "in_progress", "app"), holder_b.key: ("SYRD-200", "in_progress", "app")}, {"app": "SYRD-200"}),
    )
    for label, tid, role, kind, holders, leases, active_by_role in cases:
        pane = _ChildHoldPane(PRIOR_TURN_CHILD_WORK, holders)
        conn = _owned_lease_connection(
            [queue_row(4010, tid, target_role=role, kind=kind)],
            leases=leases,
            active_by_role=active_by_role,
        )
        listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0)
        listener.listen_once(max_notifications=1)
        pane.now += 86_400.0
        conn.queue_rows = [queue_row(4010, tid, target_role=role, kind=kind)]
        listener.listen_once(max_notifications=1)
        assert pane.sent == [], f"{label}: must remain held past bound: {pane.sent}"


def test_active_ticket_handoff_stays_held_while_turn_is_under_way() -> None:
    """SYRD-1295: a role in the middle of a turn is never typed into, even for its active ticket."""
    from scripts.ticket_board import background_child

    holder_current = background_child.Holder(
        session=5300, pgid=5300, pid=5300, started_at=1_005.0,
        command="python3 tests/sweep.py", cwd="/tmp/syrd-100", finished_turn=False,
    )
    for reason in ("hook_busy", "pane_child_work"):
        pane = _ChildHoldPane(reason, (holder_current,))
        conn = _owned_lease_connection(
            [queue_row(4020, "SYRD-200", target_role="app")],
            leases={holder_current.key: ("SYRD-100", "in_progress", "app")},
            active_by_role={"app": "SYRD-200"},
        )
        listener = pane.listener(conn, prior_turn_hold_max_seconds=900.0)
        listener.listen_once(max_notifications=1)
        pane.now += 86_400.0
        conn.queue_rows = [queue_row(4020, "SYRD-200", target_role="app")]
        listener.listen_once(max_notifications=1)
        assert pane.sent == [], f"{reason}: active turn must keep holding: {pane.sent}"


def test_nested_session_other_ticket_leases_guards() -> None:
    """SYRD-1295: every guard in `_finished_turn_other_ticket_leases` is required and tested.

    Covers:
    1. Positive: finished-turn detached runner spawning a nested session leased
       to another owned ticket (SYRD-100) allows active ticket SYRD-200 past
       the 15-minute bound.
    2. Own ticket: a nested-session run for the ticket the notice is about
       (SYRD-100) returns [] and keeps holding.
    3. Unleased holder: a second nested-session holder with no open lease
       returns [] and keeps holding.
    4. Current-turn command: a command started after `trusted_idle_at` directly
       under the provider — even with an open lease for another ticket —
       returns [] and keeps holding.
    """
    import subprocess
    from scripts.ticket_board import background_child
    from scripts.ticket_board.notification_activity_hold import ChildHoldTrace
    from scripts.ticket_board.notify_listener import PaneHookStateStore
    from scripts.ticket_board.pane_activity_gate import PaneActivityGate
    from ticket_board_stale_prior_turn_child_work_test import (
        QUIET_PANE,
        constant_cursor_runner,
        targeted_capture_runner,
    )

    class _NestedLeaseResult:
        def __init__(self, rows, columns=None) -> None:
            self._rows = rows
            from types import SimpleNamespace
            self.description = [SimpleNamespace(name=c) for c in (columns or ())]

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return list(self._rows)

    class _NestedLeaseConn(FakeConnection):
        def __init__(self, queue_rows, *, lease_rows, tickets, active_ticket) -> None:
            super().__init__(queue_rows)
            self._lease_rows = lease_rows
            self._tickets = tickets
            self._active_ticket = active_ticket

        def execute(self, statement, params=None):
            text = statement if isinstance(statement, str) else str(statement)
            if "to_regclass('ticket_board.execution_leases')" in text:
                return _NestedLeaseResult([(True,)])
            if "to_regclass('ticket_board.serial_focus')" in text:
                return _NestedLeaseResult([(True,)])
            if "FROM ticket_board.serial_focus" in text:
                return _NestedLeaseResult([(self._active_ticket,)])
            if "SELECT child, ticket_id, pid, start_ticks, evidence, ended_at FROM ticket_board.execution_leases" in text:
                return _NestedLeaseResult(
                    self._lease_rows,
                    columns=("child", "ticket_id", "pid", "start_ticks", "evidence", "ended_at"),
                )
            if "SELECT id, state, assignee FROM ticket_board.tickets WHERE id = ANY" in text:
                wanted = set(params[0] or ()) if params else set()
                matched = [row for row in self._tickets if row[0] in wanted]
                return _NestedLeaseResult(matched, columns=("id", "state", "assignee"))
            return super().execute(statement, params)

    def run_case(
        *,
        ticket_id: str,
        active_ticket: str,
        kind: str = "transition",
        extra_unleased: bool = False,
        current_turn_leased: bool = False,
    ) -> tuple[list[str], list[tuple[str, str]]]:
        with TemporaryStateDir() as state_dir:
            base_now = 1_800_000_000.0
            now = [base_now]
            probe = PaneActivityGate(state_store=PaneHookStateStore(state_dir))
            target = probe.role_targets["app"]
            ticks = [0]

            def read_table():
                ticks[0] += 5
                rows = [
                    # (pid, ppid, cpu_ticks, session, started_at)
                    (100, 1, 0, 100, base_now - 120.0),      # pane shell
                    (101, 100, 0, 100, base_now - 110.0),    # provider (pane session)
                ]
                if current_turn_leased:
                    # Command started AFTER turn end directly under provider, leased to SYRD-100.
                    rows.append((300, 101, ticks[0], 300, base_now + 15.0))
                else:
                    # Finished-turn detached runner (pid 200) spawning nested session (pid 201).
                    rows.append((200, 101, 0, 200, base_now - 20.0))
                    rows.append((201, 200, ticks[0], 201, base_now + 10.0))
                if extra_unleased:
                    # Second finished-turn detached runner (pid 210) with nested session (pid 211), NO lease.
                    rows.append((210, 101, 0, 210, base_now - 25.0))
                    rows.append((211, 210, ticks[0], 211, base_now + 12.0))
                return tuple(rows)

            gate = PaneActivityGate(
                state_store=PaneHookStateStore(state_dir),
                cursor_position_runner=constant_cursor_runner(),
                capture_pane_runner=targeted_capture_runner(target, QUIET_PANE),
                pane_pid_runner=lambda *a, **k: subprocess.CompletedProcess([], 0, stdout="100\n"),
                process_table_reader=read_table,
                child_work_sample_delay_seconds=0.0,
                director_startup_hold_seconds=0.0,
                wall_time=lambda: now[0],
                monotonic=lambda: now[0],
                sleeper=lambda _s: None,
            )
            fake_proc = state_dir / "proc"
            for fake_pid, fake_ppid, fake_sess in ((200, 101, 200), (201, 200, 201), (210, 101, 210), (211, 210, 211), (300, 101, 300)):
                pdir = fake_proc / str(fake_pid)
                pdir.mkdir(parents=True, exist_ok=True)
                # /proc/<pid>/stat: field 22 (0-indexed 19 after comm) is start_ticks = 12345.
                (pdir / "stat").write_text(
                    f"{fake_pid} (python3) S {fake_ppid} {fake_sess} {fake_sess} 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 12345 0 0\n",
                    encoding="utf-8",
                )
            gate.proc_root = fake_proc
            gate.state_store.write(target, "busy", source="claude.UserPromptSubmit", now=base_now - 30.0)
            gate.pre_send_busy(target)
            gate.state_store.write(target, "idle", source="claude.Stop", now=base_now)
            now[0] = base_now + 30.0

            if current_turn_leased:
                lease_holder = background_child.Holder(
                    session=300, pgid=300, pid=300, started_at=base_now + 15.0,
                    command="python3 tests/sweep.py", cwd="/tmp", finished_turn=False,
                )
                holders = (lease_holder,)
                lease_rows = [(lease_holder.key, "SYRD-100", 300, 12345, {}, None)]
            else:
                outer = background_child.Holder(
                    session=200, pgid=200, pid=200, started_at=base_now - 20.0,
                    command="python3 tests/sweep.py", cwd="/tmp", finished_turn=True,
                )
                nested = background_child.Holder(
                    session=201, pgid=201, pid=201, started_at=base_now + 10.0,
                    command="python3 suite.py", cwd="/tmp", finished_turn=False,
                )
                holders_list = [nested]
                if extra_unleased:
                    holders_list.append(
                        background_child.Holder(
                            session=211, pgid=211, pid=211, started_at=base_now + 12.0,
                            command="python3 mystery.py", cwd="/tmp", finished_turn=False,
                        )
                    )
                holders = tuple(holders_list)
                lease_rows = [(outer.key, "SYRD-100", 200, 12345, {}, None)]

            tickets = [
                ("SYRD-100", "in_progress", "app"),
                ("SYRD-200", "in_progress", "app"),
            ]
            sent: list[tuple[str, str]] = []
            conn = _NestedLeaseConn(
                [queue_row(4030, ticket_id, target_role="app", kind=kind)],
                lease_rows=lease_rows,
                tickets=tickets,
                active_ticket=active_ticket,
            )
            listener = TicketBoardNotifyListener(
                conninfo="dbname=test",
                sender=lambda t, m: sent.append((t, m)),
                activity_gate=gate.is_working,
                connector=lambda *a, **k: conn,
                poll_seconds=0,
                pre_send_recheck_delay_seconds=0,
                prior_turn_hold_max_seconds=900.0,
                submission_confirm_seconds=0.0,
                monotonic=lambda: now[0],
            )
            trace = ChildHoldTrace(True, "pane_child_work", "", holders)
            direct = listener.activity_hold._finished_turn_other_ticket_leases(
                conn, "app", target, ticket_id, trace, holders
            )

            listener.listen_once(max_notifications=1)
            now[0] += 901.0
            conn.queue_rows = [queue_row(4030, ticket_id, target_role="app", kind=kind)]
            listener.listen_once(max_notifications=1)
            return direct, sent

    # 1. Positive: finished-turn nested session for SYRD-100 allows active SYRD-200 past bound.
    direct, sent = run_case(ticket_id="SYRD-200", active_ticket="SYRD-200")
    assert direct == ["SYRD-100"], f"positive nested-session case must return ['SYRD-100']: {direct}"
    assert len(sent) == 1, f"positive nested-session case must deliver past bound: {sent}"

    # 2. Own ticket: notice about SYRD-100 behind SYRD-100's own nested run must return [] and hold.
    direct, sent = run_case(ticket_id="SYRD-100", active_ticket="SYRD-100")
    assert direct == [], f"own-ticket nested-session run must return []: {direct}"
    assert sent == [], f"own-ticket nested-session run must stay held: {sent}"

    # 3. Unleased holder alongside leased holder must return [] and hold.
    direct, sent = run_case(ticket_id="SYRD-200", active_ticket="SYRD-200", extra_unleased=True)
    assert direct == [], f"unleased nested-session holder must return []: {direct}"
    assert sent == [], f"unleased nested-session holder must stay held: {sent}"

    # 4. Current-turn command (started after trusted_idle_at) even with an open lease for SYRD-100 must return [] and hold.
    direct, sent = run_case(ticket_id="SYRD-200", active_ticket="SYRD-200", current_turn_leased=True)
    assert direct == [], f"current-turn leased command must return []: {direct}"
    assert sent == [], f"current-turn leased command must stay held: {sent}"

    # 5. Non-active ticket handoff past another ticket's nested-session run must stay held.
    _direct, sent = run_case(ticket_id="SYRD-200", active_ticket="SYRD-100")
    assert sent == [], f"non-active ticket handoff past nested-session run must stay held: {sent}"

    # 6. Non-handoff notice (ticket_update) for active ticket past another ticket's nested-session run must stay held.
    _direct, sent = run_case(ticket_id="SYRD-200", active_ticket="SYRD-200", kind="ticket_update")
    assert sent == [], f"non-handoff notice past nested-session run must stay held: {sent}"


def main() -> int:
    # The listener dead-letters a notification whose tmux target is absent, long
    # before the activity gate is consulted. These cases are about the gate and
    # the bound, so the pane is asserted to exist, exactly as the listener's own
    # suite does.
    from scripts.ticket_board import notify_listener

    real_exists = notify_listener.tmux_target_exists
    notify_listener.tmux_target_exists = lambda _target: True  # type: ignore[assignment]
    try:
        run_module_tests(globals())
    finally:
        notify_listener.tmux_target_exists = real_exists  # type: ignore[assignment]
    print("ticket_board_orphaned_prior_turn_waiter_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
