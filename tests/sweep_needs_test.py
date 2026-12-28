#!/usr/bin/env python3
"""SYRD-1207: a suite that needs what only a pane gives is not run where that is missing, and is not counted red.

A batch sweep runs as a `systemd-run --user` unit: no role pane above it, and no cpu controller on its cgroup. Two
suites were red in every batch for that alone. The sweep now lists them under "could not run here" without running
them, and names the command that runs them from a pane.
"""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sweep  # noqa: E402
import sweep_requirements  # noqa: E402

CHECKS = 0
PANE = "a role pane above the run"
CPU = "a cpu controller on its cgroup"


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


REQS = (
    "HOST_ONLY = {}\nISOLATES_IN_MAIN = {}\nLOAD_SENSITIVE = ()\nEXPLICIT_ONLY = {}\n"
    f"REQUIRES = {{{PANE!r}: ('pane_test', 'both_test'), {CPU!r}: ('cpu_test', 'both_test'), 'root': ('root_test',)}}\n"
    "def host_reason(s): return ''\n"
    "def load_sensitive(s): return False\n"
    "def isolates_in_main(s): return False\n"
    "def explicit_only_reason(s): return ''\n"
    "def requirements(s):\n"
    "    stem = s.rsplit('/', 1)[-1].removesuffix('.py').removesuffix('.sh')\n"
    "    return tuple(req for req, suites in REQUIRES.items() if stem in suites)\n"
)
SUITES = ("pane_test", "cpu_test", "both_test", "root_test", "plain_test")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def make_repo(marks: Path, red: tuple[str, ...]) -> tuple[Path, str]:
    """A committed tree whose suites each leave a mark when they run; those in `red` then fail."""
    repo = Path(tempfile.mkdtemp(prefix="sweep-needs-git."))
    (repo / "tests").mkdir()
    (repo / "tests" / "sweep_requirements.py").write_text(REQS, encoding="utf-8")
    for name in SUITES:
        (repo / "tests" / f"{name}.py").write_text(
            f"open({str(marks / name)!r}, 'a').write('ran\\n')\n"
            f"raise SystemExit({'1' if name in red else '0'})\n", encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Sweep Test")
    git(repo, "config", "user.email", "sweep-test@example.invalid")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def run(repo: Path, work: Path, present: dict[str, bool], extra: list[str], suites=SUITES) -> tuple[int, str]:
    printed = io.StringIO()
    probes = {name: (lambda value=value: value) for name, value in present.items()}
    with mock.patch.dict(sweep.REQUIREMENT_PROBES, probes), contextlib.redirect_stdout(printed):
        code = sweep.main(["--root", str(repo), "--out", str(work / "logs"), "--jobs", "2", "--no-sandbox",
                           *extra, *suites])
    return code, printed.getvalue()


def commands(text: str) -> list[list[str]]:
    lead = "sweep:   python3 "
    return [shlex.split(line[len(lead):]) for line in text.splitlines() if line.startswith(lead)]


@contextlib.contextmanager
def scene(red: tuple[str, ...] = ()):
    work = Path(tempfile.mkdtemp(prefix="sweep-needs."))
    marks = work / "marks"
    marks.mkdir()
    repo, base = make_repo(marks, red)
    try:
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(work / "cache")}):
            yield repo, base, work, marks
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


def ran(marks: Path) -> list[str]:
    return sorted(p.name for p in marks.iterdir())


