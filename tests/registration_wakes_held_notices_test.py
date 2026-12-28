#!/usr/bin/env python3
"""SYRD-902: a notice held only because its role had no live runtime goes out within seconds of the role registering.

On 2026-11-28, after a reboot, the User resumed syrd and ocstab at about the same moment as starting them. Every
released notice was claimed while its role had no live runtime assignment, and each requeue doubled the gap
(`role_runtime_unassigned`): OCSTAB-11 reached 16 attempts with its next try minutes out, and nothing reached the
ocstab panes after they were all up. The User: "we should make it so the order doesn't matter".

A board built as production builds one (schema.sql, rbac.sql, every migration), and the real
`TicketBoardNotifyListener` with the real `PaneActivityGate`. Its panes are SYRD-756's measured stand-ins
(work_pause_test). Each registration is the real `register_role_runtime`, run as the board service, for a live
process. In the listener cases the listener really blocks on its LISTEN until its next notice is due, as in
production, so only a wake gets it there sooner.

- **Resumed before start:** the Director is up. main's row is from before the reboot, its process gone. app and ops
  have no row. Drained notices for each are released while none of them runs, and pass after pass backs them off
  to minutes. Then main registers: its notice is delivered within seconds and traced. app's and ops' deadlines are
  untouched, as is main's notice held for something else. Then app registers, from no row at all: the same.
- **A role that never registers** (ops): its gaps double pass after pass as before, nothing retries it in a loop,
  and no other role's registration moves it.
- **Started before resume:** Audit registered first, then the drain and the resume. The resume delivers it, as
  before.
- **Registered mid-pass:** the registration commits after the listener's pass read the assignments and before it
  judged the notice it claimed. That notice goes out in the same pass, not after a backed-off gap.
- schema.sql's trigger function is pgu1064's.
"""

from __future__ import annotations

import json
import os
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()  # SYRD-814: any tmux server it reaches gets a user bus of its own

import psycopg  # noqa: E402

import ticket_board_write_api_test as fixture  # noqa: E402
import work_pause_test as wp  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from schema_function_drift import assert_no_drift, owning_migration  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
MIGRATION = "pgu1064_syrd902_registration_wakes_held_notices.sql"
#: "Within seconds": far inside the minutes the backed-off notices would otherwise wait.
PROMPT_SECONDS = 15.0
#: More claims of one notice in one pass than any backoff allows: a retry loop.
LOOP_CLAIMS = 25


def check(condition: object, detail: object) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def start_ticks(pid: int) -> int:
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])


