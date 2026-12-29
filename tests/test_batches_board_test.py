#!/usr/bin/env python3
"""SYRD-1221: the board keeps the record of test batches, and tells the Director once when one is due.

Production-built boards, the real HTTP server, the real listener (`listen_once`, its sender injected), the real
command-line clients, and a real repository the board checks commits in. Tickets are closed and reopened through the
board's own actions.

Each part has a board of its own; name parts on the command line to run only those.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rig  # noqa: E402  (isolates the tmux bus)
from router_role_board_test import Board, example, fixture, migrate  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from schema_function_drift import assert_no_drift, owning_migration  # noqa: E402
from scripts.ticket_board import batch_testing, batch_testing_ops as ops, read_client, schema_compatibility, workflow_config, write_cli  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1138_syrd1221_test_batches.sql"
LATER = ROOT / "scripts/ticket_board/migrations/pgu1141_syrd1230_test_batch_runs.sql"
KNOWN = next((ROOT / "scripts/ticket_board/migrations").glob("pgu*_syrd1265_known_faults.sql"))
CORNERS = next((ROOT / "scripts/ticket_board/migrations").glob("pgu*_syrd1277_batch_corners.sql"))
NO_WORK = next((ROOT / "scripts/ticket_board/migrations").glob("pgu*_syrd1244_batch_when_no_work.sql"))
DIRECTOR = "pgu-director:0.0"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Batches(Board):
    """A board whose commits are in a repository of its own, and what the checks ask of it."""

    def __init__(self, cluster, name: str, root: Path, *, every: int | None = 5, before: Path | None = None,
                 **declared):
        document = {**example(False), **declared}
        if every:
            document["batch_testing"] = {"every": every}
        super().__init__(cluster, name, document, before=before)
        self.repo = root / name
        self.git("init", "-q", "-b", "main", str(self.repo), cwd=root)
        self.app.commit_git_dirs = (self.repo,)
        self.listener.batch_repositories = [self.repo]  # as its unit tells it
        self.number = 0
        self.base_commit = self.commit()

    def git(self, *args: str, cwd: Path | None = None) -> str:
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(cwd or self.repo), *args],
                              check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(self, message: str = "x") -> str:
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def close(self, ticket: str = "", commit: str | None = None) -> str:
        """A ticket the Director marks done on a commit of main; a new one unless one is named."""
        if not ticket:
            self.number += 1
            ticket = f"PGU-{self.number}"
            fixture.seed_postgres_ticket(self.admin, ticket, title=ticket, state="director_review", assignee="director",
                                         audit_signoff=True)
        self.ok(self.act(ticket, "mark_done", "director", commit_hash=self.commit(ticket) if commit is None else commit))
        return ticket

    def reopen(self, ticket: str) -> None:
        self.ok(self.act(ticket, "reopen", "director", reason="again"))
        self.ok(self.act(ticket, "force_move", "director", state="director_review", assignee="director", reason="again"))
        # Audit's sign-off, which is not what is tested here: set with the triggers off.
        self.sql("BEGIN; SET LOCAL session_replication_role = replica; "
                 f"UPDATE ticket_board.tickets SET audit_signoff = true WHERE id = '{ticket}'; COMMIT;")

    @staticmethod
    def ok(answer: dict) -> dict:
        assert "ok" in answer, answer
        return answer["ok"]

    def write(self, *argv: str, role: str = "director", stdin: str = "") -> dict:
        """`ticket-board-write` as that role runs it: {"ok": its answer} or {"refused": what it said}."""
        code, out, err = self.cli(write_cli.main, ["--board-url", self.base, f"--write-token={self.server.write_token}", *argv], role, stdin)
        return {"ok": json.loads(out)} if code == 0 else {"refused": err or out}

    def read(self, *argv: str, role: str = "director") -> str:
        code, out, err = self.cli(read_client.main, ["--board-url", self.base, *argv], role)
        assert code == 0, (out, err)
        return out

    def cli(self, main, argv: list[str], role: str, stdin: str = "") -> tuple[int, str, str]:
        out, err, keep = io.StringIO(), io.StringIO(), dict(os.environ)
        os.environ.update(TICKET_BOARD_CALLER_ROLE=role)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(sys, "stdin", io.StringIO(stdin)):
                try:
                    code = main(argv)
                except SystemExit as exc:
                    code = int(exc.code or 0)
        finally:
            os.environ.clear()
            os.environ.update(keep)
        return code, out.getvalue(), err.getvalue()

    def record(self) -> dict:
        return json.loads(self.read("batches", "--json"))

    def told(self) -> list[str]:
        """What one run of the real listener types to the Director about a batch; its turn is over before and after."""
        before = len(self.sent)
        self.busy.clear()
        self.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                 "WHERE dead_lettered_at IS NULL AND claimed_at IS NULL;")
        for _ in range(4):
            self.busy.clear()
            self.listener.listen_once(max_notifications=self.listener.delivered_count + 100)
        self.busy.clear()
        found = self.sent[before:]
        check(all(target == DIRECTOR for target, text in found if "TEST BATCH" in text), "only the Director is told of a batch")
        return [text for _target, text in found if "TEST BATCH" in text]

    def passed(self, commit: str, *start: str) -> int:
        number = self.ok(self.write("batch-start", "--commit", commit, *start))["test_batch"]["id"]
        self.ok(self.write("batch-result", "passed"))
        return number


def due_once(cluster, root: Path) -> None:
    board = Batches(cluster, "due", root)
    try:
        board.passed(board.base_commit)
        first = [board.close() for _ in range(4)]
        check(board.told() == [], "four finished tickets are no batch")
        check("due" not in board.read("director") and not board.record()["due"], "and nothing says so")
        first.append(board.close())
        told = board.told()
        check(len(told) == 1, ("the fifth ticket gives one notice", told))
        check(all(ticket in told[0] for ticket in first), ("it names the five tickets", told))
        check(board.base_commit[:12] in told[0], ("and the base to compare with", told))
        check(len(told[0]) <= 200, ("and is typed whole in the Director's pane, which takes 200 characters", len(told[0]), told[0]))
        check(board.told() == [], "a later pass says nothing more")
        line = board.read("director").splitlines()[0]
        check("Test batch: due (5 tickets Done" in line and board.base_commit[:12] in line, ("the Director's view shows it in one line", line))
        sixth = board.close()
        check(board.told() == [], "the sixth ticket gives none")
        tip = board.git("rev-parse", "HEAD")
        started = board.ok(board.write("batch-start", "--commit", tip))
        check([t["id"] for t in started["test_batch"]["tickets"]] == [*first, sixth], ("the batch covers all six", started))
        check(started["test_batch"]["reason"] == "due" and started["test_batch"]["base"] == board.base_commit
              and started["test_batch"]["started_by"] == "director" and started["replaced"] is None, started)
        check("batch 2 on " + tip[:12] + " running" in board.read("director").splitlines()[0], "the view shows it running")
        for _ in range(4):
            board.close()
        check(board.told() == [], "four more after the start")
        board.close()
        again = board.told()
        check(len(again) == 1 and "PGU-11" in again[0] and "PGU-6," not in again[0],
              ("five more give one again, and name only those", again))
        check("with 6 of earlier batches" in again[0], ("and say what else the next batch covers", again))
        check(board.told() == [], "once")
        # A notice that waits when a batch is started is not delivered afterwards.
        board.passed(board.git("rev-parse", "HEAD"))
        check("Test batch" not in board.read("director"), "a passed batch is no line")
        for _ in range(5):
            board.close()
        board.listener.activity_gate = lambda _target: True
        board.listener.listen_once(max_notifications=board.listener.delivered_count + 100)
        check(board.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE payload->>'kind' = 'test_batch_due';") == "1", "it waits")
        board.listener.activity_gate = lambda target: target in board.busy
        board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))
        check(board.told() == [], "a notice overtaken by the start of its batch is dropped")
    finally:
        Board.close(board)


def counting(cluster, root: Path) -> None:
    board = Batches(cluster, "counting", root, every=3)
    try:
        one, two = board.close(), board.close()
        board.reopen(two)
        check(board.record()["since_started"] == [one], "a reopened ticket is not Done")
        board.close(two)
        check(board.record()["since_started"] == [one, two] and board.told() == [], "closed again it counts once")
        fixture.seed_postgres_ticket(board.admin, "PGU-90", title="no code", state="done", assignee="unassigned", commit_exempt=True)
        fixture.seed_postgres_ticket(board.admin, "PGU-91", title="dropped", state="cancelled", assignee="unassigned",
                                     commit_hash=board.base_commit)
        check(board.record()["since_started"] == [one, two] and board.told() == [], "one without a commit, or cancelled, does not count")
        three = board.close()
        told = board.told()
        check(len(told) == 1 and "no base yet" in told[0], ("with no passed batch the notice says there is no base", told))
        board.reopen(three)
        board.close(three)
        check(board.told() == [], "a reopened ticket closed again does not tell the Director twice")
        middle = board.git("rev-parse", "HEAD")
        later = board.close()
        started = board.ok(board.write("batch-start", "--commit", middle, "--reason", "release"))
        check([t["id"] for t in started["test_batch"]["tickets"]] == [one, two, three] and started["left_out"] == [later],
              ("a ticket whose commit comes after the tested one is not covered, and is named", started))
        check(started["test_batch"]["reason"] == "release", started)
        check(board.record()["since_started"] == [later], "and counts for the next batch")
        board.ok(board.write("batch-result", "passed"))
        same = next(t["commit"] for t in started["test_batch"]["tickets"] if t["id"] == one)
        board.reopen(one)
        board.close(one, commit=same)
        check(board.record()["since_passed"] == [later], "a tested commit closed again is not tested again")
        board.reopen(two)
        board.close(two)
        check(sorted(board.record()["since_passed"]) == sorted([later, two]), "a new commit is")
    finally:
        Board.close(board)


def failures(cluster, root: Path) -> None:
    board = Batches(cluster, "failures", root)
    try:
        base = board.passed(board.base_commit)
        first = [board.close() for _ in range(5)]
        tested = board.git("rev-parse", "HEAD")
        parent = board.git("rev-parse", "HEAD^")
        board.told()
        board.ok(board.write("batch-start", "--commit", tested))
        refused = board.write("batch-result", "to-judge")
        check("no failure left to judge" in refused.get("refused", ""), refused)
        board.ok(board.write("batch-failure", "a_test", "--run", f"red@{tested}", "--run", f"green@{parent}", "--blamed", tested[:10],
                             "--log", "/logs/a"))
        board.ok(board.write("batch-failure", "b_test", "--run", f"red@{tested}"))
        got = board.ok(board.write("batch-failure", "b_test", "--run", f"green@{tested[:9]}"))["test_batch"]
        a, b = got["failures"]
        check(a["runs"] == [{"commit": tested, "outcome": "red"}, {"commit": parent, "outcome": "green"}] and a["blamed"] == tested
              and a["log"] == "/logs/a" and not a["by_chance"], ("red here and green before it is a break", a))
        check(len(b["runs"]) == 2 and b["by_chance"] and b["blamed"] is None, ("red and green on one commit is chance", b))
        refused = board.write("batch-result", "passed")
        check("not judged: a_test, b_test" in refused.get("refused", ""), ("a failure that is not judged: never passed", refused))
        board.ok(board.write("batch-result", "to-judge"))
        check("to be judged (2 of 2 failures left)" in board.read("director").splitlines()[0], board.read("director"))
        check("passed" not in {b["state"] for b in board.record()["batches"] if b["id"] != base}, "to be judged is not passed")
        check(board.record()["last_passed"]["commit"] == board.base_commit, "and the version to offer stays")
        refused = board.write("batch-judge", "a_test", "--fault", "product")
        check("say whether that is right" in refused.get("refused", ""), ("a blamed commit is confirmed or corrected in words", refused))
        refused = board.write("batch-judge", "a_test", "--fault", "product", "--commit", "same", "--ticket", "PGU-999")
        check("ticket not found: PGU-999" in refused.get("refused", ""), refused)
        board.ok(board.write("batch-judge", "a_test", "--fault", "product", "--commit", parent[:12], "--note", "it was the other one"))
        board.ok(board.write("batch-judge", "a_test", "--ticket", first[0].lower()))
        got = board.ok(board.write("batch-judge", "b_test", "--fault", "surroundings"))["test_batch"]
        a, b = got["failures"]
        check((a["fault"], a["commit_verdict"], a["blamed"], a["commit"], a["ticket"], a["judgment"], a["judged_by"])
              == ("product", "corrected", tested, parent, first[0], "it was the other one", "director"),
              ("a corrected commit keeps both, and the ticket can follow", a))
        check((b["fault"], b["commit_verdict"], b["commit"]) == ("surroundings", "none", None), b)
        refused = board.write("batch-result", "passed")
        check("the product or a test is at fault: a_test" in refused.get("refused", ""), ("a fault of the product: never passed", refused))
        board.ok(board.write("batch-result", "failed", "--note", "one real break", "--log", "/logs"))
        check("failed" in board.read("director").splitlines()[0], "the view shows it failed")
        refused = board.write("batch-failure", "c_test")
        check("no test batch is open" in refused.get("refused", ""), refused)
        refused = board.write("batch-result", "passed", "--batch", "2")
        check("test batch 2 is over: failed" in refused.get("refused", ""), ("a failed batch does not become a passed one", refused))
        check(board.ok(board.write("batch-judge", "a_test", "--commit", "same"))["test_batch"]["failures"][0]["commit_verdict"] == "confirmed",
              "but what it left over can still be judged")
        fix = board.close()
        record = board.record()
        check(record["since_passed"] == [*first, fix] and record["since_started"] == [fix], ("tickets go on counting from the last that passed", record))
        started = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))["test_batch"]
        check([t["id"] for t in started["tickets"]] == [*first, fix] and started["base"] == board.base_commit
              and started["reason"] == "by_hand", ("the next batch covers the tickets of both", started))
        again = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))
        check(again["replaced"] == started["id"] and [t["id"] for t in again["test_batch"]["tickets"]] == [*first, fix],
              ("a new one replaces the open one, says so, and covers the same", again))
        refused = board.write("batch-result", "passed", "--batch", str(started["id"]))
        check(f"batch {again['test_batch']['id']} replaced it" in refused.get("refused", ""), ("a replaced batch never passes", refused))
        board.ok(board.write("batch-failure", "b_test", "--by-chance"))
        board.ok(board.write("batch-judge", "b_test", "--fault", "surroundings"))
        now = board.git("rev-parse", "HEAD")
        board.ok(board.write("batch-failure", "d_test", "--run", f"red@{now}"))
        board.ok(board.write("batch-judge", "d_test", "--fault", "test"))
        refused = board.write("batch-result", "passed")
        check("at fault: d_test" in refused.get("refused", ""), ("a test that is wrong holds the batch back", refused))
        board.ok(board.write("batch-failure", "d_test", "--run", f"green@{now}"))
        board.ok(board.write("batch-judge", "d_test", "--fault", "product"))
        refused = board.write("batch-result", "passed")
        check("at fault: d_test" in refused.get("refused", ""), ("so does a product that fails now and then", refused))
        board.ok(board.write("batch-judge", "d_test", "--fault", "test"))
        refused = board.write("batch-result", "passed")
        check("d_test: no ticket" in refused.get("refused", ""), ("and one that fails now and then needs its ticket (SYRD-1265)", refused))
        fixture.seed_postgres_ticket(board.admin, "PGU-80", title="d_test fails now and then", state="analysis", assignee="director",
                                     commit_exempt=True)
        board.ok(board.write("batch-judge", "d_test", "--ticket", "PGU-80"))
        done = board.write("batch-result", "passed")
        check("ok" in done, ("a test that only fails now and then, judged, does not", done))
        record = board.record()
        check(record["last_passed"]["id"] == again["test_batch"]["id"] and record["since_passed"] == [] and record["open"] is None,
              ("all judged and none at fault: it passes, and is the next base", record))
        check([(c["suite"], c["times"], c["fault"]) for c in record["by_chance"]] == [("b_test", 2, "surroundings"), ("d_test", 1, "test")],
              ("suites that fail by chance are listed", record["by_chance"]))
        refused = board.write("batch-judge", "b_test", "--fault", "test", "--batch", str(record["last_passed"]["id"]))
        check("is over: passed" in refused.get("refused", ""), ("a passed batch's judgment stands", refused))
        text = board.read("batches")
        for words in ("Batch testing: on, every 5 tickets", f"Compare it with, and offer until it passes: {again['test_batch']['commit']}",
                      "Open batch:\n  none", "batch 2 on " + tested[:12] + ": failed", f"replaced by batch {again['test_batch']['id']}",
                      "a_test: blamed " + tested[:12], "product at fault, the blamed commit is right, ticket " + first[0] + " -- it was the other one",
                      f"runs: red@{tested[:12]}, green@{parent[:12]}", "note: one real break", "b_test (fails now and then)",
                      "b_test: 2 batches, last in batch"):
            check(words in text, (words, text))
        check(board.read("batches", role="audit") == text, "everybody can read it")
    finally:
        Board.close(board)


def paused(cluster, root: Path) -> None:
    board = Batches(cluster, "paused", root, every=2)
    try:
        board.passed(board.base_commit)
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        board.close(), board.close()
        check(board.told() == [], "nothing while work is paused")
        check(board.record()["due"] and board.record()["due_told_at"] is None, "the record knows")
        board.ok(board.write("resume-work", "--reason", "x"))
        check(len(board.told()) == 1 and board.told() == [], "once after the resume")
        # Queued behind a busy pane when the pause begins: held, not dropped.
        board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))
        board.close(), board.close()
        board.listener.activity_gate = lambda _target: True
        board.listener.listen_once(max_notifications=board.listener.delivered_count + 100)
        board.listener.activity_gate = lambda target: target in board.busy
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        check(board.told() == [], "one already queued waits too")
        check("work_paused" in board.sql("SELECT string_agg(last_error, ',') FROM ticket_board.ticket_notification_queue "
                                         "WHERE payload->>'kind' = 'test_batch_due';"), "held by the pause")
        board.ok(board.write("resume-work", "--reason", "x"))
        check(len(board.told()) == 1 and board.told() == [], "and comes once after the resume")
    finally:
        Board.close(board)


def declared(cluster, root: Path) -> None:
    board = Batches(cluster, "declared", root, every=None)
    try:
        def declare(value) -> None:
            document = {k: v for k, v in board.app.workflow_document()["document"].items() if k != "batch_testing"}
            if value is not None:
                document["batch_testing"] = value
            board.app.apply_workflow(document, expected_revision=board.app.workflow_document()["revision"], dry_run=False,
                                     caller_role="director")

        def queued() -> str:
            return board.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE payload->>'kind' = 'test_batch_due';")

        old = [board.close() for _ in range(7)]
        check(board.told() == [] and board.record()["every"] is None and not board.record()["due"], "without the declaration no notice")
        check("Batch testing: off" in board.read("batches"), "and it says so")
        declare({})
        check(board.record()["every"] == 5 and board.record()["since_started"] == board.record()["since_passed"] == [],
              ("turned on, five when no number is given, and the count starts now", board.record()))
        check(board.told() == [], "an old project is not told of its old tickets")
        kept = board.sql("SELECT ticket_board.provisioned_workflow('{\"project\": \"pgu\"}')::text;")
        check(json.loads(kept) == {"project": "pgu", "batch_testing": {}}, ("root's packet keeps it as it was declared", kept))
        new = [board.close() for _ in range(5)]
        told = board.told()
        check(len(told) == 1 and new[0] in told[0] and old[-1] + "," not in told[0], ("five new ones give one", told))
        declare({"every": 3})
        check(board.told() == [], "another number tells nothing again")
        kept = board.sql("SELECT ticket_board.provisioned_workflow('{\"project\": \"pgu\", \"batch_testing\": {\"every\": 9}}')::text;")
        check(json.loads(kept) == {"project": "pgu", "batch_testing": {"every": 3}}, ("root's packet keeps what the board decided", kept))
        board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))
        [board.close() for _ in range(3)]
        declare(None)
        check(board.told() == [] and len(board.record()["batches"]) == 1, "turned off: no notice, and the record is kept")
        kept = board.sql("SELECT ticket_board.provisioned_workflow('{\"project\": \"pgu\", \"batch_testing\": {\"every\": 9}}')::text;")
        check(json.loads(kept) == {"project": "pgu"}, ("off stays off", kept))
        declare({"every": 3})
        check(board.record()["since_started"] == [] and board.told() == [], "turned on again it counts from then")
        check(len(board.record()["since_passed"]) == 8, ("while the next batch still covers what none has passed", board.record()))
        # A notice still queued when batch testing is turned off is dropped, not delivered.
        [board.close() for _ in range(3)]
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            check(conn.execute("SELECT ticket_board.note_test_batch_due()").fetchone()[0] is not None, "due again")
        check(queued() != "0", "and queued")
        declare(None)
        check(board.told() == [] and queued() == "0", ("turned off: the queued notice is dropped", queued()))
        declare({"every": 3})
        condition = schema_compatibility.DECLARED[MIGRATION.name].holds_while
        check(board.sql(f"SELECT {condition};") == "f", "an older release would refuse this workflow: no rollback")
        declare(None)
        check(board.sql(f"SELECT {condition};") == "t", "and runs without the declaration")
        # The record works on a project that does not test in batches.
        board.passed(board.git("rev-parse", "HEAD"))
        check(board.record()["last_passed"] and board.record()["since_passed"] == [], board.record())
    finally:
        Board.close(board)

    base = example(False)
    for value, wrong in (({}, None), ({"every": 1}, None), ({"every": 99}, None), ({"every": 0}, "from 1 to 99"), ({"every": 100}, "from 1 to 99"),
                         ({"every": True}, "from 1 to 99"), ({"every": "5"}, "from 1 to 99"), (True, "batch_testing must be"),
                         ({"each": 5}, "batch_testing must be")):
        try:
            workflow_config.validate({**copy.deepcopy(base), "batch_testing": value})
            said = None
        except ValueError as exc:
            said = str(exc)
        check(said is None if wrong is None else said and wrong in said, (value, said))


def who_may_write(cluster, root: Path) -> None:
    board = Batches(cluster, "writers", root)
    try:
        board.ok(board.write("batch-start", "--commit", board.base_commit))
        before = board.record()
        calls = (f"start_test_batch('{board.base_commit}', NULL, NULL)", "record_test_batch_failure(NULL, 'x', NULL, NULL, NULL, NULL)",
                 "judge_test_batch_failure(NULL, 'x', 'test', NULL, NULL, NULL, NULL)", "finish_test_batch(NULL, 'passed', NULL, NULL)")
        for role in ("main", "audit", "user"):
            for call in calls:
                said = board.as_role_sql(role, f"SELECT ticket_board.{call}")
                check("of a test batch: the record is the Director's" in said.get("refused", ""), (role, call, said))
            check("refused" in fixture_post(board, role, {"do": "result", "state": "passed"}), role)
        check("invalid choice" in board.write("batch-result", "passed", role="main").get("refused", ""), "others are not offered it")
        for call in ("note_test_batch_due()", "open_test_batch(NULL)", "test_batch_writer('run')"):
            check("permission denied" in board.as_role_sql("director", f"SELECT ticket_board.{call}").get("refused", ""), call)
        for payload in ({"do": "start", "commit": "zz"}, {"do": "start"}, {"do": "result", "state": "running"}, {"do": "what"},
                        {"do": "result", "state": "passed", "commit": "x"}, {"do": "failure", "suite": " "},
                        {"do": "failure", "suite": "x", "runs": [{"commit": board.base_commit, "outcome": "pink"}]},
                        {"do": "start", "commit": "f" * 40}):
            check("refused" in fixture_post(board, "director", payload), payload)
        check(board.record() == before, "and nothing of that changed the record")
    finally:
        Board.close(board)


def fixture_post(board: Batches, role: str, payload: dict) -> dict:
    fixture.TEST_WRITE_TOKEN = board.server.write_token
    try:
        return {"ok": fixture.post_json(board.base, "/api/tickets/actions/test_batch", payload, caller=role)}
    except AssertionError as exc:
        return {"refused": str(exc)}


def release_before(root: Path) -> Path:
    """The tree as it stood before this ticket's migration joined it."""
    adding = subprocess.run(["git", "-C", str(ROOT), "log", "--format=%H", "--diff-filter=A", "--", str(MIGRATION.relative_to(ROOT))],
                            check=True, capture_output=True, text=True).stdout.split()
    check(adding, "the migration is committed")
    before = root / "before"
    if before.exists():
        return before
    before.mkdir()
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", f"{adding[-1]}^", "scripts"], check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(before)], input=archive.stdout, check=True)
    return before


