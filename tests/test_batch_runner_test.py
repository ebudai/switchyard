#!/usr/bin/env python3
"""SYRD-1230: the program that runs one test batch, on small projects of its own: real repositories, real commands.

The runner is started as the listener's job starts it, with a job file. No board and no systemd: those are
`test_batch_runs_board_test`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fixture_processes  # noqa: E402
from scripts import test_batch_runner as runner  # noqa: E402

CHECKS = 0
#: A project's test tool: each file in suites/ is one suite. It ends 0 passed, 3 noise, 4 no result, 5 cannot run here,
#: 6 red and green in one run; anything else is a failure. With a name it runs that one.
TOOL = '''#!/usr/bin/env python3
import json, os, subprocess, sys
here = sorted(os.listdir("suites")) if len(sys.argv) < 2 else sys.argv[1:]
if len(sys.argv) > 1 and not os.path.exists("suites/" + sys.argv[1]):
    sys.exit(66)
words = {3: "noise", 4: "no_result", 5: "not_run", 6: "by_chance"}
blame = open("blame").read().strip() if os.path.exists("blame") else ""
passed, suites = 0, []
for name in here:
    code = subprocess.run(["sh", "suites/" + name]).returncode
    if code == 0:
        passed += 1
    else:
        own = "blame-" + name
        suites.append({"suite": name, "result": words.get(code, "failed"), "why": "exit %s" % code,
                       "blamed": open(own).read().strip() if os.path.exists(own) else blame})
json.dump({"passed": passed, "suites": suites}, open(os.environ["BATCH_REPORT"], "w"))
sys.exit(1 if any(s["result"] != "noise" for s in suites) else 0)
'''


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Project:
    def __init__(self, root: Path, name: str) -> None:
        self.root, self.repo = root / name, root / name / "repo"
        self.repo.mkdir(parents=True)
        self.count = self.root / "count"
        self.git("init", "-q", "-b", "trunk")
        self.jobs = 0

    def git(self, *args: str) -> str:
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True, env=env).stdout.strip()

    def commit(self, message: str = "x", **files: str) -> str:
        """A commit with suites/<name> as given; `tool`, `blame` and `value` are files of the project itself."""
        for name, text in files.items():
            path = self.repo / name if name in ("tool", "blame", "value") else self.repo / "suites" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def job(self, commit: str, base: str = "", **more: object) -> Path:
        self.jobs += 1
        folder = self.root / f"batch-{self.jobs}"
        (folder / "logs").mkdir(parents=True)
        path = folder / "job.json"
        path.write_text(json.dumps({"batch": self.jobs, "started_at": "123.5", "project": "p", "commit": commit, "base": base or None,
                                    "branch": "trunk", "repository": str(self.repo / ".git"), "folder": str(folder),
                                    "clones": str(self.root / f"clones-{self.jobs}"), "run": "python3 tool",
                                    "rerun": "python3 tool", "checks": [], **more}))
        return path

    def run(self, commit: str, base: str = "", **more: object) -> dict:
        path = self.job(commit, base, **more)
        env = {**os.environ, "TICKET_BOARD_DATABASE_URL": "secret", "PGHOST": "secret", "TMUX": "secret", "KEPT": "yes",
               "BATCH_BASE": "stale", "GIT_DIR": "/nowhere"}
        done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/test_batch_runner.py"), str(path)], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr
        found = json.loads((path.parent / "result.json").read_text())
        found["said"] = done.stdout
        found["left"] = {entry["suite"]: entry for entry in found["failures"]}
        check(found["complete"] is True and found["started_at"] == "123.5", "the result is of this very batch")
        check(not Path(json.loads(path.read_text())["clones"]).exists(), "its clones are gone")
        check(Path(found["log"]).is_dir() and list(Path(found["log"]).glob("*/output.log")), "its logs stay")
        return found

    def every_other(self, name: str) -> str:
        """A suite that is red on its first run, green on the second, and so on, wherever it runs."""
        count = self.root / f"count-{name}"
        return f'n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}; [ $((n % 2)) -eq 1 ]\n'


def runs(entry: dict) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for run in entry["runs"]:
        found.setdefault(run["commit"], []).append(run["outcome"])
    return found


def all_pass(root: Path) -> None:
    p = Project(root, "pass")
    base = p.commit(tool=TOOL, a="exit 0\n", aa=f'env > {root}/env; pwd > {root}/pwd; git status --porcelain > {root}/clean\n')
    p.git("tag", "v1")
    top = p.commit(b=f"git tag > {root}/tags; git rev-parse HEAD origin/trunk > {root}/heads; touch left-behind\n")
    p.commit("later work")
    done = p.run(top, base)
    check(done["failures"] == [] and done["noise"] == [], done["said"])
    check("the whole run: 3 passed" in done["note"], done["note"])
    env = dict(line.split("=", 1) for line in (root / "env").read_text().splitlines() if "=" in line)
    check(env["BATCH_COMMIT"] == top and env["BATCH_BASE"] == base and env["KEPT"] == "yes", env)
    check(not [name for name in env if name.startswith(("TICKET_BOARD_", "PG", "TMUX", "GIT_"))], sorted(env))
    check((root / "clean").read_text() == "" and str(p.repo) not in (root / "pwd").read_text(), "in a clean clone, not the repository")
    check((root / "tags").read_text().split() == ["v1"], "tags are in it")
    check((root / "heads").read_text().split() == [top, top], "main of its own origin stands at the tested commit")


def told_apart(root: Path) -> None:
    """The ticket's case: one real break, one test that fails every second time, one noisy suite."""
    p = Project(root, "apart")
    base = p.commit(tool=TOOL, broken='[ "$(cat value)" = 1 ]\n', value="1\n", fine="exit 0\n", noisy="exit 3\n",
                    flaky=p.every_other("flaky"))
    p.commit("one"), p.commit("two")
    culprit = p.commit("the break", value="2\n")
    p.commit("three")
    top = p.commit("four")
    done = p.run(top, base)
    check(set(done["left"]) == {"broken", "flaky"}, done["said"])
    broken, flaky = done["left"]["broken"], done["left"]["flaky"]
    check(broken["finding"] == "break" and broken["blamed"] == culprit and not broken["by_chance"], broken)
    seen, before = runs(broken), p.git("rev-parse", f"{culprit}^")
    check(seen[culprit] == ["red"] * 5 and seen[before] == ["green"] * 5 and seen[top] == ["red"] * 5, seen)
    check(flaky["finding"] == "by_chance" and flaky["by_chance"] and flaky["blamed"] == "", flaky)
    check(set(runs(flaky)[top]) == {"red", "green"}, flaky)
    check(done["noise"] == [{"suite": "noisy", "why": "exit 3"}], done["noise"])
    # The same without a command that runs one suite: the whole command again, and nothing is mixed up.
    (p.root / "count-flaky").unlink()
    done = p.run(top, base, rerun="")
    check(set(done["left"]) == {"broken", "flaky"} and done["left"]["broken"]["blamed"] == culprit, done["said"])
    check(done["left"]["flaky"]["by_chance"], done["left"])
    # Red and green already within the project's own run: left over at once, never dropped as repaired.
    top = p.commit(value="1\n", flaky="exit 6\n")
    done = p.run(top, base)
    check(set(done["left"]) == {"flaky"} and runs(done["left"]["flaky"]) == {top: ["red", "green"]}, done["left"])


