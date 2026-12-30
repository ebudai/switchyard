#!/usr/bin/env python3
"""SYRD-1230: `tests/sweep_batch.py`, this repository's test command for a batch, on small repositories of its own.

Real sweeps, a real pane of a tmux server of its own, a real user namespace with a second account; and that the VM kit
says by its exit status when nothing was learned of the commit.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(ROOT), str(HERE), str(HERE / "vm_kit")]
sys.dont_write_bytecode = True

import fixture_processes  # noqa: E402
import sweep_batch  # noqa: E402
import sweep_failures  # noqa: E402
import vm_kit  # noqa: E402
from scripts import test_batch_runner as runner  # noqa: E402

CHECKS = 0
#: Two suites the sweep declares: one needs a role pane above it, the other root.
PANE_SUITE, ROOT_SUITE = "ticket_board_deploy_smoke_boundary_test", "repository_hooks_foreign_owner_test"
DRIFT = "print('drift_test: 3 checks ok')\nprint('test boundary: LIVE DRIFT: 1 file')\nprint('  /x: changed')\nraise SystemExit(1)\n"
ABOVE = """
import os
pid, above = os.getpid(), ''
while pid > 1:
    above += open(f'/proc/{pid}/cmdline').read()
    pid = int(open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()[1])
assert '/tmp/sweep-pane.' in above and 'TMUX' not in os.environ, above
"""
AS_ROOT = "import os\nassert os.geteuid() == 0\nassert os.environ['SWITCHYARD_TEST_BOUNDARY_WRAPPED']\nopen('x', 'w').close()\nos.chown('x', 1, 1)\nassert os.stat('x').st_uid == 1\n"


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


def commit(repo: Path, **suites: str) -> str:
    (repo / "tests").mkdir(exist_ok=True)
    if not (repo / ".git").exists():
        git(repo, "init", "-q")
    for name, text in suites.items():
        (repo / "tests" / f"{name}.py").write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    return git(repo, "rev-parse", "HEAD")


def batch(repo: Path, out: Path, *suite: str, base: str = "") -> tuple[int, dict | None, str]:
    """sweep_batch as the runner starts it: its exit status, what the runner reads in its report, and what it said."""
    out.mkdir()
    done = subprocess.run([sys.executable, "-B", str(HERE / "sweep_batch.py"), *suite], cwd=repo, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True,
                          env={**{key: value for key, value in os.environ.items() if not runner.NOT_FOR_TESTS.match(key)}, "BATCH_BASE": base, "BATCH_LOGS": str(out), "BATCH_REPORT": str(out / "report.json")})
    said = done.stdout + done.stderr
    if not (out / "report.json").exists():
        return done.returncode, None, said
    read = runner.read_report(out / "report.json")
    check(not isinstance(read, str), ("the runner can read it", read))
    return done.returncode, {"passed": read[1], "suites": read[0], "note": read[2]}, said


def results(report: dict) -> dict[str, str]:
    return {suite: entry["result"] for suite, entry in report["suites"].items()}


def test_a_whole_run(root: Path) -> None:
    repo = root / "repo"
    repo.mkdir()
    base = commit(repo, green_test="", broken_test="", red_test="raise SystemExit('as before')", drift_test=DRIFT)
    culprit = commit(repo, broken_test="raise SystemExit('broken')")
    commit(repo)
    status, report, said = batch(repo, root / "since", base=base)
    check(status == 1 and results(report) == {"broken_test": "failed", "red_test": "failed", "drift_test": "noise"},
          (status, report, said))
    check(report["passed"] == 1 and report["suites"]["broken_test"]["blamed"] and culprit.startswith(report["suites"]["broken_test"]["blamed"]),
          ("the commit that broke it", report))
    check(report["suites"]["red_test"]["blamed"] == "" and "also red there" in report["suites"]["red_test"]["why"], report)
    check(all(Path(entry["log"]).is_file() for entry in report["suites"].values()), "each with its log")
    status, report, said = batch(repo, root / "all")
    check(status == 1 and results(report) == {"broken_test": "failed", "red_test": "failed", "drift_test": "noise"}, (status, report, said))
    commit(repo, broken_test="", red_test="")
    status, report, said = batch(repo, root / "clean")
    check(status == 0 and results(report) == {"drift_test": "noise"} and report["passed"] == 3, ("noise alone is no failure", status, report, said))
    check(report["note"] == "", report)
    # A suite the sweep never takes is named, and the runner puts that into the batch's note.
    commit(repo, vm_kit_test="raise SystemExit('never run here')")
    status, report, said = batch(repo, root / "excluded")
    check(status == 0 and report["passed"] == 3 and report["note"].endswith("run by hand: vm_kit_test"), (status, report, said))


def test_each_verdict_of_the_sweep(root: Path) -> None:
    """What `sweep.py` calls each result, in the runner's words."""
    from types import SimpleNamespace

    def result(stem: str, status: str) -> SimpleNamespace:
        log = root / f"{stem}.log"
        log.write_text(DRIFT.split("'")[1] + "\ntest boundary: LIVE DRIFT: 1 file\n" if stem == "drift_test" else f"{stem} said this\n")
        return SimpleNamespace(plan=SimpleNamespace(suite=f"tests/{stem}.py"), status=status, log=log)

    red = [result(stem, "FAIL") for stem in ("broken", "new", "before", "chance", "drift_test", "camera")]
    every = [result("green", "PASS"), result("loaded", "PASS-ON-RETRY"), result("slow", "TIMEOUT"), *red]
    verdicts = {"broken here": ["broken", "slow"], "new here": ["new"], "also red there": ["before"], "passed on rerun": ["chance"]}
    path = root / "verdicts.json"
    sweep_failures.write_report(path, every, SimpleNamespace(verdicts=verdicts, drift_only=["drift_test"]), {"a camera": ["camera"]},
                                {"tests/broken.py": "0123abc the subject", "tests/new.py": "one of 3 commits"})
    raw = json.loads(path.read_text())
    suites, passed, _note = runner.read_report(path)
    check({suite: entry["result"] for suite, entry in suites.items()} == {
        "loaded": "noise", "slow": "failed", "broken": "failed", "new": "failed", "before": "failed", "chance": "by_chance", "drift_test": "noise"}, suites)
    check(passed == 1 and raw["could_not_run"] == {"a camera": ["camera"]}, raw)
    check(suites["broken"]["blamed"] == "0123abc" and suites["new"]["blamed"] == "", "a commit, or none")
    check(suites["broken"]["why"] == "broken here: broken said this" and suites["slow"]["why"] == "broken here: TIMEOUT", suites)
    sweep_failures.write_report(path, every, None, {}, {})
    suites, _passed, _note = runner.read_report(path)
    check({suite for suite, entry in suites.items() if entry["result"] == "noise"} == {"loaded", "drift_test"} and len(suites) == 8, suites)


