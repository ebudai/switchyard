#!/usr/bin/env python3
"""SYRD-1331: a process's start time keeps the boot time's fraction, and its identity does not move with it.

`btime` is the boot time cut to whole seconds, so every process looked up to a second older than it is, and a command
started just after a hand-over belonged to no ticket. The /proc here is made up and stands in for the real one; the
kernel's `btime` and the measured boot time are set, so each fraction is forced.
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board import background_authorization, background_child, background_episode  # noqa: E402
from scripts.ticket_board import director_capacity, execution_lease_pass, proc_table  # noqa: E402

CHECKS = 0
BTIME = 1_800_000_000
HZ = 100
#: The hand-over, this long after `btime`; the commands are a tenth of a second either side of it.
HANDED = 1000.35
PANE, AFTER, BEFORE = 100, 200, 300


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Proc:
    """A made-up /proc on a machine that booted `fraction` of a second after `btime`."""

    def __init__(self, root: Path, fraction: float) -> None:
        self.root, self.boot = root, BTIME + fraction
        self.handed = BTIME + HANDED
        self.ticks: dict[int, int] = {}
        self.set_btime(BTIME)
        self.process(PANE, 1, self.handed - 900)
        self.process(AFTER, PANE, self.handed + 0.1)
        self.process(BEFORE, PANE, self.handed - 0.1)

    def set_btime(self, btime: int) -> None:
        (self.root / "stat").write_text(f"cpu  1 2 3 4\nbtime {btime}\n")

    def process(self, pid: int, ppid: int, started: float) -> None:
        """A process that started at `started` by the wall clock; the kernel keeps only its ticks since boot."""
        self.ticks[pid] = ticks = int((started - self.boot) * HZ)
        entry = self.root / str(pid)
        entry.mkdir(exist_ok=True)
        fields = ["S", str(ppid), str(pid), str(pid)] + ["0"] * 7 + ["1", "1"] + ["0"] * 6 + [str(ticks)]
        (entry / "stat").write_text(f"{pid} (job) " + " ".join(fields) + "\n")
        (entry / "cmdline").write_bytes(b"bash\0job.sh\0")

    def old_second(self, pid: int) -> int:
        """The second in the key as it has been made until now: `int(btime + ticks / hz)`."""
        return int(BTIME + self.ticks[pid] / HZ)

    def holders(self) -> dict[int, background_child.Holder]:
        gate = SimpleNamespace(LAUNCHER_SEED_SETTLE_SECONDS=20.0)
        found, _ = execution_lease_pass.commands_under(gate, list(nl.read_process_table(self.root)), PANE, self.root)
        return {holder.pid: holder for holder in found.values()}


class Conn:
    """The two questions `role_ticket` asks: the role's open tickets with their hand-over, and its active one."""

    def __init__(self, handed: float) -> None:
        self.handed = handed

    def execute(self, sql, _params=()):
        from datetime import datetime, timezone

        rows = [] if "serial_queue" in sql else [
            {"id": "PGU-2", "assigned_at": datetime.fromtimestamp(self.handed, tz=timezone.utc)}]
        return SimpleNamespace(description=None, fetchall=lambda: rows, fetchone=lambda: None)


class machine:
    """`proc` is this machine's /proc, and its clocks measure its boot time (`jitter` away from it)."""

    def __init__(self, proc: Proc) -> None:
        self.proc, self.jitter = proc, 0.0

    def __enter__(self):
        self.patches = [
            mock.patch.object(proc_table, "REAL_PROC", self.proc.root, create=True),
            mock.patch.object(proc_table, "_measured_boot_time", lambda: self.proc.boot + self.jitter, create=True),
            mock.patch.object(proc_table, "_kept_boot", (0.0, 0.0), create=True),
        ]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_exc) -> None:
        for patch in reversed(self.patches):
            patch.stop()