def blame(root: Path) -> None:
    p = Project(root, "blame")
    base = p.commit(tool=TOOL, value="1\n", broken='[ "$(cat value)" = 1 ]\n', always="exit 1\n")
    good = p.commit("good")
    culprit = p.commit("the break", value="2\n")
    top = p.commit("after", added="exit 1\n")
    done = p.run(top, base)
    check({name: entry["finding"] for name, entry in done["left"].items()}
          == {"broken": "break", "always": "red_before", "added": "break"}, done["said"])
    check(done["left"]["broken"]["blamed"] == culprit and done["left"]["always"]["blamed"] == "", done["left"])
    check(set(runs(done["left"]["always"])) == {top, base}, "red on the base too: no commit between is tried")
    check(done["left"]["added"]["blamed"] == top and runs(done["left"]["added"])[culprit] == ["none"], "a suite that is new")
    check("does not have it" in done["left"]["added"]["why"], done["left"]["added"])
    # The project's own report names a commit: tried first, and not believed when the one before is red too, or it is green.
    for named, right in ((culprit[:10], culprit), (top, culprit), (good, culprit), ("f" * 40, culprit)):
        done = p.run(p.commit(blame=named, always="exit 0\n", added="exit 0\n"), base)
        check(done["left"]["broken"]["blamed"] == right, (named, done["left"]))
    # Without a base there is nothing to compare with, and no commit is blamed.
    done = p.run(top)
    check(all(entry["blamed"] == "" for entry in done["left"].values()) and "no commit found" in done["left"]["broken"]["why"], done["left"])
    # Nor when the base is not behind the tested commit.
    p.git("checkout", "-q", "-b", "aside", base)
    aside = p.commit("aside", **{"zz": f'printf "%s" "$BATCH_BASE" > {root}/base\n'})
    p.git("checkout", "-q", "trunk")
    last = p.commit(zz=f'printf "[%s]" "$BATCH_BASE" >> {root}/base\n')
    for other in (aside, last):
        done = p.run(last, other)
        check(done["left"]["broken"]["blamed"] == "" and "nothing to compare with" in done["said"], "a base that is not behind it")
    check(set((root / "base").read_text()) == set("[]"), "and the project's command is given none")
    # A tool that names one commit without a base.
    check(p.run(p.commit(blame=culprit))["left"]["broken"]["blamed"] == culprit, "the report's own, confirmed")


