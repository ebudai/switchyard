#!/usr/bin/env python3
"""SYRD-1230: the listener starts a project's test batch as a job of its own, and records what it found.

Production-built boards, the real HTTP server, the real listener, the real command-line clients, the real runner on a real
repository. Only systemd is a stand-in: `systemd-run --user` and `systemctl --user` on PATH start, ask for and stop a real
process, apart from the listener's, and keep how they were asked. `test_batch_runner_test` has the runner by itself.

Each part has a board of its own, copied from one that is built once, and runs in a process of its own, a few side by side.
Name parts on the command line to run only those, one after the other.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import fixture_processes  # noqa: E402
import test_batches_board_test as record  # noqa: E402  (isolates the tmux bus)
from test_batches_board_test import Board, Batches, check, fixture_post, rig  # noqa: E402
from schema_function_drift import assert_no_drift, owning_migration  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from test_batch_runner_test import TOOL  # noqa: E402
from test_batches_board_test import fixture  # noqa: E402
from scripts.ticket_board import batch_runs, schema_compatibility, workflow_config  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1141_syrd1230_test_batch_runs.sql"
LATER = ROOT / "scripts/ticket_board/migrations/pgu1153_syrd1248_long_batches_and_old_logs.sql"
SYSTEMD_RUN = '''#!/usr/bin/env python3
import json, os, subprocess, sys
state, argv = os.environ["STAND_IN_SYSTEMD"], sys.argv[1:]
open(state + "/asked", "a").write(json.dumps(argv) + "\\n")
if os.path.exists(state + "/broken"):
    sys.exit("Failed to start transient service unit: stand-in")
options = [word for word in argv if word.startswith("--")]
at = max(argv.index(word) for word in options[:argv.index(sys.executable) if sys.executable in argv else None]) + 1
value = lambda name: [word.split("=", 1)[1] for word in argv[:at] if word.startswith(name + "=")]
log = [v.split("append:", 1)[1] for v in value("--property") if v.startswith("StandardOutput=append:")][0]
env = {k: os.environ[k] for k in ("PATH", "HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME") if k in os.environ}
env.update({k: v for k, v in os.environ.items() if k.startswith("SWITCHYARD_TEST_FIXTURE_")})  # so the suite can end it
job = subprocess.Popen(argv[at:], cwd=value("--working-directory")[0], env=env, stdin=subprocess.DEVNULL,
                       stdout=open(log, "a"), stderr=subprocess.STDOUT, start_new_session=True)
open(state + "/" + value("--unit")[0], "w").write(str(job.pid))
'''
SYSTEMCTL = '''#!/usr/bin/env python3
import os, signal, sys
state, words = os.environ["STAND_IN_SYSTEMD"], [word for word in sys.argv[1:] if not word.startswith("--")]
if os.path.exists(state + "/away"):
    sys.exit("Failed to connect to user scope bus")
def running(pid):
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False
try:
    pid = int(open(state + "/" + words[1]).read())
except OSError:
    pid = 0
if words[0] == "stop" and pid and running(pid):
    open(state + "/stopped", "a").write(words[1] + "\\n")
    os.kill(pid, signal.SIGKILL)
elif words[0] == "is-active":
    print("active" if pid and running(pid) else "inactive")
'''


class Runs(Batches):
    """A board whose project declares its test command, and a listener that is the project's account."""

    def __init__(self, cluster, name: str, root: Path, *, every: int = 5, declared: dict | None = None) -> None:
        super().__init__(cluster, name, root, every=None)
        self.listener.batch_repositories = None  # the environment below names it
        self.home = root / f"{name}-home"
        for folder in ("bin", "systemd", "run/systemd", "state", "cache"):
            (self.home / folder).mkdir(parents=True)
        (self.home / "run/systemd/private").touch()
        for program, text in (("systemd-run", SYSTEMD_RUN), ("systemctl", SYSTEMCTL)):
            (self.home / "bin" / program).write_text(text)
            (self.home / "bin" / program).chmod(0o755)
        self.environ = {**os.environ, "PATH": f"{self.home / 'bin'}:{os.environ['PATH']}", "HOME": str(self.home),
                        "TICKET_BOARD_PROCESS_AUTHORITY": "1", "TICKET_BOARD_COMMIT_GIT_DIR": str(self.repo),
                        "XDG_RUNTIME_DIR": str(self.home / "run"), "XDG_STATE_HOME": str(self.home / "state"),
                        "XDG_CACHE_HOME": str(self.home / "cache"), "STAND_IN_SYSTEMD": str(self.home / "systemd"),
                        "TICKET_BOARD_DATABASE_URL": "never for a test"}
        real = batch_runs.run
        self.fetched: list = []  # what each start asked the listener's refresh worker for; `fetch` is what that brings in
        self.fetch = lambda: None
        self.patched = [mock.patch.object(batch_runs.commit_refresh, "ask", lambda app: self.fetched.append(app) or self.fetch()),
                        mock.patch.object(batch_runs, "run", lambda listener, conn: real(listener, conn, self.environ)),
                        mock.patch.object(batch_runs, "START_SECONDS", 0.0), mock.patch.object(batch_runs, "RETRY_SECONDS", 0.0),
                        mock.patch.object(batch_runs, "LOOK_SECONDS", 0.0)]
        for patch in self.patched:
            patch.start()
        self.declare({"every": every, "run": "python3 tool", "rerun": "python3 tool"} if declared is None else declared)
        self.base_commit = self.change(tool=TOOL, fine="exit 0\n")

    def shut(self) -> None:
        for patch in self.patched:
            patch.stop()
        for pid in (self.home / "systemd").glob("*.service"):
            try:
                os.killpg(int(pid.read_text()), signal.SIGKILL)
            except OSError:
                pass
        Board.close(self)

    def declare(self, batch_testing: dict | None) -> None:
        served = self.app.workflow_document()
        document = {key: value for key, value in served["document"].items() if key != "batch_testing"}
        self.app.apply_workflow({**document, **({"batch_testing": batch_testing} if batch_testing is not None else {})},
                                expected_revision=served["revision"], dry_run=False, caller_role="director")

    def change(self, message: str = "x", **files: str) -> str:
        for name, text in files.items():
            path = self.repo / name if name in ("tool", "value") else self.repo / "suites" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        return self.commit(message)

    def asked(self) -> list[list[str]]:
        path = self.home / "systemd/asked"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def passes(self, until, seconds: float = 90) -> list[str]:
        """Passes of the real listener until `until()`: what the Director was told of a batch."""
        told, deadline = [], time.monotonic() + seconds
        while True:
            told += self.told()
            worker = getattr(self.listener, "_batch_runs_worker", None)
            if worker is not None:
                worker.join(30)
            if until():
                return told + self.told()
            assert time.monotonic() < deadline, ("it never came to that", self.read("batches"), self.logs())
            time.sleep(0.1)

    def logs(self) -> str:
        return "\n".join(path.read_text(errors="replace")[-3000:] for path in (self.home / "state").rglob("*.log"))

    def batch(self, number: int) -> dict:
        return next(batch for batch in self.record()["batches"] if batch["id"] == number)

    def state(self, number: int) -> str:
        return next((batch["state"] for batch in self.record()["batches"] if batch["id"] == number), "")

    def over(self, number: int):
        return lambda: self.state(number) not in ("", "running")

    def quiet(self, passes: int = 3) -> list[str]:
        """Some passes with their work done: what the Director was told of a batch in them."""
        return [text for _ in range(passes) for text in self.passes(lambda: True)]

    def pid(self, number: int) -> int:
        return int((self.home / "systemd" / batch_runs.unit("pgu", number)).read_text())

    def folder(self, number: int) -> Path:
        return batch_runs.folder(self.environ, "pgu", number)

    def clones(self, number: int) -> Path:
        return batch_runs.clones(self.environ, "pgu", number)


