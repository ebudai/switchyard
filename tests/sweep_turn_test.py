#!/usr/bin/env python3
"""SYRD-1112: `tests/sweep.py` starts the longest suites first, takes turns with other large sweeps, compares with the
base beside the first pass, and reuses a base result across commits of the base only when the run was watched to read
nothing that changed.
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import py_compile
import re
import shutil
import signal
import struct
import subprocess
import fixture_processes  # SYRD-1252: the scenario child dies with this test
import sys
import tempfile
import threading
import time
import types
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import sweep  # noqa: E402
import sweep_queue  # noqa: E402
import sweep_reads  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    check(done.returncode == 0, f"git {args}: {done.stderr}")
    return done.stdout.strip()


def _tree(suites: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="sweep-turn-tree."))
    (root / "tests").mkdir()
    for name, body in suites.items():
        (root / "tests" / f"{name}.py").write_text(body, encoding="utf-8")
    return root


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(suites: dict[str, str]) -> tuple[Path, str]:
    repo = _tree(suites)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    return repo, _commit_all(repo, "base")


def _run_main(*argv: str) -> tuple[int, str]:
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        code = sweep.main(list(argv))
    return code, printed.getvalue()


def test_suites_start_longest_first_with_the_untimed_among_them() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-order."))
    started = tmp / "started"
    body = f"open({str(started)!r}, 'a').write(__file__.rsplit('/', 1)[-1] + ' ')\n"
    repo = _tree({name: body for name in ("a_test", "b_test", "c_test", "d_test")})
    try:
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache")}):
            times = sweep.default_times_path()
            times.parent.mkdir(parents=True)
            times.write_text('{"tests/a_test.py": 1, "tests/b_test.py": 900, "tests/c_test.py": 5}')
            code, text = _run_main("--root", str(repo), "--out", str(tmp / "out"), "--jobs", "1", "--no-sandbox",
                                   "--all")
            order = started.read_text().split()
            check(code == 0 and order == ["b_test.py", "d_test.py", "c_test.py", "a_test.py"],
                  f"longest first, the untimed after the long and before the short: rc={code} {order}\n{text}")
            recorded = sweep.load_times(times)
            check(set(recorded) == {f"tests/{n}_test.py" for n in "abcd"} and recorded["tests/b_test.py"] < 900,
                  f"each suite's own time is recorded over the old one: {recorded}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


#: Folders this scenario process made, one per line, so that the harness can look for what is left of them.
NOTES: Path | None = None


def _note(path: Path) -> Path:
    if NOTES is not None:
        with NOTES.open("a", encoding="utf-8") as out:
            out.write(f"{path}\n")
    return path


def _strays(marks: list[str], groups: list[int]) -> list[tuple[int, str]]:
    """What of the test is still running: a process in one of its process groups, or whose command or folder names one
    of its folders. Read from /proc, so a process that outlived its parent is found too."""
    found: list[tuple[int, str]] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            state, _ppid, pgrp = Path(f"/proc/{entry}/stat").read_text(errors="replace").rsplit(")", 1)[1].split()[:3]
            if state == "Z":  # ended, waiting to be reaped
                continue
            command = Path(f"/proc/{entry}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            folder = os.readlink(f"/proc/{entry}/cwd")
        except OSError:
            continue
        if int(pgrp) in groups or any(mark in command or mark in folder for mark in marks):
            found.append((int(entry), f"pid {entry} ({state}) in {folder}: {command[:160]}"))
    return found


def _settled(marks: Callable[[], list[str]], groups: Callable[[], list[int]], what: str) -> None:
    """Every process the test started, and every child of those, has ended: a few seconds are allowed, then they are named."""
    deadline = time.monotonic() + 5
    found = _strays(marks(), groups())
    while found and time.monotonic() < deadline:
        time.sleep(0.05)
        found = _strays(marks(), groups())
    check(not found, f"{what}: {[text for _, text in found]}")


def _kill_strays(marks: Callable[[], list[str]], groups: Callable[[], list[int]]) -> None:
    """Clean-up only, after a check has been made: whatever is still running of the test is ended."""
    for pid, _text in _strays(marks(), groups()):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _holder_source(folder: Path, release: Path, owner: int, code: int) -> str:
    """A suite that waits for the release, and ends by itself once the sweep that started it, its folder or the test
    that made it is gone: a release file that is made and removed again at once is then not the only way out."""
    return ("import os, sys, time\n"
            "parent = os.getppid()\n"
            "def gone():\n"
            f"    if os.getppid() != parent or not os.path.isdir({str(folder)!r}):\n"
            "        return True\n"
            "    try:\n"
            f"        os.kill({owner}, 0)\n"
            "    except ProcessLookupError:\n"
            "        return True\n"
            "    return False\n"
            f"while not os.path.exists({str(release)!r}):\n"
            "    if gone():\n"
            "        sys.exit(0)\n"
            "    time.sleep(0.05)\n"
            f"sys.exit({code})\n")


def _stop_point(name: str, procs: list[subprocess.Popen]) -> None:
    """The harness stops a scenario here, when it is run as a process of its own: the scenario is killed while this point
    is reached (`kill`), or made to fail a check here (`fail`). In `fail`, a planted program that has no end of its own is
    left running, so that only the clean-up of the test can end it."""
    point, _, mode = os.environ.get("SWITCHYARD_TURN_STOP", "").partition(":")
    if point != name:
        return
    mark = Path(os.environ["SWITCHYARD_TURN_MARK"])
    if mode == "fail":
        procs.append(subprocess.Popen(
            [sys.executable, "-c", "import time\nwhile True:\n    time.sleep(0.1)", str(mark.parent)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
    mark.write_text(name, encoding="utf-8")
    if mode == "fail":
        check(False, f"FAILED CHECK: the harness made the test fail at {name}")
    while True:
        time.sleep(3600)  # the harness kills the scenario here


def test_one_large_sweep_at_a_time_and_a_dead_holder_leaves_the_turn() -> None:
    tmp = _note(Path(tempfile.mkdtemp(prefix="sweep-turn.")))
    release = tmp / "release"
    ran = tmp / "ran"
    waiting = _note(_tree({"next_test": f"open({str(ran)!r}, 'a').write('x')\n", "also_test": "pass\n"}))
    trees: list[Path] = [waiting]
    env = {**os.environ, "SWITCHYARD_SWEEP_TURN_FILE": str(tmp / "turn"), "SWITCHYARD_SWEEP_TURN_SUITES": "2",
           "XDG_CACHE_HOME": str(tmp / "cache")}
    procs: list[subprocess.Popen] = []

    def start(tree: Path, name: str, *suites: str) -> tuple[subprocess.Popen, Path]:
        log = tmp / f"{name}.txt"
        with log.open("w") as out:
            # Its own process group, so that everything it starts can be ended with it.
            procs.append(subprocess.Popen(
                [sys.executable, "-B", str(HERE / "sweep.py"), "--root", str(tree), "--out", str(tmp / name),
                 "--no-sandbox", *(suites or ("--all",))],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=env, start_new_session=True))
        return procs[-1], log

    def until(condition, what: str) -> None:
        deadline = time.monotonic() + 30
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.05)
        check(condition(), what)

    def marks() -> list[str]:
        return [str(tmp), *(str(tree) for tree in trees)]

    def groups() -> list[int]:
        return [proc.pid for proc in procs]

    try:
        for ending, code in (("finishes", 0), ("fails", 1), ("is killed", 0)):
            release.unlink(missing_ok=True)
            ran.unlink(missing_ok=True)
            holding = _note(_tree({"hold_test": "pass\n", "also_test": "pass\n"}))
            trees.append(holding)
            # The suite is owned by this test process: the test that made it is what it waits to be gone.
            (holding / "tests" / "hold_test.py").write_text(
                _holder_source(holding, release, os.getpid(), code), encoding="utf-8")
            first, first_log = start(holding, f"first {ending}")
            until(lambda: (tmp / "turn").is_file() and f"pid {first.pid}" in (tmp / "turn").read_text(),
                  f"the first sweep holds the turn: {first_log.read_text()}")
            _stop_point("holder-running", procs)
            second, second_log = start(waiting, f"second {ending}")
            until(lambda: "waiting for its turn" in second_log.read_text(), f"the second says it waits: {second_log.read_text()}")
            _stop_point("waiter-waiting", procs)
            check(f"waiting for its turn, 1st; running now: pid {first.pid}, 2 suites of {holding}" in second_log.read_text() and not ran.exists(),
                  f"it names whom it waits for and runs nothing meanwhile: {second_log.read_text()}")
            small, small_log = start(waiting, f"small {ending}", "also_test")
            until(lambda: small.poll() is not None, f"a run of fewer suites does not wait: {small_log.read_text()}")
            check(small.returncode == 0 and "waiting for its turn" not in small_log.read_text(),
                  f"a run of fewer suites does not wait: {small_log.read_text()}")
            time.sleep(1.2)  # long enough that the wait is one worth saying
            if ending == "is killed":
                first.kill()  # SIGKILL: the suite it started is left behind, and must end by itself
                first.wait(timeout=30)
            else:
                release.touch()
                check(first.wait(timeout=30) == code, f"first ends {ending}: {first_log.read_text()}")
            check(second.wait(timeout=30) == 0 and ran.read_text() == "x"
                  and re.search(r"^sweep: waited [1-9]\d*s for its turn before starting$", second_log.read_text(), re.M),
                  f"the second starts once the holder {ending}: {second_log.read_text()}")
            _settled(marks, groups, f"when the first sweep {ending}, nothing it started is left running")
    finally:
        release.touch()
        for proc in procs:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)  # the group: a suite and whatever it started
            proc.wait(timeout=30)
        for path in (*trees, tmp):
            shutil.rmtree(path, ignore_errors=True)


SCENARIOS = {
    "turn": ("test_one_large_sweep_at_a_time_and_a_dead_holder_leaves_the_turn", ("holder-running", "waiter-waiting")),
    "line": ("test_the_turn_goes_to_the_sweep_that_has_waited_longest", ("waiter-starting",)),
}


def _end_with_parent(owner: int) -> None:
    """From a thread of its own: this process ends, wherever it is, as soon as its parent is no longer `owner`."""
    def watch() -> None:
        while os.getppid() == owner:
            time.sleep(0.02)
        os._exit(3)

    threading.Thread(target=watch, daemon=True).start()


#: Starts a scenario whose parent is this process, and returns at once: the scenario is then one whose parent is gone.
LAUNCHER = ("import os, subprocess, sys\n"
            "log = open(os.path.join(sys.argv[3], 'scenario.txt'), 'w')\n"
            "subprocess.Popen([sys.executable, '-B', sys.argv[1], '--scenario', sys.argv[2], sys.argv[3], str(os.getpid())],\n"
            "                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)\n")


def _stopped_run(scenario: str, point: str, mode: str, tmp: Path | None = None) -> None:
    """The scenario runs as a process of its own, whose parent is this harness. It is stopped at `point`: killed with
    SIGKILL (`kill`), made to fail a check (`fail`), or started by a parent that is gone already (`orphan`). Then nothing
    of it may be left running."""
    own = tmp is None
    tmp = Path(tempfile.mkdtemp(prefix="sweep-stop.")) if tmp is None else tmp
    mark, notes = tmp / "mark", tmp / "notes"
    env = {**os.environ, "SWITCHYARD_TURN_STOP": f"{point}:{mode}", "SWITCHYARD_TURN_MARK": str(mark)}
    what = f"{scenario}, stopped at {point} by {mode}"

    def marks() -> list[str]:
        return [str(tmp), *(notes.read_text(encoding="utf-8").split() if notes.exists() else [])]

    proc: subprocess.Popen | None = None
    try:
        if mode == "orphan":
            subprocess.run([sys.executable, "-B", "-c", LAUNCHER, str(HERE / "sweep_turn_test.py"), scenario, str(tmp)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=env, timeout=60, check=True)
            time.sleep(3)  # long enough for a scenario that is not stopped to reach its point
            _settled(marks, lambda: [], f"{what}: its parent was gone before it reached its point")
            return
        with (tmp / "scenario.txt").open("w") as out:
            proc = subprocess.Popen([sys.executable, "-B", str(HERE / "sweep_turn_test.py"), "--scenario", scenario,
                                     str(tmp), str(os.getpid())],
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=env, start_new_session=True,
                                    preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM))  # SYRD-1252
        deadline = time.monotonic() + 60
        while not mark.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        check(mark.exists(), f"{what}: the scenario reached its point: {(tmp / 'scenario.txt').read_text()}")
        if mode == "kill":
            check(proc.poll() is None, f"{what}: still running when it is killed")
            proc.kill()  # SIGKILL: nothing of the scenario gets to clean up after itself
        proc.wait(timeout=60)
        check(proc.returncode == (1 if mode == "fail" else -signal.SIGKILL),
              f"{what}: it ends as stopped: rc={proc.returncode}\n{(tmp / 'scenario.txt').read_text()}")
        _settled(marks, lambda: [proc.pid], what)
    finally:
        if proc is not None:
            proc.wait(timeout=60)
        _kill_strays(marks, lambda: [proc.pid] if proc is not None else [])
        for line in (notes.read_text(encoding="utf-8").split() if notes.exists() else []):
            shutil.rmtree(line, ignore_errors=True)
        if own:
            shutil.rmtree(tmp, ignore_errors=True)


def test_a_stopped_or_failed_run_leaves_nothing_running() -> None:
    """Each scenario runs as a process of its own and is stopped at each point it reaches: killed with SIGKILL, made to
    fail a check, or started from a parent that is already gone. The points are chosen, not left to timing; the one in
    `line` is while a waiter is still starting."""
    for scenario, (_function, points) in SCENARIOS.items():
        for point in points:
            for mode in ("kill", "fail", "orphan"):
                _stopped_run(scenario, point, mode)


def test_a_killed_harness_leaves_nothing_running() -> None:
    """The harness itself is killed with SIGKILL while its scenario sits at a point: the scenario ends by itself, and so
    do the sweeps and waiters it started."""
    for scenario, (_function, points) in SCENARIOS.items():
        for point in points:
            tmp = Path(tempfile.mkdtemp(prefix="sweep-stop."))
            mark, notes = tmp / "mark", tmp / "notes"
            env = {**os.environ, "SWITCHYARD_TURN_STOP": f"{point}:kill", "SWITCHYARD_TURN_MARK": str(mark)}
            what = f"{scenario}, its harness killed at {point}"

            def marks() -> list[str]:
                return [str(tmp), *(notes.read_text(encoding="utf-8").split() if notes.exists() else [])]

            harness: subprocess.Popen | None = None
            try:
                harness = subprocess.Popen([sys.executable, "-B", str(HERE / "sweep_turn_test.py"), "--harness",
                                            scenario, point, str(tmp)],
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           env=env, start_new_session=True)
                deadline = time.monotonic() + 60
                while not mark.exists() and harness.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                check(mark.exists(), f"{what}: the scenario reached its point")
                harness.kill()  # the harness alone is killed; its scenario is not in its group to be killed with it
                harness.wait(timeout=30)
                _settled(marks, lambda: [], what)
            finally:
                _kill_strays(marks, lambda: [])
                for line in (notes.read_text(encoding="utf-8").split() if notes.exists() else []):
                    shutil.rmtree(line, ignore_errors=True)
                shutil.rmtree(tmp, ignore_errors=True)


WAITER = """
import os, sys, threading, time, types
from pathlib import Path
owner = int(sys.argv[6])  # the test that started this waiter: its parent
def watch():
    # Ends the waiter, from a thread of its own, as soon as its parent is not the test: whether the turn is being waited
    # for or held, and whether the test was killed before this line ran (then the parent is already another process).
    while os.getppid() == owner:
        time.sleep(0.02)
    os._exit(3)