def unsure(root: Path) -> None:
    """A rerun that says nothing is no green one: a commit is blamed only when the one before it is known to be good."""
    p = Project(root, "unsure")
    base = p.commit(tool=TOOL, value="1\n", broken='[ "$(cat value)" = 1 ]\n')
    first = p.commit("first")
    culprit = p.commit("the break", value="2\n")
    third, _fourth, top = p.commit("third"), p.commit("fourth"), p.commit("fifth")
    for line, said in (("no-such-tool", "no commit was looked for"), ("exit 125; :", "no commit was looked for"), ("exit 75; :", "no commit was looked for")):
        entry = p.run(top, base, rerun=line)["left"]["broken"]
        check(entry["finding"] == "break" and entry["blamed"] == "" and said in entry["why"], (line, entry))
        check(runs(entry) == {top: ["red", "none", "none"]}, ("no other commit is tried with it", line, runs(entry)))
    # It works only on some commits: `at` counts them, the base is 1 and the culprit 3.
    at = "n=$(git rev-list --count HEAD); "
    for nothing in ("125", "127", "75"):
        entry = p.run(top, base, rerun=f"{at}[ $n -ge 5 ] || exit {nothing}; python3 tool")["left"]["broken"]
        check(entry["blamed"] == "" and entry["finding"] == "break" and "3 commits between came to no result" in entry["why"], (nothing, entry))
        entry = p.run(top, base, rerun=f"{at}[ $n -ne 1 ] || exit {nothing}; python3 tool")["left"]["broken"]
        check(entry["blamed"] == culprit, ("the base says nothing, but the commit before the break does", entry))
    entry = p.run(top, base, rerun=f"{at}[ $n -ne 3 ] || exit 75; python3 tool")["left"]["broken"]
    check(entry["blamed"] == "" and f"red on {third[:12]}, but on {culprit[:12]}, the one before, it came to no result" in entry["why"], entry)
    entry = p.run(top, base, rerun=f"{at}[ $n -ne 2 ] || exit 75; python3 tool")["left"]["broken"]
    check(entry["blamed"] == "" and f"on {first[:12]}, the one before" in entry["why"], ("the one before the break says nothing", entry))
    # Red once on the blamed commit and then nothing is not enough either.
    once = p.root / "once"
    entry = p.run(top, base, rerun=f"{at}if [ $n -eq 3 ]; then [ -e {once} ] && exit 75; touch {once}; fi; python3 tool")["left"]["broken"]
    check(entry["blamed"] == "" and "run again there it came to no result" in entry["why"], entry)
    # Commit after commit that says nothing ends the search.
    for number in range(8):
        top = p.commit(f"more {number}")
    entry = p.run(top, base, rerun=f"{at}[ $n -ne 7 ] || exit 75; python3 tool")["left"]["broken"]
    check(entry["blamed"] == culprit and ["none"] in runs(entry).values(), ("one silent commit is passed over", entry))
    entry = p.run(top, base, rerun=f"{at}[ $n -ge 14 ] || exit 75; python3 tool")["left"]["broken"]
    check(entry["blamed"] == "" and "3 commits between came to no result" in entry["why"] and len(runs(entry)) <= 6, entry)


