#!/usr/bin/env python3
"""SYRD-1231: the Detective judges what a test batch left over; without one, the Director does.

Production-built boards, the real HTTP server, the real listener with an injected sender, the real `ticket-board-write` and
`ticket-board-read`, and a real repository the board checks commits in. Finished tickets are built by the implementer they name.

Each part has a board of its own, copied from one that is built once; name parts on the command line to run only those.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import test_batches_board_test as batches  # noqa: E402  (isolates the tmux bus)
from test_batches_board_test import Batches, Board, check, fixture, fixture_post, rig  # noqa: E402
from schema_function_drift import assert_no_drift, owning_migration  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from scripts.ticket_board import batch_detective, read_client, schema_compatibility, workflow_config  # noqa: E402
from scripts.ticket_board.detective_setup import with_detective, without_detective  # noqa: E402

MIGRATION = next((ROOT / "scripts/ticket_board/migrations").glob("pgu*_syrd1231_detective.sql"))
TEMPLATE = "s1231_template"
WHO = {"pgu-director:0.0": "director", "pgu-detective:0.0": "detective", "pgu-main:0.0": "main", "pgu-app:0.0": "app", "pgu-ops:0.0": "ops"}


def copied_board(cluster, dbname: str, *, before: Path | None = None, build=rig.build_board) -> str:
    """A fresh board like `rig.build_board`'s, as a copy of the one this run built; an older one is built."""
    if before:
        return build(cluster, dbname, before=before)
    fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T", TEMPLATE, dbname])
    return fixture.conninfo(cluster.socket_dir, cluster.port, dbname)


class Judged(Batches):
    """A board whose implementers finished tickets, with a Detective unless `detective` is False."""

    def __init__(self, cluster, name: str, root: Path, *, detective: bool = True, before: Path | None = None) -> None:
        super().__init__(cluster, name, root, every=50, before=before)
        self.pane: datetime | None = None  # since when the Detective's pane is idle; `pane_state` reads the real hook state
        if detective:
            self.change(lambda document: with_detective(document, runtime="claude"))
            self.start("detective", "claude")
        self.built: dict[str, str] = {}
        self.handed = 0

    def change(self, how) -> None:
        served = self.app.workflow_document()
        self.app.apply_workflow(how(served["document"]), expected_revision=served["revision"], dry_run=False, caller_role="director")

    def start(self, role: str, runtime: str) -> None:
        """A process for the role's pane, as its launcher registers one: a new one replaces the last."""
        from scripts.ticket_board.peer_identity import read_process
        sleeper = fixture_processes.standin(["sleep", "3600"])
        self.sleepers.append(sleeper)
        self.sql("INSERT INTO ticket_board.role_runtime_assignments AS a (role, runtime, actual_target, worktree, session_dir, process_pid, "
                 f"process_start_time, process_uid) VALUES ('{role}', '{runtime}', 'pgu-{role}:0.0', '/w/{role}', '/s/{role}', {sleeper.pid}, "
                 f"{read_process(sleeper.pid).start_time}, {os.getuid()}) ON CONFLICT (role) DO UPDATE SET runtime = EXCLUDED.runtime, "
                 "process_pid = EXCLUDED.process_pid, process_start_time = EXCLUDED.process_start_time, generation = a.generation + 1, "
                 "registered_at = clock_timestamp();")

    def unused(self) -> str:
        """The next ticket id: the board numbers its own tickets too."""
        self.number = max(self.number, int(self.sql("SELECT coalesce(max(ticket_number), 0) FROM ticket_board.tickets;"))) + 1
        return f"PGU-{self.number}"

    def finished(self, implementer: str) -> str:
        """A ticket that implementer built, closed on a commit of its own."""
        ticket = self.unused()
        fixture.seed_postgres_ticket(self.admin, ticket, title=ticket, state="in_progress", assignee=implementer)
        self.ok(self.act(ticket, "force_move", "director", state="director_review", assignee="director", reason="built"))
        # Audit's sign-off, which is not what is tested here: set with the triggers off.
        self.sql("BEGIN; SET LOCAL session_replication_role = replica; "
                 f"UPDATE ticket_board.tickets SET audit_signoff = true WHERE id = '{ticket}'; COMMIT;")
        self.close(ticket)
        self.built[ticket] = self.git("rev-parse", "HEAD")
        return ticket

    def waiting(self, implementer: str) -> str:
        ticket = self.unused()
        fixture.seed_postgres_ticket(self.admin, ticket, title=ticket, state="analysis", assignee="director", commit_exempt=True)
        self.ok(self.act(ticket, "route", "director", state="in_progress", assignee=implementer))
        return ticket

    def batch(self, *failures: tuple) -> int:
        """A batch on main that left these over, run and recorded by the program: each the suite, the commit that is blamed
        and, where it was not just red once, the outcomes of its runs on the tested commit."""
        with rig.psycopg.connect(self.listener_url, autocommit=True) as conn:
            self.ok(self.write("batch-start", "--commit", self.git("rev-parse", "HEAD")))
            number = self.record()["open"]["id"]
            self.sql(f"UPDATE ticket_board.test_batches SET by_program = true WHERE id = {number};")
            tip = self.git("rev-parse", "HEAD")
            result = {"complete": True, "log": "/logs", "failures": [
                {"suite": suite, "finding": "break" if blamed else "no_result", "blamed": blamed, "log": f"/logs/{suite}",
                 "runs": [{"commit": tip, "outcome": outcome} for outcome in outcomes or ["red"]]}
                for suite, blamed, *outcomes in failures]}
            conn.execute("SELECT ticket_board.record_test_batch_run(%s, %s::jsonb)", (number, json.dumps(result)))
        self.handed = number
        return number

    def heard(self) -> list[tuple[str, str]]:
        """What some passes of the real listener type into the panes, every turn being over: (role, text)."""
        before = len(self.sent)
        for _ in range(4):
            self.busy.clear()
            self.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                     "WHERE dead_lettered_at IS NULL AND claimed_at IS NULL;")
            with mock.patch.object(batch_detective, "_idle_since", lambda _listener: self.pane):
                self.listener.listen_once(max_notifications=self.listener.delivered_count + 100)
        self.busy.clear()
        return [(WHO.get(target, target), text) for target, text in self.sent[before:]]

    def of_batches(self) -> list[tuple[str, str]]:
        return [(role, text) for role, text in self.heard() if "TEST BATCH" in text or role == "detective"]

    def judge(self, *argv: str, role: str = "detective") -> dict:
        """A write of the Detective's, on the batch it was handed last unless another is named."""
        named = () if "--batch" in argv or argv[0] == "batch-start" else ("--batch", str(self.handed))
        return self.write(*argv, *named, role=role)

    def repairs(self) -> list[dict]:
        return next(batch for batch in self.record()["batches"])["repairs"]

    def queue(self, implementer: str) -> list[str]:
        return json.loads(self.sql("SELECT coalesce(json_agg(ticket_id ORDER BY queue_position), '[]') FROM ticket_board.serial_queue() "
                                   f"WHERE implementer = '{implementer}';"))

    def ago(self, minutes: float, number: int) -> None:
        """The batch, its hand-off and the notices of it, as if that long ago."""
        self.sql(f"UPDATE ticket_board.test_batches SET handed_at = handed_at - interval '{minutes} minutes' WHERE id = {number}; "
                 f"UPDATE ticket_board.notification_trace SET ts = ts - interval '{minutes} minutes' WHERE kind = 'test_batch_judge'; "
                 f"UPDATE ticket_board.role_runtime_assignments SET registered_at = registered_at - interval '{minutes} minutes';")


def shut(board: Judged) -> None:
    Board.close(board)