def upgraded(cluster, root: Path) -> None:
    """A board of the release before, with finished tickets, upgraded: the same as a fresh one."""
    admin = rig.build_board(cluster, "older", before=release_before(root))
    for number in range(1, 9):
        fixture.seed_postgres_ticket(admin, f"PGU-{number}", title="old", state="done", assignee="unassigned", commit_hash="a" * 40)
    # The new board service and listener on a board that is not migrated yet.
    app = fixture.TicketBoardApp(root / "frames", root / "assets", project="pgu", ticket_prefix="PGU",
                                 database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "older", fixture.SERVICE_ROLE))
    check(ops.status(app) == {"available": False} and ops.line(ops.status(app)) == "", "no record is no error")
    check("keeps no record" in ops.describe(ops.status(app)), "and says so")
    warned: list = []
    with rig.psycopg.connect(fixture.conninfo(cluster.socket_dir, cluster.port, "older", "ticket_board_listener"), autocommit=True) as conn:
        quiet = SimpleNamespace(logger=SimpleNamespace(warning=lambda *a: warned.append(a), info=lambda *a: warned.append(a)))
        check(batch_testing.run(quiet, conn) is None and not warned, ("the listener asks nothing", warned))
    fixture.psql(admin, MIGRATION.read_text())  # by itself: rbac.sql, which an upgrade runs after it, would hide a grant left open
    left_open = fixture.psql(admin, "SELECT string_agg(oid::regprocedure::text, ' ') FROM pg_proc WHERE pronamespace = 'ticket_board'::regnamespace "
                                    "AND proname ~ 'test_batch|batch_testing' AND has_function_privilege('public', oid, 'EXECUTE');").strip()
    check(left_open == "", ("the migration leaves none of its functions to everybody", left_open))
    migrate(admin)
    migrate(admin)  # and once more changes nothing
    seen = {}
    for name, url in (("upgraded", admin), ("fresh", rig.build_board(cluster, "newer"))):
        status = json.loads(fixture.psql(url, "SELECT ticket_board.test_batch_status()::text;"))
        seen[name] = {**status, "definitions": fixture.psql(url, "SELECT md5(string_agg(pg_get_functiondef(p.oid), '' ORDER BY p.oid::regprocedure::text)) "
                                                "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace AND n.nspname = 'ticket_board' "
                                                "WHERE p.proname ~ 'test_batch|batch_testing|provisioned_workflow';"),
                      "grants": fixture.psql(url, "SELECT string_agg(what, ' ' ORDER BY what) FROM ("
                                             "SELECT p.oid::regprocedure::text || '=' || coalesce((SELECT string_agg(a::text, ',' ORDER BY a::text) "
                                             "FROM unnest(p.proacl) a), 'default') AS what FROM pg_proc p "
                                             "WHERE p.pronamespace = 'ticket_board'::regnamespace AND p.proname ~ 'test_batch|batch_testing|provisioned_workflow' "
                                             "UNION ALL SELECT c.relname || '=' || coalesce((SELECT string_agg(a::text, ',' ORDER BY a::text) "
                                             "FROM unnest(c.relacl) a), 'default') FROM pg_class c "
                                             "WHERE c.relnamespace = 'ticket_board'::regnamespace AND c.relkind IN ('r', 'S') AND c.relname ~ 'test_batch') x;")}
    check(seen["upgraded"] == seen["fresh"] and seen["fresh"]["since_passed"] == [], ("upgraded is as fresh, and old tickets do not count", seen))
    for name in ("test_batch_every", "provisioned_workflow", "test_batch_pending", "note_test_batch_due", "start_test_batch",
                 "finish_test_batch", "judge_test_batch_failure", "record_test_batch_failure", "test_batch", "test_batch_status"):
        try:
            assert_no_drift(name)
            drift = ""
        except AssertionError as exc:
            drift = str(exc)
        check(not drift, ("a fresh and an upgraded board run the same function", drift))
        # SYRD-1230 (pgu1141) replaced two of these in place and SYRD-1223 (pgu1145) another; test_batch_runs_board_test
        # and batch_testing_switch_test hold what they added; SYRD-1231 three more (batch_detective_board_test).
        # SYRD-1244 three, two of those again (batch_when_no_work_test). SYRD-1265 one of them again (batch_known_faults_board_test).
        # SYRD-1277 judging again.
        owner = {"provisioned_workflow": ROOT / "scripts/ticket_board/migrations/pgu1161_syrd1274_notice_limits_and_queue_wait.sql",
                 "test_batch_status": NO_WORK, "note_test_batch_due": NO_WORK, "start_test_batch": NO_WORK,
                 "finish_test_batch": KNOWN, "judge_test_batch_failure": CORNERS}.get(name, MIGRATION)
        check(owning_migration(name).name == owner.name, name)