def running(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def age(board: Batches, minutes: float) -> None:
    """That many minutes pass for what makes a batch due (as `batch_when_no_work_test` has it)."""
    past = f"interval '{minutes * 60} seconds'"
    board.sql("BEGIN; SET LOCAL session_replication_role = replica; "
              f"UPDATE ticket_board.test_batch_state SET idle_since = idle_since - {past}, on_since = on_since - {past}, "
              f"counting_since = counting_since - {past}; "
              f"UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = entered_current_state_at - {past}; "
              f"UPDATE ticket_board.test_batch_tickets SET done_at = done_at - {past}; COMMIT;")


def all_pass(cluster, root: Path) -> None:
    board = Runs(cluster, "pass", root)
    try:
        for _ in range(4):
            board.close()
        board.quiet()
        check(not board.asked() and board.record()["batches"] == [], "four tickets start nothing")
        tickets = [f"PGU-{number}" for number in range(1, 6)]
        board.close()
        # Main has moved where it is published, and the board's copy learns it by the fetch its own worker does.
        tip = board.commit("published")
        board.git("reset", "-q", "--hard", "HEAD^")
        board.git("update-ref", "refs/remotes/origin/main", "HEAD")
        board.fetch = lambda: board.git("update-ref", "refs/remotes/origin/main", tip)
        everybody = len(board.sent)
        told = board.passes(board.over(1))
        batch = board.batch(1)
        check(batch["state"] == "passed" and batch["commit"] == tip and batch["reason"] == "due", batch)
        check([ticket["id"] for ticket in batch["tickets"]] == tickets and batch["failures"] == [], batch)
        check(batch["started_by"] == batch["recorded_by"] == "the program" and batch["by_program"], batch)
        check(len(told) == 1 and told[0].startswith("TEST BATCH PASSED: " + tip[:12]) and "5 tickets" in told[0], told)
        check(len(told[0]) <= 200, len(told[0]))
        check([target for target, text in board.sent[everybody:] if "BATCH" in text] == [record.DIRECTOR], "the one line, to the Director")
        check(all(target == record.DIRECTOR for target, _text in board.sent[everybody:]), "and no notice to any other role")
        board.quiet()
        check(len(board.asked()) == 1 and board.told() == [], "one job, one line")
        check([(app.commit_git_dirs, app.database_url) for app in board.fetched] == [((board.repo,), board.listener_url)], "asked once, for this copy")
        # The job: the account's own manager, nothing of the board, its own unit, and its logs where the record says.
        argv = board.asked()[0]
        check(argv[:3] == ["--user", "--quiet", "--collect"] and "--unit=switchyard-test-batch-pgu-1.service" in argv, argv)
        check("--property=CPUWeight=100" in argv and "--property=OOMPolicy=continue" in argv, argv)
        check("never for a test" not in json.dumps(argv) and not [word for word in argv if word.startswith("--setenv")], argv)
        check(batch["log"] == str(board.folder(1) / "logs") and (board.folder(1) / "logs/job.log").exists(), batch["log"])
        check(not board.clones(1).exists() and (board.folder(1) / "result.json").exists(), "the clones go, the logs stay")
        check("Last one that passed" in board.read("batches") and "2 passed" not in batch["note"] and "1 passed" in batch["note"], batch["note"])
        check("A program runs the batches" in board.read("batches"), board.read("batches"))
    finally:
        board.shut()


def told_apart(cluster, root: Path) -> None:
    board = Runs(cluster, "apart", root, every=5)
    try:
        count = root / "flaky-count"
        base = board.change(value="1\n", broken='[ "$(cat value)" = 1 ]\n', noisy="exit 3\n",
                            flaky=f'n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}; [ $((n % 2)) -eq 1 ]\n')
        board.passed(base)
        board.close(), board.close()
        culprit = board.change("the break", value="2\n")
        board.close(commit=culprit), board.close(), board.close()
        told = board.passes(board.over(2))
        batch = board.batch(2)
        left = {failure["suite"]: failure for failure in batch["failures"]}
        check(batch["state"] == "to_judge" and set(left) == {"broken", "flaky"}, (batch, board.logs()))
        check(left["broken"]["blamed"] == culprit and left["broken"]["finding"] == "break" and not left["broken"]["by_chance"], left)
        check(left["flaky"]["by_chance"] and left["flaky"]["blamed"] is None and left["flaky"]["finding"] == "by_chance", left)
        check(batch["noise"] == [{"suite": "noisy", "why": "exit 3"}], batch["noise"])
        check(all(failure["fault"] is None for failure in left.values()), "nothing is judged by the program")
        check(len(told) == 1 and "TEST BATCH TO JUDGE: batch-judge what batch 2" in told[0] and "broken, flaky" in told[0], told)
        shown = board.read("batches")
        check("broken: blamed " + culprit[:12] in shown and "flaky (fails now and then)" in shown and "noisy: exit 3" in shown, shown)
        check(all(Path(failure["log"]).exists() for failure in left.values()), "with the logs kept")
        # It waits for the judgment: the next due batch does not take its place, but one asked for does.
        for _ in range(5):
            board.close()
        board.quiet()
        check(board.state(2) == "to_judge" and len(board.asked()) == 1, "an unjudged batch is not replaced by the next due one")
        board.ok(board.write("batch-judge", "broken", "--fault", "product", "--commit", "same"))
        board.ok(board.write("batch-judge", "flaky", "--fault", "test"))
        board.ok(board.write("batch-result", "failed"))
        board.change(value="1\n", flaky="exit 0\n")
        board.passes(board.over(3))
        check(board.state(3) == "passed" and board.batch(3)["base"] == base and len(board.batch(3)["tickets"]) == 10, board.batch(3))
    finally:
        board.shut()


def never_passed(cluster, root: Path) -> None:
    board = Runs(cluster, "never", root, every=2, declared={"every": 2, "run": "no-such-command"})
    try:
        board.close(), board.close()
        told = board.passes(board.over(1))
        left = board.batch(1)["failures"]
        check(board.state(1) == "to_judge" and [f["finding"] for f in left] == ["no_result"] and "TO JUDGE" in told[0], (left, told))
        check("came to no result, twice" in board.read("batches"), board.read("batches"))
        check("refused" in board.write("batch-result", "passed"), "and it cannot be recorded as passed unjudged")
        # Killed half way: that batch failed, the same commit is run once more, and then it is to be judged.
        board.declare({"every": 2, "run": f"touch {root}/slow; sleep 600"})
        tip = board.git("rev-parse", "HEAD")
        board.ok(board.write("batch-run", "--reason", "release"))
        (root / "slow").unlink(missing_ok=True)
        board.passes(lambda: (root / "slow").exists())
        check(board.state(2) == "running" and board.state(1) == "replaced", "asked for, it takes the unjudged one's place")
        board.commit("main moves on")
        board.quiet()
        check(board.state(2) == "running" and len(board.asked()) == 2, "it stays running while its job does")
        check("batch 2 is running" in board.write("batch-run").get("refused", ""), "one at a time")
        (board.home / "systemd/away").touch()
        os.killpg(board.pid(2), signal.SIGKILL)
        board.quiet()
        check(board.state(2) == "running", "while the user manager does not answer, nothing is concluded")
        (board.home / "systemd/away").unlink()
        (root / "slow").unlink()
        told = board.passes(lambda: (root / "slow").exists())
        check(told == [] and board.state(2) == "failed" and board.batch(2)["cut_short"], (told, board.batch(2)))
        check("ended before it came to a result" in board.batch(2)["note"], board.batch(2)["note"])
        third = board.batch(3)
        check(third["state"] == "running" and third["commit"] == tip and third["reason"] == "release", "once more, the same commit")
        os.killpg(board.pid(3), signal.SIGKILL)
        told = board.passes(board.over(3))
        check(board.state(3) == "to_judge" and [f["suite"] for f in board.batch(3)["failures"]] == ["the whole run"], board.batch(3))
        check(len(told) == 1 and "TO JUDGE" in told[0], told)
        board.quiet()
        check(len(board.record()["batches"]) == 3, "and not a third time")
        # A job that cannot be started at all.
        (board.home / "systemd/broken").touch()
        board.ok(board.write("batch-run"))
        with mock.patch.object(batch_runs, "START_SECONDS", 60.0):  # known at once, not after the wait for a job to show
            board.passes(board.over(5))
        check([board.state(n) for n in (4, 5)] == ["failed", "to_judge"], board.read("batches"))
        check("did not start: Failed to start transient service unit" in board.batch(4)["note"], board.batch(4)["note"])
    finally:
        board.shut()


def restarted(cluster, root: Path) -> None:
    """A new listener finds what the one before it left."""
    board = Runs(cluster, "restarted", root, every=1, declared={"every": 1, "run": f"[ -e {root}/go ] || sleep 600"})
    try:
        board.close()
        board.passes(lambda: board.state(1) == "running" and board.clones(1).exists())
        first = board.listener
        board.listener = type(first)(conninfo=board.listener_url, sender=first.sender, activity_gate=first.activity_gate,
                                     target_exists=lambda _target: True, submission_witness=first.submission_witness,
                                     poll_seconds=0, project="pgu")
        board.quiet()
        check(board.state(1) == "running" and running(board.pid(1)), "the job outlives its listener")
        (root / "go").touch()
        os.killpg(board.pid(1), signal.SIGKILL)  # the machine went down: the job, its unit and nothing else are gone
        (board.home / "systemd" / batch_runs.unit("pgu", 1)).unlink()
        told = board.passes(board.over(2))
        check([board.state(n) for n in (1, 2)] == ["failed", "passed"] and len(told) == 1, (board.read("batches"), told))
        check(not board.clones(1).exists() and not board.clones(2).exists(), "and its clones with it")
        # The Director ends one that runs: its job is stopped, its clones go, and nothing starts it again.
        (root / "go").unlink()
        board.close()
        board.passes(lambda: board.state(3) == "running" and board.clones(3).exists())
        board.ok(board.write("batch-result", "failed", "--note", "not now"))
        board.quiet()
        board.passes(lambda: not running(board.pid(3)) and not board.clones(3).exists())
        check(len(board.record()["batches"]) == 3 and board.batch(3)["note"] == "not now" and not board.batch(3)["cut_short"], board.read("batches"))
        # A folder of the same number from another board of this name: its result is not this batch's.
        old = board.folder(4)
        old.mkdir(parents=True)
        (old / "result.json").write_text(json.dumps({"complete": True, "started_at": "1.0", "failures": [], "noise": []}))
        board.close()
        board.passes(lambda: board.state(4) == "running" and board.clones(4).exists())
        board.quiet()
        check(board.state(4) == "running" and list(old.parent.glob("4.before-*/result.json")), "put aside, and not believed")
        (board.folder(4) / "result.json").write_text(json.dumps({"complete": True, "started_at": "1.0"}))
        board.quiet()
        check(board.state(4) == "running", "not even in this batch's own folder")
        # A result the board refuses is no result, and does not leave the batch running.
        started = json.loads((board.folder(4) / "job.json").read_text())["started_at"]
        (board.folder(4) / "result.json").write_text(json.dumps({"complete": True, "started_at": started, "failures": [{"suite": " "}]}))
        board.passes(board.over(4))
        check(board.state(4) == "failed" and "the board refused its result" in board.batch(4)["note"], board.batch(4))
    finally:
        board.shut()


def paused(cluster, root: Path) -> None:
    board = Runs(cluster, "paused", root, every=2)
    try:
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        board.close(), board.close()
        board.quiet()
        check(not board.asked() and board.record()["batches"] == [], "nothing starts while work is paused")
        board.ok(board.write("resume-work", "--reason", "x"))
        told = board.passes(board.over(1))
        board.quiet()
        check(board.state(1) == "passed" and len(told) == 1 and len(board.asked()) == 1, "the due batch starts once after the resume")
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        check("is older than" in board.write("batch-run", "--commit", board.base_commit).get("refused", ""), "an older version does not take its place")
        chosen, _later = board.commit("chosen"), board.commit("later")
        answer = board.ok(board.write("batch-run", "--commit", chosen, "--reason", "release"))
        check("after the resume" in answer["starts"] and answer["asked"]["commit"] == chosen, answer)
        board.quiet()
        check(len(board.asked()) == 1 and "one asked for starts by itself" in board.read("director"), "nor what is asked for")
        check("asked for by director (release), of " + chosen[:12] in board.read("batches"), board.read("batches"))
        board.ok(board.write("resume-work", "--reason", "x"))
        board.passes(board.over(2))
        check(board.batch(2)["commit"] == chosen and board.batch(2)["reason"] == "release", board.batch(2))
        board.quiet()
        check(len(board.record()["batches"]) == 2, "once")
        # A batch cut short while work is paused is over at once, and is not run again before the resume.
        board.declare({"every": 2, "run": "sleep 600"})
        check(board.ok(board.write("batch-run"))["starts"].startswith("within a few seconds, or you are told"), "now")
        board.passes(lambda: board.state(3) == "running" and board.clones(3).exists())
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        os.killpg(board.pid(3), signal.SIGKILL)
        board.passes(board.over(3))
        board.quiet()
        check(board.state(3) == "failed" and len(board.asked()) == 3 and board.record()["asked"]["by"] == "the program", board.read("batches"))
        board.ok(board.write("resume-work", "--reason", "x"))
        board.passes(lambda: board.state(4) == "running")
        check(len(board.asked()) == 4, "after it, it is")
    finally:
        board.shut()


def cannot(cluster, root: Path) -> None:
    """Where no program can run it, the Director is told that a batch is due, as before."""
    board = Runs(cluster, "cannot", root, every=1)
    try:
        for change in ({"TICKET_BOARD_PROCESS_AUTHORITY": ""}, {"XDG_RUNTIME_DIR": str(root)}, {"PATH": str(root)},
                       {"TICKET_BOARD_COMMIT_GIT_DIR": str(root / "nowhere")}):
            good = dict(board.environ)
            board.environ.update(change)
            board.close()
            told = board.passes(lambda: board.record()["due_told_at"])
            board.quiet()
            check(len(told) == 1 and "TEST BATCH DUE" in told[0] and board.record()["batches"] == [], (change, told))
            board.environ.update(good)
            board.sql("UPDATE ticket_board.test_batch_state SET due_told_at = NULL;")
        told = board.passes(board.over(1))
        check(board.state(1) == "passed" and len(board.batch(1)["tickets"]) == 4 and "PASSED" in told[-1], "and it runs once it can")
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            check(batch_runs.run(board.listener, conn) is True, "the listener says again that the program runs them")
        board.close()
        told = board.passes(board.over(2))
        check(len(told) == 1 and "PASSED" in told[0], ("and the Director is not told that one is due any more", told))
        # Without a test command nothing is ever started, asked for or not.
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        board.ok(board.write("batch-run"))
        board.declare({"every": 1})
        board.ok(board.write("resume-work", "--reason", "x"))
        check(board.record()["asked"] is None, "a run asked for goes with the test command")
        check("declares no test command" in board.write("batch-run").get("refused", ""), "and none can be asked for")
        board.close()
        told = board.passes(lambda: board.record()["due_told_at"])
        check(len(told) == 1 and "TEST BATCH DUE" in told[0] and len(board.asked()) == 2, told)
        check("You run the batches" in board.read("batches"), board.read("batches"))
        # Turned off, a run can still be asked for only with a command; an unknown commit is refused.
        board.declare({"every": 1, "run": "true"})
        check("refused" in board.write("batch-run", "--commit", "f" * 40), "a commit nobody knows")
        # A ticket whose commit is built on the tested one was not in what is tested.
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        tested, later = board.close(), board.close()
        commit = board.sql(f"SELECT commit_hash FROM ticket_board.tickets WHERE id = '{tested}';")
        board.ok(board.write("batch-run", "--commit", commit))
        board.ok(board.write("resume-work", "--reason", "x"))
        board.passes(board.over(3))
        covered = [ticket["id"] for ticket in board.batch(3)["tickets"]]
        check(tested in covered and later not in covered, covered)
    finally:
        board.shut()


def asked_in_vain(cluster, root: Path) -> None:
    """A run asked for where none can start: the Director is told once, with the reason, and every read says it."""
    board = Runs(cluster, "vain", root, every=2)
    try:
        for change, why in (({"XDG_RUNTIME_DIR": str(root)}, "no systemd user manager"),
                            ({"TICKET_BOARD_COMMIT_GIT_DIR": str(root / "nowhere")}, "no main branch")):
            good = dict(board.environ)
            board.environ.update(change)
            tickets = [board.close()]
            # While work is paused nothing would start anyway, so nothing is said.
            board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
            check(board.write("batch-run", "--reason", "release")["ok"]["starts"].startswith("after the resume"), "not known yet")
            board.quiet()
            check(board.told() == [], "nothing while work is paused")
            board.ok(board.write("resume-work", "--reason", "x"))
            told = board.passes(lambda: board.record()["cannot"] and not board.sql("SELECT 1 FROM ticket_board.test_batch_state WHERE asked_told_at IS NULL;"))
            board.quiet()
            told += board.told()
            check(len(told) == 1 and told[0].startswith("TEST BATCH CANNOT START") and why in told[0] and len(told[0]) <= 200, told)
            check(board.record()["batches"] == [] or board.record()["batches"][0]["state"] == "passed", "nothing was started")
            line = board.read("director")
            check("the one asked for cannot start: " in line and why in line and "starts by itself" not in line, line)
            shown = board.read("batches")
            check("A program should run the batches, and cannot: " in shown and why in shown and "it cannot start, see above" in shown, shown)
            check("A program runs the batches" not in shown, shown)
            # Asked again it says so at once, and that request is answered once too. One that is due is told beside it.
            answer = board.write("batch-run")["ok"]["starts"]
            check(answer.startswith("not as things are: ") and why in answer, answer)
            tickets += [board.close(), board.close()]
            told = board.passes(lambda: board.record()["due_told_at"])
            board.quiet()
            told += board.told()
            check(sorted(text[:16] for text in told) == ["TEST BATCH CANNO", "TEST BATCH DUE: "], told)
            check("; due (3 tickets" in board.read("director"), board.read("director"))
            # Put right, it starts, and all of that is over.
            board.environ.update(good)
            number = len(board.record()["batches"]) + 1
            told = board.passes(board.over(number))
            check(board.state(number) == "passed" and [t["id"] for t in board.batch(number)["tickets"]] == tickets and "PASSED" in told[-1], told)
            check(board.record()["cannot"] is None and board.record()["asked"] is None and "A program runs the batches" in board.read("batches"), "no more")
            check(not board.quiet() and board.told() == [], "and nothing more is said")
        # A notice still waiting when the run could start after all is not given.
        gate = board.listener.activity_gate
        board.listener.activity_gate = lambda _target: True
        board.environ["XDG_RUNTIME_DIR"] = str(root)
        board.ok(board.write("batch-run"))
        board.passes(lambda: not board.sql("SELECT 1 FROM ticket_board.test_batch_state WHERE asked_told_at IS NULL;"))
        board.environ.update(good)
        board.passes(board.over(3))
        board.listener.activity_gate = gate
        told = board.told()
        check(len(told) == 1 and "PASSED" in told[0], told)
        # Without the test command there is nothing to say of it.
        board.environ["XDG_RUNTIME_DIR"] = str(root)
        board.passes(lambda: board.record()["cannot"])
        board.declare({"every": 2})
        check(board.record()["cannot"] is None, "it goes with the test command")
    finally:
        board.shut()


def as_declared(cluster, root: Path) -> None:
    """The three kinds of command the project declares are what the job runs, and what it says reaches the record whole."""
    report = json.dumps({"passed": 1, "suites": [{"suite": "real_red", "result": "failed", "why": "got \x00 bytes, caf\xe9"}]})
    (root / "report").write_text(report)
    declared = {"every": 1, "run": f'cp {root}/report "$BATCH_REPORT"; exit 1', "rerun": f"echo >> {root}/rerun; exit 1; :",
                "checks": [{"name": "vm", "run": f"echo >> {root}/vm"}, {"name": "smoke", "run": "exit 125"}]}
    board = Runs(cluster, "declared", root, declared=declared)
    try:
        board.close()
        told = board.passes(board.over(1))
        job = json.loads((board.folder(1) / "job.json").read_text())
        check({key: job[key] for key in ("run", "rerun", "checks")} == {key: declared[key] for key in ("run", "rerun", "checks")}, job)
        check(((root / "rerun").read_text(), (root / "vm").read_text()) == ("\n" * 4, "\n"), ("each was run", len((root / "rerun").read_text()), len(board.asked()), [(b["id"], b["state"], b["note"]) for b in board.record()["batches"]]))
        left = {failure["suite"]: failure for failure in board.batch(1)["failures"]}
        check(set(left) == {"real_red", "smoke"} and left["real_red"]["finding"] == "break" and left["smoke"]["finding"] == "not_run", left)
        check("got \ufffd bytes, caf\xe9" in left["real_red"]["judgment"] and board.state(1) == "to_judge" and len(told) == 1, (left, told))
        check("vm: passed" in board.batch(1)["note"], board.batch(1)["note"])
    finally:
        board.shut()


def main_of(cluster, root: Path) -> None:
    """Which commit is main's: the Publisher's mark, the published branch, the local one."""
    repo = root / "refs"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}).stdout.strip()

    git("init", "-q", "-b", "main")
    found = []
    for message in "abc":
        git("commit", "-q", "--allow-empty", "-m", message)
        found.append(git("rev-parse", "HEAD"))
    check(batch_runs.main_tip((repo,)) == (found[2], "main"), "the local one")
    git("update-ref", "refs/remotes/origin/main", found[1])
    check(batch_runs.main_tip((root / "nowhere", repo)) == (found[1], "main"), "the published one before it")
    git("update-ref", "refs/remotes/origin/release/x", found[0])
    git("symbolic-ref", "refs/publisher/integration", "refs/remotes/origin/release/x")
    check(batch_runs.main_tip((repo,)) == (found[0], "release/x"), "the Publisher's mark before both")
    check(batch_runs.main_tip(()) == ("", ""), "none")
    check(batch_runs.comes_after((repo,), found[0], found[1]) and not batch_runs.comes_after((repo,), found[1], found[0])
          and not batch_runs.comes_after((repo,), found[1], found[1]) and not batch_runs.comes_after((repo,), found[1], "f" * 40), "later work")
    check(batch_runs.holder((root / "nowhere", repo), found[0]) == repo / ".git" and batch_runs.holder((repo,), "f" * 40) is None, "who has it")