def causes(cluster, root: Path) -> None:
    """Two red suites of one cause and one of another: one hand-off, two tickets, each first in the right queue."""
    board = Judged(cluster, "causes", root)
    try:
        by_main, by_app = board.finished("main"), board.finished("app")
        active, waiting = board.waiting("main"), board.waiting("main")
        elsewhere = board.waiting("app")  # it names the same commit, and is newer, but the batch does not cover it
        board.sql("BEGIN; SET LOCAL session_replication_role = replica; UPDATE ticket_board.tickets SET updated_at = clock_timestamp(), "
                  f"commit_hash = '{board.built[by_main]}' WHERE id = '{elsewhere}'; COMMIT;")
        board.heard()
        check(board.queue("main") == [active, waiting], board.queue("main"))
        number = board.batch(("a_test", board.built[by_main]), ("b_test", board.built[by_main]), ("c_test", board.built[by_main]))
        told = board.of_batches()
        check([role for role, _text in told] == ["detective", "detective"] and told[0][1] == "/clear", ("one hand-off, on a cleared session", told))
        said = told[1][1]
        check(said.startswith("You are the Detective") and "switchyard-detective skill" in said and "a_test, b_test, c_test" in said
              and "batch-judge" in said and "batch-ticket" in said and f"--batch {number}" in said, said)
        check(board.of_batches() == [], "once, for all of them")
        check("with the Detective" in board.read("director").splitlines()[0], board.read("director"))
        seen = board.read("batches", role="detective")
        check("/logs/a_test" in seen and "the record knows nothing of this suite" in seen, seen)

        # The blamed commit of c_test is wrong: corrected, and the record keeps both.
        check("say whether that is right" in board.judge("batch-judge", "a_test", "--fault", "product").get("refused", ""), "in words")
        for suite in ("a_test", "b_test"):
            board.ok(board.judge("batch-judge", suite, "--fault", "product", "--commit", "same", "--note", "one cause"))
        got = board.ok(board.judge("batch-judge", "c_test", "--fault", "test", "--commit", board.built[by_app][:12]))["test_batch"]
        c = got["failures"][2]
        check((c["blamed"], c["commit"], c["commit_verdict"], c["judged_by"]) == (board.built[by_main], board.built[by_app], "corrected", "detective"), c)

        # The result waits for the tickets, and a ticket is for one cause.
        refused = board.judge("batch-result", "failed")
        check("faults with no ticket (batch-ticket): a_test, b_test, c_test" in refused.get("refused", ""), refused)
        text = ("--title", "It is broken", "--body", "How it shows, and `what` repaired means.")
        refused = board.judge("batch-ticket", "a_test", "c_test", *text)
        check("broken by different commits" in refused.get("refused", ""), refused)
        refused = board.judge("batch-ticket", "a_test", "--caused-by", by_app, *text)
        check(f"is the commit of {by_main}, not of {by_app}" in refused.get("refused", ""), refused)
        one = board.ok(board.judge("batch-ticket", "a_test", "b_test", *text))["ticket"]
        check((one["cause"], one["commit"], one["assignee"], one["state"], one["filed_by"])
              == (by_main, board.built[by_main], "main", "in_progress", "detective"), one)
        refused = board.judge("batch-ticket", "a_test", *text)
        check(f"one ticket for each cause: a_test has {one['ticket']}" in refused.get("refused", ""), ("never twice", refused))
        two = board.ok(board.judge("batch-ticket", "c_test", *text, "--undo", "every install is broken by it"))["ticket"]
        check((two["cause"], two["assignee"], two["undo"]) == (by_app, "app", "every install is broken by it"), two)

        # Each is first of what waits, and does not interrupt what is under way.
        check(board.queue("main") == [active, one["ticket"], waiting], ("behind the work under way, before the older ticket", board.queue("main")))
        check(board.queue("app")[1] == two["ticket"], board.queue("app"))
        ticket = board.ticket(one["ticket"])
        check(ticket["cause"]["caused_by"] == {"ticket": by_main, "commit": board.built[by_main], "set_by": "detective", "first": by_main},
              ("the Detective's repair says what caused it", ticket["cause"]))
        for words in (f"At filing the batch traced it to {by_main}, commit {board.built[by_main]}.", f"Found by test batch {number}", "`what` repaired", "a_test: product at fault",
                      "/logs/b_test"):
            check(words in ticket["body"], (words, ticket["body"]))
        check(ticket["title"] == "It is broken" and ticket["needs_audit"] is True, ticket["title"])
        check(board.where(by_main) == ["done", "unassigned"] or board.where(by_main)[0] == "done", ("the finished ticket stays finished", board.where(by_main)))

        refused = board.judge("batch-result", "passed")
        check("at fault: a_test, b_test, c_test" in refused.get("refused", ""), refused)
        board.ok(board.judge("batch-result", "failed", "--note", "two causes"))
        told = board.of_batches()
        check([role for role, _text in told] == ["director"], ("the Director is told once, and nobody else", told))
        line = told[0][1]
        check(line.startswith("TEST BATCH FAILED: decide whether to undo " + board.built[by_app][:12]) and f"{one['ticket']} (main, from {by_main})" in line
              and "\n" not in line and len(line) <= 200, line)
        shown = board.read("batches")
        for words in (f"caused by {by_main} at {board.built[by_main][:12]}", f"undoing {board.built[by_app][:12]} is recommended", "blamed " + board.built[by_main][:12],
                      f"the commit is {board.built[by_app][:12]}"):
            check(words in shown, (words, shown))
        check(board.record()["last_passed"] is None and board.record()["batches"][0]["recorded_by"] == "detective", "never the version to offer")

        # The work under way ends: the repair is next, before the older ticket. Given to somebody else it is first there too.
        third = board.waiting("ops")
        fourth = board.waiting("ops")
        board.ok(board.act(active, "force_move", "director", state="cancelled", assignee="unassigned", reason="x"))
        check(board.reservations()["main"] == one["ticket"], board.reservations())
        check(any(role == "main" and one["ticket"] in text for role, text in board.heard()), "and main is told")
        board.ok(board.act(two["ticket"], "reassign", "director", assignee="ops", reason="main has enough"))
        check(board.queue("ops") == [third, two["ticket"], fourth], ("the Director gave it to somebody else", board.queue("ops")))

        # The next batch: what the record knows of these suites is with them.
        board.batch(("a_test", None), ("z_test", None))
        shown = board.read("batches", role="detective")
        check(f"batch {number} on " in shown and f"product at fault, broken by {board.built[by_main][:12]}, ticket {one['ticket']}" in shown, shown)
    finally:
        shut(board)


def passes(cluster, root: Path) -> None:
    """A batch that passes never wakes the Detective; one whose failures are nobody's fault passes."""
    board = Judged(cluster, "passes", root)
    try:
        board.finished("main")
        board.batch()
        told = board.of_batches()
        check([role for role, _text in told] == ["director"] and told[0][1].startswith("TEST BATCH PASSED"), ("no hand-off", told))
        old = board.finished("app")
        number = board.batch(("a_test", board.built[old]), ("b_test", None, "red", "green"))  # b fails now and then
        board.heard()
        board.ok(board.judge("batch-judge", "a_test", "--fault", "surroundings", "--note", "the disk was full"))
        refused = board.judge("batch-result", "passed")
        check("not judged: b_test" in refused.get("refused", ""), refused)
        refused = board.judge("batch-result", "failed")
        check("not judged yet: b_test" in refused.get("refused", ""), ("all of it is judged", refused))
        board.ok(board.judge("batch-judge", "b_test", "--fault", "test", "--by-chance", "--commit", "none"))
        refused = board.judge("batch-result", "passed")
        check("faults with no ticket (batch-ticket): b_test" in refused.get("refused", ""), ("a test that fails now and then is repaired too", refused))
        refused = board.judge("batch-ticket", "a_test", "--title", "x", "--body", "y")
        check("nothing to repair here: a_test" in refused.get("refused", ""), refused)
        filed = board.ok(board.judge("batch-ticket", "b_test", "--title", "x", "--body", "y"))["ticket"]
        check((filed["cause"], filed["commit"], filed["state"], filed["assignee"]) == (None, None, "analysis", "unassigned"),
              ("no known cause: it goes where a new ticket goes", filed))
        refused = board.judge("batch-result", "failed")
        check("record it as passed" in refused.get("refused", ""), refused)
        board.ok(board.judge("batch-result", "passed"))
        told = [text for role, text in board.of_batches() if role == "director"]
        check(len(told) == 1 and told[0].startswith("TEST BATCH PASSED, WITH KNOWN FAULTS") and f"Route {filed['ticket']}. " in told[0], told)
        check(board.record()["last_passed"]["id"] == number, "the version to offer")
        refused = board.judge("batch-judge", "b_test", "--fault", "product")
        check("is over: passed" in refused.get("refused", ""), refused)
    finally:
        shut(board)