def judged_again(cluster, root: Path) -> None:
    """More runs of a judged suite are to be judged; free text from standard input or a file; a batch however old."""
    board = Batches(cluster, "again", root)
    try:
        ticket, other = board.close(), board.close()
        first, second = board.git("rev-parse", "HEAD^"), board.git("rev-parse", "HEAD")
        board.ok(board.write("batch-start", "--commit", second))
        board.ok(board.write("batch-failure", "x_test", "--run", f"red@{first}", "--blamed", first, "--log", "/logs/first"))
        said = "it's `flaky`; $HOME \"quoted\"\n-- a second line"
        got = board.ok(board.write("batch-judge", "x_test", "--fault", "surroundings", "--commit", "same", "--ticket", ticket,
                                   "--note", "-", stdin=said))["test_batch"]["failures"][0]
        check(got["judgment"] == said and got["commit_verdict"] == "confirmed", ("--note - is the text on standard input", got))
        got = board.ok(board.write("batch-failure", "x_test", "--run", f"red@{second}", "--run", f"green@{first}", "--blamed", second))
        got = got["test_batch"]["failures"][0]
        check([got[k] for k in ("fault", "commit_verdict", "commit", "ticket", "judged_by", "judged_at")] == [None] * 6 and got["blamed"] == second,
              ("another failure of a judged suite is not judged", got))
        check(got["log"] == "/logs/first" and len(got["runs"]) == 3, ("with no new log the first one stays", got))
        earlier = f"the earlier runs were judged by director: surroundings at fault, commit {first[:12]}, ticket {ticket} -- {said}"
        check(got["judgment"] == earlier, ("what was judged before stays as text", got["judgment"]))
        text = board.read("batches")
        check(f"not judged -- {earlier}" in text and "the blamed commit is right" not in text, ("and is shown so", text))
        refused = board.write("batch-result", "passed")
        check("not judged: x_test" in refused.get("refused", ""), ("it cannot pass on the earlier judgment", refused))
        got = board.ok(board.write("batch-failure", "x_test", "--run", f"red@{second}", "--log", "/logs/more"))["test_batch"]["failures"][0]
        check(got["judgment"] == earlier and got["log"] == "/logs/more", ("still not judged: nothing is said twice; a new log replaces", got))
        got = board.ok(board.write("batch-judge", "x_test", "--fault", "surroundings", "--commit", "none"))["test_batch"]["failures"][0]
        check((got["commit_verdict"], got["ticket"]) == ("none", None), ("judged again, by what is said now", got))
        # What is marked by a judgment, and what was blamed, stay when the suite is recorded again without them.
        board.ok(board.write("batch-failure", "y_test", "--run", f"red@{second}", "--blamed", first))
        got = board.ok(board.write("batch-judge", "y_test", "--fault", "test", "--commit", "none", "--by-chance"))["test_batch"]["failures"][1]
        check(got["suite"] == "y_test" and got["by_chance"], ("batch-judge --by-chance marks the failure", got))
        got = board.ok(board.write("batch-failure", "y_test", "--run", f"red@{second}"))["test_batch"]["failures"][1]
        check(got["by_chance"], ("the mark stays when it is recorded again without it", got))
        check(got["blamed"] == first, ("and so does the blamed commit", got))
        note = root / "note.txt"
        note.write_text("from `a` file")
        got = board.ok(board.write("batch-result", "failed", "--note-file", str(note)))["test_batch"]
        check(got["note"] == "from `a` file", ("--note-file is the file's text", got))
        for _ in range(31):
            board.ok(board.write("batch-start", "--commit", second))
        check(got["id"] not in [b["id"] for b in board.record()["batches"]], "the batch is not among the latest any more")
        # Its last judgment was of the surroundings: the blamed commit is asked about again (SYRD-1277).
        answer = board.write("batch-judge", "x_test", "--batch", str(got["id"]), "--fault", "test", "--commit", "none", "--ticket", other)
        judged = answer.get("ok", {}).get("test_batch") or {"failures": [{}]}
        check(judged.get("id") == got["id"] and judged["failures"][0].get("ticket") == other, ("an old batch's judgment is answered", answer))
    finally:
        Board.close(board)


