#!/usr/bin/env python3
"""SYRD-1017: held notices dropped when overtaken, annotated with hold age, and payloads kept longer.

Reproduces the 2026-12-11 sapi SAPI-208 incident end-to-end on real Postgres
plus unit checks for every branch of `held_notice_currency` and `directorctl`
staged payload retention:
* a `transition` notice held behind a busy pane is dropped (with
  `transition_premise` traced) once the ticket moves to an active
  `awaiting_role` on another role, both at claim and at `pre_send_recheck`;
* a `transition` notice overtaken by a newer assignment (`current_assignment_at
  > q.created_at`) is dropped;
* a held notice that still holds after being requeued behind a busy pane carries
  `(held <age> while the pane was busy)` even after
  `reset_notification_backoff_for_idle_roles` clears `last_error`;
* immediate deliveries, sub-threshold retries, and pure serial-focus
  (`finish_current`) queue waits stay unannotated;
* `directorctl` retains staged payload files for 24h by default (not 60m) and
  still reaps files past the retention window.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)
import psycopg  # noqa: E402

import ticket_board_write_api_test as fixture  # noqa: E402
from scripts.ticket_board import held_notice_currency as hnc  # noqa: E402
from scripts.ticket_board.notify_listener import TicketBoardNotifyListener  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from user_review_serial_release_test import build_board, workflow  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


class _RowConn:
    def __init__(self, row: object) -> None:
        self.row = row
        self.calls = 0

    def execute(self, _sql: str, _params: tuple = ()) -> object:
        self.calls += 1
        row = self.row

        class _Res:
            def fetchone(self) -> object:
                return row

        return _Res()


def run_unit_checks() -> None:
    # format_hold_age
    check(hnc.format_hold_age(-5) == "0s", "negative clamps to 0s")
    check(hnc.format_hold_age(0) == "0s", "0s")
    check(hnc.format_hold_age(45.9) == "45s", "45s")
    check(hnc.format_hold_age(60) == "1m", "exact minute omits seconds")
    check(hnc.format_hold_age(291) == "4m51s", "4m51s")
    check(hnc.format_hold_age(245) == "4m05s", "zero-pads seconds")
    check(hnc.format_hold_age(3600) == "1h", "exact hour omits minutes")
    check(hnc.format_hold_age(3905) == "1h05m", "hours and minutes")

    # overtaken_transition_reason
    t0 = datetime(2026, 12, 11, 3, 17, 25, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=4, seconds=9)
    t_before = t0 - timedelta(seconds=10)
    payload = json.dumps({"kind": "transition", "new_state": "in_progress", "assignee": "ops"})

    reason = hnc.overtaken_transition_reason(
        _RowConn((b"director", t1, t0, t0, True)),
        notification_id=6091, ticket_id="SAPI-208", target_role="ops", kind="transition", payload=payload,
    )
    check(reason is not None and "awaiting director" in reason, f"active wait on other role drops: {reason}")

    # Equal timestamp (same-instant wait) still counts as overtaken
    eq_reason = hnc.overtaken_transition_reason(
        _RowConn(("director", t0, t0, t0, True)),
        notification_id=6091, ticket_id="SAPI-208", target_role="ops", kind="transition", payload=payload,
    )
    check(eq_reason is not None and "awaiting director" in eq_reason, f"equal timestamp drops: {eq_reason}")

    # Controls that must NOT drop
    for label, kwargs, row in (
        ("non-transition kind", dict(kind="awaiting_role", payload=payload), ("director", t1, t0, t0, True)),
        ("terminal new_state", dict(kind="transition", payload=json.dumps({"new_state": "done"})), ("director", t1, t0, t0, True)),
        ("cancelled new_state", dict(kind="transition", payload=json.dumps({"new_state": "cancelled"})), ("director", t1, t0, t0, True)),
        ("required_final_review_handoff", dict(kind="transition", payload=json.dumps({"new_state": "director_review", "required_final_review_handoff": True})), ("director", t1, t0, t0, True)),
        ("wait inactive", dict(kind="transition", payload=payload), ("director", t1, t0, t0, False)),
        ("awaiting same role", dict(kind="transition", payload=payload), ("ops", t1, t0, t0, True)),
        ("awaiting empty", dict(kind="transition", payload=payload), ("", t1, t0, t0, True)),
        ("wait predates queue", dict(kind="transition", payload=payload), ("director", t_before, t0, t0, True)),
        ("same assignment timestamp", dict(kind="transition", payload=payload), ("", None, t0, t0, False)),
        ("no row", dict(kind="transition", payload=payload), None),
    ):
        got = hnc.overtaken_transition_reason(
            _RowConn(row), notification_id=1, ticket_id="T-1", target_role="ops", **kwargs,
        )
        check(got is None, f"{label} must not drop: {got}")

    # Newer assignment drops
    reassigned = hnc.overtaken_transition_reason(
        _RowConn(("", None, t1, t0, False)),
        notification_id=2, ticket_id="T-1", target_role="ops", kind="transition", payload=payload,
    )
    check(reassigned is not None and "superseded by newer assignment" in reassigned, f"newer assignment drops: {reassigned}")

    # annotate_held_text
    conn = _RowConn((291.0, "", 250.0, False))
    check(hnc.annotate_held_text(conn, notification_id=1, attempts=1, message="hello") == "hello" and conn.calls == 0,
          "attempts == 1 skips DB query and leaves text unchanged")

    annotated = hnc.annotate_held_text(
        _RowConn((291.0, "", 250.0, False)), notification_id=1, attempts=3, message="SAPI-208 entered Implementation",
    )
    check(annotated == "SAPI-208 entered Implementation (held 4m51s while the pane was busy)", f"pane busy hold: {annotated}")

    multiline = hnc.annotate_held_text(
        _RowConn((291.0, "", 250.0, False)), notification_id=1, attempts=3, message="line 1\nline 2",
    )
    check(multiline == "line 1\nline 2\n(held 4m51s while the pane was busy)", f"multiline pane busy hold: {multiline}")

    fallback_busy = hnc.annotate_held_text(
        _RowConn((90.0, "pane busy", None, False)), notification_id=1, attempts=2, message="msg",
    )
    check(fallback_busy == "msg (held 1m30s while the pane was busy)", f"last_error pane busy fallback: {fallback_busy}")

    # Serial queue wait + later pane busy wait bills only the pane-busy portion
    serial_then_busy = hnc.annotate_held_text(
        _RowConn((1200.0, "", 125.0, True)), notification_id=1, attempts=4, message="msg",
    )
    check(serial_then_busy == "msg (held 2m05s while the pane was busy)", f"serial+busy uses pane busy age: {serial_then_busy}")

    # Pure serial-queue wait stays unannotated
    for err in ("", "finish current"):
        pure_serial = hnc.annotate_held_text(
            _RowConn((1200.0, err, None, True)), notification_id=1, attempts=4, message="msg",
        )
        check(pure_serial == "msg", f"pure finish_current ({err!r}) stays unannotated: {pure_serial}")

    # Other hold (e.g. work_paused / quota_hold)
    other_hold = hnc.annotate_held_text(
        _RowConn((120.0, "work_paused: maintenance", None, False)), notification_id=1, attempts=2, message="msg",
    )
    check(other_hold == "msg (held 2m before delivery)", f"other hold annotation: {other_hold}")

    # Sub-threshold retry stays unannotated
    for row in ((29.9, "pane busy", 29.9, False), (29.9, "work_paused", None, False), (1200.0, "", 25.0, True)):
        short = hnc.annotate_held_text(_RowConn(row), notification_id=1, attempts=2, message="msg")
        check(short == "msg", f"sub-threshold {row} stays unannotated: {short}")


class Gate:
    def __init__(self) -> None:
        self.busy: set[str] = set()
        self.on_idle: dict[str, list] = {}

    def __call__(self, target: str) -> bool:
        if target in self.busy:
            return True
        for action in self.on_idle.pop(target, []):
            action()
        return False


class Board:
    def __init__(self, cluster, admin: str) -> None:
        self.admin = admin
        self.app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE),
        )
        self.server = fixture.TicketBoardServer(("127.0.0.1", 0), self.app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        self.sent: list[tuple[str, str]] = []
        self.gate = Gate()
        self.listener = TicketBoardNotifyListener(
            conninfo=self.listener_url, sender=lambda t, m: self.sent.append((t, m)),
            activity_gate=self.gate, target_exists=lambda _target: True,
            submission_witness=lambda target, _since: any(t == target for t, _m in self.sent),
            poll_seconds=0, project="pgu",
        )

    def act(self, ticket: str, operation: str, actor: str, **payload) -> str:
        fixture.post_json(self.base, f"/api/tickets/{ticket}/actions/{operation}", payload, caller=actor)
        return "ok"

    def sql(self, statement: str) -> str:
        return fixture.psql(self.admin, statement).strip()

    def one_pass(self, *, idle_reset_roles: list[str] | None = None) -> list[tuple[str, str]]:
        before = len(self.sent)
        with psycopg.connect(self.listener_url, autocommit=True) as conn:
            self.listener.refresh_workflow(conn)
            if idle_reset_roles:
                idle_map = json.dumps({r: "2026-12-11T03:22:15Z" for r in idle_reset_roles})
                conn.execute("SELECT ticket_board.reset_notification_backoff_for_idle_roles(%s::jsonb)", (idle_map,))
            else:
                self.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                         "WHERE dead_lettered_at IS NULL;")
            self.listener.process_due_notifications(conn)
        return self.sent[before:]

    def pending(self, ticket: str, role: str) -> list[str]:
        listed = self.sql(
            "SELECT coalesce(string_agg(kind, ',' ORDER BY id), '') "
            "FROM ticket_board.ticket_notification_queue "
            f"WHERE ticket_id = '{ticket}' AND target_role = '{role}' AND dead_lettered_at IS NULL;"
        )
        return listed.split(",") if listed else []

    def drops(self, ticket: str, role: str) -> list[dict]:
        return json.loads(self.sql(
            "SELECT coalesce(jsonb_agg(jsonb_build_object('kind', kind, 'detail', detail) ORDER BY id), '[]') "
            f"FROM ticket_board.notification_trace WHERE ticket_id = '{ticket}' AND target_role = '{role}' "
            "AND event = 'drop' AND busy_reason = 'stale_notification';"
        ))


def about(batch: list[tuple[str, str]], role: str, ticket: str) -> list[str]:
    return [m for target, m in batch if target == f"pgu-{role}:0.0" and ticket in m]


def run_postgres_checks() -> None:
    with temporary_cluster(prefix="syrd1017-", shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, ROOT, "board")
        board = Board(cluster, admin)
        try:
            board.app.apply_workflow(workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
            for tid in ("PGU-208", "PGU-209", "PGU-210", "PGU-211", "PGU-212", "PGU-213"):
                fixture.seed_postgres_ticket(admin, tid, title=tid, state="analysis", assignee="director", commit_exempt=True)
            board.one_pass()

            # -- 1. Exact SAPI-208 incident: held transition overtaken by awaiting_role=director --
            board.gate.busy.add("pgu-ops:0.0")
            board.act("PGU-208", "route", "director", state="in_progress", assignee="ops")
            check(not about(board.one_pass(), "ops", "PGU-208") and board.pending("PGU-208", "ops") == ["transition"],
                  "PGU-208 transition held while Ops pane is busy")
            board.act("PGU-208", "request_dependency", "ops", role="director",
                      reason="Need Director ruling on two design questions.")
            board.gate.busy.clear()
            released = board.one_pass(idle_reset_roles=["ops", "director"])
            check(about(released, "director", "PGU-208"), f"Director receives awaiting_role notice: {released}")
            check(not about(released, "ops", "PGU-208"), f"Ops does NOT receive stale transition: {about(released, 'ops', 'PGU-208')}")
            check(board.pending("PGU-208", "ops") == [], f"stale transition removed from queue: {board.pending('PGU-208', 'ops')}")
            drops = board.drops("PGU-208", "ops")
            check(len(drops) == 1 and drops[0]["kind"] == "transition"
                  and "awaiting director" in str(drops[0]["detail"].get("transition_premise", "")),
                  f"drop traced with transition_premise: {drops}")
            board.act("PGU-208", "cancel", "director")
            board.one_pass()

            # -- 2. Pre-send race: awaiting_role lands after claim while pane is probed --
            board.act("PGU-209", "route", "director", state="in_progress", assignee="ops")
            board.gate.on_idle["pgu-ops:0.0"] = [
                lambda: board.act("PGU-209", "request_dependency", "ops", role="director", reason="Race ruling.")
            ]
            sent = board.one_pass()
            check(not about(sent, "ops", "PGU-209"), f"pre-send race drops overtaken transition: {about(sent, 'ops', 'PGU-209')}")
            race_drops = board.drops("PGU-209", "ops")
            check(len(race_drops) == 1 and race_drops[0]["detail"].get("phase") == "pre_send_recheck"
                  and "awaiting director" in str(race_drops[0]["detail"].get("transition_premise", "")),
                  f"pre_send_recheck drop traced: {race_drops}")
            board.act("PGU-209", "cancel", "director")
            board.one_pass()

            # -- 3. Still-current held notice carries hold-age even after idle backoff clears last_error --
            board.gate.busy.add("pgu-ops:0.0")
            board.act("PGU-210", "route", "director", state="in_progress", assignee="ops")
            check(not about(board.one_pass(), "ops", "PGU-210"), "PGU-210 held while Ops busy")
            board.sql("UPDATE ticket_board.ticket_notification_queue "
                      "SET created_at = clock_timestamp() - interval '291 seconds' "
                      "WHERE ticket_id = 'PGU-210' AND target_role = 'ops';"
                      "UPDATE ticket_board.ticket_notification_state "
                      "SET current_assignment_at = clock_timestamp() - interval '292 seconds' "
                      "WHERE ticket_id = 'PGU-210';")
            board.gate.busy.clear()
            delivered = board.one_pass(idle_reset_roles=["ops"])
            ops_msgs = about(delivered, "ops", "PGU-210")
            check(len(ops_msgs) == 1 and re.search(r"\(held 4m5[123]s while the pane was busy\)$", ops_msgs[0]),
                  f"held notice carries pane-busy hold age after idle backoff reset: {ops_msgs}")
            board.act("PGU-210", "cancel", "director")
            board.one_pass()

            # -- 4. Immediate delivery + pure serial-focus wait stay unannotated --
            board.act("PGU-211", "route", "director", state="in_progress", assignee="main")
            first_msgs = about(board.one_pass(), "main", "PGU-211")
            check(len(first_msgs) == 1 and "(held " not in first_msgs[0],
                  f"immediate delivery has no hold-age suffix: {first_msgs}")
            board.act("PGU-212", "route", "director", state="in_progress", assignee="main")
            check(not about(board.one_pass(), "main", "PGU-212"), "PGU-212 waits behind PGU-211 (finish_current)")
            board.sql("UPDATE ticket_board.ticket_notification_queue "
                      "SET created_at = clock_timestamp() - interval '10 minutes' "
                      "WHERE ticket_id = 'PGU-212' AND target_role = 'main';"
                      "UPDATE ticket_board.ticket_notification_state "
                      "SET current_assignment_at = clock_timestamp() - interval '11 minutes' "
                      "WHERE ticket_id = 'PGU-212';")
            board.act("PGU-211", "cancel", "director")
            next_msgs = about(board.one_pass(), "main", "PGU-212")
            check(len(next_msgs) == 1 and "(held " not in next_msgs[0],
                  f"pure serial-queue wait stays unannotated: {next_msgs}")
            board.act("PGU-212", "cancel", "director")
            board.one_pass()

            # -- 5. Newer assignment supersedes older queued transition --
            board.gate.busy.add("pgu-app:0.0")
            board.act("PGU-213", "route", "director", state="in_progress", assignee="app")
            check(not about(board.one_pass(), "app", "PGU-213"), "PGU-213 held while App busy")
            board.sql("UPDATE ticket_board.ticket_notification_state "
                      "SET current_assignment_at = clock_timestamp() + interval '5 seconds' "
                      "WHERE ticket_id = 'PGU-213';")
            board.gate.busy.clear()
            check(not about(board.one_pass(), "app", "PGU-213"), "older transition dropped on newer assignment")
            app_drops = board.drops("PGU-213", "app")
            check(len(app_drops) == 1
                  and "superseded by newer assignment" in str(app_drops[0]["detail"].get("transition_premise", "")),
                  f"newer assignment drop traced: {app_drops}")
        finally:
            board.server.shutdown()
            board.server.server_close()


def run_payload_retention_checks() -> None:
    directorctl = ROOT / "scripts" / "directorctl"
    with tempfile.TemporaryDirectory(prefix="syrd1017-payload-") as raw:
        tmp = Path(raw)
        fake_bin = tmp / "bin"
        fake_bin.mkdir()
        fake_tmux = fake_bin / "tmux"
        counter = tmp / "cap_count"
        fake_tmux.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \"$1\" == 'capture-pane' ]]; then\n"
            f"  n=$(cat '{counter}' 2>/dev/null || echo 0)\n"
            f"  n=$((n + 1)); echo \"$n\" > '{counter}'\n"
            "  echo \"pane frame $n\"\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_tmux.chmod(0o755)
        stage_dir = tmp / "stage"
        stage_dir.mkdir()

        # 90-minute-old file (would have been deleted under old 60m retention) + 25-hour-old file
        recent = stage_dir / "directorctl_payload.rec90m.txt"
        ancient = stage_dir / "directorctl_payload.old25h.txt"
        recent.write_text("90m old", encoding="utf-8")
        ancient.write_text("25h old", encoding="utf-8")
        now = time.time()
        os.utime(recent, (now - 90 * 60, now - 90 * 60))
        os.utime(ancient, (now - 25 * 60 * 60, now - 25 * 60 * 60))

        env = {k: v for k, v in os.environ.items() if not k.startswith(("TICKET_BOARD_", "DIRECTORCTL_", "PGU_DIRECTORCTL_"))}
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["TMPDIR"] = str(stage_dir)
        env["PROJECT_SLUG"] = "pgu"
        proc = subprocess.run(
            [str(directorctl), "send", "pgu-ops:0.0", "line one\nline two"],
            env=env, text=True, capture_output=True, check=False,
        )
        check(proc.returncode == 0, f"directorctl staged send succeeded: {proc.stderr}")
        check(recent.exists(), "90-minute-old staged payload is retained under default 24h retention")
        check(not ancient.exists(), "25-hour-old staged payload is reaped under default 24h retention")

        # Override via DIRECTORCTL_PAYLOAD_RETENTION_MINUTES
        env["DIRECTORCTL_PAYLOAD_RETENTION_MINUTES"] = "30"
        proc2 = subprocess.run(
            [str(directorctl), "send", "pgu-ops:0.0", "line one\nline two"],
            env=env, text=True, capture_output=True, check=False,
        )
        check(proc2.returncode == 0 and not recent.exists(),
              f"override retention=30 reaps 90m file: rc={proc2.returncode} exists={recent.exists()}")


def main() -> int:
    run_unit_checks()
    run_postgres_checks()
    run_payload_retention_checks()
    print(f"held_notice_currency_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
