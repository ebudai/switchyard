"""A turn end starts the next round at once (SYRD-1109).

A runtime's Stop hook writes the pane's state file the moment a turn ends. While the listener waits it looks at those
files, and a turn end frees that role's waiting notices and ends the wait. The round that follows delivers them in its
usual order: it first records what the finished turn changed (leases, reports, replaced notices), which a delivery
made ahead of it would not have seen. The pane gate still decides every delivery.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import time
from typing import Any, Iterator

from .pane_activity_gate import IDLE_TURN_END_SOURCES

#: How often the wait looks at the hook files.
LOOK_SECONDS = 0.5
#: A round slower than this is worth a line in the log: nothing is waited on for that long on purpose.
SLOW_ROUND_SECONDS = 30.0
#: Steps shorter than this are folded together as `other` in the slow-round line (SYRD-1287).
SMALL_STEP_SECONDS = 0.5


def begin_round(listener: Any) -> None:
    """Start recording step durations for the current listener round (SYRD-1287)."""
    listener._round_steps = {}


def start_step(listener: Any) -> float | None:
    """Return a monotonic start timestamp when the listener is tracking round steps."""
    return time.monotonic() if listener.__dict__.get("_round_steps") is not None else None


def finish_step(listener: Any, name: str, started: float | None) -> None:
    """Add the elapsed time since `started` to `name` in the current round."""
    if started is None:
        return
    steps = listener.__dict__.get("_round_steps")
    if steps is not None:
        steps[name] = steps.get(name, 0.0) + (time.monotonic() - started)


@contextlib.contextmanager
def step(listener: Any, name: str) -> Iterator[None]:
    """Time one step of the current round if the listener is tracking steps (SYRD-1287)."""
    started = start_step(listener)
    try:
        yield
    finally:
        finish_step(listener, name, started)


def run_steps(listener: Any, steps: list[tuple[str, Any]]) -> None:
    """Run `(name, callable)` pairs in order, timing each in the current round (SYRD-1287)."""
    for name, fn in steps:
        with step(listener, name):
            fn()


def _format_round_steps(steps: dict[str, float] | None, elapsed: float) -> str:
    if not steps:
        return ""
    big = sorted(
        ((name, secs) for name, secs in steps.items() if secs >= SMALL_STEP_SECONDS),
        key=lambda item: (-item[1], item[0]),
    )
    small = sum(secs for secs in steps.values() if secs < SMALL_STEP_SECONDS)
    unmeasured = max(0.0, elapsed - sum(steps.values()))
    if unmeasured >= SMALL_STEP_SECONDS:
        big.append(("unmeasured", unmeasured))
        big.sort(key=lambda item: (-item[1], item[0]))
    else:
        small += unmeasured
    parts = [f"{name} {secs:.1f}s" for name, secs in big]
    if small >= 0.05:
        parts.append(f"other {small:.1f}s")
    if not parts:
        return ""
    return f" ({', '.join(parts)})"


def _ended(listener: Any) -> dict[str, str]:
    """Each role whose turn has ended since this was last asked, and when."""
    store = getattr(getattr(listener.activity_gate, "__self__", None), "state_store", None)
    if store is None:
        return {}
    since = listener.__dict__.setdefault("_turns_ended_before", time.time())
    seen = listener.__dict__.setdefault("_turn_end_by_role", {})
    ended: dict[str, str] = {}
    for role, target in listener.role_targets.items():
        state = store.read(target)
        if (state is None or state.state != "idle" or state.source not in IDLE_TURN_END_SOURCES
                or state.updated_at <= seen.get(role, since)):
            continue
        seen[role] = state.updated_at
        ended[role] = datetime.fromtimestamp(state.updated_at, timezone.utc).isoformat()
    return ended


def wait(listener: Any, conn: Any) -> bool:
    """Wait for the board's NOTIFY, the next due time or a turn end; true when there is a reason for another round."""
    started = listener.__dict__.get("_round_started")
    steps = listener.__dict__.pop("_round_steps", None)
    if started is not None:
        elapsed = time.monotonic() - started
        if elapsed > SLOW_ROUND_SECONDS:
            listener.logger.warning(
                "Listener round took %.0fs: notices waited that long for it%s",
                elapsed,
                _format_round_steps(steps, elapsed),
            )
    deadline = time.monotonic() + listener._wait_timeout_seconds(conn)
    try:
        while True:
            left = max(deadline - time.monotonic(), 0.0)
            if next(iter(conn.notifies(timeout=min(left, LOOK_SECONDS), stop_after=1)), None) is not None:
                return True
            ended = _ended(listener)
            if ended:
                listener.idle_nudges._reset_busy_backoff_for_idle_roles(conn, ended)
                return True
            if left <= LOOK_SECONDS or listener.stop_event.is_set():
                return False
    finally:
        listener._round_started = time.monotonic()