def declaration(cluster, root: Path) -> None:
    def refused(value: object) -> str:
        try:
            workflow_config.validate({**record.example(False), "batch_testing": value})
        except ValueError as exc:
            return str(exc)
        return ""

    line = {"name": "vm", "run": "x"}
    for good in ({"run": "make test"}, {"every": 3, "run": "a", "rerun": "b", "checks": []}, {"run": "a", "checks": [line, {"name": "VM 2", "run": "y"}]},
                 {"pick": "p"}, {"run": "a", "pick": "p"}):  # SYRD-1223: `pick` is an implementer's, so it needs no `run`
        check(refused(good) == "", (good, refused(good)))
    for bad in ({"rerun": "b"}, {"checks": [line]}, {"run": ""}, {"run": " "}, {"run": 1}, {"run": "a\nb"}, {"run": "a" * 1001}, {"run": "a", "rerun": None},
                {"run": "a", "checks": line}, {"run": "a", "checks": [line, {"name": "VM", "run": "y"}]}, {"run": "a", "checks": [{"name": "vm"}]},
                {"run": "a", "checks": [{**line, "x": 1}]}, {"run": "a", "checks": [{"name": "the whole run", "run": "x"}]},
                {"run": "a", "checks": [{"name": "", "run": "x"}]}, {"run": "a", "checks": [{"name": f"c{n}", "run": "x"} for n in range(11)]},
                {"run": "a", "picks": "b"}, {"pick": ""}, {"pick": "a\nb"}, {"pick": 1}, {"run": "a", "checks": [{"name": "vm", "run": "x\ny"}]}):
        check("batch_testing" in refused(bad), (bad, refused(bad)))


