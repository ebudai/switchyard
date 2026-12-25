#!/usr/bin/env python3
"""SYRD-1107: `tests/sweep.py --against` knows one failure for the same one, whatever each run named its folders.

Two fake suites in a temporary repository are run by the real sweep, against a base that is the same but for the
reason one of them gives.
"""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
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


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    return done.stdout.strip()


def test_the_same_failure_is_the_same_whatever_this_run_was_called() -> None:
    # SYRD-1107: the folder names are random, and a message quotes them straight after `">` or a repr's `\n`, where
    # no path was recognised. The reason stands beside them, and must still tell two failures apart.
    tmp = Path(tempfile.mkdtemp(prefix="sweep-folders."))
    body = (
        "import os, sys, tempfile, uuid, datetime\n"
        "from pathlib import Path\n"
        "made = tempfile.mkdtemp(prefix='tenant.')\n"
        "tree = Path(__file__).resolve().parent.parent\n"
        "policy = f'<a key=\"exec.path\">{made}/helper</a>\\n{tree}/scripts/x'\n"
        "now = datetime.datetime.now().isoformat()\n"
        "print(f'failed: {policy!r} since {now} session {uuid.uuid4()} after {os.getpid() / 1000}s: REASON')\n"
        "sys.exit(1)\n"
    )
    repo = Path(tempfile.mkdtemp(prefix="sweep-tree."))
    (repo / "tests").mkdir()
    for name in ("same_test", "other_test"):
        (repo / "tests" / f"{name}.py").write_text(body)
    try:
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "base")
        base_sha = _git(repo, "rev-parse", "HEAD")
        (repo / "tests" / "other_test.py").write_text(body.replace("REASON", "ANOTHER"))
        _git(repo, "commit", "-am", "candidate")
        argv = ["--root", str(repo), "--jobs", "1", "--no-sandbox", "--against", base_sha, "--all"]
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "xdg-cache")}):
            for run in ("first", "with the base saved"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    sweep.main([*argv, "--out", str(tmp / run.split()[0])])
                text = out.getvalue()
                check("sweep:   broken here (1): other_test" in text and "sweep:   also red there (1): same_test" in text,
                      f"{run}: the same message is red there too; another reason in it is broken here:\n{text}")
        check("sweep: reused 1 base result" in text, f"the saved base log still says what its folders were:\n{text}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)
    # The exact shape from the ticket, and what else a run names anew: a long process id is a number like a short one.
    same = sweep_failures._normalize_failure_line
    one, two = ('exec.path">/tmp/sweep.6evkpspq/tmp/sytb.irmsr74n/t/x.u4vj</annotate> pid 4194000 at 1798163528.1344807 since 2026-12-23T13:17:08-05:00',
                'exec.path">/tmp/sweep.rr6bm8fq/tmp/sytb.65p21ea1/t/x.7iam</annotate> pid 999 at 1798163600.5 since 2026-12-24T16:32:11-05:00')
    check(same(one, ["/tmp/sweep.6evkpspq"]) == same(two, ["/tmp/sweep.rr6bm8fq"]) != same(one.replace("pid", "uid"), []),
          f"{same(one, ['/tmp/sweep.6evkpspq'])} / {same(two, ['/tmp/sweep.rr6bm8fq'])}")
    check(same("at /a/ops-2/x", ["/a/ops"]) == same("at /a/ops-2/x") and same("in '/a/ops'.", ["/a/ops"]) == "in '<path>'.",
          "a folder is that folder, not one whose name only begins the same")


def test_a_message_that_starts_partway_through_a_name() -> None:
    # What `said[-600:]` of the same message leaves in two runs: cut in the sweep's folder name, in a folder made
    # beneath it, or in the last name before a closing quote. The paths further on are whole.
    def said(scratch: str, made: str) -> str:
        return f"sudo install '{scratch}/tmp/sytb.{made}/t/x.{made}/tooling/helper' to '{scratch}/tmp/y.{made}': refused"

    one, two = ("/tmp/sweep.7apoy7bj", "lom82q6a"), ("/tmp/sweep.xjw5n56y", "fg6a043u")
    whole = said(*one)
    cuts = {"the sweep's name": "apoy7bj", "the dot before it": ".7apoy7bj", "a name beneath": "m82q6a/t/",
            "the name before the leaf": "82q6a/tooling", "the last name": "q6a': "}
    for where, begins in cuts.items():
        start = whole.rindex(begins) if where == "the last name" else whole.index(begins)
        leads = ["", "AssertionError: ", "AssertionError: FAILED CHECK: "]
        if where != "the last name":  # a closed quoted word further in is a real value, and is kept
            leads += ["AssertionError: (1, '"]
        if where not in ("the last name", "the name before the leaf"):  # after a label, what is left must show the tree
            leads += ["AssertionError: the upgrade said: "]
        for lead in leads:
            lines = [sweep_failures._normalize_failure_line(lead + said(*run)[start:], [run[0]]) for run in (one, two)]
            other = sweep_failures._normalize_failure_line(
                lead + said(*two)[start:].replace("refused", "not found"), [two[0]])
            check(lines[0] == lines[1] != other, f"cut in {where}, after {lead!r}: {lines} / {other}")
    same = sweep_failures._normalize_failure_line
    for left, right in (("tests/a.py: line 3", "scripts/a.py: line 3"), ("x: apoy7bj/tmp/a is missing", "x: apoy7bj/tmp/b is missing"),
                        ("setfacl: a/f: refused", "setfacl: b/f: refused"),
                        ("AssertionError: ['unshare', '--user']", "AssertionError: ['unshare', '--mount']"),
                        ("AssertionError: ('refused', 1)", "AssertionError: ('denied', 1)"),
                        ("AssertionError: {'why': 'held: stale'}", "AssertionError: {'why': 'held: gone'}"),
                        # A quote that starts `'s` closes nothing: the word before it is whole, not a cut name.
                        ("app's pane is gone", "ops's pane is gone"),
                        ("AssertionError: app's pane is gone", "AssertionError: ops's pane is gone")):
        check(same(left) != same(right), f"what tells two failures apart is kept: {same(left)} / {same(right)}")
    for folder in ("tests", "scripts", "docs"):
        check(same(f"{folder}/a.py: refused") == f"{folder}/a.py: refused", f"the checkout's own path: {same(folder + '/a.py: refused')}")
    # A neighbour of the checkout that goes on with a dot is not the checkout: both sides read it as before.
    check(same("cannot read '/a/ops.git'", ["/a/ops"]) == same("cannot read '/a/ops.git'", ["/a/base"]) == "cannot read '<path>'",
          f"{same(chr(39) + '/a/ops.git' + chr(39), ['/a/ops'])}")


def main() -> int:
    test_the_same_failure_is_the_same_whatever_this_run_was_called()
    test_a_message_that_starts_partway_through_a_name()
    print(f"sweep_failures_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