def with_helper(document: dict) -> dict:
    """A support role that may do nothing: what the board service's own functions let anybody do."""
    helper = {"name": "helper", "label": "Helper", "kind": "support", "active": True, "capabilities": [], "runtime": "claude",
              "target": "pgu-helper:0.0", "slot": None}
    return {**document, "roles": [*document["roles"], helper]}


def refused_writes(cluster, root: Path) -> None:
    """Every other write is refused: by the database, for each function the board service may call, and by the server."""
    board = Judged(cluster, "refused", root)
    try:
        board.change(with_helper)
        mine, open_one, waits = board.finished("main"), board.waiting("main"), board.unused()
        fixture.seed_postgres_ticket(board.admin, waits, title=waits, state="analysis", assignee="director", commit_exempt=True)
        number = board.batch(("a_test", board.built[mine]))
        board.heard()
        whole = "SELECT md5(string_agg((to_jsonb(t) - 'row_updated_at')::text, '' ORDER BY id)) FROM ticket_board.tickets t;"
        before = board.sql(whole)
        functions = json.loads(board.sql(
            "SELECT json_agg(json_build_object('name', p.proname, 'args', (SELECT coalesce(json_agg(format_type(a, NULL) ORDER BY n), '[]') "
            "FROM unnest(p.proargtypes) WITH ORDINALITY x(a, n))) ORDER BY p.proname, p.oid::regprocedure::text) FROM pg_proc p "
            "WHERE p.pronamespace = 'ticket_board'::regnamespace AND p.provolatile = 'v' AND p.prorettype <> 'trigger'::regtype "
            "AND has_function_privilege('ticket_board_service', p.oid, 'EXECUTE');"))
        check(len(functions) > 100, len(functions))
        values = {"text": f"'{open_one}'", "text[]": "'{x}'", "bigint": "1", "integer": "1", "boolean": "true", "jsonb": "'{}'",
                  "timestamp with time zone": "now()"}
        with rig.psycopg.connect(board.service, autocommit=False) as conn:
            def answer(role: str, call: str) -> str:
                """refused (not this role's), or what else came of it. Nothing stays."""
                try:
                    conn.execute("SELECT set_config('ticket_board.caller_role', %s, true)", (role,))
                    conn.execute(f"SELECT ticket_board.{call}")
                    return "done"
                except rig.psycopg.errors.InsufficientPrivilege:
                    return "refused"
                except rig.psycopg.Error as exc:
                    return str(exc).splitlines()[0]
                finally:
                    conn.rollback()

            different = set()
            for function in functions:
                call = f"{function['name']}({', '.join(values.get(a, 'NULL') + '::' + a for a in function['args'])})"
                if (answer("detective", call) == "refused") != (answer("helper", call) == "refused"):
                    different.add(function["name"])
            check(different == {"judge_test_batch_failure", "file_test_batch_ticket", "finish_test_batch"},
                  ("it may do three things more than a role that may do nothing", sorted(different)))
            # Those whose arguments are looked at before the caller, with arguments that are right: the Director's go through.
            for call, how in ((f"perform_workflow_action('{waits}', 'route', '{{\"state\": \"in_progress\", \"assignee\": \"app\"}}')", "director"), (f"add_comment('{open_one}', 'x', false)", "director"),
                              (f"force_move('{open_one}', 'cancelled', 'unassigned')", "director"),
                              (f"set_ticket_size('{open_one}', 'small', 'x')", "director"),
                              (f"start_test_batch('{board.base_commit}', NULL, NULL)", "director"),
                              (f"record_test_batch_failure({number}, 'a_test', NULL, NULL, NULL, NULL)", "director")):
                check(answer(how, call) == "done", (call, answer(how, call)))
                check(answer("detective", call) != "done" and answer("detective", call) == answer("helper", call), (call, answer("detective", call)))
        check(before == board.sql(whole), "no ticket changed")

        from scripts.ticket_board.operation_role_policy import OPERATION_ALLOWED_ROLES
        cfg = board.app.workflow_configuration()
        for operation in sorted(OPERATION_ALLOWED_ROLES):
            if operation == "test_batch":
                continue
            try:
                board.server.RequestHandlerClass.require_operation_allowed(SimpleNamespace(app=board.app), operation, "detective", open_one)
                check(False, ("the server let it in", operation))
            except PermissionError:
                check(True, operation)
        check(workflow_config.validate(cfg) is not None, "the served document is valid")
        # Only through the board service: the name alone is not enough.
        with rig.psycopg.connect(board.admin, autocommit=False) as conn:
            conn.execute("SELECT set_config('ticket_board.caller_role', 'detective', true)")
            try:
                conn.execute("SELECT ticket_board.test_batch_writer('judgment')")
                check(False, "another database role judged")
            except rig.psycopg.errors.InsufficientPrivilege:
                check(True, "refused")
        # Its own operation, in the parts that are not its own.
        for payload in ({"do": "start", "commit": board.base_commit}, {"do": "failure", "suite": "a_test"}, {"do": "result", "state": "to_judge"}):
            check("refused" in fixture_post(board, "detective", payload), payload)
        check("invalid choice" in board.judge("batch-start").get("refused", ""), "and it is not offered them")
        for role in ("main", "audit", "helper"):
            for payload in ({"do": "judge", "suite": "a_test", "fault": "test", "commit": "same"},
                            {"do": "ticket", "suites": ["a_test"], "title": "x", "body": "y"}):
                check("refused" in fixture_post(board, role, payload), (role, payload))
        check("judge what is at fault first (batch-judge): a_test" in board.judge("batch-ticket", "a_test", "--title", "x", "--body", "y").get("refused", ""), "judged first")
        failure = board.record()["open"]["failures"][0]
        check(failure["fault"] is None and failure["ticket"] is None and board.repairs() == [], failure)
        for call in ("check_test_batch_hand_off(NULL)", f"hand_over_test_batch({number}, NULL, NULL)", "test_batch_detective()"):
            check("permission denied" in board.as_role_sql("detective", f"SELECT ticket_board.{call}").get("refused", ""), call)
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--commit", "none"))
        check("there is none to undo" in board.judge("batch-ticket", "a_test", "--title", "x", "--body", "y", "--undo", "z").get("refused", ""), "nothing to undo")
        said = fixture_post(board, "detective", {"do": "result", "batch": number, "state": "to-judge"})
        check("a batch that is to be judged" in str(said.get("refused")), ("its own result only", said))
        # A batch that still runs is the run's, not its own.
        board.ok(board.write("batch-start", "--commit", board.base_commit))
        check("still runs" in board.judge("batch-result", "passed", "--batch", str(board.record()["open"]["id"])).get("refused", ""), "not while it runs")
    finally:
        shut(board)