def who_may_write(cluster, root: Path) -> None:
    board = Runs(cluster, "who", root, every=2, declared={"every": 2, "run": f"[ -e {root}/end ] || sleep 600"})
    try:
        for role in ("main", "audit", "user"):
            check("the record is the Director's" in board.as_role_sql(role, "SELECT ticket_board.request_test_batch_run(NULL, NULL)").get("refused", ""), role)
            check("refused" in fixture_post(board, role, {"do": "run"}), role)
        check("invalid choice" in board.write("batch-run", role="main").get("refused", ""), "others are not offered it")
        for call in ("next_test_batch_run()", "test_batch_run_state()", "start_test_batch_run('abcdef1', NULL)", "record_test_batch_run(1, '{}')", "note_test_batch_cannot('x')"):
            check("permission denied" in board.as_role_sql("director", f"SELECT ticket_board.{call}").get("refused", ""), call)
        listener = lambda call: _refused(board, call)
        for call in ("start_test_batch('abcdef1', NULL, NULL)", "record_test_batch_failure(1, 'x', NULL, NULL, NULL, NULL)", "test_batch_writer('run')",
                     "judge_test_batch_failure(1, 'x', 'test', NULL, NULL, NULL, NULL)", "finish_test_batch(1, 'passed', NULL, NULL)",
                     "request_test_batch_run(NULL, NULL)", "next_test_batch_run()"):
            check("permission denied" in listener(call), (call, "the listener writes only through its own two functions"))
        check(listener("start_test_batch_run('abcdef1', NULL)") == "" and board.record()["batches"] == [], "nothing is due, so nothing starts")
        # A batch the Director runs by hand is not the program's to end, and none starts beside it.
        board.ok(board.write("batch-start", "--commit", board.base_commit))
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            state = conn.execute("SELECT ticket_board.test_batch_run_state()").fetchone()[0]
        check(state["running"] is None and state["next"] is None, "a batch by hand is not one to watch")
        check("not one the program runs" in listener("record_test_batch_run(1, '{\"complete\": true}')"), "a batch by hand")
        board.close(), board.close()
        board.quiet()
        check(not board.asked() and board.state(1) == "running", "nor is it watched, replaced or cut short")
        board.ok(board.write("batch-result", "passed"))
        board.passes(lambda: board.state(2) == "running")
        # What the result says decides: complete and nothing left over.
        for result in ("{}", '{"complete": "true"}', '{"complete": null}'):
            admin = f"BEGIN; SET LOCAL SESSION AUTHORIZATION ticket_board_listener; SELECT ticket_board.record_test_batch_run(2, '{result}'); ROLLBACK;"
            check("cut_short" in board.sql(admin), result)
        left = '{"complete": true, "failures": [{"suite": "x", "finding": "not_run"}]}'
        admin = f"BEGIN; SET LOCAL SESSION AUTHORIZATION ticket_board_listener; SELECT ticket_board.record_test_batch_run(2, '{left}'); ROLLBACK;"
        check("to_judge" in board.sql(admin), "a suite that was not run keeps it from passing")
        # The job's own time is kept, not the time until the listener came to record it.
        admin = ("BEGIN; SET LOCAL SESSION AUTHORIZATION ticket_board_listener; SELECT ticket_board.record_test_batch_run(2, "
                 "'{\"complete\": true, \"seconds\": 7.5}'); RESET SESSION AUTHORIZATION; "
                 "SELECT 'ran=' || ran_seconds FROM ticket_board.test_batches WHERE id = 2; ROLLBACK;")
        check("ran=7.5" in board.sql(admin), board.sql(admin))
    finally:
        board.shut()


