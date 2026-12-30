#!/usr/bin/env python3
"""SYRD-1287: a slow listener round logs which steps took the time, largest first."""

from __future__ import annotations

import io
import logging
from pathlib import Path
import re
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board import turn_end_wake  # noqa: E402

ROUND_LINE_RE = re.compile(
    r"Listener round took (\d+)s: notices waited that long for it(?: \(([^)]+)\))?"
)
ENTRY_RE = re.compile(r"^([a-z0-9_:]+) (\d+\.\d+)s$")


def _parse_breakdown(line: str) -> tuple[int, list[tuple[str, float]]]:
    match = ROUND_LINE_RE.search(line)
    assert match is not None, f"missing slow-round warning in: {line!r}"
    total = int(match.group(1))
    raw = match.group(2)
    if not raw:
        return total, []
    entries: list[tuple[str, float]] = []
    for part in raw.split(", "):
        em = ENTRY_RE.match(part)
        assert em is not None, f"bad breakdown entry {part!r} in: {line!r}"
        entries.append((em.group(1), float(em.group(2))))
    return total, entries


class ListenerRoundTimingTest(unittest.TestCase):
    def test_format_round_steps_orders_descending_and_folds_small_steps(self) -> None:
        steps = {
            "batch_testing": 22.4,
            "delivery:ops": 5.2,
            "delivery:main": 0.9,
            "quota_hold": 0.2,
            "blocked_pane": 0.15,
            "drain_watch": 0.1,
        }
        text = turn_end_wake._format_round_steps(steps, 29.0)
        self.assertEqual(
            text,
            " (batch_testing 22.4s, delivery:ops 5.2s, delivery:main 0.9s, other 0.5s)",
        )
        # Empty steps produce no suffix (unit callers of wait() without begin_round).
        self.assertEqual(turn_end_wake._format_round_steps(None, 5.0), "")
        self.assertEqual(turn_end_wake._format_round_steps({}, 5.0), "")

    def test_format_round_steps_reports_large_unmeasured_gap(self) -> None:
        steps = {"quota_hold": 0.2, "batch_testing": 1.0}
        text = turn_end_wake._format_round_steps(steps, 4.2)
        self.assertEqual(text, " (unmeasured 3.0s, batch_testing 1.0s, other 0.2s)")

    def test_fast_round_writes_nothing_and_slow_round_is_single_line(self) -> None:
        class Quiet:
            def notifies(self, **_kw):
                return iter(())

        log = io.StringIO()
        handler = logging.StreamHandler(log)
        nl.LOGGER.addHandler(handler)
        nl.LOGGER.setLevel(logging.INFO)
        saved = turn_end_wake.SLOW_ROUND_SECONDS
        try:
            turn_end_wake.SLOW_ROUND_SECONDS = 1.0
            listener = nl.TicketBoardNotifyListener(
                conninfo="",
                project="pgu",
                sender=lambda *_a: {},
                activity_gate=lambda *_a, **_k: False,
                target_exists=lambda _t: True,
                poll_seconds=0,
            )
            listener._wait_timeout_seconds = lambda _conn: 0.0
            # Prime _round_started
            turn_end_wake.wait(listener, Quiet())
            turn_end_wake.begin_round(listener)
            with turn_end_wake.step(listener, "quota_hold"):
                time.sleep(0.05)
            turn_end_wake.wait(listener, Quiet())
            self.assertEqual(log.getvalue(), "", "a round under the limit must write nothing")

            turn_end_wake.begin_round(listener)
            with turn_end_wake.step(listener, "quota_hold"):
                time.sleep(0.1)
            with turn_end_wake.step(listener, "blocked_pane"):
                time.sleep(0.1)
            with turn_end_wake.step(listener, "batch_testing"):
                time.sleep(1.1)
            turn_end_wake.wait(listener, Quiet())
            lines = [ln for ln in log.getvalue().splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, f"expected one warning line, got: {lines!r}")
            total, entries = _parse_breakdown(lines[0])
            self.assertEqual(entries[0][0], "batch_testing", f"expected batch_testing first: {entries}")
            self.assertIn("other", [k for k, _ in entries])
            self.assertLessEqual(abs(sum(v for _, v in entries) - total), 1.0, f"{total} vs {entries}")
        finally:
            turn_end_wake.SLOW_ROUND_SECONDS = saved
            nl.LOGGER.removeHandler(handler)

    def test_listen_once_reports_slow_step_and_per_pane_deliveries(self) -> None:
        from tmux_bus_isolation import isolate_tmux_bus

        isolate_tmux_bus()
        import ticket_board_write_api_test as fixture
        from assigned_implementation_queue_test import build_board, workflow
        from temporary_cluster import temporary_cluster

        roles = ("director", "main", "app", "ops", "audit", "inspector", "perf", "research")
        targets = {r: f"pgu-{r}:0.0" for r in roles}

        with temporary_cluster(prefix="syrd1287-round.", shutdown="immediate") as cluster:
            admin = build_board(fixture, cluster, ROOT, "board")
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

            import psycopg

            fixture.seed_postgres_ticket(admin, "PGU-10", title="One", state="in_progress", assignee="ops")
            fixture.seed_postgres_ticket(admin, "PGU-11", title="Two", state="in_progress", assignee="main")
            with psycopg.connect(admin, autocommit=True) as admin_conn:
                admin_conn.execute("DELETE FROM ticket_board.ticket_notification_queue;")
                admin_conn.execute(
                    "INSERT INTO ticket_board.ticket_notification_queue "
                    "(ticket_id, kind, target_role, message, payload, dedupe_key) VALUES "
                    "('PGU-10', 'transition', 'ops', 'ops notice', "
                    "'{\"kind\": \"transition\", \"old_state\": \"analysis\", \"new_state\": \"in_progress\"}', 'k1'), "
                    "('PGU-11', 'transition', 'main', 'main notice', "
                    "'{\"kind\": \"transition\", \"old_state\": \"analysis\", \"new_state\": \"in_progress\"}', 'k2');"
                )

            log = io.StringIO()
            handler = logging.StreamHandler(log)
            nl.LOGGER.addHandler(handler)
            nl.LOGGER.setLevel(logging.INFO)
            saved_threshold = turn_end_wake.SLOW_ROUND_SECONDS
            saved_batch = nl.batch_testing.run
            try:
                turn_end_wake.SLOW_ROUND_SECONDS = 1.0
                stop = threading.Event()
                waits = 0
                slow_mode = ["none"]

                def slow_batch(_listener, _conn):
                    if slow_mode[0] == "batch":
                        time.sleep(1.2)

                nl.batch_testing.run = slow_batch

                sends: list[str] = []

                def fake_send(target, _msg):
                    sends.append(target)
                    plain = target.lstrip("=")
                    if slow_mode[0] == "delivery" and plain == listener.role_targets.get("ops"):
                        time.sleep(0.9)
                    elif slow_mode[0] == "delivery" and plain == listener.role_targets.get("main"):
                        time.sleep(0.6)
                    return {"ok": True}

                listener = nl.TicketBoardNotifyListener(
                    conninfo=listener_conn,
                    project="pgu",
                    activity_gate=lambda *_a, **_k: False,
                    target_exists=lambda _t: True,
                    sender=fake_send,
                    poll_seconds=0.0,
                    stop_event=stop,
                    sleeper=lambda _: None,
                )
                listener.role_targets = dict(targets)
                listener._wait_timeout_seconds = lambda _conn: 0.0
                orig_wait = turn_end_wake.wait

                def scripted_wait(l_obj, conn):
                    nonlocal waits
                    result = orig_wait(l_obj, conn)
                    waits += 1
                    if waits == 1:
                        # Round 2: fast round
                        slow_mode[0] = "none"
                        return True
                    if waits == 2:
                        # Round 3: slow in batch_testing
                        slow_mode[0] = "batch"
                        return True
                    if waits == 3:
                        # Round 4: slow in per-pane deliveries (ops 0.9s, main 0.6s)
                        slow_mode[0] = "delivery"
                        with psycopg.connect(admin, autocommit=True) as admin_conn:
                            admin_conn.execute(
                                "INSERT INTO ticket_board.ticket_notification_queue "
                                "(ticket_id, kind, target_role, message, payload, dedupe_key) VALUES "
                                "('PGU-10', 'transition', 'ops', 'ops notice 2', "
                                "'{\"kind\": \"transition\", \"old_state\": \"analysis\", \"new_state\": \"in_progress\"}', 'k3'), "
                                "('PGU-11', 'transition', 'main', 'main notice 2', "
                                "'{\"kind\": \"transition\", \"old_state\": \"analysis\", \"new_state\": \"in_progress\"}', 'k4');"
                            )
                        return True
                    stop.set()
                    return result

                turn_end_wake.wait = scripted_wait
                try:
                    listener.listen_once()
                finally:
                    turn_end_wake.wait = orig_wait
            finally:
                nl.batch_testing.run = saved_batch
                turn_end_wake.SLOW_ROUND_SECONDS = saved_threshold
                nl.LOGGER.removeHandler(handler)

            warnings = [
                ln for ln in log.getvalue().splitlines()
                if "Listener round took " in ln
            ]
            self.assertEqual(len(warnings), 2, f"expected 2 slow warnings (fast round silent): {warnings!r}; sends={sends!r}; log={log.getvalue()[-1500:]!r}")

            batch_total, batch_entries = _parse_breakdown(warnings[0])
            self.assertEqual(batch_entries[0][0], "batch_testing", f"batch_testing should be first: {warnings[0]!r}")
            self.assertLessEqual(
                abs(sum(v for _, v in batch_entries) - batch_total),
                1.0,
                f"batch round sum mismatch: {warnings[0]!r}",
            )

            deliv_total, deliv_entries = _parse_breakdown(warnings[1])
            deliv_names = [k for k, _ in deliv_entries]
            self.assertEqual(deliv_names[0], "delivery:ops", f"delivery:ops should be first: {warnings[1]!r}")
            self.assertIn("delivery:main", deliv_names, f"delivery:main missing: {warnings[1]!r}")
            self.assertLessEqual(
                abs(sum(v for _, v in deliv_entries) - deliv_total),
                1.0,
                f"delivery round sum mismatch: {warnings[1]!r}",
            )


if __name__ == "__main__":
    unittest.main()