def skill(cluster, root: Path) -> None:
    """The skill's own commands, as written there, on a batch: every one is accepted, and they are the whole of the work."""
    board = Judged(cluster, "skill", root)
    try:
        mine = board.finished("main")
        number = board.batch(("a_test", board.built[mine]), ("b_test", board.built[mine]))
        board.of_batches()
        text = (ROOT / "skills/switchyard-detective/SKILL.md").read_text()
        check(text.startswith("---\nname: switchyard-detective\n") and "ONLY when TICKET_BOARD_CALLER_ROLE is exactly detective" in text
              and "exactly `detective`, stop" in text.split("## ")[1], "its first section is the role check")
        check(not re.findall(r"\b[A-Z]{2,}-\d|127\.0\.0\.1|localhost|/home/", text), "it names no project, ticket, port or home")
        note = root / "note"
        note.write_text("the log says so")
        lines = [line for block in re.findall(r"```bash\n(.*?)```", text, re.S) for line in block.splitlines() if line.startswith("ticket-board-")]
        check([line.split()[1] for line in lines] == ["batches", "batch-judge", "batch-ticket", "batch-result", "batch-result"], lines)
        check(all("--batch N" in line for line in lines[1:]), ("every write names the batch", lines))
        by_verb = {line.split()[1]: line for line in lines[:3]}

        def said(line: str, **words: str) -> list[str]:
            line = line.replace(" [<suite> ...]", " b_test" if "batch-ticket" in line else "")
            return shlex.split(line.replace("<suite>", words.get("suite", "a_test")).replace("PATH", str(note)).replace("LEVEL", "2").replace("--batch N", f"--batch {number}"))[1:]

        for suite in ("a_test", "b_test"):
            board.ok(board.write(*said(by_verb["batch-judge"], suite=suite)))
        filed = board.ok(board.write(*said(by_verb["batch-ticket"]), "--undo-file", str(note)))["ticket"]
        check(filed["cause"] == mine, filed)
        rating = read_client.TicketBoardReadClient(board.base).get_ticket(filed["ticket"])["complexity"] or {}
        check((rating.get("level"), rating.get("reason")) == (2, "the log says so"), ("the line as written rates it", rating))
        check("refused" in board.write(*said(lines[3]), role="detective"), "passed is refused")
        board.ok(board.write(*said(lines[4]), role="detective"))
        check(board.record()["batches"][0]["state"] == "failed", board.record()["batches"][0])
        for option in ("--fault surroundings", "--by-chance", "--commit none", "--caused-by"):
            check(option in text, option)
    finally:
        shut(board)


def record(board: Judged) -> str:
    """Everything the board holds of batches, their failures, their repairs and the tickets."""
    return board.sql("SELECT md5(concat((SELECT string_agg(b::text, ' ' ORDER BY id) FROM ticket_board.test_batches b), "
                     "(SELECT string_agg(f::text, ' ' ORDER BY batch_id, suite) FROM ticket_board.test_batch_failures f), "
                     "(SELECT string_agg(r::text, ' ' ORDER BY ticket_id) FROM ticket_board.test_batch_repairs r), "
                     "(SELECT string_agg(t.id || t.state, ' ' ORDER BY t.id) FROM ticket_board.tickets t)));")


def late(cluster, root: Path) -> None:
    """Its writes are for the batch it was handed, while that is to be judged and still its own."""
    board = Judged(cluster, "late", root)
    text = ("--title", "x", "--body", "y")

    def all_refused(number: int | None, *words: str) -> None:
        named = ("--batch", str(number)) if number else ()
        before = record(board)
        for argv in (("batch-judge", "a_test", "--fault", "surroundings"), ("batch-judge", "a_test", "--note", "more"), ("batch-ticket", "a_test", *text),
                     ("batch-result", "passed"), ("batch-result", "failed")):
            refused = board.write(*argv, *named, role="detective").get("refused", "")
            check(all(word in refused for word in words), (argv, named, words, refused))
        check(record(board) == before, "and nothing is written")

    try:
        by_main, by_app = board.finished("main"), board.finished("app")
        first = board.batch(("a_test", board.built[by_main]))
        board.of_batches()
        all_refused(None, "--batch")
        # Replaced: what it found out about the first batch is not said of the second.
        second = board.batch(("a_test", board.built[by_app]))
        all_refused(first, f"batch {first} is over: batch {second} replaced it")
        all_refused(None, "--batch")
        # The Director's now, after three hours.
        board.of_batches()
        board.ago(181, second)
        check([role for role, _text in board.of_batches()] == ["director"], "handed on")
        all_refused(second, f"batch {second} is the Director's now", "Stop")
        # The Director does it, and may correct it after the end; the Detective may not.
        board.ok(board.write("batch-judge", "a_test", "--fault", "product", "--commit", "same"))
        board.ok(board.write("batch-ticket", "a_test", *text))
        board.ok(board.write("batch-result", "failed"))
        all_refused(second, f"batch {second} is over: failed")
        board.ok(board.write("batch-judge", "a_test", "--fault", "test", "--commit", board.built[by_main]))
        # Its own, ended by itself, also with the next one open.
        third = board.batch(("a_test", board.built[by_app]))
        board.of_batches()
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--commit", "same"))
        board.ok(board.judge("batch-ticket", "a_test", *text))
        board.ok(board.judge("batch-result", "failed"))
        all_refused(third, f"batch {third} is over: failed")
        board.batch(("a_test", board.built[by_main]))
        all_refused(third, f"batch {third} is over: failed")
    finally:
        shut(board)


def filed(cluster, root: Path) -> None:
    """Once a suite has its ticket, its judgment stays what the ticket says; the Director may correct it, and is told of the ticket."""
    board = Judged(cluster, "filed", root)
    text = ("--title", "x", "--body", "y")
    try:
        by_main, by_app = board.finished("main"), board.finished("app")
        number = board.batch(("a_test", board.built[by_main]), ("b_test", board.built[by_main]), ("c_test", None))
        board.of_batches()
        for suite in ("a_test", "b_test"):
            board.ok(board.judge("batch-judge", suite, "--fault", "product", "--commit", board.built[by_app]))
            board.ok(board.judge("batch-judge", suite, "--fault", "product", "--commit", "same"))  # before the ticket: its to change
        one = board.ok(board.judge("batch-ticket", "a_test", "b_test", *text))["ticket"]["ticket"]
        before = record(board)
        for change in (("--fault", "surroundings"), ("--fault", "test"), ("--commit", board.built[by_app]), ("--commit", "none"), ("--ticket", by_app)):
            refused = board.judge("batch-judge", "a_test", *change).get("refused", "")
            check(f"a_test has its ticket, {one}: only the Director" in refused, (change, refused))
        check(record(board) == before, "nothing changed")
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--commit", "same", "--note", "seen twice"))
        found = board.record()["open"]["failures"][0]
        check((found["ticket"], found["fault"], found["commit"]) == (one, "product", board.built[by_main]), ("the same again, with a note", found))
        # The Director corrects it: the batch can pass, and the line has the ticket that is still in a queue.
        for suite in ("a_test", "b_test"):
            board.ok(board.write("batch-judge", suite, "--fault", "surroundings", "--commit", "none"))
        board.ok(board.judge("batch-judge", "c_test", "--fault", "surroundings"))
        board.ok(board.judge("batch-result", "passed"))
        told = [said for role, said in board.of_batches() if role == "director"]
        check(len(told) == 1 and told[0].startswith("TEST BATCH PASSED") and f"Batch {number}," in told[0] and f"{one} (main, from {by_main})" in told[0]
              and "Nothing to do" not in told[0] and len(told[0]) <= 200, told)
        # Batches turned off: the role stays on, which the board accepts, and the command says so.
        off = board.ok(board.write("batch-testing", "off"))
        check("detective-role pgu disable" in off.get("detective", "") and batch_detective.detective_role(board.app.workflow_document()["document"])["active"], off)
        check("detective" not in board.ok(board.write("batch-testing", "on")), "nothing to say when they are on")
    finally:
        shut(board)