class Rig:
    def __init__(self, cluster, tmp: Path) -> None:
        self.tmp = tmp
        self.admin = build_board(fixture, cluster, ROOT, "board")
        self.service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        self.listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu",
                                     ticket_prefix="PGU", database_url=self.service_url)
        document = workflow(ROOT)
        for role in document["roles"]:
            if role["name"] in wp.RUNTIMES:
                role["runtime"] = wp.RUNTIMES[role["name"]]
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")
        self.store = nl.PaneHookStateStore(tmp / "state")
        self.panes = {role: wp.Pane(role, 9000 + 10 * i) for i, role in enumerate(wp.TARGETS)}
        self.tmux, self.table = wp.fake_tmux(self.panes)
        for role, target in wp.TARGETS.items():
            self.store.write(target, "idle", source=f"{wp.RUNTIMES[role]}.Stop", now=time.time() - 3600)
        self.sends: list[tuple[str, str]] = []
        self.lock = threading.Lock()
        self.processes: list[subprocess.Popen] = []
        self.claims: dict[int, int] = {}
        self.looped: list[str] = []

    # ------------------------------------------------------------------ the board
    def sql(self, statement: str) -> str:
        return fixture.psql(self.admin, statement).strip()

    def as_director(self, statement: str) -> str:
        with psycopg.connect(self.service_url) as conn:
            conn.execute("SELECT set_config('ticket_board.caller_role', 'director', true)")
            value = conn.execute(statement).fetchone()[0]
        return json.dumps(value) if isinstance(value, (dict, list)) else str(value)

    def register(self, role: str) -> subprocess.Popen:
        """The role's pane starts and registers, as `ticket-board-register-runtime` does, for a live process."""
        process = fixture_processes.standin([sys.executable, "-c", "import time; time.sleep(3600)"])
        self.processes.append(process)
        generation = int(self.sql("SELECT coalesce((SELECT generation FROM ticket_board.role_runtime_assignments "
                                  f"WHERE role = '{role}'), 0);"))
        home = self.tmp / "panes" / role
        home.mkdir(parents=True, exist_ok=True)
        with psycopg.connect(self.service_url, autocommit=True) as conn:
            conn.execute("SELECT ticket_board.register_role_runtime(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                         (role, wp.RUNTIMES[role], wp.TARGETS[role], str(home), str(home), process.pid,
                          start_ticks(process.pid), os.getuid(), generation))
        self.panes[role].pid = process.pid
        return process

    @staticmethod
    def end(process: subprocess.Popen) -> None:
        process.kill()
        process.wait()

    def ticket(self, ticket_id: str, assignee: str, state: str = "in_progress") -> None:
        fixture.seed_postgres_ticket(self.admin, ticket_id, title=ticket_id, state=state, assignee=assignee,
                                     commit_exempt=True)

    def notice(self, ticket_id: str) -> dict:
        """The ticket's transition notice: its queue row, with the seconds until its next try."""
        row = self.sql(
            "SELECT coalesce(json_agg(json_build_object('id', id, 'role', target_role, 'attempts', attempts, "
            "'error', last_error, 'due_in', extract(epoch FROM next_attempt_at - clock_timestamp()), "
            "'claimed', claimed_at IS NOT NULL) ORDER BY id), '[]')::text FROM ticket_board.ticket_notification_queue "
            f"WHERE ticket_id = '{ticket_id}' AND payload->>'kind' = 'transition' AND dead_lettered_at IS NULL;")
        rows = json.loads(row)
        return rows[0] if rows else {}

    def let_gaps_pass(self, *tickets: str) -> None:
        """As if each backed-off gap had run out: the notices are due now, and nothing else changes."""
        names = ", ".join(f"'{t}'" for t in tickets)
        self.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                 f"WHERE ticket_id IN ({names}) AND last_error = 'role_runtime_unassigned';")

    # ------------------------------------------------------------------ the listener
    def sender(self, target: str, message: str) -> dict:
        with self.lock:
            self.sends.append((target, message))
            self.last_send_at = time.monotonic()
        self.store.write(target, "busy", source="claude.UserPromptSubmit")
        self.store.write(target, "idle", source="claude.Stop")
        return {}

    def sent_to(self, role: str, ticket_id: str) -> list[str]:
        with self.lock:
            return [m for t, m in self.sends if t == wp.TARGETS[role] and m.startswith(f"{ticket_id} --")]

    def listener(self, *, poll_seconds: float) -> nl.TicketBoardNotifyListener:
        gate = nl.PaneActivityGate(state_store=self.store, cursor_position_runner=self.tmux,
                                   capture_pane_runner=self.tmux, pane_pid_runner=self.tmux,
                                   process_table_reader=self.table, sleeper=lambda _s: None,
                                   director_startup_hold_seconds=0, role_runtimes=dict(wp.RUNTIMES))
        gate.proc_root = self.tmp / "proc"
        listener = nl.TicketBoardNotifyListener(
            conninfo=self.listener_url, project="pgu", sender=self.sender, activity_gate=gate.is_working,
            target_exists=lambda target: target in wp.TARGETS.values(), poll_seconds=poll_seconds,
            submission_confirm_seconds=0.3, submission_poll_seconds=0.05)
        listener.delivery_submitter = lambda _target: None
        real_claim = listener._claim_notification
        per_pass: dict[int, int] = {}

        def claim(conn):
            row = real_claim(conn)
            if row is not None:
                per_pass[row[0]] = per_pass.get(row[0], 0) + 1
                self.claims[row[0]] = self.claims.get(row[0], 0) + 1
                if per_pass[row[0]] > LOOP_CLAIMS:  # a retry loop: stop it, and say so, rather than spin
                    self.looped.append(f"notification {row[0]} claimed {per_pass[row[0]]} times in one pass")
                    listener.stop_event.set()
            return row

        listener._claim_notification = claim
        real_process = listener.process_due_notifications

        def one_pass(conn, **kwargs):
            per_pass.clear()
            return real_process(conn, **kwargs)

        listener.process_due_notifications = one_pass
        return listener

    def run_pass(self, before_claim=None) -> None:
        """One listener pass that does not wait: what is due now is judged, then it returns."""
        listener = self.listener(poll_seconds=0)
        listener._wait_for_notification = lambda _conn: False
        if before_claim is not None:
            inner = listener._claim_notification

            def claim(conn):
                before_claim()
                return inner(conn)

            listener._claim_notification = claim
        listener.listen_once(max_notifications=listener.delivered_count + 20)

    def close(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                self.end(process)


class Running:
    """The listener as production runs it: passes, then a real wait on its LISTEN until the next notice is due."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.listener = rig.listener(poll_seconds=3600)
        self.waiting_since: float | None = None  # when the wait it is blocked in now began
        self.errors: list[str] = []
        real_wait = self.listener._wait_for_notification

        def wait(conn):
            self.waiting_since = time.monotonic()
            try:
                return real_wait(conn)
            finally:
                self.waiting_since = None

        self.listener._wait_for_notification = wait
        started = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.idle(started)

    def _run(self) -> None:
        try:
            self.listener.listen_once(max_notifications=None)
        except Exception as exc:  # the listener's own failure is this suite's failed check, never a hang
            self.errors.append(repr(exc))

    def idle(self, since: float) -> None:
        """Wait until the listener, after `since`, finished a pass and is blocked on its LISTEN."""
        end = time.monotonic() + 60
        while self.thread.is_alive() and time.monotonic() < end:
            began = self.waiting_since
            if began is not None and began > since:
                break
            time.sleep(0.05)
        check(self.thread.is_alive() and not self.errors and (self.waiting_since or 0) > since,
              f"the listener is running and waiting: {self.errors}")

    def stop(self) -> None:
        self.listener.stop_event.set()
        self.rig.sql("NOTIFY ticket_board_state_transition, 'test over';")
        self.thread.join(60)
        check(not self.thread.is_alive() and not self.errors, f"the listener stopped cleanly: {self.errors}")


def delivered_within(rig: Rig, role: str, ticket_id: str, seconds: float) -> float | None:
    """Seconds until the ticket's notice reached the role's pane, or None if it had not within `seconds`."""
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        if rig.sent_to(role, ticket_id):
            return time.monotonic() - start
        time.sleep(0.05)
    return None


def resumed_before_start(rig: Rig) -> None:
    rig.register("director")
    before_reboot = rig.register("main")
    rig.end(before_reboot)  # main's row outlives its process, as across a reboot
    check(rig.as_director("SELECT ticket_board.pause_work('drain', 'reboot');") is not None, "drained")
    for ticket_id, role in (("PGU-2", "main"), ("PGU-3", "app"), ("PGU-5", "ops")):
        rig.ticket(ticket_id, role)
    rig.run_pass()
    held = [rig.notice(t)["error"] or "" for t in ("PGU-2", "PGU-3", "PGU-5")]
    check(all(e.startswith("work_paused") for e in held), f"the drain holds each notice: {held}")
    released = json.loads(rig.as_director("SELECT ticket_board.resume_work('back up');"))
    check(released["released_notices"] >= 3, f"resumed while main, app and ops are not running: {released}")

    gaps: list[float] = []
    for round_ in range(6):
        if round_:
            rig.let_gaps_pass("PGU-2", "PGU-3", "PGU-5")
        rig.run_pass()
        gaps.append(rig.notice("PGU-5")["due_in"])
    check(not rig.looped, f"no notice was retried in a loop: {rig.looped}")
    rows = {t: rig.notice(t) for t in ("PGU-2", "PGU-3", "PGU-5")}
    check(all(r["error"] == "role_runtime_unassigned" and r["attempts"] >= 7 and r["due_in"] > 120
              for r in rows.values()), f"pass after pass failed for want of a runtime, backed off to minutes: {rows}")
    check(not any(rig.sent_to(role, t) for t, role in (("PGU-2", "main"), ("PGU-3", "app"), ("PGU-5", "ops"))),
          f"nothing was sent to a role that was not running: {rig.sends}")
    # A role that never registers backs off as it always has: each gap doubles, up to the cap.
    doubling = [later / earlier for earlier, later in zip(gaps, gaps[1:]) if later < 290]
    check(all(1.8 < ratio < 2.2 for ratio in doubling) and len(doubling) >= 4 and gaps[-1] > 280,
          f"ops' gaps double pass after pass to the five-minute cap: {gaps}")

    # main has a second notice, held for something else: its deadline is its own.
    other = int(rig.sql("SELECT ticket_board.enqueue_notification('PGU-2', 'ticket_update', 'main', 'background', "
                        "'{\"kind\": \"ticket_update\", \"id\": \"PGU-2\", \"target_role\": \"main\"}'::jsonb, "
                        "'syrd902-other');"))
    rig.sql("UPDATE ticket_board.ticket_notification_queue SET last_error = 'owner_background_work (claim)', "
            f"next_attempt_at = clock_timestamp() + interval '20 minutes' WHERE id = {other};")
    # And one a listener holds claimed right now, also held for want of a runtime: it is that listener's to judge.
    claimed = int(rig.sql("SELECT ticket_board.enqueue_notification('PGU-2', 'ticket_update', 'main', 'in hand', "
                          "'{\"kind\": \"ticket_update\", \"id\": \"PGU-2\", \"target_role\": \"main\"}'::jsonb, "
                          "'syrd902-claimed');"))
    rig.sql("UPDATE ticket_board.ticket_notification_queue SET last_error = 'role_runtime_unassigned', "
            "claimed_at = clock_timestamp(), next_attempt_at = clock_timestamp() + interval '20 minutes' "
            f"WHERE id = {claimed};")

    running = Running(rig)
    try:
        before = {t: rig.notice(t) for t in ("PGU-3", "PGU-5")}
        ops_claims = rig.claims.get(before["PGU-5"]["id"], 0)
        rig.register("main")
        took = delivered_within(rig, "main", "PGU-2", PROMPT_SECONDS)
        check(took is not None, f"main registered: its held notice reached it within {PROMPT_SECONDS:g} s, not at "
              f"its backed-off try {rows['PGU-2']['due_in']:.0f} s out: {rig.notice('PGU-2')} {rig.sends}")
        traced = rig.sql("SELECT coalesce(json_agg(detail ->> 'attempts'), '[]')::text FROM "
                         "ticket_board.notification_trace WHERE event = 'role_registered' "
                         f"AND notification_id = {rows['PGU-2']['id']};")
        check(json.loads(traced) == [str(rows["PGU-2"]["attempts"])],
              f"the registration's release of the notice is traced, with the attempts it had: {traced}")
        running.idle(rig.last_send_at)
        after = {t: rig.notice(t) for t in ("PGU-3", "PGU-5")}
        check(all(after[t]["error"] == "role_runtime_unassigned" and after[t]["due_in"] > before[t]["due_in"] - 60
                  for t in after) and not rig.sent_to("app", "PGU-3"),
              f"another role's registration moves no deadline of app's or ops': {before} -> {after}")
        kept = float(rig.sql("SELECT extract(epoch FROM next_attempt_at - clock_timestamp()) FROM "
                             f"ticket_board.ticket_notification_queue WHERE id = {other};") or 0)
        check(kept > 18 * 60, f"main's notice held for background work keeps its own deadline, still queued: "
              f"{kept:.0f} s")
        in_hand = float(rig.sql("SELECT extract(epoch FROM next_attempt_at - clock_timestamp()) FROM "
                                f"ticket_board.ticket_notification_queue WHERE id = {claimed} AND claimed_at IS NOT NULL;")
                        or 0)
        check(in_hand > 18 * 60, f"and a notice a listener holds claimed is left to it, claim and deadline: {in_hand:.0f} s")

        rig.register("app")  # from no row at all
        took = delivered_within(rig, "app", "PGU-3", PROMPT_SECONDS)
        check(took is not None, f"app registered from no row: its held notice reached it within "
              f"{PROMPT_SECONDS:g} s: {rig.notice('PGU-3')}")
        running.idle(rig.last_send_at)
        ops = rig.notice("PGU-5")
        check(rig.claims.get(ops["id"], 0) == ops_claims and ops["error"] == "role_runtime_unassigned"
              and ops["due_in"] > 120 and not rig.sent_to("ops", "PGU-5"),
              f"ops, never registered, was not retried while the others came up: {ops}")
    finally:
        running.stop()
    check(not rig.looped, f"no notice was retried in a loop: {rig.looped}")
    rig.let_gaps_pass("PGU-5")
    rig.run_pass()
    ops = rig.notice("PGU-5")
    check(ops["error"] == "role_runtime_unassigned" and ops["due_in"] > 280 and not rig.looped,
          f"and when its gap runs out it backs off again, once: {ops} {rig.looped}")


def started_before_resume(rig: Rig) -> None:
    rig.register("audit")  # audit's pane is up first
    check(rig.as_director("SELECT ticket_board.pause_work('drain', 'second drain');") is not None, "drained again")
    rig.ticket("PGU-6", "audit", state="audit")
    rig.run_pass()
    check((rig.notice("PGU-6").get("error") or "").startswith("work_paused"), f"held: {rig.notice('PGU-6')}")
    running = Running(rig)
    try:
        rig.as_director("SELECT ticket_board.resume_work('started first');")
        took = delivered_within(rig, "audit", "PGU-6", PROMPT_SECONDS)
        check(took is not None, f"started, then resumed: delivered at the resume as before: {rig.notice('PGU-6')}")
    finally:
        running.stop()


def registered_mid_pass(rig: Rig) -> None:
    rig.ticket("PGU-7", "inspector", state="inspection")  # the Inspector's pane has not started
    rig.run_pass()
    check(rig.notice("PGU-7").get("error") == "role_runtime_unassigned", f"inspector is down: {rig.notice('PGU-7')}")
    rig.let_gaps_pass("PGU-7")
    armed = {"on": True}

    def register_now() -> None:  # after the pass read the assignments, before it claims the Inspector's notice
        if armed["on"]:
            armed["on"] = False
            rig.register("inspector")

    rig.run_pass(before_claim=register_now)
    check(rig.sent_to("inspector", "PGU-7"), f"registered mid-pass: delivered in that same pass, not after a gap: "
          f"{rig.notice('PGU-7')}")
    check(not rig.looped, f"no notice was retried in a loop: {rig.looped}")


def test_schema_sql_is_the_migration() -> None:
    owner = owning_migration("wake_notifications_for_registered_role").name
    check(owner == MIGRATION, f"the newest migration defining the trigger function is pgu1064: {owner}")
    try:
        assert_no_drift("wake_notifications_for_registered_role")
        drift = ""
    except AssertionError as exc:
        drift = str(exc)
    check(not drift, f"schema.sql's trigger function is pgu1064's: {drift}")


def main() -> int:
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    test_schema_sql_is_the_migration()
    with temporary_cluster(prefix="s902", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd902.") as tmp:
        rig = Rig(cluster, Path(tmp))
        try:
            resumed_before_start(rig)
            started_before_resume(rig)
            registered_mid_pass(rig)
        finally:
            rig.close()
    print(f"registration_wakes_held_notices_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
