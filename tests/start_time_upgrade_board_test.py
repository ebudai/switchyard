#!/usr/bin/env python3
"""SYRD-1331, on a real board: what is open at the upgrade is still the same thing after it.

The listener first takes the boot time as `btime`, as it did until now, and the board records something by a start
time. It then takes the boot time with its fraction, which moves every start time on by most of a second:
- a command's lease stays one lease, with no second notice;
- an open Director capacity episode stays open and goes on to its retry.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import fixture_processes
import kickback_background_bypass_board_test as kb
import open_ticket_hold_test as rigs
from open_ticket_hold_test import check, document, fixture, nl, rig_board
from returned_ticket_clear_test import settle
from scripts.ticket_board import director_capacity, execution_lease_pass, proc_table
from scripts.ticket_board import execution_lease as lease

A = kb.A
TOLD = "past the default observation threshold"
HANG_GUARD_SECONDS = 120.0  # a hang guard, not a time limit: ends as soon as the Director is told


def _leases(rig) -> list[str]:
    return rig.sql("SELECT coalesce(string_agg(id || ' ' || child || ' ' || coalesce(ticket_id, '<none>') || ' ' || "
                   "(ended_at IS NULL), ',' ORDER BY id), '') FROM ticket_board.execution_leases;").strip().split(",")


def _told(rig) -> list[str]:
    return [message for role, message in rig.typed if role == "director" and TOLD in message]


def _look(rig) -> None:
    rig.listener.__dict__.pop("_execution_lease_seen", None)
    rig.passes()


def _btime() -> float:
    return float(next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines()
                      if line.startswith("btime ")))


def _boot(value: float):
    """The listener's boot time: `btime` before the upgrade, most of a second later after it."""
    return mock.patch.object(proc_table, "_measured_boot_time", lambda: value)


def _pane_process_of(rig, role: str) -> int:
    """A process in `role`'s pane whose start is not on a whole second, so the fraction moves it into the next."""
    while True:
        job = fixture_processes.standin(["sleep", "600"])
        rig.sleepers.append(job)
        if lease.start_ticks(job.pid) % 100:
            rig.pids[rig.targets[role]] = job.pid
            return job.pid
        time.sleep(0.01)


def _as_listener(rig, statement: str) -> str:
    return fixture.psql(rig.listener_url, statement).strip()


def open_capacity_episode_survives_the_upgrade(rig) -> None:
    pid = _pane_process_of(rig, "director")
    target, btime = rig.targets["director"], _btime()
    now = datetime.now(timezone.utc)

    def note(at: datetime) -> tuple[dict, dict]:
        pane = director_capacity.pane_process(rig.gate, target)
        report = {"capacity_turn": (now - timedelta(seconds=60)).isoformat(), "ended_turn": None, "human": False,
                  "pane": pane}
        action = _as_listener(rig, "SELECT ticket_board.note_director_capacity("
                              f"'{json.dumps(report)}'::jsonb, ARRAY[10]::double precision[], '{at.isoformat()}');")
        return pane, json.loads(action or "{}")

    def episodes() -> str:
        return rig.sql("SELECT coalesce(string_agg(id || ' ' || coalesce(close_reason, 'open'), ',' ORDER BY id), '') "
                       "FROM ticket_board.director_capacity_episodes;").strip()

    with _boot(btime):
        pane, action = note(now)
    kept = round(btime + lease.start_ticks(pid) / os.sysconf("SC_CLK_TCK"), 1)
    check(pane == {"pid": pid, "start_time": kept}, f"before: the pane is named as it always was: {pane} {kept}")
    before = episodes()
    check(before.endswith("open") and "," not in before, f"an episode is open: {before} {action}")
    with _boot(btime + 0.999):
        moved = round(rig.gate.provider_started_at(target), 1)
        check(moved != kept, f"the upgrade moves the provider's start: {kept} -> {moved}")
        after, action = note(now + timedelta(seconds=30))
    check(after == pane, f"after: the pane is named the same: {pane} -> {after}")
    check(episodes() == before, f"the same episode is still open: {before} -> {episodes()}")
    check("retry" in action, f"and it goes on to its retry: {action}")


def open_lease_survives_the_upgrade(rig) -> None:
    execution_lease_pass.MIN_AGE_SECONDS = 1.0
    os.environ["TICKET_BOARD_LEASE_OBSERVE_SECONDS"] = "2s"
    btime = _btime()
    rig.gate.LAUNCHER_SEED_SETTLE_SECONDS = 0.0
    kb._adopt(rig)
    rig.seed(A, "in_progress", "app")
    settle(rig)
    rig.in_a_turn("app")
    with mock.patch.object(proc_table, "_measured_boot_time", lambda: btime):
        while True:
            pid = rig.spawn(kb.BUSY)
            if lease.start_ticks(pid) % 100:  # on a whole second the fraction cannot move int(started_at)
                break
            kb._kill_job(pid)
    try:
        with mock.patch.object(proc_table, "_measured_boot_time", lambda: btime):
            deadline = time.monotonic() + HANG_GUARD_SECONDS
            while not _told(rig) and time.monotonic() < deadline:
                _look(rig)
                time.sleep(0.5)
        before, told = _leases(rig), _told(rig)
        check(len(before) == 1 and before[0].endswith(f"{A} true"), f"the command has one open lease: {before}")
        check(len(told) == 1, f"the Director is told of it once: {told}; leases={before}")
        with mock.patch.object(proc_table, "_measured_boot_time", lambda: btime + 0.999):
            moved = int(proc_table.read_process_row(pid, boot=nl._boot_time_epoch_seconds())[4])
            child = before[0].split()[1]
            check(moved != int(child.split("@")[1]), f"the upgrade moves its start into another second: {child} {moved}")
            for _ in range(4):
                _look(rig)
                time.sleep(0.5)
        after = _leases(rig)
        check(after == before, f"it is still one lease, open, under the same key: {before} -> {after}")
        check(_told(rig) == told, f"nobody is told again: {_told(rig)}")
    finally:
        kb._kill_job(pid)


CASES = [open_lease_survives_the_upgrade, open_capacity_episode_survives_the_upgrade]
rigs.CASES = {case.__name__: (case, lambda: document(ephemeral=("audit", "app"))) for case in CASES}
rigs.__file__ = __file__


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(
            cluster.socket_dir, cluster.port, dbname
        )
        raise SystemExit(rigs.run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(rigs.main(sys.argv[1:]))