def no_ticket(cluster, root: Path) -> None:
    """A board with no ticket has nothing a notice could hang on: the batch waits for one, and no hand-off is spent."""
    board = Judged(cluster, "no_ticket", root)
    try:
        check(board.sql("SELECT count(*) FROM ticket_board.tickets;") == "0", "a new project's board")
        board.batch(("a_test", None))
        for _ in range(3):
            check(board.of_batches() == [], "nobody can be told")
        check(board.record()["open"]["judge"] == "detective", ("still the Detective's", board.record()["open"]))
        board.sql("UPDATE ticket_board.test_batches SET handed_at = handed_at - interval '5 hours';")
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            check(batch_detective.run(board.listener, conn) is None, "it waits, and says nothing of it on every pass")
        board.waiting("main")
        told = board.of_batches()
        check([role for role, _text in told] == ["detective", "detective"] and "handed to you before" not in told[1][1], ("with the first ticket", told))
        check(board.of_batches() == [], "once")
    finally:
        shut(board)


def paused(cluster, root: Path) -> None:
    """While work is paused it is handed nothing, and nothing is taken from it."""
    board = Judged(cluster, "paused", root)
    try:
        mine = board.finished("main")
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        number = board.batch(("a_test", board.built[mine]))
        check(board.of_batches() == [], "paused: handed nothing")
        board.ago(600, number)
        check(board.of_batches() == [] and board.record()["open"]["judge"] == "detective", "however long the pause")
        board.sql("UPDATE ticket_board.work_pauses SET began_at = began_at - interval '700 minutes' WHERE ended_at IS NULL;")
        board.ok(board.write("resume-work", "--reason", "x"))
        told = board.of_batches()
        check([role for role, _text in told] == ["detective", "detective"], ("once after it, and the pause does not count", told))
    finally:
        shut(board)


def without(cluster, root: Path) -> None:
    """No Detective: the Director gets the hand-off and does the same with the same commands."""
    board = Judged(cluster, "without", root, detective=False)
    try:
        mine = board.finished("app")
        board.batch(("a_test", board.built[mine]), ("b_test", None))
        told = board.of_batches()
        check([role for role, _text in told] == ["director"] and told[0][1].startswith("TEST BATCH") and "batch-judge" in told[0][1], told)
        check("batch-ticket" in told[0][1] and len(told[0][1]) <= 200, told[0][1])
        check(board.of_batches() == [], "once")
        board.ok(board.write("batch-judge", "a_test", "--fault", "product", "--commit", "same"))
        board.ok(board.write("batch-judge", "b_test", "--fault", "surroundings"))
        filed = board.ok(board.write("batch-ticket", "a_test", "--title", "x", "--body", "y"))["ticket"]
        check((filed["cause"], filed["assignee"], filed["filed_by"]) == (mine, "app", "director"), filed)
        board.ok(board.write("batch-result", "failed"))
        check(not any("TEST BATCH FAILED" in text for role, text in board.heard() if role == "director"), "who recorded it is not told of it")

        # A batch the Director runs by hand and leaves to be judged is their own.
        board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))
        board.ok(board.write("batch-failure", "a_test"))
        board.ok(board.write("batch-result", "to-judge"))
        check(board.of_batches() == [], "and they are not told what they wrote")

        # Turned on with a batch waiting for the Director, it stays the Director's; the next one is the Detective's.
        board.batch(("a_test", None))
        board.of_batches()
        board.change(lambda document: with_detective(document, runtime="claude"))
        board.start("detective", "claude")
        check(board.of_batches() == [] and board.record()["open"]["judge"] == "director", "not taken from the Director")
        board.batch(("c_test", None))
        check([role for role, _text in board.of_batches()] == ["detective", "detective"], "the next is the Detective's")
        # Turned off with a batch in hand: the Director gets it.
        board.change(without_detective)
        told = board.of_batches()
        check([role for role, _text in told] == ["director"] and "turned off" in told[0][1], ("not lost with the role", told))
        # Finished by the Director, or turned off, while its notice still waits: it is not typed it.
        for ending in (lambda: board.ok(board.write("batch-result", "failed")), lambda: board.change(without_detective)):
            board.change(lambda document: with_detective(document, runtime="claude") if not batch_detective.detective_role(document)["active"] else document)
            board.batch(("d_test", None))
            ending()
            check(not [text for role, text in board.heard() if role == "detective"], "a hand-off that no longer stands is not delivered")
        # On, but with no process of its own ever started: nobody would read it.
        board.sql("DELETE FROM ticket_board.role_runtime_assignments WHERE role = 'detective';")
        board.change(lambda document: with_detective(document, runtime="claude"))
        board.batch(("d_test", None))
        check([role for role, _text in board.of_batches()] == ["director"], "a Detective that never started is handed nothing")
    finally:
        shut(board)


def again(cluster, root: Path) -> None:
    """A Detective that lost its session or stopped half-way is handed the batch again; one that cannot finish it is not kept waiting for."""
    board = Judged(cluster, "again", root)
    try:
        mine = board.finished("main")
        number = board.batch(("a_test", board.built[mine]), ("b_test", None))
        check(len(board.of_batches()) == 2, "handed over")
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--commit", "same"))
        filed = board.ok(board.judge("batch-ticket", "a_test", "--title", "x", "--body", "y"))["ticket"]
        board.pane = datetime.now(timezone.utc)
        check(board.of_batches() == [], "its turn just ended: left alone")
        board.pane = None
        board.ago(20, number)
        check(board.of_batches() == [], "still working after 20 minutes: left alone")
        board.pane = datetime.now(timezone.utc) - timedelta(minutes=6)
        told = board.of_batches()
        check([role for role, _text in told] == ["detective", "detective"] and told[0][1] == "/clear", ("idle for 6 minutes: again", told))
        check(board.of_batches() == [], "the turn that ended before it was sent does not count")
        refused = board.judge("batch-ticket", "a_test", "--title", "x", "--body", "y")
        check(f"a_test has {filed['ticket']}" in refused.get("refused", ""), ("nothing is filed twice", refused))
        board.pane = None
        board.start("detective", "claude")
        check(len(board.of_batches()) == 2, "a new process: again")
        for _ in range(2):
            board.start("detective", "claude")
            told = board.of_batches()
        check([role for role, _text in told] == ["director"] and "did not finish" in told[0][1], ("four times, then the Director", told))
        check(board.record()["open"]["judge"] == "director" and "b_test" in told[0][1], told)
        check(board.of_batches() == [], "once")
        board.ok(board.write("batch-judge", "b_test", "--fault", "surroundings"))
        board.ok(board.write("batch-result", "failed"))

        number = board.batch(("c_test", None))
        check(len(board.of_batches()) == 2, "the next batch")
        board.ago(179, number)
        check(board.of_batches() == [], "not three hours")
        board.ago(2, number)
        told = board.of_batches()
        check([role for role, _text in told] == ["director"] and "3 hours" in told[0][1] and len(told[0][1]) <= 200, ("three hours, then the Director", told))

        # Three hours with the notice never typed, as when its pane was held: the Director's now, so it is not typed any more.
        board.ago(200, board.batch(("d_test", None)))
        told = board.of_batches()
        check([role for role, _text in told] == ["director"], ("one of the two has it", told))
    finally:
        shut(board)