def _refused(board: Runs, call: str) -> str:
    try:
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            conn.execute(f"SELECT ticket_board.{call}")
    except rig.psycopg.Error as exc:
        return str(exc).splitlines()[0]
    return ""


def stale_notice(cluster, root: Path) -> None:
    board = Runs(cluster, "stale", root, every=1)
    try:
        gate = board.listener.activity_gate
        board.listener.activity_gate = lambda _target: True
        board.close()
        board.passes(board.over(1))
        board.close()
        board.passes(board.over(2))
        board.listener.activity_gate = gate
        told = board.told()
        check(len(told) == 1 and "Batch 2" in told[0], ("only the version that passed last is offered", told))
        board.declare({"every": 1, "run": "exit 1"})
        board.listener.activity_gate = lambda _target: True
        board.close()
        board.passes(board.over(3))
        board.ok(board.write("batch-judge", "the whole run", "--fault", "product", "--commit", "none"))
        board.ok(board.write("batch-result", "failed"))
        board.listener.activity_gate = gate
        check(board.told() == [], "one to be judged is not asked for once it is judged")
        kept = board.sql("SELECT ticket_board.provisioned_workflow('{\"project\": \"pgu\", \"batch_testing\": {\"every\": 9}}')->'batch_testing';")
        check(json.loads(kept) == {"every": 1, "run": "exit 1"}, ("root's packet, run again, keeps the test command", kept))
    finally:
        board.shut()


