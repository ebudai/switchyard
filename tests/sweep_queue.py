"""When a sweep's runs happen (SYRD-1112): which starts next, how many at once, and whose turn it is on the host.

Part of `tests/sweep.py`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import contextlib
import fcntl
import heapq
import json
import os
from pathlib import Path
import struct
import tempfile
import time

from scripts.ticket_board import execution_lease

#: A run of this many suites or more takes the host's one turn (SYRD-1112); a smaller one never waits.
TURN_SUITES = 100
TURN_SUITES_ENV = "SWITCHYARD_SWEEP_TURN_SUITES"
TURN_FILE = "/tmp/switchyard-sweep.turn"
TURN_FILE_ENV = "SWITCHYARD_SWEEP_TURN_FILE"
TURN_POLL_SECONDS = 2.0
TURN_LEASE_SECONDS = 1800.0  # what a waiting sweep declares, renewed every third of it while it waits
_FLOCK = "hhqqi0q"  # Linux's struct flock: type, whence, start, length, pid


def choose_jobs(*, cpus: int | None = None, load: float | None = None) -> int:
    """Choose a job count from core count and 1-minute load (~16 alone on 32 cores, floor 8 on 32 cores)."""
    total = max(1, cpus if cpus is not None else (os.cpu_count() or 1))
    if load is None:
        try:
            current = os.getloadavg()[0]
        except (AttributeError, OSError):
            current = 0.0
    else:
        current = max(0.0, float(load))
    floor = max(1, total // 4)
    free = max(0.0, total - current)
    return max(floor, min(total, int(round(free / 2.0))))


def choose_turn_jobs(*, cpus: int | None = None) -> int:
    """The job count of the one large sweep on the host: three quarters of the cores, whatever the load average says,
    which right after the sweep before it still counts that one (SYRD-1112)."""
    total = max(1, cpus if cpus is not None else (os.cpu_count() or 1))
    return max(1, total * 3 // 4)


class Scheduler:
    """At most `jobs` tasks at once, the longest expected first; what one finishes may add more (SYRD-1112)."""

    def __init__(self, jobs: int, *, drain: Callable[[], None]) -> None:
        self.jobs = max(1, jobs)
        self.drain = drain
        self._waiting: list[tuple[float, int, Callable[[], object], Callable[[object], None]]] = []
        self._added = 0

    def add(self, seconds: float, task: Callable[[], object], done: Callable[[object], None]) -> None:
        self._added += 1
        heapq.heappush(self._waiting, (-seconds, self._added, task, done))

    def run(self) -> None:
        pool = ThreadPoolExecutor(self.jobs)
        running: dict[object, Callable[[object], None]] = {}
        try:
            while self._waiting or running:
                while self._waiting and len(running) < self.jobs:
                    _key, _order, task, done = heapq.heappop(self._waiting)
                    running[pool.submit(task)] = done
                finished, _rest = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    running.pop(future)(future.result())
        except BaseException:
            self.drain()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)


def load_times(path: Path) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): float(v) for k, v in data.items() if isinstance(v, (int, float))}


def write_atomically(target: Path, text: str) -> None:
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=".tmp.", suffix=".json", delete=False) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def save_times(path: Path, results: Iterable) -> None:
    seen = {r.plan.suite: round(r.seconds, 2) for r in results if r.status != "INTERRUPTED"}
    if seen:
        write_atomically(path, json.dumps({**load_times(path), **seen}, sort_keys=True))


def turn_path() -> Path:
    return Path(os.environ.get(TURN_FILE_ENV) or TURN_FILE)


def turn_suites() -> int:
    return int(os.environ.get(TURN_SUITES_ENV) or TURN_SUITES)


def _open_turn(path: Path) -> int:
    """One file for every account: whoever makes it opens it to the rest."""
    while True:
        with contextlib.suppress(FileNotFoundError):
            return os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        with contextlib.suppress(FileExistsError):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
            os.fchmod(fd, 0o666)
            return fd


def _byte_lock(fd: int, command: int, start: int, length: int) -> tuple:
    return struct.unpack(_FLOCK, fcntl.fcntl(fd, command, struct.pack(_FLOCK, fcntl.F_WRLCK, os.SEEK_SET, start,
                                                                      length, 0)))


def _join_queue(fd: int) -> int:
    """A place in line for the turn: one byte of the turn file, locked at the offset that is the moment of arrival, so
    an earlier sweep holds a lower byte. The kernel drops the lock with the process (SYRD-1186)."""
    place = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    while True:
        try:
            _byte_lock(fd, fcntl.F_OFD_SETLK, place, 1)
            return place
        except (BlockingIOError, PermissionError):
            place += 1


def _waiting_between(fd: int, start: int, end: int) -> int:
    """How many places in [start, end) are held. The kernel names one lock at a time, in no order: count both sides."""
    if end <= start:
        return 0
    kind, _, found, length, _ = _byte_lock(fd, fcntl.F_OFD_GETLK, start, end - start)
    if kind == fcntl.F_UNLCK:
        return 0
    return 1 + _waiting_between(fd, start, found) + _waiting_between(fd, found + length, end)


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


@contextlib.contextmanager
def host_turn(suites: int, root: Path, *, argv: list[str], poll: float = TURN_POLL_SECONDS) -> Iterator[float]:
    """The host's one large sweep: yields the seconds waited for it. It goes to whoever has waited longest. The lock
    goes with the process, so a holder or a waiter that died or was killed is passed over. While it waits it keeps a
    declaration standing for its session, so the wait is not taken for a stuck command, and prints its place in line and
    whom it waits for. The `flock` alone lets a sweep run, so trees from before the line still take turns with these."""
    fd = _open_turn(turn_path())
    lease = execution_lease.SessionLease()
    started = time.monotonic()
    try:
        told, renew_at = None, 0.0
        place = _join_queue(fd)
        while True:
            ahead = _waiting_between(fd, 1, place)
            if not ahead:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    pass
            holder = os.pread(fd, 400, 0).decode("utf-8", errors="replace").strip() or "another sweep"
            if (ahead, holder) != told:
                print(f"sweep: waiting for its turn, {_ordinal(ahead + 1)}; running now: {holder}", flush=True)
                told = (ahead, holder)
            if time.monotonic() >= renew_at and (lease.declared is not None or not lease.standing()):
                with contextlib.suppress(OSError):
                    lease.declare(TURN_LEASE_SECONDS, hard=False, label=execution_lease.TURN_WAIT_LABEL, run="",
                                  command=execution_lease.sanitize_command(["sweep.py", *argv]))
                renew_at = time.monotonic() + TURN_LEASE_SECONDS / 3
            time.sleep(poll)
        fcntl.fcntl(fd, fcntl.F_OFD_SETLK, struct.pack(_FLOCK, fcntl.F_UNLCK, os.SEEK_SET, place, 1, 0))
        lease.withdraw()
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"pid {os.getpid()}, {suites} suites of {root}, since {time.strftime('%H:%M:%S')}".encode(), 0)
        yield time.monotonic() - started
    finally:
        lease.withdraw()
        os.close(fd)
