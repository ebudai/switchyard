#!/usr/bin/env python3
"""SYRD-1127: the clock time a ticket spends testing, and one notice to the Director past the limit.

The User, 2026-12-24: testing in batches is the normal way of working, and they want to be warned when testing
itself gets slow. A run is a command under an implementer's or Audit's pane that declared itself to the board
(switchyard-bounded, tests/sweep.py); the listener's lease pass records it (`ticket_test_time`).

On a board built as production builds one:
- the real lease pass over a real `switchyard-bounded` process records its run for the ticket the role holds;
- overlapping runs count once, runs one after the other add up, and the first time past the limit tells the
  Director once; a later run, or a later round, adds to the total and tells nobody;
- an implementer's and Audit's runs count, the Director's, the Librarian's and Router's do not, and a run for no
  ticket counts for none;
- the limit can be changed and turned off, and the runs are recorded either way;
- the ticket's read shows the time, and its notice stays the Director's whatever the ticket does after.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

PANE_ENV_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL")
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        label = re.split(r": [\[{(]", detail, maxsplit=1)[0]
        raise AssertionError(f"{detail}\nFAILED CHECK: {label}")
    CHECKS += 1


def _write_stat(proc_root: Path, pid: int, state: str, ticks: int, *, ppid: int = 1, pgid: int = 1,
                session: int = 1, comm: str = "proc") -> None:
    entry = proc_root / str(pid)
    entry.mkdir(parents=True, exist_ok=True)
    # /proc/<pid>/stat after "(comm) ": state, ppid, pgid, session, 15 other fields, starttime (index 19).
    fields = [state, str(ppid), str(pgid), str(session)] + ["0"] * 15 + [str(ticks)]
    (entry / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")


def module_checks() -> None:
    from scripts.ticket_board import execution_lease as lease_mod, ticket_test_time as tt

    env = lambda value: {tt.NOTICE_ENV: value}
    check(tt.limit_seconds({}) == 3600.0, "the default limit is 60 minutes")
    check(tt.limit_seconds(env("45m")) == 2700.0, "the project's limit is read")
    check(tt.limit_seconds(env("off")) is None and tt.limit_seconds(env(" OFF ")) is None, "it can be turned off")
    check(tt.limit_seconds(env("soon")) == 3600.0, "a value that is no duration is the default, not off")
    text = tt.describe("PGU-1", {"seconds": 2460, "runs": 2, "longest": [
        {"role": "main", "seconds": 1200, "command": "sweep.py --all", "label": "sweep of 9 suites"},
        {"role": "audit", "seconds": 40, "command": "x", "label": ""}]}, 1800.0)
    check("PGU-1 has spent 41 min testing" in text and "30 min limit" in text and "set-notice-limits --test-time" in text,
          f"the notice names the ticket, total, limit, and how to adjust it: {text}")
    check("main 20 min `sweep.py --all` (sweep of 9 suites)" in text and "audit 40 s `x`" in text,
          f"and the longest runs: {text}")

    with tempfile.TemporaryDirectory(prefix="syrd1204.") as tmp:
        fake_proc = Path(tmp) / "proc"
        _write_stat(fake_proc, 4242, "Z", 99999, ppid=1, pgid=4242, session=4242, comm="zombie")
        check(tt._declared_alive({"wrapper_pid": 4242, "wrapper_ticks": 99999}, fake_proc) is False,
              "_declared_alive with a zombie process is not alive")
        _write_stat(fake_proc, 4243, "S", 99999, ppid=1, pgid=4243, session=4243, comm="live")
        check(tt._declared_alive({"wrapper_pid": 4243, "wrapper_ticks": 99998}, fake_proc) is False,
              "_declared_alive with a live pid and wrong start ticks is not alive")
        check(tt._declared_alive({"wrapper_pid": 4243, "wrapper_ticks": 99999}, fake_proc) is True,
              "_declared_alive with a live pid and matching start ticks is alive")

        lease_dir = Path(tmp) / "leases"
        now = time.time()
        written_path = lease_mod.declare(lease_dir, 12345, 67890, deadline=now + 60, hard=False, command="echo hi")
        written_ticks = json.loads(written_path.read_text(encoding="utf-8")).get("wrapper_ticks")
        found = lease_mod.declaration(lease_dir, 12345, 67890, now=now)
        check(isinstance(written_ticks, int) and written_ticks > 0
              and found is not None and found.get("wrapper_ticks") == written_ticks,
              f"declaration() forwards wrapper_ticks as written by declare(): written={written_ticks!r} found={found!r}")


def main() -> int:
    for name in [name for name in os.environ if name.startswith(PANE_ENV_PREFIXES)]:
        del os.environ[name]
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    module_checks()

    import psycopg
    from psycopg.rows import dict_row

    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from temporary_cluster import temporary_cluster
    from scripts.ticket_board import (execution_lease as lease_mod, execution_lease_pass as lp, notify_listener as nl,
                                      ticket_test_time as tt)
    from scripts.ticket_board.notification_eligibility import NotificationEligibility
    from scripts.ticket_board.pane_activity_gate import read_process_table
    from scripts.ticket_board.read_client import format_ticket

    jobs: list[subprocess.Popen] = []
    with temporary_cluster(prefix="s1127", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1127.") as tmp:
        tmp_path = Path(tmp)
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        os.environ["TICKET_BOARD_PANE_STATE_DIR"] = str(state_dir)  # what a pane is given, so the wrapper finds it
        admin = build_board(fixture, cluster, ROOT, "board")
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board",
                                                                   fixture.SERVICE_ROLE))
        app.apply_workflow(workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        for ticket, assignee in (("PGU-1", "main"), ("PGU-2", "main"), ("PGU-3", "app"), ("PGU-4", "ops"),
                                 ("PGU-5", "main")):
            fixture.seed_postgres_ticket(admin, ticket, title=ticket, state="in_progress", assignee=assignee,
                                         commit_exempt=True)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        conn = psycopg.connect(listener_url, autocommit=True, row_factory=dict_row)
        warnings: list[str] = []
        listener = SimpleNamespace(logger=SimpleNamespace(warning=lambda *a: warnings.append(a[0] % a[1:])))

        def notices(ticket: str = "PGU-1") -> list[dict]:
            return json.loads(sql("SELECT coalesce(json_agg(json_build_object('role', target_role, 'payload', payload) "
                                  "ORDER BY id), '[]')::text FROM ticket_board.ticket_notification_queue "
                                  f"WHERE payload->>'kind' = 'test_time' AND ticket_id = '{ticket}';"))

        def lease(role: str, ticket: str, child: str, minutes: float) -> int:
            """A lease the listener holds for a run that began `minutes` ago."""
            row = conn.execute("SELECT ticket_board.observe_execution_lease(%s, %s, 1, 1, 1, "
                               "clock_timestamp() - make_interval(secs => %s), 'sweep.py --all', %s, NULL, "
                               "clock_timestamp() + interval '1 hour', 'declared', false, '{}'::jsonb) AS l",
                               (role, child, minutes * 60, ticket or None)).fetchone()
            return int(row["l"]["id"])

        declared: dict[tuple, float] = {}

        def look(lease_id: int, minutes: float, label: str = "sweep of 3 suites") -> bool:
            at = declared.setdefault((lease_id, minutes), time.time() - minutes * 60)  # one declaration, one time
            return tt.record(listener, conn, lease_id, {"declared_at": at, "label": label})

        def total(ticket: str) -> int:
            value = sql(f"SELECT ticket_board.ticket_test_time('{ticket}')->>'seconds';")
            return int(value or 0)

        def move_back(lease_id: int, minutes: float) -> None:
            sql(f"UPDATE ticket_board.ticket_test_runs SET started_at = started_at - interval '{minutes} min', "
                f"seen_at = seen_at - interval '{minutes} min' WHERE lease_id = {lease_id};")

        # ---- who counts -------------------------------------------------------------------------------------------
        counted = json.loads(sql("SELECT json_object_agg(r, ticket_board.test_run_counts(r))::text FROM unnest(ARRAY["
                                 "'main','app','ops','audit','director','librarian','router','inspector','research',"
                                 "'user','']) r;"))
        check({role for role, yes in counted.items() if yes} == {"main", "app", "ops", "audit"},
              f"implementers' and Audit's runs count: {counted}")

        # ---- overlapping runs count once ----------------------------------------------------------------------------
        first, second = lease("main", "PGU-1", "a@1", 40), lease("audit", "PGU-1", "b@1", 40)
        check(look(first, 40) is False and look(second, 40) is False, "40 minutes and a run over it: under the limit")
        check(2395 <= total("PGU-1") <= 2410, f"two overlapping 40-minute runs count as 40 minutes: {total('PGU-1')}")
        check(notices() == [], f"and nobody is told: {notices()}")

        # ---- one after the other: past the limit, told once ----------------------------------------------------------
        move_back(first, 50)  # the first ran from 90 to 50 minutes ago
        check(4795 <= total("PGU-1") <= 4810, f"one after the other they add up: {total('PGU-1')}")
        check(look(second, 40) is True, "the next look, past the limit, tells the Director")
        found = notices()
        check([n["role"] for n in found] == ["director"], f"one notice, to the Director only: {found}")
        message = found[0]["payload"]["message"]
        check("PGU-1 has spent 80 min testing" in message and "60 min limit" in message and "`sweep.py --all`" in message
              and "(sweep of 3 suites)" in message, f"it names the ticket, the total and the runs: {message}")
        check(look(second, 40) is False and len(notices()) == 1, "and not again")
        check(sql("SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE target_role IN ('main','audit') "
                  "AND payload->>'kind' = 'test_time';") == "0", "the implementer is not told")

        # ---- a later round adds to the total and tells nobody --------------------------------------------------------
        sql("DELETE FROM ticket_board.ticket_notification_queue WHERE payload->>'kind' = 'test_time';")  # delivered
        move_back(second, 100)
        later = lease("main", "PGU-1", "c@1", 10)
        before = total("PGU-1")
        check(look(later, 10) is False and total("PGU-1") - before >= 595, f"a later run adds: {before} {total('PGU-1')}")
        check(notices() == [], f"and no second notice: {notices()}")
        again = conn.execute("SELECT ticket_board.note_ticket_test_time('PGU-1', 9999, 'again') AS noted").fetchone()
        check(again["noted"] is False and notices() == [], "the board itself refuses a second notice for a ticket")

        # ---- what counts for nothing -------------------------------------------------------------------------------
        for role, ticket, child in (("director", "PGU-2", "d@1"), ("librarian", "PGU-2", "e@1"), ("main", "", "f@1")):
            run = lease(role, ticket, child, 120)
            check(look(run, 120) is False, f"a {role} run for {ticket or 'no ticket'} tells nobody")
        check(total("PGU-2") == 0 and notices("PGU-2") == [], "a batch run or a run for no ticket is counted nowhere")

        # ---- the project's limit -----------------------------------------------------------------------------------
        os.environ[tt.NOTICE_ENV] = "off"
        run = lease("app", "PGU-3", "g@1", 90)
        check(look(run, 90) is False and total("PGU-3") >= 5300 and notices("PGU-3") == [],
              f"off: recorded, nobody told: {total('PGU-3')}")
        os.environ[tt.NOTICE_ENV] = "2h"
        check(look(run, 90) is False and notices("PGU-3") == [], "a longer limit is not passed")
        os.environ[tt.NOTICE_ENV] = "1h"
        check(look(run, 90) is True and len(notices("PGU-3")) == 1, "the project's own limit is")
        del os.environ[tt.NOTICE_ENV]

        # ---- a claimed start before the command began is held to the command's own start ----------------------------
        run = lease("ops", "PGU-4", "h@1", 1)
        look(run, 600)
        check(total("PGU-4") <= 70, f"a run cannot claim to have started before its process: {total('PGU-4')}")

        # ---- the notice is the Director's, whatever the ticket does after ------------------------------------------
        payload = json.dumps(notices("PGU-3")[0]["payload"])
        eligibility = NotificationEligibility(logger=logging.getLogger("syrd1127"), ledger=None,
                                              workflow=lambda: workflow(ROOT), decode_text=str)
        eligibility._current_ticket_state = lambda _conn, _ticket: ("done", "app", False, False, False)
        check(eligibility._notification_is_current(conn, "PGU-3", "director", payload) is True
              and eligibility._notification_is_current(conn, "PGU-3", "app", payload) is False,
              "it is delivered to the Director, also once the ticket is done")

        # ---- the read shows it ---------------------------------------------------------------------------------------
        ticket = app.get_ticket("PGU-3")
        check((ticket.get("test_time") or {}).get("seconds", 0) >= 5300 and ticket["test_time"]["runs"] == 1,
              f"the ticket's read carries its test time: {ticket.get('test_time')}")
        check("  test_time: 90 min in 1 run(s)" in format_ticket(ticket), f"and ticket-board-read shows it: {format_ticket(ticket)[:900]}")
        check(app.get_ticket("PGU-4")["test_time"]["runs"] == 1 and "test_time" not in format_ticket(app.get_ticket("PGU-2") | {"test_time": None}),
              "a ticket with no run shows no line")
        # ---- the real lease pass over a real switchyard-bounded command ----------------------------------------------
        # The session starts three seconds before the run declares itself: they are not test time.
        proc = fixture_processes.standin(["bash", "-c", 'sleep 3; exec "$0" --expect 5m --label "real run" -- sleep 60',
                                 str(ROOT / "scripts/switchyard-bounded")], start_new_session=True, cwd=str(tmp_path),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        jobs.append(proc)
        deadline = time.time() + 30
        while not list((state_dir / "leases").glob(f"{proc.pid}-*.json")) and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(1.5)
        gate = SimpleNamespace(_child_work_sample=None, role_targets={"app": "pgu-app:0.0"},
                               _pane_pid=lambda _target: os.getpid(), process_table_reader=read_process_table,
                               proc_root="/proc", LAUNCHER_SEED_SETTLE_SECONDS=0,
                               state_store=SimpleNamespace(state_dir=str(state_dir), read=lambda _target: None))
        real = SimpleNamespace(activity_gate=SimpleNamespace(__self__=gate), logger=listener.logger,
                               activity_hold=SimpleNamespace(_terminal_states=lambda: {"done", "cancelled"}))
        def recorded() -> list[dict]:
            return json.loads(sql("SELECT coalesce(json_agg(json_build_object('ticket', ticket_id, 'role', role, "
                                  "'label', label, 'span', extract(epoch FROM seen_at - started_at))), '[]')::text "
                                  "FROM ticket_board.ticket_test_runs WHERE label = 'real run';"))

        lp.run(real, conn)
        rows = recorded()
        check(len(rows) == 1 and rows[0]["ticket"] == "PGU-3" and rows[0]["role"] == "app",
              f"the pass records the declared run for the role's ticket: {rows} {warnings}")
        first_span = rows[0]["span"]
        check(1.0 <= first_span < 3.0, f"from the run's declaration, not the command's start: {first_span}")
        time.sleep(1.5)
        lp.run(real, conn)
        rows = recorded()
        check(len(rows) == 1 and rows[0]["span"] >= first_span + 1.4, f"a later look moves its end: {first_span} {rows}")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)

        # ---- one shell, two declared commands with a gap, then a queued sweep's wait -------------------------------
        # Started as a role's CLI starts a command: a shell, which is the session's leader.
        bounded = str(ROOT / "scripts/switchyard-bounded")
        wait = ("import sys, time; sys.path.insert(0, sys.argv[1]); from scripts.ticket_board import execution_lease as e; "
                "own = e.SessionLease(); own.declare(600, hard=False, label=e.TURN_WAIT_LABEL, command='sweep.py'); "
                "time.sleep(3); own.withdraw()")
        (tmp_path / "one_test.py").write_text("import time; time.sleep(3)\n")
        script = ('"$0" --expect 5m --label one -- python3 one_test.py; sleep 6; '
                  '"$0" --expect 5m --label two -- python3 one_test.py; python3 -c "$1" "$2"; sleep 3')
        os.environ[tt.NOTICE_ENV] = "1s"
        for table in ("ticket_test_runs", "ticket_test_notices", "ticket_notification_queue"):
            sql(f"DELETE FROM ticket_board.{table} WHERE ticket_id = 'PGU-3';")  # start this ticket's time afresh
        proc = subprocess.Popen(["zsh" if shutil.which("zsh") else "bash", "-c", script, bounded, wait, str(ROOT)],
                                start_new_session=True, cwd=str(tmp_path), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        jobs.append(proc)
        deadline = time.time() + 60
        while proc.poll() is None and time.time() < deadline:
            lp.run(real, conn)
            time.sleep(0.25)
        del os.environ[tt.NOTICE_ENV]
        two = json.loads(sql("SELECT json_agg(json_build_object('label', label, 'command', command, 'lease', lease_id, "
                             "'span', extract(epoch FROM seen_at - started_at)) ORDER BY declared_at)::text "
                             "FROM ticket_board.ticket_test_runs WHERE label IN ('one', 'two', 'sweep waiting for its turn');"))
        check([row["label"] for row in two] == ["one", "two"] and two[0]["lease"] == two[1]["lease"],
              f"two declarations of one session are two runs, and the queue wait is none: {two}")
        check(all(1.5 <= row["span"] < 4.5 for row in two) and total("PGU-3") < 9,
              f"the time between them is not test time: {two} {total('PGU-3')}")
        check(all(row["command"] == "python3 one_test.py" for row in two),
              f"a run is named by the command it declared, not by the shell: {two}")
        newest = [n["payload"]["message"] for n in notices("PGU-3")]
        check(len(newest) == 1 and "`python3 one_test.py` (one)" in newest[0], f"and the notice says so: {newest}")
        check(tt._plain("a\nb\x1b[2J\u00e9" + "x" * 300, 12) == "a b [2J?xxxx", "a role's own text is one bounded line")

        # ---- more than three runs: the notice names the three longest, never the shortest ---------------------------
        durations = (("run 1", 2, 200), ("run 2", 18, 160), ("run 3", 6, 120), ("run 4", 24, 80), ("run 5", 14, 0))
        told = []
        for index, (label, mins, back) in enumerate(durations, start=1):
            run = lease("main", "PGU-5", f"l{index}@1", mins)
            told.append(look(run, mins, label=label))
            if back:
                move_back(run, back)
        check(told == [False, False, False, False, True], f"only the fifth run passes 60 min: {told}")
        found = notices("PGU-5")
        check(len(found) == 1, f"one notice for five runs: {found}")
        message = found[0]["payload"]["message"]
        check("(run 4)" in message and "(run 2)" in message and "(run 5)" in message
              and "(run 1)" not in message and "(run 3)" not in message,
              f"the notice names the three longest, not the shortest: {message}")
        check(message.index("(run 4)") < message.index("(run 2)") < message.index("(run 5)"),
              f"ordered longest first: {message}")
        longest = app.get_ticket("PGU-5")["test_time"]["longest"]
        check([item["label"] for item in longest] == ["run 4", "run 2", "run 5"],
              f"ticket read carries the three longest: {longest}")

        # ---- command and label text is cleaned where it is stored, not only in the helper ---------------------------
        dirty_cmd = "cmd\nline\x1b[2J\u00e9" + "c" * (lease_mod.COMMAND_CHARS + 50)
        dirty_label = "lbl\nline\x1b[31m\u00e9" + "l" * 200
        dirty_run = lease("ops", "PGU-4", "clean@1", 1)
        tt.record(listener, conn, dirty_run, {"declared_at": time.time() - 30, "command": dirty_cmd,
                                              "label": dirty_label})
        stored = json.loads(sql(f"SELECT json_build_object('command', command, 'label', label)::text "
                                f"FROM ticket_board.ticket_test_runs WHERE lease_id = {dirty_run};"))
        check(stored["command"] == tt._plain(dirty_cmd, lease_mod.COMMAND_CHARS)
              and len(stored["command"]) == lease_mod.COMMAND_CHARS
              and "\n" not in stored["command"] and "\x1b" not in stored["command"] and "\u00e9" not in stored["command"],
              f"stored command is cleaned and bounded: {stored!r}")
        check(stored["label"] == tt._plain(dirty_label, 120)
              and len(stored["label"]) == 120
              and "\n" not in stored["label"] and "\x1b" not in stored["label"] and "\u00e9" not in stored["label"],
              f"stored label is cleaned and bounded: {stored!r}")

        # ---- a switchyard-bounded killed with SIGKILL stops counting while its shell lives --------------------------
        child_pid_file = tmp_path / "killed_child.pid"
        killed_script = ('"$0" --expect 5m --label killed -- bash -c \'echo $$ > "$1"; exec sleep 30\' _ "$1"; sleep 30')
        proc = subprocess.Popen(["bash", "-c", killed_script, bounded, str(child_pid_file)],
                                start_new_session=True, cwd=str(tmp_path), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        jobs.append(proc)
        child_pid = 0
        try:
            deadline = time.time() + 30
            lease_files: list[Path] = []
            while (not lease_files or not child_pid_file.is_file()) and time.time() < deadline:
                lease_files = list((state_dir / "leases").glob(f"{proc.pid}-*.json"))
                time.sleep(0.1)
            check(len(lease_files) == 1 and child_pid_file.is_file(), "the bounded run declared itself and started")
            child_pid = int(child_pid_file.read_text().strip())
            wrapper_pid = int(json.loads(lease_files[0].read_text())["wrapper_pid"])
            time.sleep(1.0)
            lp.run(real, conn)
            rows = json.loads(sql("SELECT coalesce(json_agg(json_build_object('span', "
                                  "extract(epoch FROM seen_at - started_at))), '[]')::text "
                                  "FROM ticket_board.ticket_test_runs WHERE label = 'killed';"))
            check(len(rows) == 1 and rows[0]["span"] >= 0.8, f"the running bounded command is counted: {rows}")
            first_span = rows[0]["span"]
            os.kill(wrapper_pid, signal.SIGKILL)
            time.sleep(1.5)
            check(proc.poll() is None and lease_files[0].is_file(),
                  "the shell still lives and the declaration file was left behind after SIGKILL")
            lp.run(real, conn)
            rows = json.loads(sql("SELECT coalesce(json_agg(json_build_object('span', "
                                  "extract(epoch FROM seen_at - started_at))), '[]')::text "
                                  "FROM ticket_board.ticket_test_runs WHERE label = 'killed';"))
            check(len(rows) == 1 and rows[0]["span"] == first_span,
                  f"after SIGKILL the run stops counting even while its shell lives: {first_span} {rows}")
        finally:
            if child_pid > 0:
                try:
                    os.kill(child_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            if proc.poll() is None:
                proc.wait(timeout=30)

        # ---- the lease pass hands its own proc_root to record -------------------------------------------------------
        custom_proc = tmp_path / "custom_proc"
        custom_state = tmp_path / "custom_state"
        custom_leases = lease_mod.lease_dir(custom_state)
        self_pid = os.getpid()
        real_self_ticks = lease_mod.start_ticks(self_pid)
        fake_self_ticks = real_self_ticks + 123456
        check(real_self_ticks > 0 and fake_self_ticks != real_self_ticks,
              f"readable own start ticks for proc_root check: {real_self_ticks}")
        holder_pid, holder_ticks = 200200, 50000
        _write_stat(custom_proc, 100100, "S", 10000, ppid=1, pgid=100100, session=100100, comm="pane")
        _write_stat(custom_proc, holder_pid, "S", holder_ticks, ppid=100100, pgid=holder_pid, session=holder_pid,
                    comm="sh")
        (custom_proc / str(holder_pid) / "cmdline").write_bytes(b"sh\x00-c\x00sleep\x00")
        _write_stat(custom_proc, self_pid, "S", fake_self_ticks, ppid=holder_pid, pgid=holder_pid, session=holder_pid,
                    comm="wrapper")
        now = time.time()
        decl_path = lease_mod.declare(custom_leases, holder_pid, holder_ticks, deadline=now + 300, hard=False,
                                      command="sleep 300", label="proc root check")
        decl = json.loads(decl_path.read_text(encoding="utf-8"))
        decl["wrapper_pid"] = self_pid
        decl["wrapper_ticks"] = fake_self_ticks
        decl_path.write_text(json.dumps(decl, sort_keys=True), encoding="utf-8")
        custom_gate = SimpleNamespace(
            _child_work_sample=None, role_targets={"app": "pgu-app:0.0"}, _pane_pid=lambda _target: 100100,
            process_table_reader=lambda: [(100100, 1, 0, 100100, now - 60),
                                          (holder_pid, 100100, 0, holder_pid, now - 30)],
            proc_root=str(custom_proc), LAUNCHER_SEED_SETTLE_SECONDS=0,
            state_store=SimpleNamespace(state_dir=str(custom_state), read=lambda _target: None))
        custom_real = SimpleNamespace(activity_gate=SimpleNamespace(__self__=custom_gate), logger=listener.logger,
                                      activity_hold=SimpleNamespace(_terminal_states=lambda: {"done", "cancelled"}))
        lp.run(custom_real, conn)
        rows = json.loads(sql("SELECT coalesce(json_agg(json_build_object('label', label, 'role', role)), '[]')::text "
                              "FROM ticket_board.ticket_test_runs WHERE label = 'proc root check';"))
        check(len(rows) == 1 and rows[0]["role"] == "app",
              f"the lease pass hands its own proc_root to record: {rows} {warnings}")

        check(warnings == [], f"nothing was logged as failed: {warnings}")
        conn.close()
    for job in jobs:
        if job.poll() is None:
            job.kill()
    print(f"ticket_test_time_test: {CHECKS} checks OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