def crashes(root: Path) -> None:
    """A program that crashes failed: it is not run again until it passes."""
    p = Project(root, "crash")
    top = p.commit(tool=TOOL, a="exit 0\n")
    count = p.root / "count"
    for number in (4, 5, 6, 7, 8, 11):
        for line in (f"kill -{number} $$", f"exit {128 + number}"):
            entry = p.run(top, run=line, rerun="")["left"].get("the whole run", {})
            check(entry.get("finding") == "break" and f"signal {number}" in entry["why"] and runs(entry) == {top: ["red"] * 5}, (line, entry))
    every_other = f"n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}; [ $((n % 2)) -eq 1 ] || kill -6 $$"
    done = p.run(top, run=every_other)
    check(done["left"]["the whole run"]["finding"] == "by_chance", ("never dropped", done["said"]))
    # Whatever it reported before.
    for report in ('{"passed": 3}', '{"passed": 0}', "{", '{"passed": 1, "suites": [{"suite": "a", "result": "failed"}]}'):
        left = p.run(top, run=f"echo '{report}' > \"$BATCH_REPORT\"; kill -11 $$", rerun="")["left"]
        check(left.get("the whole run", {}).get("finding") == "break" and ("a" in left) == ("failed" in report), (report, left))
    check(p.run(top, run="kill -6 $$", rerun="kill -6 $$; :")["left"].keys() == {"the whole run"}, "one failure")
    # One ended from outside and then clean passes, and the note says what happened.
    count.unlink()
    for ended, said in (("kill -9 $$", "signal 9 ended it"), ("kill -1 $$", "signal 1 ended it"), ("exit 75", "it says it came to no result")):
        done = p.run(top, run=f"[ -e {count} ] || {{ touch {count}; {ended}; }}", rerun="")
        check(done["failures"] == [] and f"the first came to no result: {said}" in done["note"], (ended, done["note"]))
        count.unlink()


def words(root: Path) -> None:
    """What the job hands over is what the board can hold, and the commands get what they are promised."""
    p = Project(root, "words")
    base = p.commit(a="exit 0\n")
    p.commit("without a tool")
    top = p.commit(tool=TOOL, value="2\n", broken='[ "$(cat value 2>/dev/null)" != 2 ]\n')
    report = json.dumps({"passed": 1, "note": "n\x00", "suites": [{"suite": "x\x00y", "result": "not_run", "why": "got \x00 and \ud800 bytes"},
                                                              {"suite": "z", "result": "noise", "why": "\x1b[31m" + "w" * 2000}]})
    (p.root / "report").write_text(report)
    path = p.job(top, run=f'cp {p.root}/report "$BATCH_REPORT"; exit 1')
    done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/test_batch_runner.py"), str(path)], capture_output=True, text=True)
    check(done.returncode == 0, done.stdout + done.stderr)
    text = (path.parent / "result.json").read_text()
    found = json.loads(text)
    check(not [bad for bad in ("\\u0000", "\\ud800", "\\u001b") if bad in text], text)
    check(found["failures"][0]["why"].count("\ufffd") == 2 and found["failures"][0]["suite"] == "x\ufffdy", found)
    check("n\ufffd; 1 left over" in found["note"], ("the report's own note is in the batch's", found["note"]))
    check(len(found["noise"][0]["why"]) <= 900, "nor more of it than anybody reads")
    # BATCH_TOOLS is the tested commit's tree: a tool of today, on a commit that has none.
    done = p.run(top, base, run='python3 "$BATCH_TOOLS/tool"', rerun='python3 "$BATCH_TOOLS/tool"')
    entry = done["left"].get("broken", {})
    check(entry.get("blamed") == top and "does not have it" in entry["why"], done["left"])


def later_repeat(root: Path) -> None:
    """Without a command for one suite, a repeat of the whole run may show another one red."""
    p = Project(root, "later")
    count = p.root / "n"
    second = f'n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}; [ $n -ne 1 ]\n'
    base = p.commit(tool=TOOL, value="1\n", broken='[ "$(cat value)" = 1 ]\n')
    top = p.commit(value="2\n", zz=second, noisy="exit 3\n")
    done = p.run(top, base, rerun="")
    check(set(done["left"]) == {"broken", "zz"} and done["left"]["zz"]["finding"] == "by_chance", done["said"])
    check(set(runs(done["left"]["zz"])[top]) == {"red", "green"} and done["left"]["broken"]["blamed"] == top, done["left"])
    # The same when the first run called it noise, whose own checks passed.
    count.unlink()
    top = p.commit(zz=second.replace("[ $n -ne 1 ]", "[ $n -ne 0 ] || exit 3; [ $n -ne 1 ]"))
    check(p.run(top, base, rerun="")["left"].get("zz", {}).get("finding") == "by_chance", "noise once and red once")
    # And when the first run said nothing of any suite: it failed as a whole, and only the repeats name one.
    count.unlink()
    top = p.commit(zz="exit 1\n", broken="exit 0\n")
    left = p.run(top, run=f"[ -e {count} ] || {{ touch {count}; exit 1; }}; python3 tool", rerun="")["left"]
    check(left["the whole run"]["finding"] == "by_chance" and left["zz"]["finding"] == "break"
          and runs(left["zz"])[top] == ["none"] + ["red"] * 4, left)


