#!/usr/bin/env python3
"""SYRD-1119: `tests/sweep.py --affected` picks the suites a change touches, and `--since` names the commit that broke
a suite.

Small stand-in repositories: a program of a few files, and suites that reach it each in one way.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(1, str(HERE.parent))  # sweep_queue, which sweep_trace writes through, imports the program
import sweep_pick  # noqa: E402
import sweep_trace  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "core.hooksPath=/dev/null", *args],
                          check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return done.stdout.strip()


def commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@contextlib.contextmanager
def stand_in(files: dict[str, str]):
    repo = Path(tempfile.mkdtemp(prefix="sweep-pick."))
    try:
        git(repo, "init", "-q")
        yield repo, commit(repo, files, "base")
    finally:
        shutil.rmtree(repo, ignore_errors=True)


#: One program file each way of reaching it: `core` directly, through `middle`, from code in a string, as a script
#: built from a path, by a shell script's line, and by a data folder.
PROGRAM = {
    "scripts/core.py": "VALUE = 1\n",
    "scripts/middle.py": "def use():\n    from scripts import core\n    return core.VALUE\n",
    "scripts/mentions.py": '"""Explains scripts/core.py."""\nHELP = "see scripts/core.py for more"\n',
    "scripts/runs.py": 'COMMAND = ["scripts/core.py"]\n',
    "scripts/tool": "#!/usr/bin/env python3\nprint(1)\n",
    "scripts/health.sh": "#!/bin/sh\nexec scripts/tool\n",
    "scripts/other.py": "OTHER = 1\n",
    "scripts/db/one.sql": "select 1;\n",
    "docs/guide.md": "guide\n",
    "tests/helpers.py": "from scripts import core\n",
    "tests/direct_test.py": "from scripts import core\n",
    "tests/helped_test.py": "import helpers\n",
    "tests/borrows_test.py": "import direct_test\n",
    "tests/lists_suites_test.py": 'NAMES = ["tests/direct_test.py"]\n',
    "tests/far_test.py": "from scripts import middle\n",
    "tests/string_test.py": 'PROBE = """\nimport sys\nfrom scripts import core as C\n"""\n',
    "tests/built_test.py": 'from pathlib import Path\nTOOL = Path(__file__).parents[1] / "scripts" / "tool"\n',
    "tests/shell_test.sh": "#!/bin/sh\nbash scripts/health.sh\n",
    "tests/sql_test.py": 'ROOT = object()\nSQL = ROOT / "scripts" / "db"\n',
    "tests/reads_doc_test.py": 'DOC = "docs/guide.md"\n',
    "tests/mentions_test.py": "from scripts import mentions\n",
    "tests/runs_test.py": "from scripts import runs\n",
    "tests/guard_test.py": 'from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n'
                           'SCRIPTS = ROOT / "scripts"\nFOUND = list(SCRIPTS.glob("*.py"))\n',
    "tests/own_folder_test.py": "import tempfile\nfrom pathlib import Path\n"
                                "FOUND = list(Path(tempfile.gettempdir()).glob('x*'))\n",
    "tests/quiet_lint_test.py": "pass\n",
    "tests/apart_test.py": "from scripts import other\n",
    "tests/told_test.py": '"""Says nothing of its own about scripts/core.py: it opens no such file."""\n',
}
ALWAYS = {"guard_test", "quiet_lint_test"}


def stems(taken: dict[str, str]) -> set[str]:
    return {Path(suite).stem for suite in taken}


def picked(repo: Path, base: str, records: dict | None = None) -> sweep_pick.Pick:
    suites = sorted(f"tests/{p.name}" for p in (repo / "tests").iterdir() if p.name.endswith(("_test.py", "_test.sh")))
    try:
        return sweep_pick.pick(repo, base, suites, records)
    except Exception as error:
        check(False, f"the pick failed: {type(error).__name__}: {error}")


def records_of(at: str, **opened: list[str]) -> dict[str, dict]:
    return {f"tests/{name}.py": {"commit": at, "files": files, "git": False} for name, files in opened.items()}


def test_each_way_of_reaching_a_changed_file_is_followed() -> None:
    with stand_in(PROGRAM) as (repo, base):
        check(picked(repo, base).taken == {}, "nothing changed: nothing taken")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        got = picked(repo, base)
        want = {"direct_test", "helped_test", "borrows_test", "far_test", "string_test", "runs_test", "lists_suites_test"} | ALWAYS
        check(stems(got.taken) == want, f"core: {sorted(stems(got.taken))}")
        check(got.taken["tests/direct_test.py"] == "imports or names core.py", got.taken["tests/direct_test.py"])
        check(got.taken["tests/helped_test.py"] == "imports or names core.py (from tests/helpers.py)",
              got.taken["tests/helped_test.py"])
        check(got.taken["tests/far_test.py"] == "reaches core.py (from middle.py)", got.taken["tests/far_test.py"])
        check(got.total == 17 and got.static and not got.recorded, f"{got.total} {got.static} {got.recorded}")
        check(got.taken["tests/borrows_test.py"] == "imports or names core.py (from tests/direct_test.py)",
              f"a suite that imports another runs what that one imports: {got.taken['tests/borrows_test.py']}")
        check(got.taken["tests/lists_suites_test.py"].startswith("reaches"),
              f"naming another suite is not running it: {got.taken['tests/lists_suites_test.py']}")
        git(repo, "checkout", "-q", "--", "scripts/core.py")

        (repo / "scripts/tool").write_text("#!/usr/bin/env python3\nprint(2)\n")
        got = stems(picked(repo, base).taken)
        check(got == {"built_test", "shell_test"} | ALWAYS, f"a script with no suffix: {sorted(got)}")
        git(repo, "checkout", "-q", "--", "scripts/tool")

        (repo / "docs/guide.md").write_text("changed\n")
        got = stems(picked(repo, base).taken)
        check(got == {"reads_doc_test"} | ALWAYS, f"a document: {sorted(got)}")
        git(repo, "checkout", "-q", "--", "docs/guide.md")

        (repo / "scripts/db/one.sql").write_text("select 2;\n")
        got = stems(picked(repo, base).taken)
        check(got == {"sql_test"} | ALWAYS, f"a file of a folder of data: {sorted(got)}")


def test_changed_new_and_removed_files() -> None:
    with stand_in(PROGRAM) as (repo, base):
        (repo / "tests/apart_test.py").write_text("from scripts import other  # changed\n")
        (repo / "tests/fresh_test.py").write_text("pass\n")  # not yet added to git
        got = picked(repo, base).taken
        check(got.get("tests/apart_test.py") == "changed" and got.get("tests/fresh_test.py") == "new", f"{got}")
        git(repo, "checkout", "-q", "--", "tests/apart_test.py")
        (repo / "tests/fresh_test.py").unlink()
        git(repo, "rm", "-q", "scripts/core.py")
        got = stems(picked(repo, base).taken)
        check({"direct_test", "helped_test", "far_test"} <= got and "apart_test" not in got,
              f"whoever still names a removed file is taken: {sorted(got)}")


def test_a_record_of_what_a_suite_opened_is_used() -> None:
    with stand_in(PROGRAM) as (repo, base):
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        records = records_of(base, far_test=["scripts/middle.py"], runs_test=["scripts/runs.py", "scripts/core.py"],
                             direct_test=["tests/direct_test.py"], helped_test=["tests/helpers.py"])
        got = picked(repo, base, records)
        check("tests/far_test.py" not in got.taken, f"it never opened the file, so it is not taken: {got.taken}")
        check(got.taken["tests/runs_test.py"] == f"opened core.py when swept at {base[:8]}", got.taken["tests/runs_test.py"])
        check(got.taken.get("tests/direct_test.py", "").startswith("imports"), "what a suite names itself needs no record")
        check("tests/helped_test.py" not in got.taken,
              f"its record settles what a helper names: it never opened the file: {got.taken}")
        check(got.recorded == 3 and got.static, f"{got.recorded} {got.static}")
        unknown = records_of("0" * 40, far_test=["scripts/middle.py"])
        check("tests/far_test.py" in picked(repo, base, unknown).taken, "a record of a commit git lost says nothing")


def test_a_record_older_than_a_new_step_is_not_trusted_for_it() -> None:
    with stand_in({**PROGRAM, "scripts/middle.py": "def use():\n    return 1\n"}) as (repo, recorded):
        base = commit(repo, {"scripts/middle.py": PROGRAM["scripts/middle.py"], "scripts/other.py": "OTHER = 2\n"},
                      "middle now imports core, and other changes")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        records = records_of(recorded, far_test=["scripts/middle.py"])
        got = picked(repo, base, records).taken
        check("tests/far_test.py" in got, f"middle gained the import after the record was made: {got}")
        records = records_of(recorded, far_test=["scripts/other.py"])
        check("tests/far_test.py" not in picked(repo, base, records).taken,
              "a suite that opened only a file that changed without coming to import core")


def test_a_new_data_file_is_found_by_whoever_reads_the_ones_beside_it() -> None:
    with stand_in(PROGRAM) as (repo, base):
        (repo / "scripts/db/two.sql").write_text("select 2;\n")
        records = records_of(base, far_test=["scripts/db/one.sql"], apart_test=["scripts/other.py"])
        got = picked(repo, base, records).taken
        check("tests/far_test.py" in got and "tests/apart_test.py" not in got, f"{got}")


def test_a_suite_that_runs_code_out_of_git_is_not_judged_by_its_record() -> None:
    body = 'import subprocess\nsubprocess.run(["git", "clone", str(ROOT), "x"])\nfrom scripts import middle\n'
    with stand_in({**PROGRAM, "tests/far_test.py": body}) as (repo, base):
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        records = records_of(base, far_test=["scripts/middle.py"])
        records["tests/far_test.py"]["git"] = True
        check("tests/far_test.py" in picked(repo, base, records).taken, "it read the checkout's git: judged by reach")
        records["tests/far_test.py"]["git"] = False
        check("tests/far_test.py" not in picked(repo, base, records).taken, "it never touched git: its record holds")
        (repo / "scripts/install-switchyard").write_text("#!/bin/sh\n")
        records = records_of(base, apart_test=["scripts/install-switchyard"])
        records["tests/apart_test.py"]["git"] = True
        (repo / "tests/apart_test.py").write_text("from scripts import middle\n")
        git(repo, "add", "-A")
        head = commit(repo, {}, "apart reaches core, and there is an installer")
        (repo / "scripts/core.py").write_text("VALUE = 3\n")
        records["tests/apart_test.py"]["commit"] = head
        check("tests/apart_test.py" in picked(repo, head, records).taken, "it ran the installer, which copies from git")
        records["tests/apart_test.py"]["files"] = ["scripts/middle.py"]
        check("tests/apart_test.py" not in picked(repo, head, records).taken, "it ran no installer: its record holds")


def test_taking_an_older_commit_out_of_git_is_not_taking_this_one() -> None:
    body = 'import subprocess\nsubprocess.run(["git", "-C", str(ROOT), "archive", "1a2b^"])\nfrom scripts import middle\n'
    with stand_in({**PROGRAM, "tests/far_test.py": body}) as (repo, base):
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        records = records_of(base, far_test=["scripts/middle.py"])
        records["tests/far_test.py"]["git"] = True
        check("tests/far_test.py" not in picked(repo, base, records).taken, "it takes an older commit to compare with, and its record holds")


def test_the_commit_that_broke_it_is_found_by_halving() -> None:
    commits = [f"c{n}" for n in range(1, 9)]
    for first in range(1, 9):
        ran: list[str] = []
        found = sweep_trace.first_bad(commits, lambda c: ran.append(c) or int(c[1:]) >= first)
        check(found == f"c{first}" and len(ran) <= 3, f"broken at c{first}: found {found} by running {ran}")
    with stand_in({"a": "1"}) as (repo, base):
        check(sweep_trace.trace(repo, [base], ["tests/x_test.py"], lambda _c, _s: True)["tests/x_test.py"].endswith("base"),
              "one commit between: it is that one")
        calls = iter([True, False])
        said = sweep_trace.trace(repo, ["x", base], ["tests/x_test.py"], lambda _c, _s: next(calls))
        check(said["tests/x_test.py"].startswith("no commit for certain"), f"a flake is not blamed on a commit: {said}")


def sweep(repo: Path, cache: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "XDG_CACHE_HOME": str(cache), "SWITCHYARD_SWEEP_TURN_FILE": str(cache / "turn")}
    return subprocess.run([sys.executable, "-B", str(HERE / "sweep.py"), "--root", str(repo), "--jobs", "2",
                           "--no-sandbox", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env,
                          timeout=600)


def test_since_names_the_breaking_commit_and_records_for_affected() -> None:
    value = "from pathlib import Path\nimport sys\nROOT = Path(__file__).resolve().parents[1]\n" \
            "sys.path.insert(0, str(ROOT))\nfrom scripts import core\nassert core.VALUE == 1, core.VALUE\n"
    files = {"scripts/__init__.py": "", "scripts/core.py": "VALUE = 1\n", "scripts/other.py": "OTHER = 1\n",
             "tests/value_test.py": value,
             "tests/quiet_test.py": "from pathlib import Path\nPath(__file__).resolve().parents[1]\n"}
    cache = Path(tempfile.mkdtemp(prefix="sweep-pick-cache."))
    try:
        with stand_in(files) as (repo, base):
            commit(repo, {"scripts/other.py": "OTHER = 2\n"}, "harmless")
            broke = commit(repo, {"scripts/core.py": "VALUE = 2\n"}, "breaks value_test")
            commit(repo, {"scripts/other.py": "OTHER = 3\n"}, "harmless again")
            done = sweep(repo, cache, "--since", base, "--out", str(cache / "out"))
            line = f"sweep: value_test was broken by {git(repo, 'log', '-1', '--format=%h %s', broke)}"
            check(done.returncode == 1 and line in done.stdout, f"traced to the commit two back: {done.stdout}{done.stderr}")
            records = sweep_trace.load_records(cache / "switchyard" / "sweep-reads.json")
            check(sorted(records) == ["tests/quiet_test.py"], f"only a passing run is recorded: {records}")
            check(git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1, "every checkout is removed")

            (repo / "scripts/core.py").write_text("VALUE = 1\n")
            done = sweep(repo, cache, "--affected", "--against", "HEAD", "--list")
            check(done.returncode == 0 and " PASS " not in done.stdout
                  and "sweep: takes value_test: imports or names core.py" in done.stdout
                  and "takes quiet_test" not in done.stdout and "touch 1 of 2 suites; about " in done.stdout,
                  f"the pick, why, how many of all and the time: {done.stdout}{done.stderr}")
            done = sweep(repo, cache, "--affected", "--against", "HEAD", "--out", str(cache / "out2"))
            check(done.returncode == 0 and "value_test PASS" in done.stdout and "quiet_test PASS" not in done.stdout,
                  f"the pick is what runs: {done.stdout}{done.stderr}")
            done = sweep(repo, cache, "--since", base)
            check(done.returncode != 0 and "committed tree" in done.stderr, f"a dirty tree is not recorded: {done.stderr}")
            git(repo, "checkout", "-q", "--", "scripts/core.py")
            done = sweep(repo, cache, "--since", base, "value_test")
            check(done.returncode == 2 and "--since sweeps everything" in done.stderr, done.stderr)
    finally:
        shutil.rmtree(cache, ignore_errors=True)


def main() -> int:
    for name, value in list(globals().items()):
        if name.startswith("test_") and callable(value):
            value()
    print(f"sweep_pick_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