def long_line(board: Runs, number: int) -> str:
    return f"TEST BATCH {number} RUNS LONG"


def long_told(board: Runs, number: int) -> bool:
    return bool(board.batch(number)["long_told_at"])


def aged(board: Runs, number: int, seconds: float) -> None:
    """The batch started that long ago. Only for one that is ended by hand: its job's own start time no longer fits."""
    board.sql(f"UPDATE ticket_board.test_batches SET started_at = clock_timestamp() - interval '{seconds} seconds' WHERE id = {number};")


def runs_long(cluster, root: Path) -> None:
    """A command that hangs: the Director is told once, and nothing is stopped."""
    hang = f"[ -e {root}/go ] || {{ echo started; sleep 600; }}"
    declared = {"every": 99, "run": "true", "checks": [{"name": "check-vm", "run": hang}]}
    board = Runs(cluster, "long", root, declared=declared)
    try:
        board.close()  # a Director notice hangs on a ticket
        # A batch passed by hand says nothing of how long the program's take.
        board.passed(board.base_commit)

        def hung(number: int) -> Path:
            board.ok(board.write("batch-run"))
            current = board.folder(number) / "current.json"
            board.passes(lambda: current.exists() and '"check-vm"' in current.read_text())
            return Path(json.loads(current.read_text())["log"])

        log = hung(2)
        aged(board, 2, 6 * 3600 - 60)
        check(board.quiet() == [] and not long_told(board, 2), "not before six hours, while none of the program's has passed")
        os.utime(log, (time.time() - 3 * 3600, time.time() - 3 * 3600))
        aged(board, 2, 6 * 3600 + 60)
        told = board.passes(lambda: long_told(board, 2)) + board.quiet()
        check(len(told) == 1 and told[0].startswith(long_line(board, 2) + " (6 h 1 min)"), told)
        typed = told[0][:200]  # directorctl cuts the Director's notice there
        check("`ticket-board-write batch-result failed`" in typed and "No new line for 3 h 0 min in `check-vm`" in typed
              and "`ticket-board-read batches`" in typed, ("how to end it, where the log is named, what hangs", typed))
        check(told[0].endswith(f"`check-vm`: ~/{log.relative_to(board.home)}"), told)
        shown = board.read("batches")
        check(f"runs long: after 6 h 1 min, `check-vm` had written no new line for 3 h 0 min. It runs `{hang}` and writes {log}." in shown and "Nothing was stopped." in shown, shown)
        check(board.state(2) == "running" and running(board.pid(2)), "nothing is stopped")
        check("refused" not in board.write("batch-result", "failed"), "and the command it names ends it")
        board.passes(lambda: not running(board.pid(2)))
        check("runs long" not in board.read("batches"), "not said of one that is over")
        # With one passed: three times as long as the longest of those.
        (root / "go").touch()
        board.ok(board.write("batch-run"))
        board.passes(board.over(3))
        ran = float(board.sql("SELECT ran_seconds FROM ticket_board.test_batches WHERE id = 3;"))
        check(board.state(3) == "passed" and 0 < ran < 60, ("the job's own time is kept", ran))
        # Only one that passed says how long they take. The longest that passed took one second: three times that is
        # three seconds, and the ten-minute floor (SYRD-1303) is what counts.
        board.sql("UPDATE ticket_board.test_batches SET ran_seconds = 1 WHERE id = 3; "
                  "UPDATE ticket_board.test_batches SET ran_seconds = 10000 WHERE id = 2;")
        (root / "go").unlink()
        hung(4)
        aged(board, 4, 240)
        check(board.quiet() == [], "not before ten minutes")
        aged(board, 4, 540)  # SYRD-1302: wide enough for a loaded host to take the steps between the checks
        check(board.quiet() == [] and not long_told(board, 4), "not at nine minutes, though three times one second is three seconds")
        # Not while work is paused; after the resume.
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        aged(board, 4, 660)
        check(board.quiet() == [] and not long_told(board, 4), "nothing while work is paused")
        board.ok(board.write("resume-work", "--reason", "x"))
        told = board.passes(lambda: long_told(board, 4)) + board.quiet()
        check(len(told) == 1 and told[0].startswith(long_line(board, 4) + " (11 min)"), told)  # aged to 660 s (SYRD-1302)
        # A notice still waiting when the batch is over is not given.
        board.ok(board.write("batch-result", "failed"))
        # The longest that passed took ten minutes: three times that, thirty minutes, is when the notice comes.
        board.sql("UPDATE ticket_board.test_batches SET ran_seconds = 600 WHERE id = 3;")
        hung(5)
        aged(board, 5, 1740)
        check(board.quiet() == [] and not long_told(board, 5), "not at twenty-nine minutes when that took ten")
        gate = board.listener.activity_gate
        board.listener.activity_gate = lambda _target: True
        aged(board, 5, 1860)
        board.passes(lambda: long_told(board, 5))
        board.ok(board.write("batch-result", "failed"))
        board.listener.activity_gate = gate
        check(board.quiet() == [], "it is over, so there is nothing to end")
    finally:
        board.shut()


def old_logs(cluster, root: Path) -> None:
    """The logs of the last ten batches, of the last that passed and of every unjudged failure stay; no others do."""
    board = Runs(cluster, "logs", root, declared={"every": 99, "run": f"[ ! -e {root}/red ]"})
    try:
        kept = lambda: sorted(int(path.name) for path in board.folder(1).parent.iterdir() if path.name.isdigit() and len(path.name) <= 18)

        def run(number: int, judged: bool = False) -> None:
            board.ok(board.write("batch-run"))
            board.passes(board.over(number))
            if judged:
                board.ok(board.write("batch-judge", "the whole run", "--fault", "surroundings", "--commit", "none"))
                board.ok(board.write("batch-result", "failed"))

        run(1)
        (root / "red").touch()
        run(2)  # its failure is never judged
        for number in range(3, 9):
            run(number, judged=True)
        for number in range(9, 13):
            run(number)
        check(kept() == [1, *range(2, 13)], ("removed when a batch starts: the eleventh from last has gone by then", kept()))
        check([board.state(n) for n in (1, 2, 11)] == ["passed", "replaced", "replaced"], board.read("batches"))
        base = board.folder(1).parent
        # Folders that are not this program's own, under numbers that would go.
        job = json.loads((board.folder(4) / "job.json").read_text())
        (board.folder(4) / "job.json").write_text(json.dumps({**job, "project": "another"}))
        job = json.loads((board.folder(5) / "job.json").read_text())
        (board.folder(5) / "job.json").write_text(json.dumps({**job, "started_at": "1.0"}))
        elsewhere = root / "elsewhere"
        board.folder(6).rename(elsewhere)
        board.folder(6).symlink_to(elsewhere)
        (elsewhere / "job.json").chmod(0o400)
        (board.folder(7) / "job.json").unlink()
        (base / "notes").mkdir()
        (base / ("9" * 25)).mkdir()  # more than the board's numbers hold
        (base / "3.before-123").mkdir()
        # One a suite left nobody may write to still goes.
        closed = board.folder(3) / "logs" / "closed"
        closed.mkdir()
        (closed / "file").write_text("x")
        closed.chmod(0)
        for number in range(13, 19):
            run(number)
        # 1 passed last, 2 has a failure to judge, 4 to 7 are not the program's own; 9 to 18 are the last ten.
        check(kept() == [1, 2, 4, 5, 6, 7, *range(9, 19)], ("kept", kept()))
        check((elsewhere / "job.json").exists() and (base / "notes").is_dir() and (base / "3.before-123").is_dir() and (base / ("9" * 25)).is_dir(), "left alone")
        check((elsewhere / "job.json").stat().st_mode & 0o777 == 0o400, "nor anything behind a link changed, as making it removable would")
        (root / "red").unlink()
        run(19)
        run(20)  # 19 passed, so 1 is no longer the last that did
        check(board.state(19) == "passed" and 1 not in kept() and 2 in kept() and 8 not in kept(), ("the last that passed", kept()))
    finally:
        board.shut()