def no_result(root: Path) -> None:
    p = Project(root, "none")
    top = p.commit(tool=TOOL, a="exit 0\n")
    count = p.root / "count"
    for line, why in (("no-such-command", "could not be started"), ("kill -9 $$", "signal 9"), ("exit 75", "came to no result"),
                      ("exit 143", "signal 15"), ('echo "{" > "$BATCH_REPORT"', "cannot be read"),
                      ("""echo '{"suites": [{"suite": "x", "result": "pink"}]}' > "$BATCH_REPORT" """, "entry that is none"),
                      ("""echo '{"passed": 0}' > "$BATCH_REPORT" """, "ran nothing")):
        count.write_text("")
        done = p.run(top, run=f"echo x >> {count}; {line}", rerun="")
        check(set(done["left"]) == {"the whole run"}, (line, done["said"]))
        entry = done["left"]["the whole run"]
        check(entry["finding"] == "no_result" and why in entry["why"] and runs(entry) == {top: ["none", "none"]}, (line, entry))
        check(count.read_text() == "x\nx\n", (line, "run once more, and only once"))
    # Once more is enough for one that then comes to a result; a check is a step of its own.
    count.unlink()
    boots = f"[ -e {count} ] || {{ touch {count}; exit 75; }}"
    done = p.run(top, checks=[{"name": "vm", "run": boots}, {"name": "gpu", "run": "exit 125"}, {"name": "red", "run": "exit 9"}])
    check("vm" not in done["left"] and "vm: passed" in done["note"], done["said"])
    check(set(done["left"]) == {"gpu", "red"}, done["left"])
    check(done["left"]["gpu"]["finding"] == "not_run" and runs(done["left"]["gpu"]) == {top: ["none"]}, "not run is named, and not tried again")
    check(done["left"]["red"]["finding"] == "break" and runs(done["left"]["red"])[top] == ["red"] * 5, done["left"])
    # The same for one suite of many.
    top = p.commit(never="exit 4\n", cannot="exit 5\n", late=f"[ -e {count}-late ] && exit 0; touch {count}-late; exit 4\n")
    done = p.run(top)
    check({name: entry["finding"] for name, entry in done["left"].items()} == {"never": "no_result", "cannot": "not_run"}, done["said"])
    # A failure without a report is one suite, and a report that names none does not make it pass.
    for line in ("exit 1", """echo '{"passed": 3}' > "$BATCH_REPORT"; exit 1"""):
        left = p.run(top, run=line, rerun="")["left"]
        check(left.get("the whole run", {}).get("finding") == "break", (line, left))
    # What failed only as a whole says nothing of a suite.
    said = runner.Outcome("failed", {"a": {"result": "by_chance"}, "b": {"result": "noise"}, "c": {"result": "not_run"}})
    check([said.of(suite, "run") for suite in "abcd"] == ["red", "green", "none", "green"], "what a rerun says of a suite")
    said = runner.Outcome("failed", {"the whole run": {"result": "failed"}})
    check(said.of("a", "the whole run") == "none" and said.of("the whole run", "the whole run") == "red", "nothing of a suite")


def no_clone(root: Path) -> None:
    p = Project(root, "clone")
    top = p.commit(tool=TOOL, a="exit 0\n")
    path = p.job(top, repository=str(root / "nowhere"))
    subprocess.run([sys.executable, "-B", str(ROOT / "scripts/test_batch_runner.py"), str(path)], check=True, capture_output=True)
    found = json.loads((path.parent / "result.json").read_text())
    check([entry["suite"] for entry in found["failures"]] == ["the clean clone"] and found["failures"][0]["finding"] == "no_result", found)