threading.Thread(target=watch, daemon=True).start()
sys.path[:0] = [sys.argv[1], str(Path(sys.argv[1]).parent)]  # tests/, and the tree for `scripts`: from any directory
import sweep_queue
sweep_queue.execution_lease.SessionLease = lambda: types.SimpleNamespace(
    declared=None, standing=lambda: True, withdraw=lambda: None)
name, held, release = sys.argv[2:5]
with sweep_queue.host_turn(200, name, argv=[], poll=float(sys.argv[5])):
    with open(held, "a") as out:
        out.write(name + " ")
    while not os.path.exists(release):
        time.sleep(0.01)
"""


def _until(condition, what: Callable[[], str]) -> None:
    deadline = time.monotonic() + 30
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    check(condition(), what())  # said after the wait, so that a failure shows what had been printed by then


class _Line:
    """A turn file that is held, and waiters that come to it one after another."""

    def __init__(self) -> None:
        self.tmp = _note(Path(tempfile.mkdtemp(prefix="sweep-line.")))
        self.held, self.release = self.tmp / "held", self.tmp / "release"
        self.env = {**os.environ, "SWITCHYARD_SWEEP_TURN_FILE": str(self.tmp / "turn")}
        self.procs: list[subprocess.Popen] = []
        self.holder = sweep_queue._open_turn(self.tmp / "turn")

    def hold(self) -> None:
        """Take the turn as a tree from before the line does: the `flock` and nothing else."""
        fcntl.flock(self.holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def old_version_gets_the_turn(self) -> bool:
        try:
            self.hold()
        except BlockingIOError:
            return False
        fcntl.flock(self.holder, fcntl.LOCK_UN)
        return True

    def waiter(self, name: str, poll: float, *, held: bool = True) -> subprocess.Popen:
        """Start a waiter and see it in line; with the turn not `held`, running is as good an answer."""
        log = self.tmp / f"{name}.txt"
        with log.open("w") as out:
            proc = subprocess.Popen([sys.executable, "-B", "-c", WAITER, str(HERE), name, str(self.held),
                                     str(self.release), str(poll), str(os.getpid())],
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=self.env)
        self.procs.append(proc)
        _stop_point("waiter-starting", self.procs)
        _until(lambda: "waiting for its turn" in log.read_text() or (not held and name in self.order()),
               lambda: f"{name} says it waits: {log.read_text()}")
        return proc

    def said(self, name: str) -> str:
        return (self.tmp / f"{name}.txt").read_text()

    def order(self) -> list[str]:
        return self.held.read_text().split() if self.held.exists() else []

    def close(self) -> None:
        self.release.touch()
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        os.close(self.holder)
        shutil.rmtree(self.tmp, ignore_errors=True)


def test_the_turn_goes_to_the_sweep_that_has_waited_longest() -> None:
    for attempt in range(3):
        line = _Line()
        try:
            line.hold()
            # The later a waiter came, the more often it looks: whoever looks first must not be who gets the turn.
            procs = [line.waiter(name, poll) for name, poll in (("a", 0.4), ("b", 0.1), ("c", 0.02))]
            for name, place in (("a", "1st"), ("b", "2nd"), ("c", "3rd")):
                check(f"waiting for its turn, {place}; running now:" in line.said(name),
                      f"{name} is told its place: {line.said(name)}")
            line.release.touch()
            fcntl.flock(line.holder, fcntl.LOCK_UN)
            check([p.wait(timeout=30) for p in procs] == [0, 0, 0] and line.order() == ["a", "b", "c"],
                  f"attempt {attempt}: they get the turn in the order they came: {line.order()}")
        finally:
            line.close()


def test_a_newcomer_to_a_freed_turn_does_not_go_first() -> None:
    line = _Line()
    try:
        line.hold()
        # The first looks again only after seconds: the newcomer comes while the turn is free and not yet taken.
        first = line.waiter("first", 5.0)
        fcntl.flock(line.holder, fcntl.LOCK_UN)
        newcomer = line.waiter("newcomer", 0.02, held=False)
        line.release.touch()
        check([first.wait(timeout=30), newcomer.wait(timeout=30)] == [0, 0] and line.order() == ["first", "newcomer"],
              f"the one already waiting gets the freed turn, not the newcomer: {line.order()}")
    finally:
        line.close()


def test_a_killed_waiter_does_not_hold_up_the_next() -> None:
    line = _Line()
    try:
        line.hold()
        first, second = line.waiter("first", 0.05), line.waiter("second", 0.05)
        first.kill()
        first.wait(timeout=30)
        _until(lambda: "waiting for its turn, 1st" in line.said("second"),
               lambda: f"the second moves up: {line.said('second')}")
        line.release.touch()
        fcntl.flock(line.holder, fcntl.LOCK_UN)
        check(second.wait(timeout=30) == 0 and line.order() == ["second"],
              f"the second gets the turn past a killed first: {line.order()}")
    finally:
        line.close()


def test_a_version_without_the_line_never_runs_beside_one_with_it() -> None:
    line = _Line()
    try:
        line.hold()
        new = line.waiter("new", 0.02)
        time.sleep(0.3)
        check(line.order() == [] and new.poll() is None, f"the new one waits while an old one runs: {line.order()}")
        fcntl.flock(line.holder, fcntl.LOCK_UN)
        _until(lambda: line.order() == ["new"], lambda: f"the new one gets the turn: {line.said('new')}")
        check(not line.old_version_gets_the_turn(), "an old one does not get the turn while a new one runs")
        line.release.touch()
        check(new.wait(timeout=30) == 0 and line.old_version_gets_the_turn(), "and gets it once the new one has ended")
    finally:
        line.close()


def _wait_for_a_held_turn(*, stands_already: bool) -> list[str]:
    """A wait of five polls, on a clock that passes the renewal time at each: what was asked of the lease."""
    tmp = Path(tempfile.mkdtemp(prefix="sweep-wait-lease."))
    calls: list[str] = []
    now = [1000.0]

    class FakeLease:
        declared = None

        def standing(self) -> bool:
            return stands_already

        def declare(self, budget: float, **kwargs) -> None:
            self.declared = True
            calls.append(f"declare {budget:.0f} {kwargs['label']}")

        def withdraw(self) -> None:
            if self.declared:
                calls.append("withdraw")
            self.declared = None

    try:
        other = sweep_queue._open_turn(tmp / "turn")
        fcntl.flock(other, fcntl.LOCK_EX)
        polls: list[float] = []

        def sleep(seconds: float) -> None:
            polls.append(seconds)
            now[0] += sweep.TURN_LEASE_SECONDS / 3 + 1
            if len(polls) == 3:
                fcntl.flock(other, fcntl.LOCK_UN)

        clock = types.SimpleNamespace(monotonic=lambda: now[0], sleep=sleep, strftime=time.strftime,
                                      clock_gettime_ns=time.clock_gettime_ns, CLOCK_BOOTTIME=time.CLOCK_BOOTTIME)
        with mock.patch.dict(os.environ, {"SWITCHYARD_SWEEP_TURN_FILE": str(tmp / "turn")}), \
                mock.patch.object(sweep_queue.execution_lease, "SessionLease", FakeLease), \
                mock.patch.object(sweep_queue, "time", clock), contextlib.redirect_stdout(io.StringIO()):
            with sweep.host_turn(200, tmp, argv=["--all"]):
                calls.append("held")
        os.close(other)
        return calls
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_a_waiting_sweep_keeps_a_declaration_standing_and_withdraws_it() -> None:
    calls = _wait_for_a_held_turn(stands_already=False)
    declared = f"declare {sweep.TURN_LEASE_SECONDS:.0f} sweep waiting for its turn"
    check(calls == [declared] * 3 + ["withdraw", "held"],
          f"the wait is declared, renewed as it goes on, and withdrawn before the run starts: {calls}")
    calls = _wait_for_a_held_turn(stands_already=True)
    check(calls == ["held"], f"a declaration that already stands is left alone: {calls}")


def test_the_one_large_sweep_takes_three_quarters_of_the_cores() -> None:
    check(sweep.choose_turn_jobs(cpus=32) == 24 and sweep.choose_turn_jobs(cpus=1) == 1,
          f"turn jobs: {sweep.choose_turn_jobs(cpus=32)}")
    tmp = Path(tempfile.mkdtemp(prefix="sweep-turn-jobs."))
    repo = _tree({"ok_test": "pass\n"})
    try:
        with mock.patch.dict(os.environ, {"SWITCHYARD_SWEEP_TURN_FILE": str(tmp / "turn"),
                                          "SWITCHYARD_SWEEP_TURN_SUITES": "1"}), \
                mock.patch.object(sweep, "choose_turn_jobs", return_value=7), \
                mock.patch.object(sweep, "declare", return_value=None):
            code, text = _run_main("--root", str(repo), "--out", str(tmp / "out"), "--no-sandbox", "ok_test")
        check(code == 0 and "sweep: chose 7 jobs" in text, f"a large run takes the turn's job count: rc={code}\n{text}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_comparison_runs_beside_the_first_pass_and_a_clear_result_runs_twice() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-beside."))
    runs = tmp / "runs"
    base_ran = tmp / "base-ran"
    red = (f"import sys\n"
           f"open({str(runs)!r}, 'a').write('x')\n"
           f"if 'sweep-against' in __file__: open({str(base_ran)!r}, 'w').close()\n"
           f"print('same boom'); sys.exit(1)\n")
    # Ends only once the base run of the red suite has happened, which is while this one is still in the first pass.
    slow = (f"import os, sys, time\n"
            f"for _ in range(400):\n"
            f"    if os.path.exists({str(base_ran)!r}): sys.exit(0)\n"
            f"    time.sleep(0.05)\n"
            f"sys.exit('the base run never came')\n")
    repo, base_sha = _repo({"red_test": red, "slow_test": slow})
    try:
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache")}):
            code, text = _run_main("--root", str(repo), "--out", str(tmp / "out"), "--jobs", "2", "--no-sandbox",
                                   "--against", base_sha, "red_test", "slow_test")
        check(code == 0 and "sweep:   also red there (1): red_test" in text and "slow_test PASS" in text,
              f"the base run goes on beside the first pass: rc={code}\n{text}")
        check(runs.read_text() == "xxx", f"one failing base run is not yet a result: it runs once more: {runs.read_text()}")
        runs.write_text("")
        (repo / "program.py").write_text("# the base moves\n")
        moved = _commit_all(repo, "moved")
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache")}):
            code, text = _run_main("--root", str(repo), "--out", str(tmp / "again"), "--jobs", "2", "--no-sandbox",
                                   "--against", moved, "red_test", "slow_test")
        check(code == 0 and "also red there (1): red_test" in text and runs.read_text() == "xx",
              f"a failure saved from an earlier base settles the next with one run: rc={code} {runs.read_text()}\n{text}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_a_base_result_outlives_only_changes_it_was_watched_not_to_read() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-across."))
    red = ("import sys\nfrom pathlib import Path\nimport helper\n"
           "Path(__file__).resolve().parents[1].joinpath('docs', 'read.md').read_text()\n"
           "print('same boom'); sys.exit(1)\n")
    repo = _tree({"red_test": red, "other_test": "pass\n"})
    for name, body in (("tests/helper.py", "X = 1\n"), ("docs/read.md", "one\n"), ("docs/unread.md", "one\n"),
                       ("program.py", "one\n")):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(body)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    first = _commit_all(repo, "base")

    def against(base: str, name: str) -> str:
        code, text = _run_main("--root", str(repo), "--out", str(tmp / name), "--jobs", "1", "--against", base,
                               "red_test")
        check(code == 0 and "also red there (1): red_test" in text, f"{name}: rc={code}\n{text}")
        return text

    def next_base(name: str, path: str, body: str) -> str:
        (repo / path).write_text(body)
        return _commit_all(repo, name)

    try:
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache")}):
            against(first, "confirm-1")
            against(first, "confirm-2")
            tree = _git(repo, "rev-parse", f"{first}^{{tree}}")
            entry = next((tmp / "cache" / "switchyard" / "sweep-base-cache" / tree).glob("red_test-*.json"))
            reads = json.loads(entry.read_text())["reads"]
            check(reads is not None and {"tests/red_test.py", "tests/helper.py", "docs/read.md"} <= set(reads["files"])
                  and "docs/unread.md" not in reads["files"] and "tests/other_test.py" not in reads["files"],
                  f"what the sandboxed base run opened is recorded: {reads}")
            # An unread document, an unread test changed, a new test nothing names: the saved result still holds.
            base = next_base("unread-doc", "docs/unread.md", "two\n")
            check("reused 1 base result (1 measured on an earlier commit" in against(base, "unread-doc"), "unread doc")
            base = next_base("unread-test", "tests/other_test.py", "pass  # changed\n")
            check("reused 1 base result (1 measured" in against(base, "unread-test"), "unread test")
            # Anything it read, or anything outside tests/ and docs/, is run again.
            for name, path, body in (("read-doc", "docs/read.md", "two\n"), ("read-helper", "tests/helper.py", "X = 2\n"),
                                     ("program", "program.py", "two\n")):
                base = next_base(name, path, body)
                against(base, f"{name}-confirm")
                base = next_base(f"{name}-again", path, body + "# more\n")
                text = against(base, name)
                check("reused 0 base results" in text, f"a change of {path} is not reused across commits: {text}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_an_added_file_and_a_history_read_are_not_reused_in_doubt() -> None:
    repo = _tree({"keep_test": "pass\n"})
    try:
        _git(repo, "init", "-q")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "tests" / "plain.py").write_text("import helper\n")
        (repo / "tests" / "lister.py").write_text("from pathlib import Path\nlist(Path('tests').glob('*'))\n")
        (repo / "tests" / "historian.py").write_text("run(['git', 'show', 'HEAD:tests/keep_test.py'])\n")
        (repo / "tests" / "namer.py").write_text("WANTED = 'added_later'\n")
        old = _commit_all(repo, "base")
        (repo / "tests" / "added_later_test.py").write_text("pass\n")
        _commit_all(repo, "add")
        trees = [_git(repo, "rev-parse", f"{c}^{{tree}}") for c in (old, "HEAD")]

        def holds(sources: list[str], *, listed: tuple[str, ...] = ("tests",), git: bool = False) -> bool:
            return sweep_reads.unread_change(repo, trees[0], trees[1], {"files": sources, "listed": list(listed), "git": git})

        check(holds(["tests/plain.py"]), "an import lists tests/, which alone is no doubt")
        check(not holds(["tests/lister.py"]), "a run that lists to find files would have found the new one")
        check(holds(["tests/lister.py"], listed=()), "unless it listed no folder that holds it")
        check(holds(["tests/historian.py"]) and not holds(["tests/historian.py"], git=True),
              "reading git's copy of the files is a doubt once .git was opened")
        (repo / "tests" / "added_later.py").write_text("pass\n")
        _commit_all(repo, "add-named")
        trees[1] = _git(repo, "rev-parse", "HEAD^{tree}")
        check(not holds(["tests/namer.py"]), "a run that names the new file looks for it")
        check(not sweep_reads.unread_change(repo, trees[0], trees[1], None), "nothing recorded: in doubt")
        check(not sweep_reads.unread_change(repo, "0" * 40, trees[1], {"files": [], "listed": []}), "a tree git lost: in doubt")
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_a_program_outside_tests_that_lists_or_reads_git_rules_reuse_out() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-programs."))
    programs = {
        "lister": ("import pathlib, sys\n"
                   "there = 'guide.md' in [p.name for p in pathlib.Path('docs').glob('*.md')]\n"
                   "print('ok' if there else 'boom: no guide')\nsys.exit(not there)\n"),
        "gitter": ("import subprocess, sys\n"
                   "text = subprocess.run(['git', 'show', 'HEAD:tests/data.txt'], capture_output=True, text=True).stdout\n"
                   "print('ok' if 'good' in text else 'boom: bad data')\nsys.exit('good' not in text)\n"),
    }
    repo = _tree({f"{name}_test": f"import subprocess, sys\nsys.exit(subprocess.run([sys.executable, "
                                  f"'scripts/{name}.py']).returncode)\n" for name in programs})
    try:
        (repo / "scripts").mkdir()
        for name, body in programs.items():
            (repo / "scripts" / f"{name}.py").write_text(body)
        (repo / "docs").mkdir()
        (repo / "docs" / "other.md").write_text("x\n")
        (repo / "tests" / "data.txt").write_text("bad\n")
        _git(repo, "init", "-q")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        red = _commit_all(repo, "base red")
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache")}):
            suites = ("lister_test", "gitter_test")
            code, text = _run_main("--root", str(repo), "--out", str(tmp / "red"), "--jobs", "1", "--against", red,
                                   *suites)
            check(code == 0 and "2 also red there" in text, f"both are red on the first base: rc={code}\n{text}")
            # The base is repaired under tests/ and docs/ alone; the candidate breaks both again.
            (repo / "docs" / "guide.md").write_text("hi\n")
            (repo / "tests" / "data.txt").write_text("good\n")
            green = _commit_all(repo, "base repaired")
            _git(repo, "rm", "-q", "docs/guide.md")
            (repo / "tests" / "data.txt").write_text("bad\n")
            _commit_all(repo, "candidate breaks both")
            code, text = _run_main("--root", str(repo), "--out", str(tmp / "green"), "--jobs", "1", "--against", green,
                                   *suites)
            check(code == 1 and "broken here (2): gitter_test, lister_test" in text and "reused 0 base results" in text,
                  f"what a program under scripts/ listed or read from git is not reused: rc={code}\n{text}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_watch_counts_bytecode_as_its_source_and_an_overflow_as_doubt() -> None:
    repo = _tree({"mod": "X = 1\n"})
    try:
        py_compile.compile(str(repo / "tests" / "mod.py"), doraise=True)
        watch = sweep_reads.ReadWatch(repo)
        watch.start()
        subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, 'tests'); import mod"], cwd=repo,
                       check=True)
        reads = watch.reads()
        check(reads is not None and "tests/mod.py" in reads["files"],
              f"an import served from __pycache__ read the source it stands for: {reads}")
        watch = sweep_reads.ReadWatch(repo)
        watch.start()
        events = [struct.pack("iIII", -1, watch._OVERFLOW, 0, 0)]

        def read(fd: int, size: int) -> bytes:
            if events:
                return events.pop()
            raise BlockingIOError

        with mock.patch.object(sweep_reads.os, "read", read):
            reads = watch.reads()
        check(reads is None, f"events lost to an overflow leave what was read unknown: {reads}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_a_drift_report_is_no_part_of_a_suites_failure() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-drift."))
    report = ("test boundary: LIVE DRIFT while running tests/x_test.py\n  /run/user/1/leases/1.json: deleted\n"
              "  namespace command: unshare --user bash -c 'umask 077\nrm -rf /tmp/t'\n"
              "  namespace command: unshare --user sh -c 'true\nexit 0'\n")
    try:
        def result(output: str) -> sweep.Result:
            (tmp / "x.log").write_text(output + report)
            return sweep.Result(sweep.Plan("tests/x_test.py", "host", ""), "FAIL", 1.0, tmp / "x.log")

        for ok in ("x_test: ok", "x_test: 20 tests ok", "x_test: 1 check ok"):
            check(sweep._is_drift_only(result(ok + "\n")) and sweep._failure_line(result(ok + "\n")) == ok,
                  f"{ok!r} under a report of many-line commands is drift only: {sweep._failure_line(result(ok))!r}")
        broken = result("AssertionError: a real break\n")
        check(not sweep._is_drift_only(broken) and sweep._failure_line(broken) == "AssertionError: a real break",
              f"a failing suite's own line is the one compared: {sweep._failure_line(broken)!r}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    tmp_cache = Path(tempfile.mkdtemp(prefix="sweep-turn-cache."))
    try:
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp_cache),
                                          "SWITCHYARD_SWEEP_TURN_FILE": str(tmp_cache / "turn")}):
            for name, value in list(globals().items()):
                if name.startswith("test_") and callable(value):
                    value()
    finally:
        shutil.rmtree(tmp_cache, ignore_errors=True)
    print(f"sweep_turn_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--scenario":
        # Run by the harness, as a process of its own: it ends with its parent, and its folder records what it made.
        _end_with_parent(int(sys.argv[4]))
        NOTES = Path(sys.argv[3]) / "notes"
        os.environ["XDG_CACHE_HOME"] = str(Path(sys.argv[3]) / "cache")
        globals()[SCENARIOS[sys.argv[2]][0]]()
        raise SystemExit(0)
    if len(sys.argv) == 5 and sys.argv[1] == "--harness":
        # Run by the harness that kills it: the harness of one scenario, which is killed while its scenario is at a point.
        _stopped_run(sys.argv[2], sys.argv[3], "kill", Path(sys.argv[4]))
        raise SystemExit(0)
    raise SystemExit(main())
