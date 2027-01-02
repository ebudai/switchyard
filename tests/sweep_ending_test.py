#!/usr/bin/env python3
"""SYRD-1313: a red suite says how its process ended, on its printed line, in its log and in report.json.

Split from sweep_test.py (its size limit). Fake suites in a temporary tree, run on the host and in the sandbox.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sweep  # noqa: E402
import sweep_failures  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def _tree(suites: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="sweep-ending."))
    (root / "tests").mkdir()
    for name, body in suites.items():
        (root / "tests" / f"{name}.py").write_text(body)
    return root


def test_a_suite_that_ends_without_a_word_says_how_in_each_place() -> None:
    """SYRD-1313: a red suite says how it ended (its exit code, or the signal that killed it by name) on its printed
    line, in its log's last line and in report.json; the log also says when it started and ended. Host and sandbox."""
    check((sweep_failures.describe_exit(-9), sweep_failures.describe_exit(3), sweep_failures.describe_exit(0),
           sweep_failures.describe_exit(137), sweep_failures.describe_exit(-99))
          == ("killed by SIGKILL", "exit 3", "exit 0", "exit 137: SIGKILL (128+9, as a sandbox or shell passes a signal on)",
              "killed by signal 99"),
          "a signal ends a process by its name, an exit code is said as one, and a status above 128 names its signal")
    root = _tree({
        "check_test": "print('checking')\nraise AssertionError('FAILED CHECK: the thing')\n",
        "exit3_test": "raise SystemExit(3)\n",
        "sigkill_test": "import os, signal\nprint('about to die')\nos.kill(os.getpid(), signal.SIGKILL)\n",
        "sigterm_test": "import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n",
        "green_test": "print('green_test: ok')\n",
    })
    modes = {"host": (["--no-sandbox"], {"sigkill_test": "killed by SIGKILL", "sigterm_test": "killed by SIGTERM"})}
    if shutil.which("bwrap"):  # a sandbox passes a signal on as 128+n
        modes["sandbox"] = ([], {"sigkill_test": "exit 137: SIGKILL (128+9, as a sandbox or shell passes a signal on)",
                                 "sigterm_test": "exit 143: SIGTERM (128+15, as a sandbox or shell passes a signal on)"})
    try:
        for mode, (flags, signalled) in modes.items():
            out = root / mode
            report = root / f"{mode}-report.json"
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                code = sweep.main(["--root", str(root), "--out", str(out), "--report", str(report), "--jobs", "1",
                                   *flags, "check_test", "exit3_test", "sigkill_test", "sigterm_test", "green_test"])
            ended = {"check_test": "exit 1", "exit3_test": "exit 3", **signalled}
            lines = {line.split()[0]: line for line in printed.getvalue().splitlines() if not line.startswith("sweep:")}
            for name, how in ended.items():
                last = (out / f"{name}.log").read_text(encoding="utf-8").splitlines()[-1]
                check(lines[name].endswith(f": {how}") and re.fullmatch(
                          rf"# tests/{name}\.py: ended \S+ after \d+s: {re.escape(how)}", last),
                      f"{mode} {name}: the printed line and the log's last line both say how it ended, {how!r}: "
                      f"{lines[name]!r} / {last!r}")
                check(f"# tests/{name}.py: started " in (out / f"{name}.log").read_text(encoding="utf-8"),
                      f"{mode} {name}: the log says when the suite started")
            check(lines["green_test"].split()[1] == "PASS" and ": " not in lines["green_test"] and code == 1,
                  f"{mode}: a green suite says nothing of how it ended, and the sweep is red: {printed.getvalue()}")
            entries = {entry["suite"]: entry for entry in json.loads(report.read_text(encoding="utf-8"))["suites"]}
            check({name: entry["ended"] for name, entry in entries.items()} == {
                      name: how for name, how in ended.items()} and "green_test" not in entries,
                  f"{mode}: report.json carries how each red suite ended, and not a green one: {entries}")
            check(entries["sigkill_test"]["why"] == f"red: {ended['sigkill_test']}",
                  f"{mode}: a suite that printed nothing is said by how it ended, not by an empty line: {entries}")
    finally:
        shutil.rmtree(root, ignore_errors=True)

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@b", *args], check=True,
                   capture_output=True)


