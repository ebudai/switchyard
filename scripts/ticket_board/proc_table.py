"""Full and single-pid `/proc` readers and sweep-local sample sharing (SYRD-1263)."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterator, Sequence


def _ticks_per_second() -> float:
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except (ValueError, OSError, AttributeError):
        return 0.0


def parse_proc_stat(
    pid: int,
    stat: str,
    boot: float,
    ticks_per_second: float,
) -> tuple[int, int, int, int, float] | None:
    """Parse `/proc/<pid>/stat` into `(pid, ppid, cpu_ticks, session, started_at)`."""
    close = stat.rfind(")")
    if close < 0:
        return None
    fields = stat[close + 2 :].split()
    if len(fields) < 13:
        return None
    # A start time of 0.0 means unknown, not old -- guessing the other way would
    # let an unreadable process be dismissed as somebody else's leftovers (SYRD-101).
    started_at = 0.0
    if boot > 0 and ticks_per_second > 0 and len(fields) >= 20:
        try:
            started_at = boot + int(fields[19]) / ticks_per_second
        except ValueError:
            started_at = 0.0
    try:
        return (
            pid,
            int(fields[1]),
            int(fields[11]) + int(fields[12]),
            int(fields[3]),
            started_at,
        )
    except ValueError:
        return None


def read_process_row(
    pid: int,
    proc_root: Path = Path("/proc"),
    *,
    boot: float | None = None,
    ticks_per_second: float | None = None,
) -> tuple[int, int, int, int, float] | None:
    """`(pid, ppid, cpu_ticks, session, started_at)` for one process, or None when absent."""
    from . import notify_listener as listener

    try:
        stat = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    boot_s = listener._boot_time_epoch_seconds(proc_root) if boot is None else boot
    tps = _ticks_per_second() if ticks_per_second is None else ticks_per_second
    return parse_proc_stat(pid, stat, boot_s, tps)


def read_process_table(
    proc_root: Path = Path("/proc"),
    *,
    boot: float | None = None,
) -> tuple[tuple[int, int, int, int, float], ...]:
    """`(pid, ppid, cpu_ticks, session, start time)` for every visible process."""
    from . import notify_listener as listener

    rows: list[tuple[int, int, int, int, float]] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return ()
    boot_s = listener._boot_time_epoch_seconds(proc_root) if boot is None else boot
    ticks_per_second = _ticks_per_second()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        row = parse_proc_stat(int(entry.name), stat, boot_s, ticks_per_second)
        if row is not None:
            rows.append(row)
    return tuple(rows)


class SweepTableCache:
    """Coalesce fresh full process-table readings across threads of one `pane_sweep` (SYRD-1263).

    All panes in a sweep take their first sample (`slot=0`) together and their second sample (`slot=1`)
    together after the sample delay. Each slot coalesces concurrent reads within `coalesce_seconds`,
    and `slot=1` always requires a reading taken at or after the calling thread's `slot=0` reading.
    """

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        coalesce_seconds: float = 0.25,
    ) -> None:
        self._lock = threading.Lock()
        self._monotonic = monotonic
        self._coalesce_seconds = max(0.0, coalesce_seconds)
        self._slots: dict[int, tuple[float, tuple[Sequence[Any], ...]]] = {}

    def sample(
        self,
        reader: Callable[[], Sequence[Sequence[Any]]],
        *,
        slot: int,
        not_before: float = 0.0,
    ) -> tuple[float, Sequence[Sequence[Any]]]:
        with self._lock:
            now = self._monotonic()
            cached = self._slots.get(slot)
            if (
                cached is not None
                and cached[0] >= not_before
                and (now - cached[0]) <= self._coalesce_seconds
            ):
                return cached
            table = tuple(reader())
            taken_at = self._monotonic()
            self._slots[slot] = (taken_at, table)
            return taken_at, table


_SWEEP_LOCAL = threading.local()


@contextlib.contextmanager
def use_sweep_cache(cache: SweepTableCache) -> Iterator[None]:
    """Bind `cache` to the current sweep worker thread for one pane check."""
    prev_cache = getattr(_SWEEP_LOCAL, "cache", None)
    prev_slot = getattr(_SWEEP_LOCAL, "slot", 0)
    prev_first_at = getattr(_SWEEP_LOCAL, "first_at", 0.0)
    _SWEEP_LOCAL.cache = cache
    _SWEEP_LOCAL.slot = 0
    _SWEEP_LOCAL.first_at = 0.0
    try:
        yield
    finally:
        _SWEEP_LOCAL.cache = prev_cache
        _SWEEP_LOCAL.slot = prev_slot
        _SWEEP_LOCAL.first_at = prev_first_at


def sample_for_current_thread(reader: Callable[[], Sequence[Sequence[Any]]]) -> Sequence[Sequence[Any]]:
    """Use the active sweep cache if this thread is inside `pane_sweep`; otherwise call `reader()` fresh."""
    cache: SweepTableCache | None = getattr(_SWEEP_LOCAL, "cache", None)
    if cache is None:
        return reader()
    slot = getattr(_SWEEP_LOCAL, "slot", 0)
    not_before = getattr(_SWEEP_LOCAL, "first_at", 0.0) if slot > 0 else 0.0
    taken_at, table = cache.sample(reader, slot=slot, not_before=not_before)
    if slot == 0:
        _SWEEP_LOCAL.first_at = taken_at
    _SWEEP_LOCAL.slot = slot + 1
    return table