def a_command_started_after_the_hand_over_has_the_ticket(root: Path) -> None:
    for fraction in (0.0, 0.5, 0.99):
        proc = Proc(root, fraction)
        with machine(proc):
            holders = proc.holders()
            check(sorted(holders) == [AFTER, BEFORE], f"fraction {fraction}: both commands are seen: {sorted(holders)}")
            whose = {pid: execution_lease_pass.role_ticket(Conn(proc.handed), "app", set(), holder)
                     for pid, holder in holders.items()}
            check(whose[AFTER] == "PGU-2",
                  f"fraction {fraction}: a command started 0.1 s after the hand-over has that ticket: {whose[AFTER]!r}")
            check(whose[BEFORE] == "",
                  f"fraction {fraction}: a command already running at the hand-over does not: {whose[BEFORE]!r}")
            off = holders[AFTER].started_at - (proc.handed + 0.1)
            check(-0.011 < off < 0.001, f"fraction {fraction}: its start is right to a clock tick: off by {off}")


def identities_are_what_they_were(root: Path) -> None:
    for fraction in (0.0, 0.5, 0.99):
        proc = Proc(root, fraction)
        with machine(proc):
            holders = proc.holders()
            for pid, holder in holders.items():
                old = f"{pid}@{proc.old_second(pid)}"
                check(holder.key == old, f"fraction {fraction}: the key is the one an open lease has: {holder.key} != {old}")
                kept = background_child.Holder.from_detail(holder.as_detail())
                check(kept is not None and (kept.key, kept.ticks) == (old, proc.ticks[pid]),
                      f"fraction {fraction}: a holder read back from its record is the same one: {kept}")
                found = background_authorization._child_holder(old, proc.root)
                check(found is not None and found.key == old, f"fraction {fraction}: the key finds its process: {old}")
                check(background_episode.alert_is_current({"child": old}, proc_root=proc.root),
                      f"fraction {fraction}: an alert about {old} is still current")
                other = f"{pid}@{proc.old_second(pid) - 1}"
                check(background_authorization._child_holder(other, proc.root) is None
                      and not background_episode.alert_is_current({"child": other}, proc_root=proc.root),
                      f"fraction {fraction}: another second under that number is another process: {other}")
    # A record made before this change has no second or ticks: its key is still `int(started_at)`.
    old_record = {"session": AFTER, "pgid": AFTER, "pid": AFTER, "started_at": BTIME + 1000.0}
    check(background_child.Holder.from_detail(old_record).key == f"{AFTER}@{BTIME + 1000}", "an old record keeps its key")


def readings_and_a_set_clock(root: Path) -> None:
    proc = Proc(root, 0.5)
    with machine(proc) as here:
        first = proc.holders()[AFTER]
        here.jitter = 0.004
        again = proc.holders()[AFTER]
        check(again.started_at == first.started_at,
              f"two readings a few ms apart give one start time: {first.started_at} {again.started_at}")
        # The wall clock is set forward, across a whole second or not: the process is the same one.
        for step in (0.3, 7.0):
            here.jitter = step
            proc.set_btime(int(proc.boot + step))
            now = background_episode.read(proc.root, AFTER, background_episode.Clock(proc.root))
            check(abs(now.started_at - first.started_at - step) < 0.02, f"a clock set by {step} s moves the start time")
            check(background_episode.still_there(first, now), f"a clock set by {step} s does not lose the process")
        proc.process(AFTER, PANE, proc.handed + 60)
        now = background_episode.read(proc.root, AFTER, background_episode.Clock(proc.root))
        check(not background_episode.still_there(first, now), "a reused number is another process")


def a_lead_that_is_no_holder_has_its_own_key(root: Path) -> None:
    """The lead of an episode read from /proc, not from a sample: its key is the one its lease has."""
    proc = Proc(root, 0.99)
    child = AFTER + 1
    proc.process(child, AFTER, proc.handed + 5)
    with machine(proc):
        member = proc.holders()[AFTER]
        member = background_child.Holder(session=child, pgid=child, pid=child,
                                         started_at=background_episode.read(
                                             proc.root, child, background_episode.Clock(proc.root)).started_at)
        (episode,) = background_episode.episodes([member], proc_root=proc.root, pane_pid=PANE)
        lead = episode.lead
        check((lead.pid, lead.key, lead.ticks) == (AFTER, f"{AFTER}@{proc.old_second(AFTER)}", proc.ticks[AFTER]),
              f"the lead has its lease's key and its own ticks: {lead.pid} {lead.key} {lead.ticks}")
        check(background_episode.alert_is_current({"child": lead.key}, proc_root=proc.root),
              f"an alert about that lead is still current: {lead.key}")


