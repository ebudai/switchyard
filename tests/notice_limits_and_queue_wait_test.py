#!/usr/bin/env python3
"""SYRD-1274: workflow notice limits, coalesced lease notices, quiet hold clears, queue-wait mark, and 60m defaults."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts.ticket_board import (
    background_child,
    background_hold,
    bounded_exec,
    execution_lease as lease,
    execution_lease_ops,
    execution_lease_pass,
    notice_limits,
    pane_activity_gate,
    ticket_test_time,
    workflow_config,
    write_cli,
)


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _cut_director_payload(message: str) -> str:
    """Run directorctl's real normalize_director_payload (200-char cap) on `message`."""
    source = (ROOT / "scripts/directorctl").read_text(encoding="utf-8")
    limit_line = next(line for line in source.splitlines() if "DIRECTOR_SHORT_PAYLOAD_MAX=" in line)
    start = source.index("normalize_director_payload() {")
    end = source.index("\n}\n", start) + 3
    func = source[start:end]
    return subprocess.run(
        ["bash", "-c", f'{limit_line}\n{func}\nnormalize_director_payload "$1"', "cut", message],
        check=True, capture_output=True, text=True, timeout=15,
    ).stdout


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _need(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def test_defaults_and_validation() -> None:
    # Proposal 5: 60-minute defaults across all three limits.
    check(lease.DEFAULT_OBSERVE_SECONDS == 3600.0, f"lease default should be 3600s: {lease.DEFAULT_OBSERVE_SECONDS}")
    check(background_hold.DEFAULT_ALERT_AFTER_SECONDS == 3600.0,
          f"hold default should be 3600s: {background_hold.DEFAULT_ALERT_AFTER_SECONDS}")
    check(ticket_test_time.DEFAULT_NOTICE_SECONDS == 3600.0,
          f"test time default should be 3600s: {ticket_test_time.DEFAULT_NOTICE_SECONDS}")

    # Proposal 1: workflow validation for notice_limits.
    notice_limits.validate_declared({}, _need)
    notice_limits.validate_declared(
        {"notice_limits": {"lease_observe_seconds": 5400, "background_hold_seconds": 7200, "test_time_seconds": 14400}},
        _need,
    )
    notice_limits.validate_declared({"notice_limits": {"test_time_seconds": "off"}}, _need)
    for bad in (
        {"notice_limits": {}},
        {"notice_limits": "60m"},
        {"notice_limits": {"unknown": 60}},
        {"notice_limits": {"lease_observe_seconds": 59}},
        {"notice_limits": {"lease_observe_seconds": 86401}},
        {"notice_limits": {"lease_observe_seconds": True}},
        {"notice_limits": {"lease_observe_seconds": "off"}},
        {"notice_limits": {"background_hold_seconds": "off"}},
        {"notice_limits": {"test_time_seconds": 30}},
        {"notice_limits": {"test_time_seconds": "never"}},
    ):
        failed = False
        try:
            notice_limits.validate_declared(bad, _need)
        except ValueError:
            failed = True
        check(failed, f"expected validation failure for {bad!r}")


def test_precedence_and_cli() -> None:
    class FakeConn:
        def __init__(self, declared):
            self.declared = declared

        def execute(self, _sql, _params=()):
            class Row:
                def __init__(self, v):
                    self.v = v

                def fetchone(self):
                    return {"limits": self.v}

            return Row(self.declared)

    # Workflow > env > built-in default
    env = {
        lease.OBSERVE_ENV: "20m",
        background_hold.ALERT_AFTER_ENV: "1500",
        ticket_test_time.NOTICE_ENV: "25m",
    }
    check(notice_limits.lease_observe_seconds(None, {}) == 3600.0, "default lease")
    check(notice_limits.lease_observe_seconds(None, env) == 1200.0, "env lease")
    check(notice_limits.lease_observe_seconds(FakeConn({"lease_observe_seconds": 5400}), env) == 5400.0,
          "workflow lease overrides env")
    check(notice_limits.background_hold_seconds(None, {}) == 3600.0, "default hold")
    check(notice_limits.background_hold_seconds(None, env) == 1500.0, "env hold")
    check(notice_limits.background_hold_seconds(FakeConn({"background_hold_seconds": 7200}), env) == 7200.0,
          "workflow hold overrides env")
    check(notice_limits.test_time_seconds(None, {}) == 3600.0, "default test time")
    check(notice_limits.test_time_seconds(None, env) == 1500.0, "env test time")
    check(notice_limits.test_time_seconds(FakeConn({"test_time_seconds": 14400}), env) == 14400.0,
          "workflow test time overrides env")
    check(notice_limits.test_time_seconds(FakeConn({"test_time_seconds": "off"}), env) is None,
          "workflow test time off overrides env")

    # CLI set-notice-limits dry-run, apply, and reset to default
    class FakeClient:
        def __init__(self):
            self.doc = {"project": "demo", "stages": {}}
            self.rev = 3
            self.calls = []

        def pinned_to_resolved_endpoint(self):
            return self

        def read_workflow(self):
            return {"document": dict(self.doc), "revision": self.rev}

        def configure_workflow(self, doc, *, expected_revision, dry_run, same_endpoint):
            self.calls.append((dry_run, expected_revision, dict(doc)))
            if not dry_run:
                self.doc = dict(doc)
                self.rev += 1
            return {"revision": self.rev}

    client = FakeClient()
    # Ensure director parser is offered
    prev = os.environ.get("TICKET_BOARD_CALLER_ROLE")
    os.environ["TICKET_BOARD_CALLER_ROLE"] = "director"
    try:
        parser = write_cli._build_parser()
        args = parser.parse_args(["set-notice-limits", "--lease", "90m", "--hold", "2h", "--test-time", "4h", "--dry-run"])
        out = notice_limits.run_write(client, args)
        check(out["applied"] is False and out["before"] == "default"
              and out["after"] == {"lease_observe_seconds": 5400, "background_hold_seconds": 7200,
                                   "test_time_seconds": 14400}
              and out["defaults"] == {"lease_observe_seconds": 3600, "background_hold_seconds": 3600,
                                      "test_time_seconds": 3600},
              f"dry-run preview mismatch: {out}")
        check(client.rev == 3, "dry-run must not mutate revision")

        args2 = parser.parse_args(["set-notice-limits", "--lease", "90m", "--test-time", "off"])
        out2 = notice_limits.run_write(client, args2)
        check(out2["applied"] is True and out2["revision_after"] == 4
              and client.doc["notice_limits"] == {"lease_observe_seconds": 5400, "test_time_seconds": "off"},
              f"apply mismatch: {out2} {client.doc}")

        args3 = parser.parse_args(["set-notice-limits", "--lease", "default", "--test-time", "default"])
        out3 = notice_limits.run_write(client, args3)
        check(out3["applied"] is True and out3["after"] == "default" and "notice_limits" not in client.doc,
              f"reset to default should remove notice_limits: {out3} {client.doc}")
    finally:
        if prev is None:
            os.environ.pop("TICKET_BOARD_CALLER_ROLE", None)
        else:
            os.environ["TICKET_BOARD_CALLER_ROLE"] = prev


def test_bounded_wait_flag() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1274.wait.") as tmp:
        ldir = Path(tmp) / "leases"
        probe = Path(tmp) / "seen.json"
        # Run a short command under switchyard-bounded --wait that reads the declaration file while running.
        code = (
            "import json, pathlib, sys; "
            "files = list(pathlib.Path(sys.argv[1]).glob('*.json')); "
            "pathlib.Path(sys.argv[2]).write_text(files[0].read_text() if files else '{}')"
        )
        res = bounded_exec.run(
            [sys.executable, "-c", code, str(ldir), str(probe)],
            wait=True,
            label="rlg shared machine queue",
            ticket="SYRD-1274",
            directory=ldir,
        )
        check(res.exit_code == 0, f"bounded --wait failed: {res}")
        seen = json.loads(probe.read_text(encoding="utf-8"))
        check(seen.get("wait") is True and seen.get("hard") is False
              and seen.get("label") == "rlg shared machine queue" and seen.get("ticket") == "SYRD-1274",
              f"wait declaration mismatch: {seen}")
        check(list(ldir.glob("*.json")) == [], "wait declaration must be withdrawn on exit")


def test_database_behaviors() -> None:
    import fixture_processes
    import psycopg
    from psycopg.rows import dict_row
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from temporary_cluster import temporary_cluster

    with temporary_cluster(prefix="s1274", shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, ROOT, "board")
        svc_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        lst_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=svc_url,
        )
        doc = workflow(ROOT)
        app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")
        tid = "PGU-1"
        fixture.seed_postgres_ticket(admin, tid, title="Long command test", state="in_progress",
                                     assignee="main", commit_exempt=True)

        # 1. provisioned_workflow preserves notice_limits, and rollback compatibility gates on it
        from scripts.ticket_board import schema_compatibility

        def _holds(expr: str) -> bool:
            with psycopg.connect(admin, autocommit=True) as adm_c:
                return bool(adm_c.execute(f"SELECT ({expr})").fetchone()[0])

        mig_name = "pgu1161_syrd1274_notice_limits_and_queue_wait.sql"
        check(schema_compatibility.refusals([mig_name], holds=_holds) == [],
              "pgu1161 must allow rollback when notice_limits is not declared")

        updated = dict(doc)
        updated["notice_limits"] = {"lease_observe_seconds": 5400, "test_time_seconds": "off"}
        app.apply_workflow(updated, expected_revision=1, dry_run=False, caller_role="director")
        refused = schema_compatibility.refusals([mig_name], holds=_holds)
        check(len(refused) == 1 and "notice_limits" in refused[0],
              f"pgu1161 must refuse rollback when notice_limits is declared: {refused}")
        with psycopg.connect(svc_url, autocommit=True) as svc:
            preserved = svc.execute(
                "SELECT ticket_board.provisioned_workflow(%s::jsonb)->'notice_limits'",
                (json.dumps(doc),),
            ).fetchone()[0]
            check(preserved == {"lease_observe_seconds": 5400, "test_time_seconds": "off"},
                  f"provisioned_workflow must preserve notice_limits: {preserved}")

        with psycopg.connect(lst_url, autocommit=True, row_factory=dict_row) as lst:
            # 2. Queue wait tracking on execution_leases (Proposal 4)
            now = time.time()
            # Start a lease already waiting (28 minutes ago, 60m default deadline = started + 3600)
            started = now - 1680.0
            row1 = lst.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "NULL, to_timestamp(%s), 'default', false, %s::jsonb) AS r",
                ("main", "wait-child-1", 1111, 1111, 100, started, "rlg-queue-wait", tid,
                 started + 3600.0, json.dumps({"at": now, "waiting": True})),
            ).fetchone()["r"]
            check(row1["waiting_since"] is not None and float(row1["waited_seconds"]) == 0.0,
                  f"lease starting in wait must set waiting_since: {row1}")

            # While waiting, _decide must NOT expire even if deadline were in the past
            holder = background_child.Holder(
                pid=1111, pgid=1111, session=1111, started_at=now - 5000.0,
                detached=True, argv=("rlg-queue-wait",), cwd="",
            )
            stale_deadline_row = dict(row1)
            stale_deadline_row["deadline"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 600.0))
            check(execution_lease_pass._decide(
                lst, stale_deadline_row, holder, "main", None, {"done", "cancelled"},
                Path("/tmp"), [], Path("/proc"), now, waiting=True,
            ) is None, "a waiting soft lease must not expire")

            # Wait ends: waited_seconds banked and deadline shifted forward by ~28 min
            row2 = lst.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "NULL, to_timestamp(%s), 'default', false, %s::jsonb) AS r",
                ("main", "wait-child-1", 1111, 1111, 100, started, "rlg-queue-wait", tid,
                 started + 3600.0, json.dumps({"at": now, "waiting": False})),
            ).fetchone()["r"]
            check(row2["waiting_since"] is None and float(row2["waited_seconds"]) >= 1670.0,
                  f"ending wait must bank waited_seconds: {row2}")
            dl1 = execution_lease_pass._epoch(row1["deadline"])
            dl2 = execution_lease_pass._epoch(row2["deadline"])
            check(dl2 - dl1 >= 1670.0, f"ending wait must shift default deadline forward: {dl1} -> {dl2}")

            # Transitioning from wait directly to a fresh declared budget does NOT double-count wait time
            row_w2 = lst.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "NULL, to_timestamp(%s), 'default', false, %s::jsonb) AS r",
                ("main", "wait-child-2", 1112, 1112, 101, started, "rlg-queue-wait", tid,
                 started + 3600.0, json.dumps({"at": now, "waiting": True})),
            ).fetchone()["r"]
            declared_dl = now + 7200.0
            row_d2 = lst.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "NULL, to_timestamp(%s), 'declared', false, %s::jsonb) AS r",
                ("main", "wait-child-2", 1112, 1112, 101, started, "rlg-run", tid,
                 declared_dl, json.dumps({"at": now, "waiting": False})),
            ).fetchone()["r"]
            check(abs(execution_lease_pass._epoch(row_d2["deadline"]) - declared_dl) < 2.0,
                  f"fresh declared budget after wait must not double-count wait: {row_d2['deadline']}")

            # Test time skips wait=True declarations (even with a custom project label)
            listener_stub = types.SimpleNamespace(logger=types.SimpleNamespace(warning=lambda *a, **k: None))
            check(ticket_test_time.record(
                listener_stub, lst, int(row2["id"]),
                {"wait": True, "label": "rlg queue", "declared_at": now - 100, "command": "rlg-wait"},
            ) is False, "wait=True must not be recorded as test time")

            # Lease describe shows waited time
            described = execution_lease_ops.describe({"leases": [row2]}, now=now)
            check("waited 28 min" in described or "waited 27 min" in described,
                  f"leases describe should mention waited time: {described}")

            # 3. Coalesced expired lease notices (Proposal 2)
            l_ids = []
            for idx in range(3):
                r = lst.execute(
                    "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                    "NULL, to_timestamp(%s), 'default', false, %s::jsonb) AS r",
                    ("main", f"batch-child-{idx}", 2000 + idx, 2000 + idx, 200 + idx, now - 4000.0,
                     f"trial-part-{idx}", tid, now - 100.0, json.dumps({"at": now})),
                ).fetchone()["r"]
                l_ids.append(r)

            items = [
                (r, background_child.Holder(
                    pid=int(r["pid"]), pgid=int(r["pgid"]), session=int(r["pid"]),
                    started_at=now - 4000.0, detached=True, argv=(r["command"],), cwd="",
                ), now - 100.0)
                for r in l_ids
            ]
            sent = execution_lease_pass._emit_expired(listener_stub, lst, "main", tid, items, 5400.0, now)
            check(sent == 1, f"3 expired leases on one (role, ticket) must send 1 notice: sent={sent}")
            queued = lst.execute(
                "SELECT id, payload->>'message' AS msg, payload->'leases' AS leases "
                "FROM ticket_board.ticket_notification_queue WHERE payload->>'kind' = 'execution_lease' "
                "ORDER BY id DESC LIMIT 5"
            ).fetchall()
            check(len(queued) == 1, f"expected 1 queued execution_lease notice, got {queued}")
            notif_id, msg, msg_leases = queued[0]["id"], _text(queued[0]["msg"]), queued[0]["leases"]
            check("main's 3 commands" in msg and "set-notice-limits --lease" in msg
                  and msg_leases == [int(r["id"]) for r in l_ids],
                  f"combined notice mismatch: {msg} leases={msg_leases}")
            cut_combined = _cut_director_payload(msg)
            check("90 min" in cut_combined and "set-notice-limits --lease" in cut_combined,
                  f"combined lease notice must show limit and command within 200 chars: {cut_combined!r}")

            # Non-default combined notice must NOT give --lease advice or default limit
            decl_items = [({**r, "deadline_source": "declared"}, h, d) for r, h, d in items]
            lst.execute("SELECT ticket_board.end_execution_lease(%s, 'exited', 'done')", (int(l_ids[0]["id"]),))
            still_there = lst.execute(
                "SELECT count(*) AS c FROM ticket_board.ticket_notification_queue WHERE id = %s", (notif_id,)
            ).fetchone()["c"]
            check(still_there == 1, "shared notice must remain while sibling leases are still open")
            lst.execute("SELECT ticket_board.end_execution_lease(%s, 'exited', 'done')", (int(l_ids[1]["id"]),))
            lst.execute("SELECT ticket_board.end_execution_lease(%s, 'exited', 'done')", (int(l_ids[2]["id"]),))
            gone = lst.execute(
                "SELECT count(*) AS c FROM ticket_board.ticket_notification_queue WHERE id = %s", (notif_id,)
            ).fetchone()["c"]
            check(gone == 0, "shared notice must be withdrawn once all leases in the batch end")

            # Single-command notice checks (default vs declared) + 200-char Director cap
            lst.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "NULL, to_timestamp(%s), 'default', false, %s::jsonb) AS r",
                ("main", "solo-child-1", os.getpid(), os.getpgrp(), 1, now - 4000.0,
                 "python3 solo_job.py", tid, now - 100.0,
                 json.dumps({"at": now - 60.0, "members": 1, "cpu_ticks": 100, "read_bytes": 100, "written_bytes": 200})),
            )
            solo_row = lst.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "NULL, to_timestamp(%s), 'default', false, %s::jsonb) AS r",
                ("main", "solo-child-1", os.getpid(), os.getpgrp(), 1, now - 4000.0,
                 "python3 solo_job.py", tid, now - 100.0,
                 json.dumps({"at": now, "members": 1, "cpu_ticks": 120, "read_bytes": 500, "written_bytes": 600})),
            ).fetchone()["r"]
            solo_holder = background_child.Holder(
                pid=int(solo_row["pid"]), pgid=int(solo_row["pgid"]), session=int(solo_row["pid"]),
                started_at=now - 4000.0, detached=True, argv=("python3", "solo_job.py"), cwd="",
            )
            solo_sent = execution_lease_pass._emit_expired(
                listener_stub, lst, "main", tid, [(solo_row, solo_holder, now - 100.0)], 5400.0, now,
            )
            check(solo_sent == 1, f"solo expired lease should send 1 notice: {solo_sent}")
            solo_msg = _text(lst.execute(
                "SELECT payload->>'message' AS msg FROM ticket_board.ticket_notification_queue "
                "WHERE payload->>'kind' = 'execution_lease' ORDER BY id DESC LIMIT 1"
            ).fetchone()["msg"])
            check(solo_msg.startswith("main's command has run past its lease: ")
                  and f"lease {int(solo_row['id'])} on {tid}" in solo_msg
                  and "running " in solo_msg and "past the default observation threshold" in solo_msg
                  and "CPU ticks" in solo_msg and "evidence only" in solo_msg
                  and "Nothing was stopped." in solo_msg
                  and "`ticket-board-read leases --role main`" in solo_msg
                  and f"`ticket-board-write extend-lease {int(solo_row['id'])}" in solo_msg
                  and f"`ticket-board-write interrupt-lease {int(solo_row['id'])}" in solo_msg
                  and "leave it running" in solo_msg,
                  f"single-command notice missing required details: {solo_msg}")
            cut_solo = _cut_director_payload(solo_msg)
            check("90 min" in cut_solo and "set-notice-limits --lease" in cut_solo,
                  f"single default lease notice must show limit and command within 200 chars: {cut_solo!r}")
            # Non-default single lease must NOT give --lease advice
            declared_solo_what = execution_lease_pass._single_what(
                {**solo_row, "deadline_source": "declared"}, solo_holder, "main", now - 100.0, 5400.0, now,
            )
            check("set-notice-limits" not in declared_solo_what and "past a budget it declared" in declared_solo_what,
                  f"declared single lease must not give --lease advice: {declared_solo_what}")
            # Non-default combined notice must NOT give --lease advice
            decl_r1 = lst.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "NULL, to_timestamp(%s), 'declared', false, %s::jsonb) AS r",
                ("main", "decl-b1", 2101, 2101, 210, now - 4000.0, "part-a", tid, now - 100.0, json.dumps({"at": now})),
            ).fetchone()["r"]
            decl_r2 = lst.execute(
                "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, %s, "
                "NULL, to_timestamp(%s), 'declared', false, %s::jsonb) AS r",
                ("main", "decl-b2", 2102, 2102, 211, now - 4000.0, "part-b", tid, now - 100.0, json.dumps({"at": now})),
            ).fetchone()["r"]
            decl_batch = [
                (r, background_child.Holder(
                    pid=int(r["pid"]), pgid=int(r["pgid"]), session=int(r["pid"]),
                    started_at=now - 4000.0, detached=True, argv=(r["command"],), cwd="",
                ), now - 100.0)
                for r in (decl_r1, decl_r2)
            ]
            execution_lease_pass._emit_expired(listener_stub, lst, "main", tid, decl_batch, 5400.0, now)
            decl_batch_msg = _text(lst.execute(
                "SELECT payload->>'message' AS msg FROM ticket_board.ticket_notification_queue "
                "WHERE payload->>'kind' = 'execution_lease' ORDER BY id DESC LIMIT 1"
            ).fetchone()["msg"])
            check("set-notice-limits" not in decl_batch_msg and "(limit:" not in decl_batch_msg,
                  f"declared combined lease notice must not give --lease advice: {decl_batch_msg}")
            lst.execute("SELECT ticket_board.end_execution_lease(%s, 'exited', 'done')", (int(solo_row["id"]),))
            lst.execute("SELECT ticket_board.end_execution_lease(%s, 'exited', 'done')", (int(decl_r1["id"]),))
            lst.execute("SELECT ticket_board.end_execution_lease(%s, 'exited', 'done')", (int(decl_r2["id"]),))

            # 4. background_hold_notice_left: dead_lettered STILL sends "The hold has ended" (Proposal 3)
            with psycopg.connect(admin, autocommit=True, row_factory=dict_row) as adm:
                held_nid = adm.execute(
                    "SELECT ticket_board.enqueue_notification(%s, 'ticket_update', 'main', 'hi', "
                    "jsonb_build_object('kind', 'ticket_update', 'id', %s::text, 'target_role', 'main', 'message', 'hi'), "
                    "'syrd1274:dl-test') AS id",
                    (tid, tid),
                ).fetchone()["id"]
            lst.execute(
                "SELECT ticket_board.note_background_hold(%s, 'owner_background_work', '0 seconds'::interval)",
                (held_nid,),
            )
            alert_nid = lst.execute(
                "SELECT alert_notification_id FROM ticket_board.background_hold_episodes "
                "WHERE target_role = 'main' AND cleared_at IS NULL"
            ).fetchone()["alert_notification_id"]
            check(alert_nid is not None, "background hold alert should have been enqueued")
            alert_msg = _text(lst.execute(
                "SELECT payload->>'message' AS msg FROM ticket_board.ticket_notification_queue WHERE id = %s", (alert_nid,)
            ).fetchone()["msg"])
            check("set-notice-limits --hold" in alert_msg, f"hold notice should name set-notice-limits: {alert_msg}")
            cut_hold = _cut_director_payload(alert_msg)
            check("0 s" in cut_hold and "set-notice-limits --hold" in cut_hold,
                  f"hold notice must show limit and command within 200 chars: {cut_hold!r}")

            # Child hold description + test-time notice also fit within 200 chars
            child_desc = background_hold.child_hold_description(
                lst,
                [background_child.Holder(
                    session=os.getpid(), pgid=os.getpgrp(), pid=os.getpid(),
                    started_at=now - 3700.0, command="sleep 9999",
                ).as_detail()],
                limit=3600.0,
            )
            full_child_hold = f"main's pane has held 1 ticket notice ({tid}) for 61 minutes: {child_desc}"
            cut_child_hold = _cut_director_payload(full_child_hold)
            check("1 h" in cut_child_hold and "set-notice-limits --hold" in cut_child_hold,
                  f"child hold notice must show limit and command within 200 chars: {cut_child_hold!r}")

            tt_msg = ticket_test_time.describe(
                tid, {"seconds": 4800, "runs": 2, "longest": [{"role": "main", "seconds": 2400, "command": "pytest", "label": "unit"}]},
                3600.0,
            )
            cut_tt = _cut_director_payload(tt_msg)
            check("60 min" in cut_tt and "set-notice-limits --test-time" in cut_tt,
                  f"test-time notice must show limit and command within 200 chars: {cut_tt!r}")
            with psycopg.connect(admin, autocommit=True, row_factory=dict_row) as adm:
                adm.execute("DELETE FROM ticket_board.ticket_notification_queue WHERE id = %s", (alert_nid,))
                adm.execute(
                    "UPDATE ticket_board.ticket_notification_queue SET dead_lettered_at = clock_timestamp() WHERE id = %s",
                    (held_nid,),
                )
            ended = lst.execute(
                "SELECT payload->>'message' AS msg FROM ticket_board.ticket_notification_queue "
                "WHERE payload->>'kind' = 'background_hold' AND payload->>'cleared' = 'dead_lettered'"
            ).fetchall()
            check(len(ended) == 1 and "has ended: its ticket notices were dead-lettered." in _text(ended[0]["msg"]),
                  f"dead-lettered hold must still send 'has ended': {ended}")