def test_one_suite(root: Path) -> None:
    repo = root / "one"
    repo.mkdir()
    commit(repo, green_test="", red_test="raise SystemExit('red')", drift_test=DRIFT)
    for suite, status, found in (("green_test", 0, {}), ("red_test", 1, {"red_test": "failed"}), ("drift_test", 0, {"drift_test": "noise"})):
        got, report, said = batch(repo, root / suite, suite, base="f" * 40)
        check((got, results(report)) == (status, found), (suite, got, report, said))
    got, report, said = batch(repo, root / "none", "new_test")
    check(got == runner.NO_SUCH_SUITE and report is None and "there is no tests/new_test.py here" in said, ("a suite the commit lacks", got, said))
    check(batch(repo, root / "usage", "--all")[0] == 2, "no options")


def test_what_a_job_leaves_out(root: Path) -> None:
    repo = root / "left"
    repo.mkdir()
    commit(repo, **{PANE_SUITE: ABOVE, ROOT_SUITE: AS_ROOT})
    left = {"passed": 7, "suites": [{"suite": "x", "result": "noise", "why": "", "log": "", "blamed": ""}],
            "could_not_run": {sweep_batch.PANE: [PANE_SUITE], sweep_batch.ROOT_NEED: [ROOT_SUITE], "a camera": ["photo_test"]}}
    out = root / "left-out"
    found = sweep_batch.what_is_left(repo, out, left, [])
    check(found["passed"] == 9 and {entry["suite"]: entry["result"] for entry in found["suites"]} == {"x": "noise", "photo_test": "not_run"},
          (found, [path.read_text() for path in out.rglob("*.log")]))
    check("needs a camera" in found["suites"][-1]["why"], found)
    commit(repo, **{PANE_SUITE: "raise SystemExit('red')", ROOT_SUITE: "raise SystemExit('red')"})
    found = sweep_batch.what_is_left(repo, root / "left-red", left, [])
    check({entry["suite"]: entry["result"] for entry in found["suites"]} == {"x": "noise", PANE_SUITE: "failed", ROOT_SUITE: "failed",
                                                                          "photo_test": "not_run"} and found["passed"] == 7, found)
    # SYRD-1313: the root path's log says when the suite started and how it ended, as a sweep's does.
    root_log = (root / "left-red" / "root" / f"{ROOT_SUITE}.log").read_text(encoding="utf-8").splitlines()
    check(f"# tests/{ROOT_SUITE}.py: started " in "\n".join(root_log)
          and re.fullmatch(rf"# tests/{ROOT_SUITE}\.py: ended \S+ after \d+s: exit 1", root_log[-1]) is not None,
          f"the root path's log has its start, and its last line says how the suite ended: {root_log}")
    commit(repo, **{ROOT_SUITE: DRIFT.replace("drift_test", ROOT_SUITE)})
    check(sweep_batch.as_namespace_root(repo, ROOT_SUITE, root / "left-drift").get("result") == "noise", "live files changed under it")
    # Where the namespace or tmux is missing they are named as not run, not passed over.
    with mock.patch.object(sweep_batch.sweep, "_probe_second_uid_userns", lambda: False), \
            mock.patch.object(sweep_batch.shutil, "which", lambda _name: None):
        found = sweep_batch.what_is_left(repo, root / "left-none", left, [])
    check([entry["result"] for entry in found["suites"]] == ["noise", "not_run", "not_run", "not_run"] and found["passed"] == 7, found)