def every_tick_comes_back(root: Path) -> None:
    """The ticks, the key second and the kept start time are the kernel's for any start, not only a round one."""
    for fraction in (0.0, 0.29, 0.5, 0.99, 0.999999):
        proc = Proc(root, fraction)
        with machine(proc):
            for first in (0, 12_345_600, 500_000_000):  # booted just now, a day and a half ago, two months ago
                wrong = []
                for ticks in range(first, first + 3000):
                    started = proc.boot + ticks / HZ
                    want = (ticks, int(BTIME + ticks / HZ), BTIME + ticks / HZ)
                    got = (*proc_table.kernel_identity(started, proc.boot), proc_table.kernel_start(started, proc.root))
                    if got != want:
                        wrong.append((ticks, got, want))
                check(not wrong, f"fraction {fraction} from tick {first}: {len(wrong)} wrong, first {wrong[:1]}")


def the_value_the_board_keeps(root: Path) -> None:
    """A capacity episode's pane is named as it was before the fraction."""
    proc = Proc(root, 0.99)
    with machine(proc):
        started = next(row[4] for row in nl.read_process_table(proc.root) if row[0] == AFTER)
        gate = SimpleNamespace(proc_root=proc.root, _pane_pid=lambda _t: AFTER, provider_started_at=lambda _t: started)
        old = BTIME + proc.ticks[AFTER] / HZ
        check(int(started) != int(old), f"the precise start is in another second: {started} {old}")
        pane = director_capacity.pane_process(gate, "pgu-app:0.0")
        check(pane == {"pid": AFTER, "start_time": round(old, 1)}, f"a capacity episode's pane: {pane} {old}")


def only_the_real_proc_and_only_its_own_second(root: Path) -> None:
    proc = Proc(root, 0.5)
    got = nl._boot_time_epoch_seconds(proc.root)
    check(got == BTIME, f"a /proc of a test's own gives its stat file: {got}")
    # Also when this machine's clocks would agree with its `btime`.
    with mock.patch.object(proc_table, "_measured_boot_time", lambda: proc.boot, create=True):
        got = nl._boot_time_epoch_seconds(proc.root)
    check(got == BTIME, f"a /proc of a test's own gets no fraction from these clocks: {got}")
    with machine(proc) as here:
        # Just outside the second `btime` names, as the two ways of reading it can be: held inside it.
        for jitter in (-0.500005, 0.500005):
            here.jitter = jitter
            got = nl._boot_time_epoch_seconds(proc.root)
            check(BTIME <= got < BTIME + 1 and abs(got - (proc.boot + jitter)) < 0.001,
                  f"a reading {jitter} s off stays within btime's second: {got - BTIME}")
            holder = proc.holders()[AFTER]
            check(holder.key == f"{AFTER}@{proc.old_second(AFTER)}", f"and keeps the key: {holder.key}")
        for jitter in (-2.0, 2.0, 86_400.0):  # a faked or mismatched wall clock
            here.jitter = jitter
            got = nl._boot_time_epoch_seconds(proc.root)
            check(got == BTIME, f"clocks {jitter} s away do not describe this boot: {got}")


def this_host() -> None:
    import fixture_processes

    btime = int(next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime ")))
    boot = nl._boot_time_epoch_seconds()
    check(btime <= boot < btime + 1, f"this host's boot time is within the second btime names: {btime} {boot}")
    before = time.time()
    job = fixture_processes.standin(["sleep", "30"])
    after = time.time()
    try:
        row = proc_table.read_process_row(job.pid)
    finally:
        job.kill()
        job.wait()
    check(before - 0.02 <= row[4] <= after + 0.02,
          f"a process started now is seen to start now: {row[4] - before:+.3f} s from the moment before")


def main() -> int:
    for case in (a_command_started_after_the_hand_over_has_the_ticket, identities_are_what_they_were,
                 readings_and_a_set_clock, a_lead_that_is_no_holder_has_its_own_key, every_tick_comes_back,
                 the_value_the_board_keeps, only_the_real_proc_and_only_its_own_second):
        with tempfile.TemporaryDirectory(prefix="syrd1331.") as tmp:
            case(Path(tmp))
    this_host()
    print(f"process_start_boot_fraction_test: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