def fallback(cluster, root: Path) -> None:
    """Its provider's quota is used up: it goes to its fallback and is handed the batch there."""
    from scripts.ticket_board import notify_listener, pane_activity_gate, provider_fallback
    from provider_fallback_ranked_test import DETERMINISTIC_MODELS

    board = Judged(cluster, "fallback", root)
    try:
        mine = board.finished("main")
        board.batch(("a_test", board.built[mine]))
        check(len(board.of_batches()) == 2, "handed over")
        folder = root / "fallback-state"
        folder.mkdir()
        for role in ("director", "detective", "main", "app", "ops", "audit"):
            (folder / f"pgu-{role}_0.0.json").write_text(json.dumps(
                {"target": f"pgu-{role}:0.0", "state": "idle", "source": "test", "updated_at": time.time()}))
        listener, switched = board.listener, []
        plain = listener.activity_gate
        gate = pane_activity_gate.PaneActivityGate(state_store=notify_listener.PaneHookStateStore(folder), process_table_reader=lambda: [])
        listener.ranked_available_models = DETERMINISTIC_MODELS

        def switcher(meta: dict) -> dict:
            switched.append(meta)
            board.start(meta["role"], meta["fallback_runtime"])
            return {"status": "switched", "runtime": meta["fallback_runtime"], "model": meta["fallback_model"]}

        listener.fallback_switcher = switcher
        with rig.psycopg.connect(board.admin, autocommit=True) as conn:
            conn.execute("INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, deadline, reset_at, evidence, evidence_at) "
                         "SELECT role, runtime, generation, 'held', clock_timestamp() + interval '2 hours', clock_timestamp() + interval '2 hours', "
                         "'{\"message\": \"quota held\"}', clock_timestamp() FROM ticket_board.role_runtime_assignments WHERE role = 'detective'")
        listener.activity_gate = gate.is_working
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            listener.refresh_workflow(conn)
            moved = provider_fallback.run(listener, conn, environ={**os.environ, "TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"}, clock=lambda: 1000.0)
        # The pane's real hook state, as the pass reads it.
        read = batch_detective._idle_since(listener)
        check(read is not None and abs(read.timestamp() - time.time()) < 60, ("idle since its hook said so", read))
        (folder / "pgu-detective_0.0.json").write_text(json.dumps(
            {"target": "pgu-detective:0.0", "state": "busy", "source": "test", "updated_at": time.time()}))
        check(batch_detective._idle_since(listener) is None, "busy: not idle")
        listener.activity_gate = plain
        check(moved == 1 and switched[0]["role"] == "detective" and switched[0]["fallback_runtime"] != "claude" and switched[0]["fallback_level"] == 2,
              ("on its fallback", moved, switched))
        told = board.of_batches()
        check([role for role, _text in told] == ["detective", "detective"] and "a_test" in told[1][1], ("and is handed the batch there", told))
        board.ok(board.judge("batch-judge", "a_test", "--fault", "surroundings"))
        board.ok(board.judge("batch-result", "passed"))
    finally:
        shut(board)


def other_boards(cluster, root: Path) -> None:
    """A board whose tickets are pulled, one with a plan, and an implementer who is gone."""
    from pull_scheduling_policy_test import pull_document
    from scripts.ticket_board.plan_gate import with_plan_gate

    board = Judged(cluster, "pulled", root)
    try:
        by_app, by_main = board.finished("app"), board.finished("main")
        ready = pull_document()["scheduling"]["ready_stage"]

        def pulled(document: dict) -> dict:
            cfg = pull_document()
            cfg["project"], cfg["batch_testing"] = "pgu", document["batch_testing"]
            for role in cfg["roles"]:
                if role.get("target"):
                    role["target"] = role["target"].replace("cerulean-", "pgu-", 1)
            return with_detective(cfg, runtime="claude")

        board.change(pulled)
        older = board.unused()
        fixture.seed_postgres_ticket(board.admin, older, title=older, state="analysis", assignee="director", commit_exempt=True)
        board.ok(board.act(older, "admit", "director"))
        board.sql("BEGIN; SET LOCAL session_replication_role = replica; "
                  f"UPDATE ticket_board.tickets SET queued_for_assignee = 'app' WHERE id = '{older}'; COMMIT;")
        board.batch(("a_test", board.built[by_app]))
        board.of_batches()
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--commit", "same"))
        filed = board.ok(board.judge("batch-ticket", "a_test", "--title", "x", "--body", "y"))["ticket"]
        pinned = board.sql(f"SELECT state || '|' || queued_for_assignee FROM ticket_board.tickets WHERE id = '{filed['ticket']}';")
        check(pinned == f"{ready}|app", ("pulled by its implementer alone", pinned))
        order = [work["id"] for work in json.loads(board.sql("SELECT ticket_board.pull_queue_status()::text;"))["ready_work"]]
        check(order == [filed["ticket"], older], ("before the older one that waits for the same implementer", order))
        check(board.as_role_sql("app", "SELECT ticket_board.claim_ready_ticket('app')") == {"ok": True}, "app takes the next")
        check(board.where(filed["ticket"]) == ["in_progress", "app"] and board.where(older)[0] == ready,
              ("which is the repair", board.where(filed["ticket"]), board.where(older)))
    finally:
        shut(board)

    board = Judged(cluster, "planned", root)
    try:
        by_app = board.finished("app")
        board.change(lambda document: with_plan_gate(document, owner="main"))
        board.batch(("a_test", board.built[by_app]))
        board.of_batches()
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--commit", "same"))
        filed = board.ok(board.judge("batch-ticket", "a_test", "--title", "x", "--body", "y"))["ticket"]
        said = board.sql(f"SELECT unplanned_reason FROM ticket_board.ticket_deliverables WHERE ticket_id = '{filed['ticket']}';")
        # The cause is the ticket's own `caused by` (SYRD-1232), which the Director can correct: the reason has no copy of it.
        check("test batch" in said and by_app not in said and filed["state"] == "in_progress", ("outside the plan, with why", said, filed))
    finally:
        shut(board)

    board = Judged(cluster, "gone", root)
    try:
        by_ops = board.finished("ops")

        def without_ops(document: dict) -> dict:
            for role in document["roles"]:
                if role["name"] == "ops":
                    role["active"] = False
                    role.pop("slot", None)
            for stage in document["stages"]:
                stage["owners"] = [owner for owner in stage["owners"] if owner != "ops"]
            for move in document["transitions"]:
                move["actors"] = [actor for actor in move["actors"] if actor != "ops"]
            return document

        board.change(without_ops)
        board.batch(("a_test", board.built[by_ops]))
        board.of_batches()
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--commit", "same"))
        filed = board.ok(board.judge("batch-ticket", "a_test", "--title", "x", "--body", "y"))["ticket"]
        check((filed["cause"], filed["state"], filed["assignee"]) == (by_ops, "analysis", "unassigned"), ("goes where a new ticket goes", filed))
        board.ok(board.judge("batch-result", "failed"))
        told = [text for role, text in board.heard() if role == "director" and "TEST BATCH" in text]
        check(len(told) == 1 and told[0].startswith("TEST BATCH FAILED: route the repair that has no implementer.") and f"{filed['ticket']} (to route, from {by_ops})" in told[0],
              ("the Director is told what is left to do", told))
    finally:
        shut(board)


def declared(cluster, root: Path) -> None:
    """The document's rules, the same in Python and in the database."""
    base = {**batches.example(False), "batch_testing": {}}
    good = with_detective(base, runtime="claude")

    def role(cfg: dict) -> dict:
        return next(r for r in cfg["roles"] if r["name"] == "detective")

    def broken(**change) -> dict:
        cfg = json.loads(json.dumps(good))
        role(cfg).update(change)
        return cfg

    def stage_owner() -> dict:
        cfg = json.loads(json.dumps(good))
        next(s for s in cfg["stages"] if s["name"] == "audit")["owners"].append("detective")
        return cfg

    def mover() -> dict:
        cfg = json.loads(json.dumps(good))
        cfg["transitions"][0]["actors"].append("detective")
        return cfg

    def renamed() -> dict:
        cfg = json.loads(json.dumps(good))
        role(cfg).update(name="sleuth", target="pgu-sleuth:0.0")
        return cfg

    def another() -> dict:
        cfg = json.loads(json.dumps(good))
        next(r for r in cfg["roles"] if r["name"] == "app")["capabilities"].append("test_batch")
        return cfg

    admin = rig.build_board(cluster, "declared")
    cases = [(good, None), (without_detective(good), None), (base, None), (broken(capabilities=["test_batch", "add_comment"]), "invalid detective role"),
             (broken(kind="implementer"), "invalid detective role"), (broken(serial=True), "detective"), (stage_owner(), "detective"),
             (mover(), "invalid detective role"), (another(), "invalid detective role"),
             (renamed(), "belongs to the role named detective alone"), (broken(target=None, runtime=None), "detective")]
    with rig.psycopg.connect(admin, autocommit=True) as conn:
        for cfg, wrong in cases:
            answers = []
            for ask in (lambda: workflow_config.validate(json.loads(json.dumps(cfg))),
                        lambda: conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(cfg),))):
                try:
                    ask()
                    answers.append(None)
                except (ValueError, rig.psycopg.Error) as exc:
                    answers.append(str(exc).splitlines()[0])
            check(all((said is None) if wrong is None else (said and wrong in said) for said in answers), (wrong, answers))
        condition = schema_compatibility.DECLARED[MIGRATION.name].holds_while
        check(conn.execute(f"SELECT {condition}").fetchone()[0] is True, "an older release may run a board without one")