def upgraded_in_use(cluster, root: Path) -> None:
    """The same count and notice on an upgraded board, whose functions are the migration's."""
    board = Batches(cluster, "in_use", root, every=2, before=release_before(root))
    try:
        board.passed(board.base_commit)
        one = board.close()
        check(board.told() == [], "one of two")
        two = board.close()
        told = board.told()
        check(len(told) == 1 and one in told[0] and two in told[0] and board.base_commit[:12] in told[0], ("told on an upgraded board", told))
        board.close()
        check(board.told() == [], "once")
    finally:
        Board.close(board)


PARTS = {part.__name__: part for part in (due_once, counting, failures, paused, declared, who_may_write, upgraded, upgraded_in_use, judged_again)}


def main() -> int:
    for name in [name for name in os.environ if name.startswith(rig.PANE_ENV_PREFIXES)]:
        del os.environ[name]
    chosen = [PARTS[name] for name in sys.argv[1:]] or list(PARTS.values())
    with temporary_cluster(prefix="s1221", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="syrd1221.") as tmp:
        os.environ["TICKET_BOARD_PANE_STATE_DIR"] = tmp
        for part in chosen:
            part(cluster, Path(tmp))
            print(f"ok {part.__name__}", flush=True)
    print(f"test_batches_board_test: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