def _sweep(root: Path, tag: str, *argv: str) -> tuple[int, dict[str, str], dict[str, dict]]:
    """One sweep of `root` into root/<tag>: its exit code, each suite's printed line, and each report entry."""
    report = root / tag / "report.json"
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        code = sweep.main(["--root", str(root), "--out", str(root / tag / "logs"), "--report", str(report),
                           "--jobs", "1", *argv])
    lines = {line.split()[0]: line for line in printed.getvalue().splitlines() if not line.startswith("sweep:")}
    entries = {entry["suite"]: entry for entry in json.loads(report.read_text(encoding="utf-8"))["suites"]}
    return code, lines, entries


def test_output_without_a_newline_keeps_its_words_and_its_ending() -> None:
    """SYRD-1313 (audit r1): a suite whose last output has no newline keeps its words alone in the failure line, and its
    ending starts a line of its own: printed, in the log and in report.json."""
    root = _tree({
        "partial_test": "import os, signal, sys\nsys.stdout.write('.' * 12)\nsys.stdout.flush()\n"
                        "os.kill(os.getpid(), signal.SIGKILL)\n",
        "tail_test": "import sys\nsys.stdout.write('no newline at the end')\nraise SystemExit(3)\n",
    })
    modes = {"host": (["--no-sandbox"], "killed by SIGKILL")}
    if shutil.which("bwrap"):
        modes["sandbox"] = ([], "exit 137: SIGKILL (128+9, as a sandbox or shell passes a signal on)")
    try:
        for mode, (flags, killed) in modes.items():
            code, lines, entries = _sweep(root, mode, *flags, "partial_test", "tail_test")
            log = (root / mode / "logs" / "partial_test.log").read_text(encoding="utf-8").splitlines()
            tail_log = (root / mode / "logs" / "tail_test.log").read_text(encoding="utf-8").splitlines()
            check(code == 1 and lines["partial_test"].endswith(f": {killed}")
                  and lines["tail_test"].endswith(": exit 3"),
                  f"{mode}: the printed lines say how each ended, after output with no newline: {lines}")
            check(entries["partial_test"]["ended"] == killed and entries["partial_test"]["why"] == "red: " + "." * 12,
                  f"{mode}: the failure line is the suite's words alone, and its ending is not in them: {entries}")
            check(entries["tail_test"]["ended"] == "exit 3"
                  and entries["tail_test"]["why"] == "red: no newline at the end",
                  f"{mode}: the same for a suite that writes a sentence and exits 3: {entries['tail_test']}")
            check(log[-2] == "." * 12 and tail_log[-2] == "no newline at the end"
                  and re.fullmatch(rf"# tests/partial_test\.py: ended \S+ after \d+s: {re.escape(killed)}", log[-1]),
                  f"{mode}: the ending is the log's last line, on its own line: {log[-2:]} / {tail_log[-2:]}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_a_process_left_behind_cannot_overwrite_the_ending() -> None:
    """SYRD-1313 (audit r1): a suite that exits 3 and leaves a child that writes later: the child appends, the ending
    stays in the log and in the report, on the host."""
    root = _tree({"leftover_test": "import subprocess, sys\n"
                                   "subprocess.Popen([sys.executable, '-c', "
                                   "'import time; time.sleep(1); print(\"late child line\")'])\n"
                                   "raise SystemExit(3)\n"})
    try:
        code, lines, entries = _sweep(root, "host", "--no-sandbox", "leftover_test")
        time.sleep(1.5)  # the child prints after the sweep has ended the suite's log
        log = (root / "host" / "logs" / "leftover_test.log").read_text(encoding="utf-8")
        check(code == 1 and lines["leftover_test"].endswith(": exit 3") and entries["leftover_test"]["ended"] == "exit 3",
              f"the ending is in the printed line and the report, whatever the child writes later: {lines} {entries}")
        check(re.search(r"# tests/leftover_test\.py: ended \S+ after \d+s: exit 3\n", log) is not None
              and "late child line" in log.split("ended ", 1)[1],
              f"the child writes after the ending, which is still there: {log!r}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_red_without_a_word_then_green_on_rerun_says_how_it_ended() -> None:
    """SYRD-1313: the case the ticket was filed for: red with nothing in its log, green on the rerun under --against. Its
    report entry is by_chance, and says how the first run ended."""
    repo = Path(tempfile.mkdtemp(prefix="sweep-chance."))
    flag = repo.with_name(repo.name + ".flag")
    try:
        (repo / "tests").mkdir()
        _git(repo, "init", "-q")
        (repo / "tests" / "once_test.py").write_text("print('once_test: ok')\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "base")
        (repo / "tests" / "once_test.py").write_text(
            f"import os, pathlib, signal\nflag = pathlib.Path({str(flag)!r})\nif not flag.exists():\n"
            "    flag.touch()\n    os.kill(os.getpid(), signal.SIGKILL)\nprint('once_test: ok')\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "candidate")
        _code, lines, entries = _sweep(repo, "chance", "--no-sandbox", "--against", "HEAD^", "once_test")
        check(lines["once_test"].split()[1] == "FAIL" and entries.get("once_test", {}).get("result") == "by_chance"
              and entries["once_test"]["why"] == "killed by SIGKILL",
              f"red without a word, green on the rerun: a by_chance entry that says how it ended: {lines} {entries}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        flag.unlink(missing_ok=True)


def test_a_suite_past_its_timeout_says_what_stopped_it() -> None:
    """SYRD-1313 (audit r1): a timeout is said, with the signal that stopped the suite: SIGTERM if it went, SIGKILL if
    it ignored SIGTERM."""
    root = _tree({
        "slow_test": "import time\ntime.sleep(30)\n",
        "stubborn_test": "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                         "print('stubborn', flush=True)\ntime.sleep(30)\n",
    })
    try:
        _code, lines, entries = _sweep(root, "host", "--no-sandbox", "--timeout", "1", "slow_test", "stubborn_test")
        check(lines["slow_test"].split()[1] == "TIMEOUT"
              and lines["slow_test"].endswith(": timed out after 1s: stopped with SIGTERM"),
              f"a suite that stops on SIGTERM is said to: {lines['slow_test']}")
        check(lines["stubborn_test"].endswith(": timed out after 1s: stopped with SIGKILL")
              and entries["stubborn_test"]["ended"] == "timed out after 1s: stopped with SIGKILL",
              f"a suite that ignores SIGTERM is said to be stopped with SIGKILL, in the printed line and report: "
              f"{lines['stubborn_test']} {entries['stubborn_test']}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_a_shell_suite_that_wraps_itself_passes_a_signal_on_as_128_plus_n() -> None:
    """SYRD-1313 (audit r1): a shell suite that runs itself behind live_boundary.py and is then killed by SIGKILL says
    exit 137 (SIGKILL), not exit 247, on the host and in the sandbox."""
    root = _tree({})
    for name in ("live_boundary.py", "live_boundary_shim.c"):
        shutil.copy2(HERE / name, root / "tests" / name)
    shutil.copytree(HERE / "boundary_site", root / "tests" / "boundary_site",
                    ignore=shutil.ignore_patterns("__pycache__"))
    boundary = shlex.quote(str(root / "tests" / "live_boundary.py"))
    script = ("#!/bin/bash\n"
              "if [ -z \"$WRAP_FIXTURE_INSIDE\" ]; then\n"
              "  export WRAP_FIXTURE_INSIDE=1\n"
              f"  exec python3 {boundary} --run -- bash \"${{BASH_SOURCE[0]}}\" \"$@\"\n"
              "fi\n"
              "kill -KILL $$\n")
    (root / "tests" / "wrap_test.sh").write_text(script, encoding="utf-8")
    killed = "exit 137: SIGKILL (128+9, as a sandbox or shell passes a signal on)"
    modes = {"host": ["--no-sandbox"]}
    if shutil.which("bwrap"):
        modes["sandbox"] = []
    try:
        for mode, flags in modes.items():
            _code, lines, entries = _sweep(root, mode, *flags, "wrap_test")
            check(lines["wrap_test"].endswith(f": {killed}") and entries["wrap_test"]["ended"] == killed,
                  f"{mode}: the wrapped shell suite says it was killed, not exit 247: {lines} {entries}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    # A temporary XDG_CACHE_HOME: a run by hand never touches the account's live sweep-base-cache (as sweep_test does).
    tmp_cache = Path(tempfile.mkdtemp(prefix="sweep-ending-xdg."))
    try:
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp_cache)}):
            for name, value in list(globals().items()):
                if name.startswith("test_") and callable(value):
                    value()
    finally:
        shutil.rmtree(tmp_cache, ignore_errors=True)
    print(f"sweep_ending_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