def cannot_gone(cluster, root: Path) -> None:
    """A due batch could not be started, and the Director ran it by hand: that it cannot is not said for ever."""
    board = Runs(cluster, "gone", root, every=1)
    try:
        good = dict(board.environ)
        board.environ["TICKET_BOARD_COMMIT_GIT_DIR"] = str(root / "nowhere")
        board.close()
        board.passes(lambda: board.record()["cannot"])
        check("no main branch" in board.read("batches"), board.read("batches"))
        board.passed(board.git("rev-parse", "HEAD"))
        board.environ.update(good)
        board.quiet()
        check(board.record()["cannot"] is None, ("nothing waits to be started, so nothing is said to stop it", board.record()["cannot"]))
        check("cannot" not in board.read("batches") and "A program runs the batches" in board.read("batches"), board.read("batches"))
        check("cannot" not in board.write("batch-run")["ok"]["starts"].split(",")[0], "nor by batch-run")
        board.passes(board.over(2))
        check(board.state(2) == "passed", board.read("batches"))
    finally:
        board.shut()


def paused_cannot(cluster, root: Path) -> None:
    """A run that was asked for cannot start, and the Director has not been free to read so: it is told once, also when
    work was paused meanwhile or the listener was started again."""
    board = Runs(cluster, "paused_cannot", root, every=9)
    try:
        board.close()
        good = dict(board.environ)
        board.environ["TICKET_BOARD_COMMIT_GIT_DIR"] = str(root / "nowhere")
        free = board.listener.activity_gate

        def busy() -> None:
            """A run is asked for in a turn of the Director's, so the notice waits."""
            board.listener.activity_gate = lambda _target: True
            board.ok(board.write("batch-run"))
            board.passes(lambda: not board.sql("SELECT 1 FROM ticket_board.test_batch_state WHERE asked_told_at IS NULL;"))

        def freed() -> list[str]:
            board.listener.activity_gate = free
            return board.quiet(4)

        def pause() -> None:
            board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))

        def resume() -> None:
            board.ok(board.write("resume-work", "--reason", "x"))

        for order in ("paused, then free, then resumed", "paused and resumed, then free", "listener started again"):
            busy()
            told = []
            if order == "listener started again":
                for name in [name for name in vars(board.listener) if name.startswith("_batch_runs")]:
                    delattr(board.listener, name)
                board.quiet()
            else:
                pause()
                board.quiet()
                check("no main branch" in str(board.record()["cannot"]), (order, "still waits, for the same reason", board.record()["cannot"]))
                if order.endswith("then resumed"):
                    told += freed()
                resume()
                board.quiet()
            told += freed()
            told += board.quiet()
            check(len(told) == 1 and told[0].startswith("TEST BATCH CANNOT START") and "no main branch" in told[0], (order, told))
        board.environ.update(good)
        board.passes(board.over(1))
        check(board.state(1) == "passed" and board.record()["cannot"] is None, board.read("batches"))
    finally:
        board.shut()


def ahead_note(cluster, root: Path) -> None:
    """A finished ticket main does not have yet is noted; once main has it the note goes, whatever else is on the board."""
    board = Runs(cluster, "ahead", root, every=5)
    try:
        board.passed(board.base_commit)
        board.git("checkout", "-q", "-b", "side")
        later = board.commit("not in main yet")
        board.git("checkout", "-q", "main")
        ticket = board.close(commit=later)
        board.quiet()  # nothing left to work on, seen
        age(board, 11)
        board.passes(lambda: board.record()["ahead"] == [ticket])
        check("Done since the last batch was started: 0 of 5" in board.read("batches") and f"board's copy of the repository has it: {ticket}" in board.read("batches"), board.read("batches"))
        # Other work comes: no batch could be due now, and main then gets the commit.
        fixture.seed_postgres_ticket(board.admin, "PGU-90", title="work", state="in_progress", assignee="main")
        board.quiet()
        check(board.record()["idle_since"] is None and board.record()["ahead"] == [ticket], board.record())
        board.git("merge", "-q", "--ff-only", "side")
        board.passes(lambda: board.record()["ahead"] == [])
        shown = board.read("batches")
        check("Done since the last batch was started: 1 of 5" in shown and "not in main" not in shown, shown)
    finally:
        board.shut()


def upgraded_again(cluster, root: Path) -> None:
    """A board of the release before SYRD-1248, upgraded: its migration alone, and what it makes of the batches there are."""
    with mock.patch.object(record, "MIGRATION", LATER):
        (root / "tree").mkdir()
        before = record.release_before(root / "tree")
    admin = rig.build_board(cluster, "older2", before=before)
    for number, (state, by, by_program) in enumerate((("passed", "the program", "true"), ("failed", "the program", "true"),
                                                      ("passed", "director", "true"), ("passed", "director", "false")), 1):
        rig.fixture.psql(admin, "INSERT INTO ticket_board.test_batches (commit_hash, reason, started_by, state, recorded_by, by_program, "
                         "started_at, finished_at) VALUES ('abcdef1', 'by_hand', 'x', "
                         f"'{state}', '{by}', {by_program}, clock_timestamp() - interval '100 seconds', clock_timestamp());")
    rig.fixture.psql(admin, LATER.read_text())
    ran = rig.fixture.psql(admin, "SELECT string_agg(coalesce(round(ran_seconds)::text, '-'), ' ' ORDER BY id) FROM ticket_board.test_batches;").strip()
    check(ran == "100 - - -", ("only one the program passed by itself says how long its job ran", ran))
    new = "('test_batch_runs_long', 'note_test_batch_long', 'test_batch_logs_old')"
    found = rig.fixture.psql(admin, "SELECT count(*), count(*) FILTER (WHERE has_function_privilege('public', p.oid, 'EXECUTE')) FROM pg_proc p "
                             f"WHERE p.pronamespace = 'ticket_board'::regnamespace AND p.proname IN {new};").strip()
    check(found.split("|") == ["3", "0"], ("the migration alone leaves none open to everybody", found))
    fresh = rig.build_board(cluster, "fresh2")
    rig.migrate(admin)
    for question in FACTS:
        check(rig.fixture.psql(admin, question) == rig.fixture.psql(fresh, question), ("an upgraded board is as a fresh one", question))
    later = {"test_batch_facts": "_syrd1277_batch_corners.sql",
             "test_batch_runs_long": "_syrd1303_batch_long_floor.sql",
             "test_batch_notice_is_current": "_syrd1281_batch_rule_notice.sql",
             "test_batch_run_state": "_syrd1301_batch_commit_coverage.sql"}
    for name in ("test_batch_run_state", "record_test_batch_run", "test_batch_notice_is_current", "test_batch_facts",
                 "test_batch_runs_long", "note_test_batch_long", "test_batch_logs_old"):
        # SYRD-1265, SYRD-1254, SYRD-1277, SYRD-1303, SYRD-1281 and SYRD-1301 replaced four in place.
        check(owning_migration(name).name.endswith(later[name]) if name in later
              else owning_migration(name).name == LATER.name, name)
        assert_no_drift(name)