def test_a_suite_whose_need_is_missing_is_not_run_and_not_red() -> None:
    for against in (False, True):
        with scene(red=("pane_test", "cpu_test", "both_test")) as (repo, base, work, marks):
            extra = ["--against", base] if against else []
            code, text = run(repo, work, {PANE: False, CPU: False, "root": True}, extra)
            check(ran(marks) == ["plain_test", "root_test"],
                  f"only the suites with nothing missing run (against={against}): {ran(marks)}\n{text}")
            check(code == 0 and "sweep: 2 pass;" in text and " fail" not in text,
                  f"a suite not run is not counted red (against={against}): rc={code}\n{text}")
            check("sweep: could not run here (3):" in text
                  and f"sweep:   {PANE} (2): both_test, pane_test" in text
                  and f"sweep:   {CPU} (1): cpu_test" in text,
                  f"each is listed with its reason (against={against}): {text}")
            check(all(f"{name} NOT RUN could not run here: " in text for name in ("pane_test", "cpu_test", "both_test")),
                  f"and said as the sweep goes, not skipped silently: {text}")
            if against:
                check(f"(0 red): 0 broken here, 0 new here, 0 also red there, 0 passed on rerun, "
                      f"3 could not run here" in text, f"the comparison counts none of them red: {text}")

            named = commands(text)
            check(len(named) == 1, f"one command is named for a pane (against={against}): {text}")
            words = named[0]
            wanted = [str(HERE / "sweep.py"), "--root", str(repo.resolve()),
                      *(["--against", base] if against else []), "both_test", "cpu_test", "pane_test"]
            check(words == wanted, f"it runs exactly those suites, on this tree and base: {words} != {wanted}")


def test_the_named_command_runs_them_where_the_needs_are_met() -> None:
    with scene(red=("cpu_test",)) as (repo, base, work, marks):
        _code, text = run(repo, work, {PANE: False, CPU: False, "root": True}, [])
        words = commands(text)[0]
        check(words[0] == str(HERE / "sweep.py"), f"the command names this tool by its full path: {words}")
        printed = io.StringIO()
        with mock.patch.dict(sweep.REQUIREMENT_PROBES, {PANE: lambda: True, CPU: lambda: True}), \
                contextlib.redirect_stdout(printed):
            code = sweep.main([*words[1:], "--out", str(work / "pane-logs"), "--jobs", "1", "--no-sandbox"])
        after = printed.getvalue()
        check(ran(marks) == sorted(SUITES) and "could not run here" not in after and not commands(after),
              f"from a pane every one of them runs, and nothing is left to name: {ran(marks)}\n{after}")
        check(code == 1 and "cpu_test FAIL" in after,
              f"and a real failure there is still red: rc={code}\n{after}")


def test_present_needs_run_as_before() -> None:
    with scene() as (repo, base, work, marks):
        code, text = run(repo, work, {PANE: True, CPU: True, "root": True}, [])
        check(code == 0 and ran(marks) == sorted(SUITES) and "could not run here" not in text
              and "NOT RUN" not in text and not commands(text),
              f"with the needs met every suite runs and nothing extra is said: rc={code}\n{text}")


def test_only_the_missing_need_is_named_and_root_is_still_tried() -> None:
    with scene(red=("root_test",)) as (repo, base, work, marks):
        code, text = run(repo, work, {PANE: True, CPU: False, "root": False}, [])
        check(ran(marks) == ["pane_test", "plain_test", "root_test"],
              f"a missing need keeps back only its own suites; root's is still tried (SYRD-1064): {ran(marks)}\n{text}")
        check(code == 0 and f"sweep:   {CPU} (2): both_test, cpu_test" in text and "sweep:   root (1): root_test" in text
              and PANE not in text, f"each under the need it lacks: rc={code}\n{text}")
        check(commands(text) == [[str(HERE / "sweep.py"), "--root", str(repo.resolve()), "both_test", "cpu_test"]],
              f"the command is for the pane's needs only, never root's suite: {text}")


def test_a_sweep_of_this_tree_names_no_root() -> None:
    words = shlex.split(sweep.sweep_needs.pane_command(sweep.ROOT, sweep.ROOT, None, ["b_test", "a_test"]))
    check(words == ["python3", str(HERE / "sweep.py"), "a_test", "b_test"], f"{words}")


def test_the_two_suites_declare_what_they_need() -> None:
    check(sweep_requirements.requirements("tests/ticket_board_deploy_smoke_boundary_test.py") == (PANE,),
          f"the deploy smoke boundary suite needs a pane above it: "
          f"{sweep_requirements.requirements('ticket_board_deploy_smoke_boundary_test')}")
    check(sweep_requirements.requirements("tests/project_vm_test.py") == (CPU,),
          f"project_vm_test needs a cpu controller: {sweep_requirements.requirements('project_vm_test')}")
    check(PANE in sweep.sweep_needs.PROBES and CPU in sweep.sweep_needs.PROBES
          and all(sweep.REQUIREMENT_PROBES.get(name) is probe for name, probe in sweep.sweep_needs.PROBES.items()),
          "and both are probed by the sweep")