def release_before(root: Path) -> Path:
    """The tree as it stood before this ticket's migration joined it."""
    with mock.patch.object(batches, "MIGRATION", MIGRATION):
        return batches.release_before(root)


def rated(cluster, root: Path) -> None:
    """A repair has a complexity: the one filed with it, else its cause's; its implementer starts on that model (SYRD-1253)."""
    board = Judged(cluster, "rated", root)
    try:
        def ephemeral(document: dict) -> dict:
            return {**document, "roles": [{**role, "ephemeral": True, "runtime": "claude"} if role["name"] in ("main", "app", "ops")
                                          else role for role in document["roles"]]}

        board.change(ephemeral)
        for role in ("main", "app", "ops"):
            board.start(role, "claude")  # a pane for each, which a switch starts again
        switched: list[dict] = []
        clear = board.listener.session_clear
        clear.complexity_switcher = lambda **asked: switched.append(asked) or {"status": "applied", **asked}
        clear.complexity_available_models = ["claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"]
        clear.complexity_configured_lookup = lambda _role: ("claude-opus-5-6", "high")
        clear.complexity_running_lookup = lambda _gate, _role: ("claude-haiku-5-5", "low")
        by_main, by_app, by_ops = board.finished("main"), board.finished("app"), board.finished("ops")
        for cause, level in ((by_main, "2"), (by_app, "1")):  # by_ops is left unrated
            board.ok(board.write("set-complexity", cause, "--complexity", level, "--reason", "as built"))
        number = board.batch(("a_test", board.built[by_main]), ("b_test", board.built[by_app]), ("c_test", board.built[by_ops]))
        board.heard()
        for suite in ("a_test", "b_test", "c_test"):
            board.ok(board.judge("batch-judge", suite, "--fault", "product", "--commit", "same"))
        text = ("--title", "It is broken", "--body", "How it shows.")
        for options, words in ((("--complexity", "3"), "non-empty one-line complexity reason"),
                               (("--complexity-reason", "a lock"), "complexity_reason requires complexity"),
                               (("--complexity", "4", "--complexity-reason", "x"), "invalid choice")):
            refused = board.judge("batch-ticket", "a_test", *options, *text)
            check(words in refused.get("refused", ""), (options, refused))
        for level, reason, words in (("4", "'x'", "complexity must be 1, 2, or 3"), ("3", "''", "one-line reason"),
                                     ("NULL", "'x'", "needs a complexity")):  # the database says the same, whoever asks
            said = board.as_role_sql("detective", "SELECT ticket_board.file_test_batch_ticket("
                                                  f"{number}, '{{a_test}}', 't', 'b', '', '', {level}, {reason})")
            check(words in said.get("refused", ""), (level, reason, said))
        check(board.repairs() == [], "nothing was filed by any of them")

        given = board.ok(board.judge("batch-ticket", "a_test", "--complexity", "3", "--complexity-reason", "A lock order race.", *text))["ticket"]
        inherited = board.ok(board.judge("batch-ticket", "b_test", *text))["ticket"]
        unrated = board.ok(board.judge("batch-ticket", "c_test", *text))["ticket"]
        reader = read_client.TicketBoardReadClient(board.base)

        def rating(ticket: str) -> dict:
            return reader.get_ticket(ticket)["complexity"] or {}

        got, cx = reader.get_ticket(given["ticket"]), rating(given["ticket"])
        check((cx.get("level"), cx.get("reason"), cx.get("set_by")) == (3, "A lock order race.", "detective"), cx)
        check([(h["complexity"], h["source"], h["actor"]) for h in cx.get("history", [])] == [(3, "create", "detective")], cx)
        check([c["text"] for c in got["comments"] if "complexity" in c["text"]] == ["Set complexity to 3: A lock order race."], got["comments"])
        audited = board.sql(f"SELECT new_value->>'level' FROM ticket_board.ticket_field_audit WHERE ticket_id = '{given['ticket']}' AND field = 'complexity';")
        check(audited.strip() == "3", audited)
        cx = rating(inherited["ticket"])
        check((cx.get("level"), cx.get("reason")) == (1, f"No level was given, so it is that of {by_app}, which caused it."), cx)
        got = reader.get_ticket(unrated["ticket"])
        check(got["complexity"] is None and not [c for c in got["comments"] if "complexity" in c["text"]], (got["complexity"], got["comments"]))
        check(board.sql(f"SELECT count(*) FROM ticket_board.ticket_complexity_history WHERE ticket_id = '{unrated['ticket']}';").strip() == "0",
              "where the cause has no level, nothing is recorded")
        check([rating(cause).get("level") for cause in (by_main, by_app, by_ops)] == [2, 1, None], "filing rated no cause")

        # The Detective rates the repair as it files it, and nothing else, and not that one again.
        for ticket in (by_ops, given["ticket"], unrated["ticket"]):
            refused = board.write("set-complexity", ticket, "--complexity", "1", "--reason", "x", role="detective")
            check("refused" in refused, (ticket, refused))
            said = board.as_role_sql("detective", f"SELECT ticket_board.set_ticket_complexity('{ticket}', 1, 'x', NULL, false)")
            check("only the Director or the User may set complexity" in said.get("refused", ""), (ticket, said))
        check((rating(given["ticket"]).get("level"), rating(by_ops)) == (3, {}), "unchanged")
        board.ok(board.write("set-complexity", inherited["ticket"], "--complexity", "2", "--reason", "more than its cause"))
        check(rating(inherited["ticket"]).get("level") == 2, "the Director changes it as any ticket's")

        # Each implementer's next session is started on the model of its repair's level; the unrated one is left alone.
        board.heard()
        started = {asked["role"]: (asked["model"], asked["effort"]) for asked in switched}
        check((started.get("main"), started.get("app")) == (("claude-opus-5-6", "high"), ("claude-sonnet-5-6", "high")), switched)
        for filed, role, level, model in ((given, "main", 3, "claude-opus-5-6"), (inherited, "app", 2, "claude-sonnet-5-6")):
            applied = rating(filed["ticket"]).get("applied") or {}
            check(tuple(applied.get(key) for key in ("role", "complexity", "model", "applied")) == (role, level, model, True), applied)

        # A cause named by hand gives its level to the repair; with no cause known, a level that is given is kept.
        board.batch(("d_test", board.commit("a commit of no ticket")), ("e_test", None))
        board.heard()
        board.ok(board.judge("batch-judge", "d_test", "--fault", "product", "--commit", "same"))
        board.ok(board.judge("batch-judge", "e_test", "--fault", "product"))
        named = board.ok(board.judge("batch-ticket", "d_test", "--caused-by", by_main, *text))["ticket"]
        cx = rating(named["ticket"])
        check((named["cause"], cx.get("level"), cx.get("reason"))
              == (by_main, 2, f"No level was given, so it is that of {by_main}, which caused it."), (named, cx))
        orphan = board.ok(board.judge("batch-ticket", "e_test", "--complexity", "2", "--complexity-reason", "Two modules.", *text))["ticket"]
        cx = rating(orphan["ticket"])
        check((orphan["cause"], cx.get("level"), cx.get("reason")) == (None, 2, "Two modules."), (orphan, cx))
    finally:
        shut(board)