NAMES = "AND p.proname ~ 'test_batch|batch_testing|provisioned_workflow'"
FACTS = ("SELECT string_agg(md5(pg_get_functiondef(p.oid)) || p.proname || coalesce(p.proacl::text, ''), ',' ORDER BY p.oid::regprocedure::text) FROM pg_proc p "
         f"JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'ticket_board' {NAMES};",
         "SELECT string_agg(conname || pg_get_constraintdef(oid), ',' ORDER BY conname) FROM pg_constraint WHERE conrelid::regclass::text ~ 'test_batch';",
         "SELECT string_agg(table_name || column_name || data_type || is_nullable || coalesce(column_default, ''), ',' ORDER BY table_name, column_name) "
         "FROM information_schema.columns WHERE table_name ~ 'test_batch';")


def upgraded(cluster, root: Path) -> None:
    """A board of the release before, upgraded: the same as a fresh one."""
    with mock.patch.object(record, "MIGRATION", MIGRATION):
        before = record.release_before(root / "tree") if (root / "tree").mkdir() is None else None
    admin = rig.build_board(cluster, "older", before=before)
    listener_url = rig.fixture.conninfo(cluster.socket_dir, cluster.port, "older", "ticket_board_listener")
    with rig.psycopg.connect(listener_url, autocommit=True) as conn:
        check(batch_runs.run(mock.Mock(_batch_runs_present=False, project="pgu"), conn, {}) is False, "the new listener on a board not migrated yet")
    rig.fixture.psql(admin, MIGRATION.read_text())
    open_to_all = rig.fixture.psql(admin, "SELECT string_agg(p.proname, ',') FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                                   f"WHERE n.nspname = 'ticket_board' {NAMES} AND has_function_privilege('public', p.oid, 'EXECUTE');").strip()
    check(open_to_all in ("", "provisioned_workflow"), ("the migration alone leaves no function open to everybody", open_to_all))
    fresh = rig.build_board(cluster, "fresh")
    rig.migrate(admin)
    for question in FACTS:
        check(rig.fixture.psql(admin, question) == rig.fixture.psql(fresh, question), ("an upgraded board is as a fresh one", question))
    for name in ("test_batch_runs", "next_test_batch_run", "record_test_batch_run", "test_batch_writer", "test_batch_status", "provisioned_workflow"):
        # SYRD-1231 replaced two of these in place (batch_detective_board_test), SYRD-1244 two more (batch_when_no_work_test),
        # SYRD-1248 one of the first two again.
        later = {"record_test_batch_run": "syrd1248_long_batches_and_old_logs", "test_batch_writer": "syrd1231_detective",
                 "test_batch_status": "syrd1244_batch_when_no_work", "next_test_batch_run": "syrd1244_batch_when_no_work",
                 "provisioned_workflow": "syrd1274_notice_limits_and_queue_wait"}
        check(owning_migration(name).name.endswith(f"_{later[name]}.sql") if name in later else owning_migration(name).name == MIGRATION.name, name)
        assert_no_drift(name)
    entry = schema_compatibility.DECLARED[MIGRATION.name]
    for declared, holds in (("", "t"), ('"batch_testing": {"every": 5}', "t"), ('"batch_testing": {"run": "x"}', "f")):
        asked = entry.holds_while.replace("ticket_board.declared_workflow()", f"'{{{declared}}}'::jsonb")
        check(rig.fixture.psql(admin, f"SELECT {asked};").strip() == holds, ("an older release can read the workflow", declared))


PARTS = {part.__name__: part for part in (all_pass, told_apart, never_passed, restarted, paused, cannot, asked_in_vain, as_declared, main_of, declaration, who_may_write,
                                          stale_notice, runs_long, old_logs, cannot_gone, paused_cannot,
                                          ahead_note, upgraded, upgraded_again)}


TEMPLATE, SIDE_BY_SIDE = "s1230_template", 4
SHARED = "S1230_CLUSTER"  # where the parts of one run find their cluster


def copied_board(cluster, dbname: str, *, before: Path | None = None, build=rig.build_board) -> str:
    """A fresh board like `rig.build_board`'s, as a copy of the one this run built; an older one is built."""
    if before:
        return build(cluster, dbname, before=before)
    rig.fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T", TEMPLATE, dbname])
    return rig.fixture.conninfo(cluster.socket_dir, cluster.port, dbname)


def run_parts(cluster, names: list[str]) -> None:
    rig.build_board = copied_board
    for name in names:
        with tempfile.TemporaryDirectory(prefix="syrd1230.") as tmp:
            os.environ["TICKET_BOARD_PANE_STATE_DIR"] = tmp
            started = time.monotonic()
            with fixture_processes.owned(tmp):  # its jobs, and the commands those run in sessions of their own
                PARTS[name](cluster, Path(tmp))
        print(f"ok {name} ({time.monotonic() - started:.0f}s)", flush=True)
    print(f"test_batch_runs_board_test: {record.CHECKS} checks passed", flush=True)


def main() -> int:
    for name in [name for name in os.environ if name.startswith(rig.PANE_ENV_PREFIXES)]:
        del os.environ[name]
    names = sys.argv[1:] or list(PARTS)
    if os.environ.get(SHARED):
        socket_dir, port, folder = json.loads(os.environ[SHARED])
        run_parts(SimpleNamespace(socket_dir=Path(socket_dir), port=port, root=Path(folder)), names)
        return 0
    with tempfile.TemporaryDirectory(prefix="syrd1230.") as tmp, fixture_processes.owned(tmp), \
            temporary_cluster(prefix="s1230", shutdown="immediate") as cluster:
        rig.build_board(cluster, TEMPLATE)
        if sys.argv[1:]:
            run_parts(cluster, names)
            return 0
        env = {**os.environ, SHARED: json.dumps([str(cluster.socket_dir), cluster.port, str(cluster.root)])}

        parts: list[subprocess.Popen] = []

        def one(name: str) -> tuple[str, int]:
            with tempfile.TemporaryFile("w+") as said:  # not a pipe: what a failed part left running would hold it open
                parts.append(part := subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), name], env=env,
                                                      stdin=subprocess.DEVNULL, stdout=said, stderr=subprocess.STDOUT))
                status = part.wait()
                said.seek(0)
                print(said.read(), end="", flush=True)
            return name, status

        with ThreadPoolExecutor(SIDE_BY_SIDE) as pool:
            try:
                failed = [name for name, status in pool.map(one, names) if status != 0]
            except BaseException:  # stopped: the parts end what they started, and the pool waits for them
                pool.shutdown(wait=False, cancel_futures=True)
                for part in parts:
                    part.terminate()
                raise
    print(f"test_batch_runs_board_test: {f'FAILED: {failed}' if failed else 'ok'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