def proc_tree(root: Path, chain: list[tuple[int, str]]) -> Path:
    """A stand-in /proc: `chain` is (pid, comm), each the parent of the one before."""
    for index, (pid, comm) in enumerate(chain):
        parent = chain[index + 1][0] if index + 1 < len(chain) else 1
        (root / str(pid)).mkdir(parents=True)
        (root / str(pid) / "stat").write_text(f"{pid} ({comm}) " + " ".join(["S", str(parent), *["0"] * 17, "7"]) + "\n")
    return root


def test_the_pane_probe_reads_the_ancestry() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        probe = sweep.sweep_needs.role_pane
        paned = proc_tree(Path(tmp) / "paned", [(os.getpid(), "python3"), (50, "zsh"), (40, "tmux: server")])
        bare = proc_tree(Path(tmp) / "bare", [(os.getpid(), "python3"), (50, "systemd")])
        check(probe(proc_root=paned) is True, "a tmux server above the pane root is a pane above the run")
        check(probe(proc_root=bare) is False, "a user manager above it is not")


def test_the_cpu_probe_reads_its_own_cgroup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        probe = sweep.sweep_needs.cpu_controller
        work = Path(tmp)
        fs = work / "fs"
        for name, files in (("user/pane", ("cpu.max", "memory.max")), ("user/unit", ("memory.max",))):
            (fs / name).mkdir(parents=True)
            for each in files:
                (fs / name / each).write_text("max\n")
        for label, line, expected in (("with the controller", "1:net_cls:/\n0::/user/pane\n", True),
                                      ("without it", "0::/user/unit\n", False),
                                      ("on cgroup v1 alone", "1:cpu:/user/pane\n", False)):
            own = work / "cgroup"
            own.write_text(line)
            check(probe(own=own, fs=fs) is expected, f"a cgroup {label}: expected {expected}")
        # Empty cpu.max is not a usable controller (SYRD-1236).
        (fs / "user/empty").mkdir(parents=True)
        (fs / "user/empty/cpu.max").write_text("")
        own = work / "cgroup"
        own.write_text("0::/user/empty\n")
        check(probe(own=own, fs=fs) is False, "an empty cpu.max is no controller")
        # A systemd-run --user service unit only keeps cpu.max if the unit itself asked for the controller (SYRD-1236).
        svc = "user.slice/user-1006.slice/user@1006.service/app.slice/run-1.service"
        (fs / svc).mkdir(parents=True)
        (fs / svc / "cpu.max").write_text("max 100000\n")
        own.write_text(f"0::/{svc}\n")
        seen_units: list[str] = []
        check(probe(own=own, fs=fs, unit_holds_cpu=lambda u: seen_units.append(u) or False) is False,
              "a user service unit that did not ask for the CPU controller is refused even if cpu.max is present")
        check(seen_units == ["run-1.service"], f"unit name passed to unit_holds_cpu: {seen_units}")
        check(probe(own=own, fs=fs, unit_holds_cpu=lambda _u: True) is True,
              "a user service unit that asked for the CPU controller (e.g. CPUWeight=100) is accepted")
        # Parser for systemctl --user show output.
        holder = sweep.sweep_needs._unit_holds_cpu_controller
        for label, out, expected in (
            ("CPUWeight=100", "CPUWeight=100\nCPUQuotaPerSecUSec=infinity\n", True),
            ("unset weight", "CPUWeight=[not set]\nCPUQuotaPerSecUSec=infinity\n", False),
            ("CPUAccounting=yes", "CPUAccounting=yes\nCPUWeight=[not set]\n", True),
            ("finite CPUQuota", "CPUWeight=[not set]\nCPUQuotaPerSecUSec=500ms\n", True),
        ):
            fake = lambda argv, out=out, **_k: subprocess.CompletedProcess(argv, 0, out, "")
            check(holder("run-1.service", runner=fake) is expected, f"_unit_holds_cpu_controller ({label}): {expected}")
        check(probe(own=work / "absent", fs=fs) is False, "an unreadable cgroup file is no controller")


def main() -> int:
    for name, value in list(globals().items()):
        if name.startswith("test_") and callable(value):
            value()
    print(f"sweep_needs_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
