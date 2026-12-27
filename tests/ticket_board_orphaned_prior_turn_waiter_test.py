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