def test_an_interrupted_pane_takes_its_server_with_it(root: Path) -> None:
    made, real = [], tempfile.mkdtemp

    def mkdtemp(*args, **kwargs):
        made.append(real(*args, **kwargs))
        return made[-1]

    def running() -> list[str]:
        found = []
        for entry in Path("/proc").iterdir():
            with contextlib.suppress(OSError):
                if entry.name.isdigit() and made[0].encode() in (entry / "cmdline").read_bytes():
                    found.append(entry.name)
        return found

    seen: list = []

    def interrupted(_seconds: float) -> None:
        seen.extend(running())
        raise KeyboardInterrupt

    with mock.patch.object(sweep_batch.tempfile, "mkdtemp", mkdtemp), mock.patch.object(sweep_batch.time, "sleep", interrupted), \
            contextlib.suppress(KeyboardInterrupt):
        sweep_batch.in_a_pane(["sleep", "600"], root, root)
    left = running()
    for _ in range(50):
        if not left:
            break
        time.sleep(0.1)
        left = running()
    check(seen and not left and not Path(made[0]).exists(), ("it ran, and nothing of it is left", seen, left))


def test_a_sweep_that_dies_came_to_no_result(root: Path) -> None:
    repo = root / "no-report"
    repo.mkdir()
    commit(repo, green_test="")
    got, report, said = batch(repo, root / "bad-base", base="f" * 40)
    check(got == runner.NO_RESULT and report is None and "ended without a report" in said, ("no pass, and no failure of the tests", got, said))
    check(batch(repo, root / "bad-suite", "sweep_test.py")[0] == runner.NO_SUCH_SUITE, "a name with its ending")
    # The sweep of what needs a pane: only those suites came to nothing, and the others keep their results.
    left = {"passed": 7, "suites": [], "could_not_run": {sweep_batch.PANE: ["a_test", "b_test"]}}
    with mock.patch.object(sweep_batch, "in_a_pane", mock.Mock(side_effect=subprocess.CalledProcessError(1, "tmux"))):
        try:
            found = sweep_batch.what_is_left(repo, root / "dead-pane", left, [])
        except sweep_batch.NoReport as exc:
            found = {"passed": 0, "suites": [], "raised": str(exc)}
    check(found["passed"] == 7 and [(entry["suite"], entry["result"]) for entry in found["suites"]]
          == [("a_test", "no_result"), ("b_test", "no_result")], found)


