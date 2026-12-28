#!/usr/bin/env python3
"""Run one test batch from start to result, with no model (SYRD-1230).

    test_batch_runner.py JOB.json

The listener writes the job and starts this with `systemd-run --user` (`ticket_board/batch_runs.py`). It never asks the
board anything and is told nothing secret: it reads the job, runs the project's own commands in clean clones, and leaves
`result.json` in the batch's folder, which the listener gives to the board.

**The commands** are the project's, from `batch_testing` in its workflow document, each one shell line started in the
clone: `run`, then each of `checks`. Each gets:

- `BATCH_COMMIT`: the commit it tests; `BATCH_BASE`: the last batch that passed, empty when none is behind this commit;
- `BATCH_LOGS`: a folder for its logs, which stay; `BATCH_REPORT`: a file it may write, below;
- `BATCH_TOOLS`: a clone of the batch's own commit, for a rerun on an older commit that lacks today's test tool.

It says what came of it by its exit status: 0 passed; 75 came to no result, such as a VM that did not boot; 125 cannot be
run here at all; anything else failed, a crash with it. One that could not be started, or was ended from outside (SIGKILL,
SIGTERM, SIGINT, SIGHUP), came to no result too. `rerun` says 66 when the commit does not have the suite it is given.

**The report** is optional, for a command that runs many suites: `{"passed": 212, "suites": [{"suite": "x_test", "result":
"failed", "why": "...", "log": "...", "blamed": "<commit>"}], "note": "..."}`, with every suite that did not simply pass. A
result is one of RESULTS; the note, such as what was left out, goes into the batch's own. Without a report the command is
one suite.

**What failed runs again**, up to TIMES times, on the commit blamed for it and on the one before. `rerun`, when the
project declares it, gets the suite's name at its end; without it the whole command runs again. The blamed commit is the
one the project's own report names, or else the first bad one, found by halving the commits since the base. It is blamed
only when the one before it was seen to be green, or does not have the suite: a run that came to no result says neither.
Red and green on one commit is a test that fails now and then, and no commit is blamed. Nothing that was red once is
dropped because it was green later, also not what only a repeat of the whole command showed.

**Only so many are looked into** (SYRD-1248), since one commit can break a hundred suites. After LIMIT failures, each of the
others runs once more on the tested commit, and once on each commit one of those was blamed on and on the one before. Where
that fits, red on the commit and not on the one before, it is blamed; the rest is left over with no commit, and the note says
so. None is dropped.

**What came to no result** is run once more, and the batch's note says so. If it comes to none again it is left over, as is
what could not be run here.
**Noise**, which the project's own command must show to be noise, is listed and not left over.

A result that says `complete` is written only at the end, so a run that is killed has none.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

WHOLE_RUN = "the whole run"
RESULTS = ("failed", "by_chance", "noise", "not_run", "no_result")
#: Runs of one suite on one commit, the first among them. A test that fails every second time is red five times in a row
#: once in 32, and the commit before gives it five more to show itself.
TIMES = 5
#: Failures of one batch that are looked into as above. Each costs some fifteen reruns.
LIMIT = 10
NO_RESULT, CANNOT_RUN = 75, 125
#: What `rerun` says of a commit that does not have the suite. Not 125, which says nothing of the commit.
NO_SUCH_SUITE = 66
#: The signals that come from outside. Any other is the program's own fault (an abort, a segmentation fault): it failed.
FROM_OUTSIDE = frozenset({signal.SIGHUP, signal.SIGINT, signal.SIGKILL, signal.SIGTERM})
#: Commits that came to no result before the search for the first bad one is given up.
SILENT = 3
#: What the shell answers when it cannot start the command.
NOT_STARTED = (126, 127)
#: Settings of the board, the database and a role's pane: none of them a test's business.
NOT_FOR_TESTS = re.compile(r"(TICKET_BOARD_|SWITCHYARD_(?!TEST_)|PGU_|PG[A-Z]|TMUX|BATCH_|GIT_|INVOCATION_ID$|JOURNAL_STREAM$)")


@dataclass
class Outcome:
    """What one command came to. `suites` has every suite that did not simply pass."""

    kind: str  # "passed", "failed", "no_result", "not_run", "absent"
    suites: dict[str, dict] = field(default_factory=dict)
    passed: int | None = None
    why: str = ""
    log: str = ""
    note: str = ""

    def of(self, suite: str, label: str) -> str:
        """red, green, none, or absent (the commit does not have it): what this run says of one suite."""
        if self.kind == "absent":
            return "absent"
        if self.kind in ("no_result", "not_run"):
            return "none"
        if suite == label:  # the command as a whole: one that failed and named the suites that did is not red itself
            return "red" if label in self.suites else "green"
        entry = self.suites.get(suite)
        if entry is None:
            # A command that failed as a whole says nothing of a suite it should have named.
            return "none" if label in self.suites else "green"
        # Noise is a suite whose own checks passed.
        return {"failed": "red", "by_chance": "red", "noise": "green"}.get(entry["result"], "none")


def say(text: str) -> None:
    print(time.strftime("%H:%M:%S ") + text, flush=True)


def clean(value: object) -> object:
    """`value` with every character no text of the board can hold, or nobody can read, replaced: a NUL, half a surrogate."""
    if isinstance(value, str):
        return "".join(char if char.isprintable() or char in "\n\t" else "\N{REPLACEMENT CHARACTER}" for char in value)
    if isinstance(value, dict):
        return {key: clean(entry) for key, entry in value.items()}
    return [clean(entry) for entry in value] if isinstance(value, list) else value


def read_report(path: Path) -> tuple[dict[str, dict], int | None, str] | str:
    """The suites a report names, how many passed and its note, or what is wrong with it."""
    try:
        report = clean(json.loads(path.read_text(encoding="utf-8", errors="replace")))
        suites, passed = report.get("suites", []), report.get("passed")
        if not (passed is None or type(passed) is int and passed >= 0):
            return "its report's `passed` is not a number"
        found = {}
        for entry in suites:
            name = entry["suite"]
            if not isinstance(name, str) or not name.strip() or len(name) > 300 or entry["result"] not in RESULTS:
                return f"its report has an entry that is none: {str(entry)[:200]}"
            blamed = entry.get("blamed") or ""
            if blamed and not re.fullmatch(r"[0-9a-fA-F]{7,40}", str(blamed)):
                return f"its report blames {str(blamed)[:60]!r} for {name}, which is no commit"
            found[name.strip()] = {"result": entry["result"], "blamed": str(blamed).lower(),
                                   "why": str(entry.get("why") or ""), "log": str(entry.get("log") or "")}
        return found, passed, str(report.get("note") or "")[:300]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"its report cannot be read ({type(exc).__name__}: {str(exc)[:200]})"


def open_up(folder: Path) -> None:
    """A suite may leave folders nobody may write to."""
    subprocess.run(["chmod", "-R", "u+rwX", "--", str(folder)], stdin=subprocess.DEVNULL, capture_output=True)


class Batch:
    def __init__(self, job: dict) -> None:
        self.job, self.commit, self.base = job, job["commit"], job.get("base") or ""
        self.folder, self.work = Path(job["folder"]), Path(job["clones"])
        self.logs = self.folder / "logs"
        self.trees: dict[str, Path] = {}
        self.left: list[dict] = []
        self.noise: list[dict] = []
        self.said: list[str] = []
        self.steps = 0
        self.looked = 0  # failures looked into, up to LIMIT
        self.culprits: list[str] = []  # the commits those were blamed on
        self.briefly: list[dict] = []  # what was left over beyond the limit

    # -- clones

    def git(self, *args: str, cwd: Path | None = None) -> str:
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
               "GIT_CONFIG_GLOBAL": str(self.work / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        done = subprocess.run(["git", *(("-C", str(cwd)) if cwd else ()), *args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace")
        if done.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[:3])}: {(done.stderr or done.stdout).strip()[-500:]}")
        return done.stdout.strip()

    def tree(self, commit: str) -> Path:
        """A clone with `commit` checked out, as clean as it was made. Its origin is its own, so nothing moves in it."""
        if commit not in self.trees:
            where = self.work / commit[:12]
            shutil.rmtree(where, ignore_errors=True)
            where.mkdir(parents=True)
            origin, branch = where / "origin.git", self.job["branch"]
            source = self.job["repository"] if commit == self.commit else str(self.trees[self.commit].parent / "origin.git")
            self.git("init", "-q", "--bare", "-b", branch, str(origin))
            # By its number: the branch it is on may have moved, or be a remote's.
            self.git("-c", "protocol.version=2", "fetch", "-q", "--no-auto-gc", source,
                     f"{commit}:refs/heads/{branch}", cwd=origin)  # and git brings the tags of what it fetches
            self.git("clone", "-q", str(origin), str(where / "tree"))
            self.trees[commit] = where / "tree"
        tree = self.trees[commit]
        try:
            self.reset(tree, commit)
        except RuntimeError:
            open_up(tree)
            self.reset(tree, commit)
        return tree

    def reset(self, tree: Path, commit: str) -> None:
        self.git("reset", "-q", "--hard", commit, cwd=tree)
        self.git("clean", "-ffdxq", cwd=tree)

    def prepare(self) -> bool:
        for attempt in (1, 2):
            try:
                # The board's repository may be another account's, to read only. No setting of this account's own applies.
                self.work.mkdir(parents=True, exist_ok=True)
                quoted = str(self.job["repository"]).replace("\\", "\\\\").replace('"', '\\"')
                (self.work / "gitconfig").write_text(f'[safe]\n\tdirectory = "{quoted}"\n', encoding="utf-8")
                self.tree(self.commit)
                if self.base and not self.behind(self.base):
                    say(f"{self.base[:12]} is not behind {self.commit[:12]}, so there is nothing to compare with")
                    self.base = ""
                return True
            except (OSError, RuntimeError) as exc:
                self.trees.clear()
                say(f"no clean clone of {self.commit[:12]} (try {attempt}): {exc}")
                why = str(exc)
        self.leave("the clean clone", "no_result", runs=[(self.commit, "none")] * 2, why=why, log=str(self.logs / "job.log"))
        return False

    # -- one command, once

    def note_current(self, command: str, line: str, log: Path) -> None:
        """What runs now, for the listener to name when the batch runs long (SYRD-1248)."""
        written = self.folder / "current.new"
        written.write_text(json.dumps(clean({"command": command, "line": line, "log": str(log)})), encoding="utf-8")
        written.replace(self.folder / "current.json")

    def execute(self, line: str, label: str, commit: str, suite: str = "") -> Outcome:
        self.steps += 1
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", suite or label)[:80]
        logs = self.logs / f"{self.steps:03d}-{name}"
        logs.mkdir()
        log, report = logs / "output.log", logs / "report.json"
        try:
            tools = self.tree(self.commit)
            tree = self.tree(commit)
        except (OSError, RuntimeError) as exc:
            log.write_text(f"no clean clone of {commit}: {exc}\n", encoding="utf-8")
            return Outcome("no_result", why=f"no clean clone of {commit[:12]}: {exc}", log=str(log))
        env = {key: value for key, value in os.environ.items() if not NOT_FOR_TESTS.match(key)}
        env.update(BATCH_COMMIT=commit, BATCH_BASE=self.base, BATCH_LOGS=str(logs), BATCH_REPORT=str(report),
                   BATCH_TOOLS=str(tools), PWD=str(tree))
        say(f"{label}{f': {suite}' if suite else ''} on {commit[:12]} ({log})")
        started = time.monotonic()
        argv = ["/bin/sh", "-c", f'{line} "$@"' if suite else line, "sh", *([suite] if suite else [])]
        self.note_current(f"{label}: {suite}" if suite else label, f"{line} {suite}" if suite else line, log)
        with log.open("wb") as out:
            process = subprocess.Popen(argv, cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            status = process.wait()
        try:
            os.killpg(process.pid, signal.SIGKILL)  # what it left running must not meet the next one
        except OSError:
            pass
        outcome = self.judge(status, report, label, suite)
        outcome.log = str(log)
        say(f"  exit {status} after {time.monotonic() - started:.0f}s: {outcome.kind}"
            + (f", {len(outcome.suites)} suites not simply passed" if outcome.suites else "")
            + (f" ({outcome.why})" if outcome.why else ""))
        return outcome

    @staticmethod
    def judge(status: int, report: Path, label: str, suite: str) -> Outcome:
        if status == NO_RESULT:
            return Outcome("no_result", why="it says it came to no result")
        if status == CANNOT_RUN:
            return Outcome("not_run", why="it says it cannot run here")
        if status in NOT_STARTED:
            return Outcome("no_result", why="it could not be started")
        if suite and status == NO_SUCH_SUITE:
            return Outcome("absent", why="this commit does not have it")
        ended_by = -status if status < 0 else status - 128 if 128 < status <= 128 + 64 else 0
        if ended_by in FROM_OUTSIDE:
            return Outcome("no_result", why=f"signal {ended_by} ended it")
        found: dict[str, dict] = {}
        passed, note = None, ""
        if report.exists():
            read = read_report(report)
            if not isinstance(read, str):
                found, passed, note = read
                read = "it ran nothing" if not found and passed == 0 else ""
            if read and not ended_by:
                return Outcome("no_result", why=read)
        # One that crashed failed, whatever it reported. So did one that failed and does not say what did.
        if ended_by or status != 0 and not any(entry["result"] != "noise" for entry in found.values()):
            why = f"it crashed: signal {ended_by} ended it" if ended_by else f"exit status {status}"
            found = {**found, suite or label: {"result": "failed", "blamed": "", "why": why, "log": ""}}
        blocking = any(entry["result"] != "noise" for entry in found.values())
        return Outcome("failed" if blocking else "passed", found, passed, note=note)

    # -- a command of the project, to its end

    def step(self, line: str, label: str, rerun: str = "") -> None:
        outcome, again = self.execute(line, label, self.commit), ""
        if outcome.kind == "no_result":
            say(f"{label} came to no result, so it runs once more")
            first, outcome = outcome, self.execute(line, label, self.commit)
            if outcome.kind == "no_result":
                self.leave(label, "no_result", runs=[(self.commit, "none")] * 2, log=outcome.log,
                           why=outcome.why if outcome.why == first.why else f"{first.why}; then {outcome.why}")
                return
            again = f" (the second time; the first came to no result: {first.why})"
        if outcome.kind == "not_run":
            self.leave(label, "not_run", runs=[(self.commit, "none")], why=outcome.why, log=outcome.log)
            return
        whole = {self.commit: [outcome]}
        self.said.append(f"{label}: {outcome.kind if outcome.passed is None else f'{outcome.passed} passed'}{again}"
                         + (f"; {outcome.note}" if outcome.note else ""))

        def once(suite: str, commit: str, taken: int) -> str:
            if rerun and suite != label:
                return self.execute(rerun, label, commit, suite).of(suite, label)
            runs = whole.setdefault(commit, [])
            while len(runs) <= taken:
                runs.append(self.execute(line, label, commit))
            return runs[taken].of(suite, label)

        for suite, entry in sorted(outcome.suites.items()):
            log = entry["log"] or outcome.log
            if entry["result"] == "noise":
                self.noise.append({"suite": suite, "why": (entry["why"] or "the project's test command calls it noise")[:900]})
            elif entry["result"] == "not_run":
                self.leave(suite, "not_run", runs=[(self.commit, "none")], why=entry["why"], log=log)
            else:
                Failure(self, suite, entry, log, once).settle()
        # What a repeat of the whole command shows to be red, and the first run did not.
        seen = {suite for suite, entry in outcome.suites.items() if entry["result"] != "noise"}
        while late := [(suite, entry, run) for run in whole[self.commit][1:] for suite, entry in sorted(run.suites.items())
                       if suite not in seen and run.of(suite, label) == "red"]:
            suite, entry, run = late[0]
            seen.add(suite)
            Failure(self, suite, entry, entry["log"] or run.log, once,
                    [each.of(suite, label) for each in whole[self.commit]]).settle()

    # -- the result

    def leave(self, suite: str, finding: str, *, runs: list[tuple[str, str]], why: str = "", log: str = "",
              blamed: str = "") -> None:
        taken = {entry["suite"] for entry in self.left}
        name, number = suite, 2
        while name in taken:
            name, number = f"{suite} ({number})", number + 1
        say(f"LEFT OVER {name}: {finding}{f', blamed {blamed[:12]}' if blamed else ''}{f' ({why})' if why else ''}")
        self.left.append({"suite": name, "finding": finding, "by_chance": finding == "by_chance", "blamed": blamed,
                          "runs": [{"commit": commit, "outcome": outcome} for commit, outcome in runs],
                          "why": why[:900], "log": log[:500]})

    def run(self) -> dict:
        started = time.monotonic()
        if self.prepare():
            self.step(self.job["run"], WHOLE_RUN, self.job.get("rerun") or "")
            for check in self.job.get("checks") or []:
                self.step(check["run"], check["name"])
        beyond = []
        if self.briefly:  # first, since the board keeps only so much of a note
            blamed = sum(1 for entry in self.briefly if entry["blamed"])
            unblamed = sum(1 for entry in self.briefly if not entry["blamed"])
            beyond = [f"{len(self.briefly)} failures after the first {LIMIT} were not looked into: {blamed} blamed on a commit "
                      f"found for those, {unblamed} left with no commit"]
        note = "; ".join([*beyond, *self.said, f"{len(self.left)} left over, {len(self.noise)} noise",
                          f"took {(time.monotonic() - started) / 60:.0f} min"])
        return {"started_at": self.job["started_at"], "complete": True, "failures": self.left, "noise": self.noise,
                "note": note, "log": str(self.logs), "seconds": round(time.monotonic() - started, 3)}

    def behind(self, base: str) -> bool:
        try:
            self.git("merge-base", "--is-ancestor", base, self.commit, cwd=self.trees[self.commit])
        except RuntimeError:
            return False
        return base != self.commit

    def commits(self) -> list[str]:
        """The commits since the base, oldest first; none without a base."""
        return self.git("rev-list", "--first-parent", "--reverse", f"{self.base}..{self.commit}",
                        cwd=self.trees[self.commit]).split() if self.base else []

    def before(self, commit: str) -> str:
        try:
            return self.git("rev-parse", "--verify", "--quiet", f"{commit}^", cwd=self.trees[self.commit])
        except RuntimeError:
            return ""

    def whole_number(self, commit: str) -> str:
        try:
            return self.git("rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", cwd=self.trees[self.commit])
        except RuntimeError:
            return ""


class Failure:
    """One suite that did not pass: run again until it is known what it is. `first` is what the runs of the whole command so
    far said of it."""

    def __init__(self, batch: Batch, suite: str, entry: dict, log: str, once: Callable[[str, str, int], str],
                 first: list[str] | None = None) -> None:
        self.batch, self.suite, self.entry, self.log, self.once = batch, suite, entry, log, once
        first = first or {"failed": ["red"], "by_chance": ["red", "green"], "no_result": ["none"]}[entry["result"]]
        self.runs: dict[str, list[str]] = {batch.commit: list(first)}
        self.order: list[tuple[str, str]] = [(batch.commit, outcome) for outcome in first]
        self.passed_over = 0

    def another(self, commit: str) -> None:
        runs = self.runs.setdefault(commit, [])
        outcome = self.once(self.suite, commit, len(runs))
        runs.append(outcome)
        self.order.append((commit, "none" if outcome == "absent" else outcome))  # a run is one of three to the board

    def look(self, commit: str, times: int = TIMES) -> str:
        """red, green, absent or none on this commit, after up to `times` runs; stops when it was seen to be both."""
        runs = self.runs.setdefault(commit, [])
        while len(runs) < times and not self.mixed() and not self.silent(commit) and "absent" not in runs:
            self.another(commit)
        return next((outcome for outcome in ("red", "green", "absent") if outcome in runs), "none")

    def silent(self, commit: str) -> bool:
        """Whether running it on this commit came to nothing twice in a row, so that no more is learnt there."""
        return self.runs.get(commit, [])[-2:] == ["none", "none"]

    def mixed(self) -> bool:
        return any({"red", "green"} <= set(runs) for runs in self.runs.values())

    def halve(self) -> str:
        """The first commit since the base it is red on, each tried once; "" when it was red on the base too. One that came
        to no result is passed over for its neighbours, and SILENT of them end the search: what is found then need not be
        the first, which `settle` sees by the commit before it."""
        commits = self.batch.commits()
        if not commits or self.look(self.batch.base, 1) == "red":
            return ""
        good, bad, silent = -1, len(commits) - 1, set()
        while len(silent) < SILENT and (between := [n for n in range(good + 1, bad) if n not in silent]):
            middle = min(between, key=lambda n: abs(2 * n - good - bad))
            found = self.look(commits[middle], 1)
            if found == "none":
                silent.add(middle)
            elif found == "red":
                bad = middle
            else:
                good = middle
        self.passed_over = len(silent)
        return commits[bad]

    def leave(self, finding: str, *more: str, blamed: str = "") -> None:
        self.batch.leave(self.suite, finding, runs=self.order, log=self.log, blamed=blamed,
                         why="; ".join(filter(None, [self.entry["why"][:600], *more])))

    def settle(self) -> None:
        batch, leave = self.batch, self.leave
        if batch.looked >= LIMIT:
            self.at_a_glance()
            return
        batch.looked += 1
        here = self.look(batch.commit)
        if here in ("none", "absent"):
            leave("no_result")
            return
        if here == "green" and not self.mixed():  # it was never red
            batch.said.append(f"{self.suite} passed once it came to a result")
            return
        if self.silent(batch.commit) and not self.mixed():
            leave("break", "run again on this commit it came to no result, so no commit was looked for")
            return
        unsure = "no commit found for it"
        for find in (lambda: batch.whole_number(self.entry["blamed"]) if self.entry["blamed"] else "", self.halve):
            blamed = "" if self.mixed() else find()
            if not blamed or self.mixed() or self.look(blamed) != "red" or self.mixed():
                continue
            parent = batch.before(blamed)
            before = self.look(parent) if parent else "absent"
            if self.mixed() or before == "red":
                continue
            silent = blamed if self.silent(blamed) else parent if before == "none" or self.silent(parent) else ""
            if not silent:
                batch.culprits.append(blamed)
                leave("break", "the commit before does not have it" if parent and before == "absent" else "", blamed=blamed)
                return
            unsure = (f"no commit blamed: it is red on {blamed[:12]}, but "
                      + ("run again there" if silent == blamed else f"on {parent[:12]}, the one before,") + " it came to no result")
        if self.mixed():
            leave("by_chance")
        elif "red" in self.runs.get(batch.base, []):
            leave("red_before")
        else:
            leave("break", unsure, f"{self.passed_over} commits between came to no result" if self.passed_over else "")

    def at_a_glance(self) -> None:
        """Beyond the limit: once more on the tested commit, and on each commit one of the others was blamed on, with the
        one before it. A commit it is red on and not on the one before is blamed; otherwise it is left with none."""
        batch = self.batch
        unsearched = f"not looked into: the batch looks into {LIMIT} failures"

        def leave(finding: str, *more: str, blamed: str = "") -> None:
            self.leave(finding, *more, blamed=blamed)
            batch.briefly.append(batch.left[-1])

        def once(commit: str) -> str:
            if not self.runs.get(commit):
                self.another(commit)
            return self.runs[commit][-1]

        if not self.mixed():
            self.another(batch.commit)
        here = self.runs[batch.commit]
        if self.mixed():
            leave("by_chance", unsearched)
            return
        if "red" not in here:
            if here[-1] == "green":  # it was never red
                batch.said.append(f"{self.suite} passed once it came to a result")
            else:
                leave("no_result", unsearched)
            return
        if here[-1] != "red":
            leave("break", unsearched, "run once more on this commit it came to no result")
            return
        commits = batch.commits()
        named = batch.whole_number(self.entry["blamed"]) if self.entry["blamed"] else ""
        candidates = dict.fromkeys(filter(None, [named, *batch.culprits]))
        for commit in sorted(candidates, key=lambda commit: commits.index(commit) if commit in commits else -1):
            if once(commit) != "red":
                continue
            parent = batch.before(commit)
            before = once(parent) if parent else "absent"
            if before in ("green", "absent") and not self.mixed():
                leave("break", "the commit before does not have it" if parent and before == "absent" else "", blamed=commit)
                return
            break  # red before the oldest of them that it is red on, or nothing could be told
        if self.mixed():
            leave("by_chance", unsearched)
        else:
            leave("break", unsearched, "it fits no commit found for those")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    if os.geteuid() == 0:
        raise SystemExit("test_batch_runner: a project's tests never run as root")
    job = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    batch = Batch(job)
    say(f"test batch {job['batch']} of {job['project']}: {job['commit']}, compared with {job.get('base') or 'nothing'}")
    try:
        result = batch.run()
    finally:
        open_up(batch.work)
        shutil.rmtree(batch.work, ignore_errors=True)
    target = batch.folder / "result.json"
    written = target.with_suffix(".new")
    written.write_text(json.dumps(result, indent=1), encoding="utf-8")
    written.replace(target)
    say(f"done: {result['note']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