def as_root(root: Path) -> None:
    from unittest import mock

    p = Project(root, "root")
    path = p.job(p.commit(tool=TOOL, a="exit 0\n"))
    said = ""
    with mock.patch.object(runner.os, "geteuid", lambda: 0):
        try:
            runner.main([str(path)])
        except SystemExit as exc:
            said = str(exc)
    check("never run as root" in said and not (path.parent / "result.json").exists(), ("refused", said))


def killed(root: Path) -> None:
    p = Project(root, "killed")
    started = root / "started"
    top = p.commit(tool=TOOL, a=f"touch {started}; sleep 600\n")
    path = p.job(top)
    job = subprocess.Popen([sys.executable, "-B", str(ROOT / "scripts/test_batch_runner.py"), str(path)], start_new_session=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 60
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    check(started.exists() and job.poll() is None, "it runs")
    os.kill(job.pid, signal.SIGKILL)
    job.wait()
    check(not (path.parent / "result.json").exists(), "a run killed half way leaves no result")


def side_by_side(root: Path) -> None:
    """What a suite leaves behind does not reach the next command."""
    p = Project(root, "behind")
    behind = root / "behind-pid"
    top = p.commit(tool=TOOL, a=f"[ ! -e litter ] || exit 1; mkdir litter; touch litter/x; sleep 600 & echo $! > {behind}\n")
    done = p.run(top, checks=[{"name": "again", "run": f"[ ! -e litter ] && ! kill -0 $(cat {behind}) 2>/dev/null"}])
    check(done["failures"] == [], done["said"])
    # Nor does a folder nobody may write to: the next command gets a clean clone all the same.
    top = p.commit(a="mkdir -p d/e; touch d/e/f; chmod 0 d/e d\n", b="exit 1\n")
    done = p.run(top, checks=[{"name": "again", "run": "[ ! -e d ]"}])
    check(set(done["left"]) == {"b"} and runs(done["left"]["b"]) == {top: ["red"] * 5} and "again: passed" in done["note"], done["said"])


def broken_project(root: Path, name: str, broken: int, **extra: str) -> tuple[Project, str, str, str]:
    """`broken` suites (s00, s01, ...) that one commit of four breaks, and `extra` ones beside them."""
    p = Project(root, name)
    suites = {f"s{number:02d}": '[ "$(cat value)" = 1 ]\n' for number in range(broken)}
    base = p.commit(tool=TOOL, value="1\n", fine="exit 0\n", **suites, **extra)
    first = p.commit("one")
    p.commit("two")
    return p, base, first, p.commit("the break", value="2\n")


def counted(p: Project, **more: object) -> tuple[dict, str, str]:
    """A run of the newest commit, and how often the whole command and the command for one suite were started."""
    whole, one = p.root / "whole-runs", p.root / "one-suite-runs"
    for path in (whole, one):
        path.write_text("")
    words = {"run": f"echo >> {whole}; python3 tool", "rerun": f"echo >> {one}; python3 tool", **more}
    done = p.run(p.git("rev-parse", "HEAD"), p.git("rev-list", "--max-parents=0", "HEAD"), **words)
    return done, len(whole.read_text().splitlines()), len(one.read_text().splitlines())


def many_broken(root: Path) -> None:
    """One commit that breaks 40 suites: ten are looked into, the others run once more where one of those was blamed."""
    p, base, first, culprit = broken_project(root, "many", 40)
    top = p.commit("after")
    done, whole, one = counted(p)
    check(set(done["left"]) == {f"s{number:02d}" for number in range(40)}, ("every failure is left over", sorted(done["left"])))
    check({entry["blamed"] for entry in done["left"].values()} == {culprit}, done["left"]["s39"])
    check({entry["finding"] for entry in done["left"].values()} == {"break"}, done["left"]["s39"])
    looked, others = runs(done["left"]["s09"]), runs(done["left"]["s10"])
    check(looked[culprit] == ["red"] * 5 and len(looked[top]) == 5, looked)
    check(others == {top: ["red", "red"], culprit: ["red"], p.git("rev-parse", f"{culprit}^"): ["green"]}, others)
    # Ten as before, fifteen reruns each; thirty with three: once on the tested commit, on the blamed one and the one before.
    check((whole, one) == (1, 10 * 15 + 30 * 3), ("runs", whole, one))
    check("30 failures after the first 10" in done["note"] and "30 blamed" in done["note"], done["note"])
    # Without a command for one suite, the others cost no run of their own.
    done, whole, one = counted(p, rerun="")
    check(len(done["left"]) == 40 and {entry["blamed"] for entry in done["left"].values()} == {culprit} and one == 0, done["left"])
    q = broken_project(root, "ten", 10)[0]
    q.commit("after")
    check(counted(q, rerun="")[1] == whole, ("the runs of the whole command are those of ten", whole))


def beyond_the_limit(root: Path) -> None:
    """Three commits break suites, the ten looked into find two of them: a suite beyond that fits one is blamed on it, the
    oldest first, and one that does not is left over with no commit, never dropped."""
    count, seen = root / "beyond-count", root / "beyond-seen"
    p = Project(root, "beyond")
    value, other, third = ('[ "$(cat %s)" = 1 ]\n' % name for name in ("value", "other", "third"))
    for name in ("other", "third"):
        (p.repo / name).write_text("1\n")
    suites = {f"s{number:02d}": value for number in range(11)}
    extra = {"z_by_other": other, "z_earlier": third, "z_flaky": "exit 0\n", "z_named": third, "z_never": "exit 4\n", "z_old": "exit 1\n",
             # Red on the base and the oldest commit found for the others, green after it, red again since "the break".
             "z_again": 'if [ "$(cat third)" = 1 ] || [ "$(cat value)" = 2 ]; then exit 1; fi\n',
             "z_once": f"[ -e {seen} ] && exit 4; touch {seen}; exit 1\n"}
    # The ten looked into are a_late and b_early, then s00 to s07: the later commit is found before the earlier one.
    base = p.commit(tool=TOOL, value="1\n", a_late=value, b_early=other, **suites, **extra)
    (p.repo / "other").write_text("2\n")
    first = p.commit("breaks two")
    (p.repo / "third").write_text("2\n")
    second = p.commit("breaks two more")
    (p.repo / "blame-z_named").write_text(second)
    culprit = p.commit("the break", value="2\n", z_flaky=f'n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}; [ $((n % 2)) -eq 1 ]\n',
                       z_new="exit 1\n")
    p.commit("after")
    done, _whole, _one = counted(p)
    left = done["left"]
    check(set(left) == {"a_late", "b_early", *suites, *extra, "z_new"}, sorted(left))
    check((left["a_late"]["blamed"], left["b_early"]["blamed"]) == (culprit, first), done["said"])
    check(left["s10"]["blamed"] == culprit and left["s10"]["finding"] == "break", left["s10"])
    check(left["z_by_other"]["blamed"] == first, ("the oldest of them it is red on", left["z_by_other"]))
    check(left["z_new"]["blamed"] == culprit and "absent" not in runs(left["z_new"]), ("one the commit before does not have", left["z_new"]))
    check(left["z_named"]["blamed"] == second, ("the commit the project's own report names is tried too", left["z_named"]))
    for name in ("z_earlier", "z_old"):
        check((left[name]["finding"], left[name]["blamed"]) == ("break", "") and "not looked into" in left[name]["why"], left[name])
    check((left["z_flaky"]["finding"], left["z_flaky"]["by_chance"], left["z_flaky"]["blamed"]) == ("by_chance", True, ""), left["z_flaky"])
    check(left["z_never"]["finding"] == "no_result", left["z_never"])
    check(left["z_again"]["blamed"] == "" and "fits no commit" in left["z_again"]["why"], ("no further than the oldest it is red on", left["z_again"]))
    check(left["z_once"]["blamed"] == "" and "once more on this commit it came to no result" in left["z_once"]["why"], left["z_once"])
    check("12 failures after the first 10" in done["note"] and "6 blamed" in done["note"] and "6 left with no commit" in done["note"], done["note"])


PARTS = {part.__name__: part for part in (all_pass, told_apart, blame, unsure, crashes, words, later_repeat, no_result, no_clone, as_root, killed, side_by_side,
                                          many_broken, beyond_the_limit)}


def main() -> int:
    chosen = [PARTS[name] for name in sys.argv[1:]] or list(PARTS.values())
    with tempfile.TemporaryDirectory(prefix="syrd1230.") as tmp:
        with fixture_processes.owned(tmp):
            for part in chosen:
                part(Path(tmp))
                print(f"ok {part.__name__}", flush=True)
    print(f"test_batch_runner_test: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
