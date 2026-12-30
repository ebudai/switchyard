#!/usr/bin/env python3
"""This repository's test command for a batch (SYRD-1230): `batch_testing.run` and `rerun` in the workflow document.

    python3 tests/sweep_batch.py             every suite, compared with BATCH_BASE when there is one
    python3 tests/sweep_batch.py SUITE       one suite of the checkout it is started in

`scripts/test_batch_runner.py` starts it, with BATCH_BASE, BATCH_LOGS and BATCH_REPORT set, in a clean clone and as a
`systemd-run --user` job. It is `tests/sweep.py` as a role runs it, then what a sweep in such a job leaves out:

- **a role pane above the run**: those suites run in a pane of a tmux server of their own, on a socket of its own. No
  live server is touched, and it ends with them.
- **root**: those suites run as root of a user namespace, which is this account outside it. What they need of root is to
  give files to another account, and a namespace has other accounts to give them to.

A suite whose need is met by neither is reported as not run. One the sweep never takes by itself is named in the note. When
the sweep itself dies, which says nothing of the tests, this ends with 75: it came to no result. Both parts keep to the sweep's rules: a disposable HOME, and
nothing of the environment.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sweep  # noqa: E402
import sweep_failures  # noqa: E402
import sweep_scratch  # noqa: E402
from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

PANE, ROOT_NEED = "a role pane above the run", "root"
#: In the words of `scripts/test_batch_runner.py`: no result; and this commit does not have the suite.
NO_RESULT, NO_SUCH_SUITE = 75, 66


class NoReport(Exception):
    """A sweep that died before it could say what came of the suites."""


def run_sweep(root: Path, out: Path, *words: str, in_pane: bool = False) -> dict:
    """One sweep of `root`: its report. One that did not come to that raises NoReport."""
    out.mkdir(parents=True, exist_ok=True)
    report = out / "report.json"
    argv = [sys.executable, "-B", str(HERE / "sweep.py"), "--root", str(root), "--out", str(out / "logs"),
            "--report", str(report), *words]
    try:
        if not in_pane:
            subprocess.run(argv, cwd=root, stdin=subprocess.DEVNULL)
        else:
            in_a_pane(argv, root, out)
        return json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise NoReport(f"the sweep of {' '.join(words) or 'every suite'} ended without a report ({type(exc).__name__}); see {out}") from exc


def in_a_pane(argv: list[str], root: Path, out: Path) -> None:
    """Run `argv` in a pane of a tmux server made for it, which asks the live user manager for nothing."""
    isolate_tmux_bus()
    where = Path(tempfile.mkdtemp(prefix="sweep-pane.", dir="/tmp"))  # a socket's path must be short
    socket, log, done = str(where / "s"), out / "pane.log", where / "done"
    env = {key: value for key, value in os.environ.items() if not key.startswith("TMUX")}
    line = f"{shlex.join(argv)} > {shlex.quote(str(log))} 2>&1; : > {shlex.quote(str(done))}"
    tmux = ["tmux", "-S", socket, "-f", "/dev/null"]
    try:
        subprocess.run([*tmux, "new-session", "-d", "-s", "batch", "-x", "200", "-y", "50", "-c", str(root), "/bin/sh", "-c", line],
                       env=env, stdin=subprocess.DEVNULL, check=True)
        while not done.exists() and subprocess.run([*tmux, "has-session", "-t", "=batch"], env=env, stdin=subprocess.DEVNULL,
                                                   capture_output=True).returncode == 0:
            time.sleep(0.5)
        if log.exists():
            print(log.read_text(encoding="utf-8", errors="replace"), end="", flush=True)
    finally:
        subprocess.run([*tmux, "kill-server"], env=env, stdin=subprocess.DEVNULL, capture_output=True)
        shutil.rmtree(where, ignore_errors=True)


def as_namespace_root(root: Path, suite: str, out: Path) -> dict:
    """One suite as root of a user namespace, behind the boundary that keeps a suite off the live files: its entry for the
    report, or {} when it passed. Its log says when it started and ended, and how, as a sweep's does (SYRD-1313)."""
    out.mkdir(parents=True, exist_ok=True)
    log, scratch = out / f"{suite}.log", sweep._scratch()
    plan = sweep.plan(suite, sandbox=False, root=root)
    clock = time.monotonic()
    try:
        env = sweep.host_env(plan, scratch, root)
        log.write_text(f"# {plan.suite}: host (as root of a user namespace)\n# {plan.suite}: started {sweep_failures.now()}\n",
                       encoding="utf-8")
        with log.open("a", encoding="utf-8") as said:
            status = subprocess.run([sys.executable, "-B", str(HERE / "live_boundary.py"), "--run", "--",
                                     "unshare", "--user", "--map-root-user", "--map-auto", *sweep.command(plan)], cwd=root,
                                    env=env, stdin=subprocess.DEVNULL, stdout=said, stderr=subprocess.STDOUT).returncode
    finally:
        sweep_scratch.discard(scratch)
    ending = sweep_failures.describe_exit(status)
    sweep_failures.end_log(log, plan.suite, clock, ending)
    print(f"{suite} {'PASS' if status == 0 else 'FAIL'} as root of a user namespace", flush=True)
    if status == 0:
        return {}
    drift = sweep_failures._is_drift_only(SimpleNamespace(plan=plan, status="FAIL", log=log))
    return {"suite": suite, "result": "noise" if drift else "failed", "log": str(log), "blamed": "", "ended": ending,
            "why": "its checks passed; live files changed under it" if drift else f"{ending} as root of a user namespace"}