def upgraded(cluster, root: Path) -> None:
    """A board of the release before with a batch waiting to be judged, upgraded: the same as a fresh one, and it goes on."""
    admin = rig.build_board(cluster, "older", before=release_before(root))
    listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "older", "ticket_board_listener")
    said: list = []
    quiet = SimpleNamespace(logger=SimpleNamespace(warning=lambda *a: said.append(a), info=lambda *a: said.append(a)), role_targets={},
                            activity_gate=lambda _t: False, workflow=with_detective({**batches.example(False), "batch_testing": {}}, runtime="claude"))
    with rig.psycopg.connect(listener_url, autocommit=True) as conn:
        check(batch_detective.run(quiet, conn) is None and not said, ("the new listener on a board not migrated yet", said))
    fixture.psql(admin, MIGRATION.read_text())  # by itself: rbac.sql, run after it, would hide a grant left open
    left_open = fixture.psql(admin, "SELECT string_agg(p.oid::regprocedure::text, ' ') FROM pg_proc p WHERE p.pronamespace = 'ticket_board'::regnamespace "
                                    "AND p.prosecdef AND p.proname ~ 'test_batch|detective' AND has_function_privilege('public', p.oid, 'EXECUTE');").strip()
    check(left_open == "", ("the migration leaves none of its functions to everybody", left_open))
    rig.migrate(admin)
    rig.migrate(admin)
    seen = {}
    names = "test_batch|detective|serial_queue|pull_queue_status|claim_ready_ticket|ticket_current_reserved_ticket|validate_declared_workflow"
    for name, url in (("upgraded", admin), ("fresh", rig.build_board(cluster, "newer"))):
        seen[name] = {
            "functions": fixture.psql(url, "SELECT string_agg(p.oid::regprocedure::text || md5(pg_get_functiondef(p.oid)) || coalesce((SELECT string_agg("
                                           "a::text, ',' ORDER BY a::text) FROM unnest(p.proacl) a), 'default'), ' ' ORDER BY p.oid::regprocedure::text) "
                                           f"FROM pg_proc p WHERE p.pronamespace = 'ticket_board'::regnamespace AND p.proname ~ '{names}';"),
            "columns": fixture.psql(url, "SELECT string_agg(table_name || '.' || column_name || ' ' || data_type || is_nullable || coalesce(column_default, ''), "
                                         "' ' ORDER BY table_name, column_name) FROM information_schema.columns WHERE table_schema = 'ticket_board' "
                                         "AND table_name ~ 'test_batch|first_in_queue';"),
            "tables": fixture.psql(url, "SELECT string_agg(c.relname || '=' || coalesce((SELECT string_agg(a::text, ',' ORDER BY a::text) FROM unnest(c.relacl) a), "
                                        "'default'), ' ' ORDER BY c.relname) FROM pg_class c WHERE c.relnamespace = 'ticket_board'::regnamespace "
                                        "AND c.relkind = 'r' AND c.relname ~ 'test_batch|first_in_queue';"),
            "checks": fixture.psql(url, "SELECT string_agg(conrelid::regclass || pg_get_constraintdef(oid), ' ' ORDER BY conrelid::regclass::text, "
                                        "pg_get_constraintdef(oid)) FROM pg_constraint WHERE conrelid::regclass::text ~ 'test_batch|first_in_queue';")}
    for what in seen["fresh"]:
        check(seen["upgraded"][what] == seen["fresh"][what] and seen["fresh"][what].strip(), (what, seen["upgraded"][what], seen["fresh"][what]))
    for name in ("file_test_batch_ticket", "check_test_batch_hand_off", "hand_over_test_batch", "finish_test_batch", "test_batch_facts",
                 "test_batch_status", "test_batch_writer", "record_test_batch_run", "test_batch_notice_is_current", "claim_ready_ticket"):
        assert_no_drift(name)
        later = {"test_batch_status": "_syrd1244_batch_when_no_work.sql",  # replaced since
                 "record_test_batch_run": "_syrd1248_long_batches_and_old_logs.sql",
                 **dict.fromkeys(("finish_test_batch", "hand_over_test_batch"), "_syrd1265_known_faults.sql"),
                 "test_batch_facts": "_syrd1277_batch_corners.sql", "file_test_batch_ticket": "_syrd1253_repair_complexity.sql",
                 "test_batch_notice_is_current": "_syrd1281_batch_rule_notice.sql"}
        check(owning_migration(name).name.endswith(later.get(name, MIGRATION.name)), name)


def upgraded_in_use(cluster, root: Path) -> None:
    """A batch the Director had before the upgrade stays the Director's; the next is the Detective's."""
    before = release_before(root)
    with mock.patch.object(rig, "migrate", lambda *_a, **_k: None):
        board = Judged(cluster, "in_use", root, detective=False, before=before)
    try:
        mine = board.finished("main")
        board.sql(f"SELECT set_config('ticket_board.caller_role', 'director', false); SELECT ticket_board.start_test_batch('{board.base_commit}', NULL, NULL); "
                  "SELECT ticket_board.record_test_batch_failure(NULL, 'a_test', NULL, NULL, NULL, NULL); "
                  "SELECT ticket_board.finish_test_batch(NULL, 'to_judge', NULL, NULL);", url=board.service)
        number = schema_compatibility.migration_number
        since = sorted((path for path in MIGRATION.parent.glob("pgu*.sql") if number(path.name) >= number(MIGRATION.name)),
                       key=lambda path: number(path.name))
        for part in (*since, ROOT / "scripts/ticket_board/rbac.sql"):  # what an upgrade of this release runs
            fixture.psql(board.admin, part.read_text())
        board.change(lambda document: with_detective(document, runtime="claude"))
        board.start("detective", "claude")
        check(not any(role == "detective" for role, _text in board.of_batches()), "not taken from the Director")
        check(board.record()["open"]["judge"] in (None, "director"), board.record()["open"])
        board.ok(board.write("batch-judge", "a_test", "--fault", "surroundings"))
        board.ok(board.write("batch-result", "passed"))
        board.batch(("b_test", board.built[mine]))
        check([role for role, _text in board.of_batches()] == ["detective", "detective"], "the next is the Detective's")
        board.ok(board.judge("batch-judge", "b_test", "--fault", "product", "--commit", "same"))
        filed = board.ok(board.judge("batch-ticket", "b_test", "--title", "x", "--body", "y"))["ticket"]
        check((filed["cause"], filed["assignee"]) == (mine, "main"), filed)
    finally:
        shut(board)


PARTS = {part.__name__: part for part in (
    causes, passes, refused_writes, skill, late, filed, no_ticket, paused, without, again, fallback, other_boards, declared, rated, upgraded,
    upgraded_in_use)}


def main() -> int:
    for name in [name for name in os.environ if name.startswith(rig.PANE_ENV_PREFIXES)]:
        del os.environ[name]
    chosen = [PARTS[name] for name in sys.argv[1:]] or list(PARTS.values())
    with temporary_cluster(prefix="s1231", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="syrd1231.") as tmp:
        os.environ["TICKET_BOARD_PANE_STATE_DIR"] = tmp
        rig.build_board(cluster, TEMPLATE)
        rig.build_board = copied_board
        for part in chosen:
            began = time.monotonic()
            part(cluster, Path(tmp))
            print(f"ok {part.__name__} ({time.monotonic() - began:.0f}s)", flush=True)
    print(f"batch_detective_board_test: {batches.CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