def test_a_vm_that_did_not_boot(root: Path) -> None:
    """Of a VM check: 75 when no VM came up, 125 without KVM, 1 when the check itself failed. The runner's words."""
    check((vm_kit.NotUp.status, vm_kit.NoKvm.status) == (runner.NO_RESULT, runner.CANNOT_RUN), "the same numbers")
    kit = HERE / "vm_kit/vm_kit.py"
    for raised, status in (("NotUp", 75), ("NoKvm", 125), ("KitError", 1)):
        said = subprocess.run([sys.executable, "-B", "-c", (
            "import runpy, sys, argparse\n"
            "def stop(self, *a, **k):\n"
            f"    raise sys.modules['__main__'].__dict__.get('x') or sys._getframe(1).f_globals['{raised}']('no vm here')\n"
            "argparse.ArgumentParser.parse_args = stop\n"
            f"sys.path.insert(0, {str(kit.parent)!r}); sys.argv = ['vm_kit.py']\n"
            f"runpy.run_path({str(kit)!r}, run_name='__main__')\n")], stdin=subprocess.DEVNULL, capture_output=True, text=True)
        check(said.returncode == status and "no vm here" in said.stderr, (raised, said.returncode, said.stderr[-600:]))
    # What boot raises: without KVM, and when the VM ends before it answers.
    with mock.patch.object(vm_kit.os, "access", lambda *_a: False):
        check(isinstance(_raised(lambda: vm_kit.boot(root, "a", image=None, cpus=1, mem=1, lifetime=9)), vm_kit.NoKvm), "no /dev/kvm")
    refused = vm_kit.urllib.error.URLError("no route")
    with mock.patch.object(vm_kit.os, "access", lambda *_a: True), mock.patch.object(vm_kit, "base_image", mock.Mock(side_effect=refused)):
        got = _raised(lambda: vm_kit.boot(root, "c", image=None, cpus=1, mem=1, lifetime=9))
    check(isinstance(got, vm_kit.NotUp) and "no route" in str(got), ("the image could not be fetched", repr(got)))
    ended = mock.Mock(pid=1, poll=lambda: 1)
    for wait in (5, 0):
        with mock.patch.object(vm_kit.os, "access", lambda *_a: True), mock.patch.object(vm_kit, "base_image", lambda *_a: root / "image"), \
                mock.patch.object(vm_kit, "tool", lambda *_a, **_k: None), mock.patch.object(vm_kit, "pin_host_key", lambda *_a: None), \
                mock.patch.object(vm_kit, "seed_iso", lambda *_a: None), mock.patch.object(vm_kit.subprocess, "Popen", lambda *_a, **_k: ended), \
                mock.patch.object(vm_kit, "down", lambda *_a: None), mock.patch.object(Path, "read_text", lambda *_a, **_k: "key"), \
                contextlib.redirect_stdout(io.StringIO()):
            got = _raised(lambda: vm_kit.boot(root, f"b{wait}", image=None, cpus=1, mem=1, lifetime=9, wait=wait))
        check(isinstance(got, vm_kit.NotUp), (wait, repr(got)))


def _raised(call) -> BaseException | None:
    try:
        call()
    except vm_kit.KitError as exc:  # a SystemExit
        return exc
    return None


def main() -> int:
    tests = {name: value for name, value in globals().items() if name.startswith("test_") and callable(value)}
    with tempfile.TemporaryDirectory(prefix="sweep-batch-test.") as tmp:
        with fixture_processes.owned(tmp):
            for name in sys.argv[1:] or tests:
                tests[name](Path(tmp))
                print(f"ok {name}", flush=True)
    print(f"sweep_batch_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