def what_is_left(root: Path, out: Path, report: dict, against: list[str]) -> dict:
    """The report with what its sweep could not run, run where it can be."""
    found = {"passed": report["passed"], "suites": list(report["suites"])}

    def add(suites: list[str], result: str, why: str) -> None:
        found["suites"] += [{"suite": suite, "result": result, "why": why, "log": "", "blamed": ""} for suite in suites]

    for need, suites in report["could_not_run"].items():
        if need == PANE and shutil.which("tmux"):
            try:
                again = run_sweep(root, out / "pane", *against, *suites, in_pane=True)
            except NoReport as exc:
                add(suites, "no_result", str(exc))
                continue
            found["passed"] += again["passed"]
            found["suites"] += again["suites"]
            for still, names in again["could_not_run"].items():
                add(names, "not_run", f"needs {still}")
        elif need == ROOT_NEED and sweep._probe_second_uid_userns():
            entries = [as_namespace_root(root, suite, out / "root") for suite in suites]
            found["passed"] += sum(not entry for entry in entries)
            found["suites"] += [entry for entry in entries if entry]
        else:
            add(suites, "not_run", f"needs {need}")
    return found


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) > 1 or argv[:1] and argv[0].startswith("-"):
        print(__doc__, file=sys.stderr)
        return 2
    root, base = Path.cwd().resolve(), os.environ.get("BATCH_BASE", "").strip()
    out = Path(os.environ.get("BATCH_LOGS") or tempfile.mkdtemp(prefix="sweep-batch.")).resolve()
    if argv:
        suite = sweep.normalise(argv[0], root=root)
        if not (root / suite).is_file():
            print(f"sweep_batch: there is no {suite} here")
            return NO_SUCH_SUITE
    try:
        report = run_sweep(root, out / "sweep", *([Path(suite).stem] if argv else ["--since", base] if base else ["--all", "--record"]))
    except NoReport as exc:
        print(f"sweep_batch: {exc}")
        return NO_RESULT
    found = what_is_left(root, out, report, ["--against", base] if base and not argv else [])
    if not argv and report.get("excluded"):
        found["note"] = f"never taken by the sweep, run by hand: {', '.join(report['excluded'])}"
    text = json.dumps(found, indent=1)
    (Path(os.environ["BATCH_REPORT"]) if os.environ.get("BATCH_REPORT") else out / "report.json").write_text(text, encoding="utf-8")
    left = [entry for entry in found["suites"] if entry["result"] != "noise"]
    print(f"sweep_batch: {found['passed']} passed, {len(left)} left over, {len(found['suites']) - len(left)} noise; logs in {out}")
    for entry in left:
        print(f"sweep_batch:   {entry['suite']}: {entry['result']} ({entry['why']})")
    return 1 if left else 0


if __name__ == "__main__":
    raise SystemExit(main())