def test_real_listener_passes() -> None:
    """Exercise real execution_lease_pass.run, background_hold.note, and ticket_test_time.record.

    Verifies:
    - Workflow notice_limits (60s) override large env values (7200s / 2h) in all three real listener paths.
    - A real `switchyard-bounded --wait` process marks waiting_since via execution_lease_pass.run.
    - SIGKILLing the wait wrapper leaves its declaration on disk, but the next pass drops the dead wait,
      clears waiting_since, and lets the lease expire and alert the Director.
    """
    import fixture_processes
    import psycopg
    from psycopg.rows import dict_row
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from temporary_cluster import temporary_cluster

    with temporary_cluster(prefix="s1274p", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1274-pass.") as tmp:
        state_dir = Path(tmp) / "state"
        state_dir.mkdir()
        admin = build_board(fixture, cluster, ROOT, "board")
        service = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=service,
        )
        wf = workflow(ROOT)
        wf["notice_limits"] = {
            "lease_observe_seconds": 60,
            "background_hold_seconds": 60,
            "test_time_seconds": 60,
        }
        app.apply_workflow(wf, expected_revision=0, dry_run=False, caller_role="director")
        tid = "PGU-1"
        fixture.seed_postgres_ticket(admin, tid, title="Real listener pass", state="in_progress", assignee="main")

        class _Gate:
            LAUNCHER_SEED_SETTLE_SECONDS = 0.0
            proc_root = Path("/proc")
            role_targets = {"main": "main:0.0"}
            state_store = types.SimpleNamespace(state_dir=str(state_dir), read=lambda target: None)
            process_table_reader = staticmethod(pane_activity_gate.read_process_table)

            def _child_work_sample(self, *args, **kwargs):
                return None

            def _pane_pid(self, target: str) -> int:
                return os.getpid()

        gate = _Gate()
        listener = types.SimpleNamespace(
            activity_gate=gate._child_work_sample,
            activity_hold=types.SimpleNamespace(_terminal_states=lambda: {"done", "cancelled"}),
            logger=logging.getLogger("syrd1274_real_pass_test"),
        )

        env_overrides = {
            lease.OBSERVE_ENV: "7200s",
            background_hold.ALERT_AFTER_ENV: "7200s",
            ticket_test_time.NOTICE_ENV: "2h",
            "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
        }
        saved_env = {k: os.environ.get(k) for k in env_overrides}
        saved_min_age = execution_lease_pass.MIN_AGE_SECONDS
        saved_observe_every = execution_lease_pass.OBSERVE_EVERY_SECONDS
        procs: list[subprocess.Popen] = []
        try:
            os.environ.update(env_overrides)
            execution_lease_pass.MIN_AGE_SECONDS = 0.0
            execution_lease_pass.OBSERVE_EVERY_SECONDS = 0.0

            # 1) Plain detached command: verify execution_lease_pass.run uses workflow 60s (not env 7200s).
            plain_proc = fixture_processes.standin(["sleep", "120"], start_new_session=True)
            procs.append(plain_proc)

            # 2) Detached shell running real `switchyard-bounded --wait`, then looping after wrapper dies.
            wait_cmd = (
                f"{sys.executable} {ROOT / 'scripts/switchyard-bounded'} "
                f"--wait --label 'queue wait' -- sleep 120; "
                f"while :; do sleep 0.2; done"
            )
            wait_proc = fixture_processes.standin(
                ["/bin/bash", "-c", wait_cmd],
                start_new_session=True,
                env=os.environ.copy(),
            )
            procs.append(wait_proc)

            lease_dir = lease.lease_dir(state_dir)
            decl_file: Path | None = None
            decl_data: dict | None = None
            deadline_wait = time.time() + 10.0
            while time.time() < deadline_wait:
                files = sorted(lease_dir.glob("*.json")) if lease_dir.exists() else []
                if files:
                    try:
                        data = json.loads(files[0].read_text(encoding="utf-8"))
                        if data.get("wait") and data.get("wrapper_pid"):
                            decl_file = files[0]
                            decl_data = data
                            break
                    except (OSError, ValueError):
                        pass
                time.sleep(0.05)
            check(decl_file is not None and decl_data is not None,
                  f"switchyard-bounded --wait did not write declaration file in {lease_dir}")
            wrapper_pid = int(decl_data["wrapper_pid"])

            with psycopg.connect(listener_url, autocommit=True, row_factory=dict_row) as lst:
                # Pass 1: both commands observed.
                execution_lease_pass.run(listener, lst)
                plain_row = lst.execute(
                    "SELECT id, started_at, deadline, deadline_source, waiting_since "
                    "FROM ticket_board.execution_leases WHERE pid = %s AND ended_at IS NULL",
                    (plain_proc.pid,),
                ).fetchone()
                check(plain_row is not None, "real execution_lease_pass.run must open lease for detached command")
                span = (plain_row["deadline"] - plain_row["started_at"]).total_seconds()
                check(abs(span - 60.0) < 5.0,
                      f"execution_lease_pass.run must use workflow 60s lease limit (not env 7200s), got {span}s")

                wait_row = lst.execute(
                    "SELECT id, waiting_since FROM ticket_board.execution_leases WHERE pid = %s AND ended_at IS NULL",
                    (wait_proc.pid,),
                ).fetchone()
                check(wait_row is not None and wait_row["waiting_since"] is not None,
                      f"live switchyard-bounded --wait must set waiting_since via execution_lease_pass.run: {wait_row}")

                # Pass 1b: wrapper is STILL ALIVE, but its declared wait deadline has passed -> waiting_since must clear.
                expired_decl = dict(decl_data, deadline=time.time() - 5.0)
                decl_file.write_text(json.dumps(expired_decl), encoding="utf-8")
                check(ticket_test_time._declared_alive(expired_decl, Path("/proc")),
                      f"wrapper pid {wrapper_pid} must still be alive when testing expired wait deadline")
                execution_lease_pass.run(listener, lst)
                wait_row_expired = lst.execute(
                    "SELECT id, waiting_since FROM ticket_board.execution_leases WHERE id = %s",
                    (wait_row["id"],),
                ).fetchone()
                check(wait_row_expired["waiting_since"] is None,
                      f"live waiter past its declared deadline must clear waiting_since: {wait_row_expired}")

                # Restore a fresh future wait deadline while wrapper is alive -> waiting_since returns.
                decl_file.write_text(json.dumps(dict(decl_data, deadline=time.time() + 1800.0)), encoding="utf-8")
                execution_lease_pass.run(listener, lst)
                wait_row_restored = lst.execute(
                    "SELECT id, waiting_since FROM ticket_board.execution_leases WHERE id = %s",
                    (wait_row["id"],),
                ).fetchone()
                check(wait_row_restored["waiting_since"] is not None,
                      f"live waiter with fresh deadline must re-enter waiting_since: {wait_row_restored}")

                # SIGKILL the wait wrapper (declaration file stays on disk; outer shell keeps running).
                os.kill(wrapper_pid, signal.SIGKILL)
                # Wait for wrapper to be reaped by its parent bash (not alive and not zombie).
                reap_deadline = time.time() + 5.0
                while time.time() < reap_deadline and ticket_test_time._declared_alive(decl_data, Path("/proc")):
                    time.sleep(0.05)
                check(not ticket_test_time._declared_alive(decl_data, Path("/proc")),
                      f"killed wrapper pid {wrapper_pid} should no longer be alive")
                check(decl_file.exists(), "declaration file should remain on disk after SIGKILL")

                # Pass 2: dead wait declaration must be ignored and waiting_since cleared.
                execution_lease_pass.run(listener, lst)
                wait_row_after = lst.execute(
                    "SELECT id, waiting_since FROM ticket_board.execution_leases WHERE id = %s",
                    (wait_row["id"],),
                ).fetchone()
                check(wait_row_after["waiting_since"] is None,
                      f"SIGKILLed waiter must clear waiting_since on next pass: {wait_row_after}")

                # Backdate deadline of the formerly-waiting lease and verify it alerts the Director.
                with psycopg.connect(admin, autocommit=True) as adm:
                    adm.execute(
                        "UPDATE ticket_board.execution_leases "
                        "SET started_at = clock_timestamp() - interval '120 seconds', "
                        "    deadline = clock_timestamp() - interval '10 seconds' "
                        "WHERE id = %s",
                        (wait_row["id"],),
                    )
                told = execution_lease_pass.run(listener, lst)
                check(told >= 1, f"formerly-waiting lease whose wrapper was SIGKILLed must alert once expired: told={told}")
                alerts = lst.execute(
                    "SELECT payload->>'message' AS msg FROM ticket_board.ticket_notification_queue "
                    "WHERE payload->>'kind' = 'execution_lease' AND ticket_id = %s",
                    (tid,),
                ).fetchall()
                check(len(alerts) >= 1, f"expected Director execution_lease alert after SIGKILLed waiter expired: {alerts}")

                # 3) Real background_hold.note: must use workflow 60s (not env 7200s).
                with psycopg.connect(admin, autocommit=True, row_factory=dict_row) as adm:
                    held_nid = adm.execute(
                        "SELECT ticket_board.enqueue_notification(%s, 'ticket_update', 'main', 'hi', "
                        "jsonb_build_object('kind', 'ticket_update', 'id', %s::text, 'target_role', 'main', 'message', 'hi'), "
                        "'syrd1274:real-hold-test') AS id",
                        (tid, tid),
                    ).fetchone()["id"]
                background_hold.note(listener, lst, held_nid, "owner_background_work")
                with psycopg.connect(admin, autocommit=True) as adm:
                    adm.execute(
                        "UPDATE ticket_board.background_hold_episodes "
                        "SET held_since = clock_timestamp() - interval '90 seconds' "
                        "WHERE target_role = 'main' AND cleared_at IS NULL"
                    )
                background_hold.note(listener, lst, held_nid, "owner_background_work")
                ep = lst.execute(
                    "SELECT alert_notification_id FROM ticket_board.background_hold_episodes "
                    "WHERE target_role = 'main' AND cleared_at IS NULL"
                ).fetchone()
                check(ep is not None and ep["alert_notification_id"] is not None,
                      f"background_hold.note must alert at 90s using workflow 60s limit (not env 7200s): {ep}")

                # 4) Real ticket_test_time.record: must use workflow 60s (not env 2h).
                recorded = ticket_test_time.record(
                    listener, lst, int(wait_row["id"]),
                    {"declared_at": time.time() - 90.0, "command": "pytest", "label": "unit"},
                )
                check(recorded is True,
                      "ticket_test_time.record must alert at 90s using workflow 60s limit (not env 2h)")
                tt_notices = lst.execute(
                    "SELECT payload->>'message' AS msg FROM ticket_board.ticket_notification_queue "
                    "WHERE payload->>'kind' = 'test_time' AND ticket_id = %s",
                    (tid,),
                ).fetchall()
                check(len(tt_notices) == 1 and "set-notice-limits --test-time" in _text(tt_notices[0]["msg"]),
                      f"expected ticket_test_time notice from real record(): {tt_notices}")
        finally:
            execution_lease_pass.MIN_AGE_SECONDS = saved_min_age
            execution_lease_pass.OBSERVE_EVERY_SECONDS = saved_observe_every
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            for proc in procs:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass


def main() -> int:
    test_defaults_and_validation()
    test_precedence_and_cli()
    test_bounded_wait_flag()
    test_database_behaviors()
    test_real_listener_passes()
    print("PASS: notice_limits_and_queue_wait_test")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
