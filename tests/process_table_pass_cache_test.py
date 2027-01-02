"""Tests for opt-in pass process-table sharing, pane_sweep coalescing, and fresh safety checks (SYRD-1263)."""
from __future__ import annotations

import collections
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from scripts.ticket_board import (
    agy_menu_recovery,
    director_capacity,
    drain_watch,
    execution_lease_pass,
    notify_listener as nl,
    pane_activity_gate,
    pane_state,
    pane_sweep,
    provider_fallback,
)


def _write_proc(
    root: Path,
    pid: int,
    ppid: int,
    sid: int,
    *,
    utime: int = 10,
    stime: int = 5,
    start_ticks: int = 10000,
    cmdline: bytes = b"sleep\x0060\x00",
) -> None:
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    stat = f"{pid} (proc) S {ppid} {sid} {sid} 0 -1 0 0 0 0 0 {utime} {stime} 0 0 20 0 1 0 {start_ticks}\n"
    (d / "stat").write_text(stat, encoding="utf-8")
    (d / "cmdline").write_bytes(cmdline)


class ProcessTablePassCacheTest(unittest.TestCase):
    def _make_gate(
        self,
        proc_root: Path,
        state_dir: Path,
        target_to_pid: dict[str, int],
        *,
        process_table_reader=None,
        child_work_sample_delay_seconds: float = 0.0,
    ) -> pane_activity_gate.PaneActivityGate:
        store = pane_state.PaneHookStateStore(state_dir)
        for target in target_to_pid:
            store.write(target, state="idle", source="codex.Stop", now=time.time() - 600)

        def fake_tmux(args, **_kwargs):
            target = args[args.index("-t") + 1].lstrip("=") if "-t" in args else ""
            if len(args) > 1 and args[1] == "capture-pane":
                return subprocess.CompletedProcess(args, 0, stdout="  ready\n› \n", stderr="")
            if "cursor_x" in args[-1]:
                return subprocess.CompletedProcess(args, 0, stdout="2 1 40\n", stderr="")
            if args[-1] == "#{pane_pid}":
                return subprocess.CompletedProcess(args, 0, stdout=f"{target_to_pid[target]}\n", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="0\n", stderr="")

        kwargs = dict(
            state_store=store,
            director_target="syrd-director:0.0",
            pane_pid_runner=fake_tmux,
            capture_pane_runner=fake_tmux,
            client_activity_runner=fake_tmux,
            cursor_position_runner=fake_tmux,
            child_work_sample_delay_seconds=child_work_sample_delay_seconds,
            idle_working_timer_sample_delay_seconds=0.0,
            sleeper=lambda _: None,
        )
        if process_table_reader is not None:
            kwargs["process_table_reader"] = process_table_reader
        gate = pane_activity_gate.PaneActivityGate(**kwargs)
        gate.proc_root = proc_root
        return gate

    def test_pass_process_table_caches_within_pass_and_refreshes_next_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            state_dir = Path(td) / "state"
            proc_root.mkdir()
            state_dir.mkdir()
            (proc_root / "stat").write_text("btime 1700000000\n", encoding="utf-8")
            _write_proc(proc_root, 1000, 1, 1000)
            _write_proc(proc_root, 1001, 1000, 1000)
            gate = self._make_gate(
                proc_root,
                state_dir,
                {"syrd-main:0.0": 1000},
                process_table_reader=lambda: pane_activity_gate.read_process_table(proc_root),
            )

            gate.begin_pass()
            try:
                first = gate.pass_process_table()
                _write_proc(proc_root, 1002, 1000, 1000)
                second = gate.pass_process_table()
                self.assertEqual(first, second)
                self.assertNotIn(1002, {row[0] for row in second})
                # Default process_table_reader() stays fresh even inside a pass.
                fresh = gate.process_table_reader()
                self.assertIn(1002, {row[0] for row in fresh})
            finally:
                gate.end_pass()

            gate.begin_pass()
            try:
                third = gate.pass_process_table()
                self.assertIn(1002, {row[0] for row in third})
            finally:
                gate.end_pass()

    def test_provider_started_at_and_director_capacity_read_single_pid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            state_dir = Path(td) / "state"
            proc_root.mkdir()
            state_dir.mkdir()
            (proc_root / "stat").write_text("btime 1700000000\n", encoding="utf-8")
            _write_proc(proc_root, 1000, 1, 1000, start_ticks=10000)
            for pid in range(2000, 2100):
                _write_proc(proc_root, pid, 1, 1)
            gate = self._make_gate(proc_root, state_dir, {"syrd-director:0.0": 1000})

            orig_read_text = Path.read_text
            reads = 0
            proc_str = str(proc_root)

            def counting_read(self: Path, *args, **kwargs):
                nonlocal reads
                if str(self).startswith(proc_str):
                    reads += 1
                return orig_read_text(self, *args, **kwargs)

            Path.read_text = counting_read  # type: ignore[method-assign]
            try:
                started = gate.provider_started_at("syrd-director:0.0")
                cap = director_capacity.pane_process(gate, "syrd-director:0.0")
            finally:
                Path.read_text = orig_read_text  # type: ignore[method-assign]

            self.assertIsNotNone(started)
            self.assertIsNotNone(cap)
            self.assertEqual(cap["pid"], 1000)
            # 2 calls × (/proc/1000/stat + /proc/stat) = 4 reads, and one more /proc/stat for the start the capacity
            # report keeps (SYRD-1331); never scanning the 100 unrelated procs
            self.assertLessEqual(reads, 5)

    def test_sweep_table_cache_does_not_share_samples_past_coalesce_seconds(self) -> None:
        """SYRD-1287: two panes looked at 1.2 s apart do not share a SweepTableCache sample."""
        from scripts.ticket_board import proc_table

        now = [100.0]
        calls = 0

        def reader():
            nonlocal calls
            calls += 1
            return ((calls, 1, 0, calls, now[0]),)

        cache = proc_table.SweepTableCache(monotonic=lambda: now[0])
        with proc_table.use_sweep_cache(cache):
            first = proc_table.sample_for_current_thread(reader)
        now[0] = 100.1
        with proc_table.use_sweep_cache(cache):
            within = proc_table.sample_for_current_thread(reader)
        now[0] = 101.2
        with proc_table.use_sweep_cache(cache):
            later = proc_table.sample_for_current_thread(reader)

        self.assertEqual(calls, 2, f"expected 2 reads (1 shared, 1 fresh at +1.2s), got {calls}")
        self.assertEqual(first, within, "panes within coalesce_seconds should share the sample")
        self.assertNotEqual(first, later, "panes 1.2s apart must not share the sample")

    def test_pane_sweep_shares_two_fresh_samples_across_eight_panes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            state_dir = Path(td) / "state"
            proc_root.mkdir()
            state_dir.mkdir()
            roles = ["director", "main", "app", "ops", "audit", "inspector", "perf", "research"]
            targets = {r: f"syrd-{r}:0.0" for r in roles}
            target_to_pid = {targets[r]: 1000 + i * 10 for i, r in enumerate(roles)}
            base_rows = [(pid, 1, 50, pid, 1700000000.0) for pid in target_to_pid.values()]

            calls = 0
            lock = threading.Lock()

            def counted_reader():
                nonlocal calls
                with lock:
                    calls += 1
                    c = calls
                # Return a detached child on the second reading for `ops` to verify second sample is fresh.
                if c >= 2:
                    ops_pid = target_to_pid[targets["ops"]]
                    return (*base_rows, (ops_pid + 1, ops_pid, 10, ops_pid + 1, time.time()))
                return tuple(base_rows)

            gate = self._make_gate(proc_root, state_dir, target_to_pid, process_table_reader=counted_reader)
            gate.role_targets = targets
            # In production provider_started_at reads /proc/<pid>/stat directly without a full table scan.
            gate.provider_started_at = lambda _t: 1700000000.0  # type: ignore[method-assign]
            busy = pane_sweep.busy_by_role(gate, roles)

            self.assertEqual(calls, 2, f"8-pane sweep should take 2 shared full readings, not 16 (got {calls})")
            self.assertTrue(busy["ops"], "detached child arriving before second sample must mark ops busy")
            self.assertFalse(busy["main"])

    def test_drain_watch_sees_command_started_after_pass_first_look(self) -> None:
        """Audit point 1: drain_watch must see a background command started mid-pass."""
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            state_dir = Path(td) / "state"
            proc_root.mkdir()
            state_dir.mkdir()
            (proc_root / "stat").write_text("btime 1700000000\n", encoding="utf-8")
            _write_proc(proc_root, 1000, 1, 1000, start_ticks=1000)
            _write_proc(proc_root, 2000, 1, 2000, start_ticks=1000)
            gate = self._make_gate(
                proc_root,
                state_dir,
                {"syrd-main:0.0": 1000, "syrd-director:0.0": 2000},
                process_table_reader=lambda: pane_activity_gate.read_process_table(proc_root),
            )
            gate.role_targets = {"main": "syrd-main:0.0", "director": "syrd-director:0.0"}

            class FakeConn:
                def execute(self, sql, *_args):
                    class Res:
                        description = []

                        def fetchall(self_inner):
                            if "FROM ticket_board.roles" in sql:
                                return [("main", "syrd-main:0.0", "syrd-main:0.0")]
                            return []

                        def fetchone(self_inner):
                            return (None,)
                    return Res()

            class FakeListener:
                def __init__(self):
                    self.activity_gate = gate.is_busy
                    self.activity_hold = type("H", (), {"_terminal_states": lambda _self: {"done", "cancelled"}})()
                    self.logger = nl.LOGGER

                def _decode_text(self, v):
                    return str(v)

                def target_exists(self, _t):
                    return True

            gate.begin_pass()
            try:
                # Populate pass cache when no background command exists
                _ = gate.pass_process_table()
                # Mid-pass: detached command starts under pane 1000
                _write_proc(proc_root, 1500, 1000, 1500, start_ticks=99999999, cmdline=b"pytest\x00-q\x00")
                # drain_watch.observe must see pid 1500 from its fresh read
                found = drain_watch.observe(FakeListener(), FakeConn(), gate)
            finally:
                gate.end_pass()

            working_roles = [item["role"] for item in found["working"]]
            self.assertIn("main", working_roles, f"drain_watch missed mid-pass command: {found}")

    def test_interrupt_watch_sees_nested_session_started_after_pass_first_look(self) -> None:
        """Audit point 2: carry_out_interrupts must use fresh process_table_reader, not the pass cache."""
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            state_dir = Path(td) / "state"
            proc_root.mkdir()
            state_dir.mkdir()
            (proc_root / "stat").write_text("btime 1700000000\n", encoding="utf-8")
            _write_proc(proc_root, 1000, 1, 1000)
            _write_proc(proc_root, 1100, 1000, 1100)
            gate = self._make_gate(
                proc_root,
                state_dir,
                {"syrd-main:0.0": 1000},
                process_table_reader=lambda: pane_activity_gate.read_process_table(proc_root),
            )

            gate.begin_pass()
            try:
                # Populate pass cache with only 1000 and 1100
                cached = gate.pass_process_table()
                self.assertNotIn(1200, {r[0] for r in cached})
                # Mid-pass: runner 1100 spawns nested child session 1200
                _write_proc(proc_root, 1200, 1100, 1200)
                # Verify carry_out_interrupts reads via gate.process_table_reader() (fresh)
                seen_tables = []
                orig_step = execution_lease_pass._step_interrupt

                def capture_step(conn, row, role, terminal, directory, table, pr, now):
                    seen_tables.append(table)
                    return 0

                execution_lease_pass._step_interrupt = capture_step
                try:
                    class FakeConn:
                        def execute(self, sql, *_args):
                            class Res:
                                description = [
                                    type("Col", (), {"name": k})()
                                    for k in ("id", "role", "interrupt")
                                ]

                                def fetchone(self_inner):
                                    return (True,)

                                def fetchall(self_inner):
                                    return [(1, "main", {"requested_at": "2026-01-01T00:00:00Z"})]
                            return Res()

                    listener = type("L", (), {
                        "activity_gate": gate.is_busy,
                        "activity_hold": type("H", (), {"_terminal_states": lambda _self: {"done"}})(),
                        "logger": nl.LOGGER,
                    })()
                    execution_lease_pass.carry_out_interrupts(listener, FakeConn())
                finally:
                    execution_lease_pass._step_interrupt = orig_step
            finally:
                gate.end_pass()

            self.assertEqual(len(seen_tables), 1)
            self.assertIn(1200, {r[0] for r in seen_tables[0]}, "interrupt_watch saw stale pass table")

    def test_provider_fallback_and_agy_menu_recovery_see_mid_pass_command(self) -> None:
        """Audit point 3: provider_fallback and agy_menu_recovery must see a command started mid-pass."""
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            state_dir = Path(td) / "state"
            proc_root.mkdir()
            state_dir.mkdir()
            (proc_root / "stat").write_text("btime 1700000000\n", encoding="utf-8")
            _write_proc(proc_root, 1000, 1, 1000)
            gate = self._make_gate(
                proc_root,
                state_dir,
                {"syrd-main:0.0": 1000},
                process_table_reader=lambda: pane_activity_gate.read_process_table(proc_root),
            )
            gate.role_targets = {"main": "syrd-main:0.0"}

            gate.begin_pass()
            try:
                # Populate pass cache when pane 1000 has no detached children
                _ = gate.pass_process_table()
                # Mid-pass: detached command starts under pane 1000
                _write_proc(proc_root, 1600, 1000, 1600, cmdline=b"python3\x00sweep.py\x00")
                reg = {"pid": 1000, "runtime": "codex"}
                safe = provider_fallback._pane_is_safe_to_switch(
                    gate, "main", "syrd-main:0.0", reg, on_quota_hold=False
                )
                busy_menu = agy_menu_recovery._has_background_work(None, gate, "main", reg)
            finally:
                gate.end_pass()

            self.assertFalse(safe, "provider_fallback must not switch a pane with a mid-pass detached command")
            self.assertTrue(busy_menu, "agy_menu_recovery must see a mid-pass detached command")

    def test_listen_once_shares_process_table_across_pass_and_sweeps(self) -> None:
        """Audit point 6: end-to-end listen_once pass counts full process-table readings."""
        from tmux_bus_isolation import isolate_tmux_bus
        isolate_tmux_bus()
        import ticket_board_write_api_test as fixture
        from assigned_implementation_queue_test import build_board, workflow
        from temporary_cluster import temporary_cluster

        roles = ("director", "main", "app", "ops", "audit", "inspector", "perf", "research")
        targets = {r: f"pgu-{r}:0.0" for r in roles}
        target_to_pid = {targets[r]: 1000 + i * 10 for i, r in enumerate(roles)}

        with temporary_cluster(prefix="syrd1263-listen.", shutdown="immediate") as cluster, \
                tempfile.TemporaryDirectory(prefix="syrd1263-state.") as td:
            base = Path(td)
            state_dir = base / "state"
            proc_root = base / "proc"
            state_dir.mkdir()
            proc_root.mkdir()
            (proc_root / "stat").write_text("btime 1700000000\n", encoding="utf-8")
            for pid in target_to_pid.values():
                _write_proc(proc_root, pid, 1, pid, start_ticks=10000)

            build_board(fixture, cluster, ROOT, "board")
            service_conn = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
            listener_conn = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
            app = fixture.TicketBoardApp(
                cluster.root / "frames",
                cluster.root / "assets",
                project="pgu",
                ticket_prefix="PGU",
                database_url=service_conn,
            )
            server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
            fixture.TEST_WRITE_TOKEN = server.write_token
            threading.Thread(target=server.serve_forever, daemon=True).start()
            app.apply_workflow(workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")

            gate = self._make_gate(proc_root, state_dir, target_to_pid)
            gate.role_targets = dict(targets)
            # Mark one pane blocked so blocked_pane.run exercises pass_process_table() alongside
            # claude_background_session.run and execution_lease_pass.run.
            gate.state_store.write(targets["ops"], state="blocked", source="codex.PermissionRequest")

            # Count full read_process_table calls in proc_table
            from scripts.ticket_board import proc_table
            orig_read = proc_table.read_process_table
            full_reads = 0
            lock = threading.Lock()

            def counted_read(*args, **kwargs):
                nonlocal full_reads
                with lock:
                    full_reads += 1
                return orig_read(*args, **kwargs)

            proc_table.read_process_table = counted_read
            try:
                stop = threading.Event()
                listener = nl.TicketBoardNotifyListener(
                    conninfo=listener_conn,
                    project="pgu",
                    activity_gate=gate.is_busy,
                    target_exists=lambda _t: True,
                    sender=lambda _t, _m: {"ok": True},
                    poll_seconds=0.0,
                    stop_event=stop,
                    sleeper=lambda _: None,
                )
                listener.role_targets = dict(targets)
                # Run exactly one pass of listen_once
                orig_wait = listener._wait_for_notification

                def stop_after_one_pass(_conn):
                    stop.set()
                    return False

                listener._wait_for_notification = stop_after_one_pass  # type: ignore[method-assign]
                try:
                    listener.listen_once()
                finally:
                    listener._wait_for_notification = orig_wait  # type: ignore[method-assign]
            finally:
                proc_table.read_process_table = orig_read

            # Without sharing: 59+ full reads (24+24 in 2 sweeps + 8 replaced_delivery + blocked_pane +
            # claude_background_session + execution_lease_pass + director_capacity).
            # With sharing: 1 pass table + 2 per sweep × 2 sweeps = 5 full reads!
            self.assertLessEqual(
                full_reads,
                5,
                f"listen_once pass did {full_reads} full /proc reads (expected <= 5: 1 pass + 2×2 sweeps)",
            )
            self.assertGreaterEqual(full_reads, 1)


if __name__ == "__main__":
    unittest.main()
