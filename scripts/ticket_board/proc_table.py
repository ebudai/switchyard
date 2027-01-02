"""Full and single-pid `/proc` readers and sweep-local sample sharing (SYRD-1263)."""

from __future__ import annotations

import contextlib
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterator, Sequence


#: The /proc this machine's clocks describe. Any other root is a recorded or made-up one, and its `stat` is all it has.
REAL_PROC = Path("/proc")
#: Two measurements of one boot closer than this are the same one; further apart, the wall clock has been set.
SAME_BOOT_SECONDS = 0.02
#: (kernel's whole second, the value given out), so start times do not move from one reading to the next.
_kept_boot = (0.0, 0.0)


def _measured_boot_time() -> float:
    """Now less the time since boot. The boot clock is read on both sides of the wall clock, and the closest pair
    taken, so a preemption between the readings cannot move the answer."""
    best = (float("inf"), 0.0)
    for _ in range(5):
        before = time.clock_gettime(time.CLOCK_BOOTTIME)
        wall = time.clock_gettime(time.CLOCK_REALTIME)
        after = time.clock_gettime(time.CLOCK_BOOTTIME)
        best = min(best, (after - before, wall - (before + after) / 2))
        if best[0] < 0.001:
            break
    return best[1]


def precise_boot_time(whole: float) -> float:
    """The boot time with its fraction, given `btime`, which the kernel cuts to whole seconds (SYRD-1331).

    Cut off, it makes every process look up to a second older than it is. Always within the second `btime` names,
    so that second can be had back from it; `btime` itself when the clocks here do not describe that boot.
    """
    global _kept_boot
    try:
        measured = _measured_boot_time()
    except (AttributeError, OSError):
        return whole
    if not whole - 0.01 <= measured < whole + 1.01:
        return whole
    measured = min(max(measured, whole), whole + 0.999999)
    kept_whole, kept = _kept_boot
    if kept_whole == whole and abs(kept - measured) < SAME_BOOT_SECONDS:
        return kept
    _kept_boot = (whole, measured)
    return measured


def kernel_identity(started_at: float, boot: float) -> tuple[int, int]:
    """`(start ticks, whole second)` of a start time worked out from `boot`; zeros when either is unknown.

    The second is the one `pid@second` keys have always been made of, from the kernel's whole-second boot time:
    the boot time's fraction must not rename a process that already has a lease (SYRD-1331).
    """
    hz = _ticks_per_second()
    if boot <= 0 or hz <= 0 or started_at < boot:
        return 0, 0
    ticks = round((started_at - boot) * hz)
    return ticks, int(math.floor(boot) + ticks / hz)


def kernel_start(started_at: float, proc_root: Path) -> float:
    """A start time as `btime + ticks / hz`: for a value the board keeps only to see whether it changes.

    It is what was stored before the boot time had its fraction, so what is open at the upgrade still matches, and
    it does not move with a reading of the boot time. Compare moments with `started_at` itself (SYRD-1331).
    """
    from . import notify_listener as listener

    boot = listener._boot_time_epoch_seconds(proc_root)
    ticks, second = kernel_identity(started_at, boot)
    return math.floor(boot) + ticks / _ticks_per_second() if second else started_at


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
