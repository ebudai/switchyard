#!/usr/bin/env python3
"""SYRD-1119: `tests/sweep.py --affected` picks the suites a change touches, and `--since` names the commit that broke
a suite.

Small stand-in repositories: a program of a few files, and suites that reach it each in one way.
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
import types
from unittest import mock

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


def picked(repo: Path, base: str, records: dict | None = None, *, wide: bool = True) -> sweep_pick.Pick:
    suites = sorted(f"tests/{p.name}" for p in (repo / "tests").iterdir() if p.name.endswith(("_test.py", "_test.sh")))
    try:
        return sweep_pick.pick(repo, base, suites, records, wide=wide)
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
        check(got.taken["tests/borrows_test.py"] == "reaches core.py (from tests/direct_test.py)",
              f"another suite is no helper: borrowing its rig only reaches: {got.taken['tests/borrows_test.py']}")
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


def test_the_short_pick_takes_what_names_a_changed_file_and_counts_what_only_opens_it() -> None:
    with stand_in(PROGRAM) as (repo, base):
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        (repo / "tests/apart_test.py").write_text("from scripts import other  # changed\n")
        got = picked(repo, base, wide=False)
        want = {"apart_test", "direct_test", "helped_test", "string_test"} | ALWAYS
        check(stems(got.taken) == want, f"changed, naming, through its own helper, and guards: {sorted(stems(got.taken))}")
        # borrows (another suite's rig), far and runs (through the program), lists_suites
        check(got.left == 4 and not got.unnamed, f"{got.left} {got.unnamed}")
        wide = picked(repo, base)
        check(stems(wide.taken) == want | {"borrows_test", "far_test", "runs_test", "lists_suites_test"} and not wide.left,
              f"--wide takes them too: {sorted(stems(wide.taken))} {wide.left}")
        said = sweep_trace.describe(got, seconds={}, jobs=1, untimed=60.0)
        check("sweep: 4 more suites only open these files; the next batch runs them (--wide takes them now)" in said,
              f"counted in one line: {said}")
        check(not any("far_test" in line for line in said), f"and not listed: {said}")
        check(not any("more suites only open" in line for line in
                      sweep_trace.describe(wide, seconds={}, jobs=1, untimed=60.0)), "nothing left to count with --wide")

        opened = records_of(base, far_test=["scripts/middle.py", "scripts/core.py"], runs_test=["scripts/runs.py"])
        got = picked(repo, base, opened, wide=False)
        check("tests/far_test.py" not in got.taken and "tests/runs_test.py" not in got.taken and got.left == 3,
              f"a recorded run that opened it does not take it, and one that did not is not counted: {got.left}")


def test_a_suite_that_scans_with_a_lint_suites_scan_is_a_guard() -> None:
    top = "from pathlib import Path\nHERE = Path(__file__).resolve().parent\n"
    files = {**PROGRAM, "tests/files_lint_test.py": top + 'def paths():\n    return list(HERE.glob("*.py"))\n',
             "tests/borrows_scan_test.py": "from files_lint_test import paths\n"}
    with stand_in(files) as (repo, base):
        (repo / "tests/apart_test.py").write_text("pass\n")
        got = picked(repo, base, wide=False).taken
        check(got.get("tests/borrows_scan_test.py") == "a guard: scans with tests/files_lint_test.py", f"{got}")


def test_a_document_nothing_names_takes_no_openers() -> None:
    with stand_in({**PROGRAM, "docs/other.md": "a\n"}) as (repo, base):
        (repo / "docs/other.md").write_text("b\n")
        got = picked(repo, base, records_of(base, far_test=["docs/other.md"]), wide=False)
        check(got.unnamed == {} and stems(got.taken) == ALWAYS and got.left == 1, f"{got.unnamed} {got.taken} {got.left}")


def test_a_file_that_only_guards_name_takes_the_suites_most_about_it() -> None:
    with stand_in(PROGRAM) as (repo, base):
        (repo / "scripts/middle.py").write_text("def use():\n    return 2\n")
        (repo / "scripts/runs.py").write_text("COMMAND = []\n")
        got = picked(repo, base, wide=False)
        check({"far_test", "mentions_test"} & stems(got.taken) == {"far_test"}, f"{sorted(stems(got.taken))}")
        check(got.taken["tests/far_test.py"] == "imports or names middle.py", got.taken["tests/far_test.py"])

        git(repo, "checkout", "-q", "--", "scripts")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        for name in ("tests/direct_test.py", "tests/helpers.py", "tests/string_test.py"):
            (repo / name).unlink()
        git(repo, "add", "-A")
        base = commit(repo, {}, "nothing names core")
        (repo / "scripts/core.py").write_text("VALUE = 3\n")
        many = ["scripts/core.py", "scripts/other.py", "scripts/middle.py", "scripts/mentions.py"]
        records = records_of(base, far_test=many, apart_test=["scripts/core.py"], mentions_test=["scripts/mentions.py"])
        with mock.patch.object(sweep_pick, "OPENERS_A_FILE", 1):
            got = picked(repo, base, records, wide=False)
        check(got.unnamed == {"scripts/core.py": 1} and stems(got.taken) == {"apart_test"} | ALWAYS,
              f"the one that opened the fewest other files of its kind: {got.unnamed} {sorted(stems(got.taken))}")
        check(got.taken["tests/apart_test.py"] == "opens core.py, which only guards name, if any",
              got.taken["tests/apart_test.py"])
        said = sweep_trace.describe(got, seconds={}, jobs=1, untimed=60.0)
        check("sweep: no suite but a guard imports or names scripts/core.py: takes 1 that open it and the fewest other "
              "files of its kind" in said, f"it says so: {said}")

        got = picked(repo, base, records, wide=False)
        check({"apart_test", "far_test", "runs_test"} <= stems(got.taken) and "mentions_test" not in got.taken,
              f"up to the number: those recorded, then those that reach it, and no other: {sorted(stems(got.taken))}")
        check(got.unnamed["scripts/core.py"] == len(stems(got.taken) - ALWAYS) and got.left == 0,
              f"{got.unnamed} {got.left}")


def test_the_number_taken_for_unnamed_files_is_shared_among_them() -> None:
    files = {"scripts/a.py": "A = 1\n", "scripts/b.py": "B = 1\n",
             **{f"tests/{name}{n}_test.py": "pass\n" for name in "ab" for n in range(4)}}
    with stand_in(files) as (repo, base):
        (repo / "scripts/a.py").write_text("A = 2\n")
        (repo / "scripts/b.py").write_text("B = 2\n")
        records = records_of(base, **{f"{name}{n}_test": [f"scripts/{name}.py"] for name in "ab" for n in range(4)})
        with mock.patch.object(sweep_pick, "OPENERS_IN_ALL", 4):
            got = picked(repo, base, records, wide=False)
        check(got.unnamed == {"scripts/a.py": 2, "scripts/b.py": 2} and len(got.taken) == 4 and got.left == 4,
              f"one each in turn: {got.unnamed} {got.left}")


def test_a_guard_that_names_a_file_does_not_name_it_for_the_fallback() -> None:
    guard = PROGRAM["tests/guard_test.py"] + "from scripts import core\n"
    files = {"scripts/__init__.py": "", "scripts/core.py": "A = 1\n", "tests/guard_test.py": guard,
             "tests/far_test.py": "pass\n"}
    with stand_in(files) as (repo, base):
        (repo / "scripts/core.py").write_text("A = 2\n")
        got = picked(repo, base, records_of(base, far_test=["scripts/core.py"]), wide=False)
        check(got.unnamed == {"scripts/core.py": 1} and "tests/far_test.py" in got.taken,
              f"only a guard names it: {got.unnamed} {got.taken}")


def test_a_file_that_nothing_names_or_opens_is_said() -> None:
    with stand_in(PROGRAM) as (repo, base):
        (repo / "scripts/brand_new.py").write_text("pass\n")
        got = picked(repo, base, wide=False)
        check(got.unnamed == {"scripts/brand_new.py": 0} and stems(got.taken) == ALWAYS, f"{got.unnamed}")
        said = sweep_trace.describe(got, seconds={}, jobs=1, untimed=60.0)
        check(any(line.startswith("sweep: no suite but a guard imports or names scripts/brand_new.py: no suite that "
                                  "opens it was added") for line in said), f"never in silence: {said}")


#: A helper that writes its own folder of guides somewhere else, and so names every guide of the checkout.
GUIDES = {
    "scripts/tool.py": "T = 1\n",
    "tests/tool_test.py": 'TOOL = "scripts/tool.py"\n',
    "docs/onboarding/a.md": "a\n",
    "docs/onboarding/b.md": "b\n",
    "tests/stands_in.py": 'from pathlib import Path\nDOCS = Path("/tmp/x") / "onboarding"\n',
    "tests/helped_test.py": "import stands_in\n",
    "tests/says_test.py": 'DOC = "docs/onboarding/a.md"\n',
}


def test_a_record_that_never_opened_what_only_a_helper_names_clears_the_suite() -> None:
    with stand_in(GUIDES) as (repo, base):
        (repo / "docs/onboarding/a.md").write_text("changed\n")
        got = picked(repo, base, wide=False).taken
        check(stems(got) == {"helped_test", "says_test"}, f"no record: the helper's naming takes it: {got}")

        records = records_of(base, helped_test=["docs/onboarding/b.md"], says_test=[])
        got = picked(repo, base, records, wide=False)
        check(stems(got.taken) == {"says_test"} and not got.left,
              f"it never opened the guide; what a suite names itself needs no record: {got.taken} {got.left}")
        check(stems(picked(repo, base, records).taken) == {"says_test"}, "nor does --wide take it")
        records = records_of(base, helped_test=["docs/onboarding/a.md"])
        got = picked(repo, base, records, wide=False).taken
        check(got.get("tests/helped_test.py") == "imports or names docs/onboarding/a.md (from tests/stands_in.py)",
              f"a record that opened it takes it: {got}")

        (repo / "scripts/tool.py").write_text("T = 2\n")
        records = records_of(base, helped_test=["scripts/tool.py"])
        got = picked(repo, base, records, wide=False)
        check("tests/helped_test.py" not in got.taken and got.left == 1,
              f"opening another changed file only counts it: {got.taken} {got.left}")
        wide = picked(repo, base, records).taken
        check(wide.get("tests/helped_test.py") == f"opened tool.py when swept at {base[:8]}", f"{wide}")
        git(repo, "checkout", "-q", "--", "scripts/tool.py", "docs/onboarding/a.md")

        records = records_of(base, helped_test=[])
        (repo / "docs/onboarding/c.md").write_text("c\n")
        check("tests/helped_test.py" in picked(repo, base, records, wide=False).taken, "a record cannot clear a new file")
        (repo / "docs/onboarding/c.md").unlink()
        (repo / "docs/onboarding/b.md").unlink()
        check("tests/helped_test.py" in picked(repo, base, records, wide=False).taken, "nor a removed one")
        git(repo, "checkout", "-q", "--", "docs")

        later = commit(repo, {"docs/onboarding/a.md": "a, again\n"}, "a guide changed since the record")
        (repo / "docs/onboarding/a.md").write_text("changed\n")
        check("tests/helped_test.py" not in picked(repo, later, records, wide=False).taken,
              "a guide that was only changed since the record does not undo what it says")
        git(repo, "checkout", "-q", "--", "docs")

        later = commit(repo, {"docs/onboarding/c.md": "c\n"}, "a guide added since the record")
        (repo / "docs/onboarding/c.md").write_text("changed\n")
        check("tests/helped_test.py" in picked(repo, later, records, wide=False).taken,
              "a record older than the file cannot clear it")
        git(repo, "checkout", "-q", "--", "docs")

        later = commit(repo, {"scripts/tool.py": 'GUIDE = "docs/onboarding/a.md"\n'}, "the tool now reads a guide")
        (repo / "docs/onboarding/a.md").write_text("changed\n")
        got = picked(repo, later, records_of(base, helped_test=["scripts/tool.py"]), wide=False).taken
        check("tests/helped_test.py" in got, f"a program it opened has since come to use it: {got}")


def test_a_file_whose_only_namers_are_cleared_takes_openers() -> None:
    files = {"scripts/tool.py": "T = 1\n", "tests/names_it.py": 'TOOL = "scripts/tool.py"\n',
             "tests/helped_test.py": "import names_it\n", "tests/opens_test.py": "pass\n"}
    with stand_in(files) as (repo, base):
        (repo / "scripts/tool.py").write_text("T = 2\n")
        records = records_of(base, helped_test=[], opens_test=["scripts/tool.py"])
        got = picked(repo, base, records, wide=False)
        check(got.unnamed == {"scripts/tool.py": 1} and stems(got.taken) == {"opens_test"},
              f"never in silence: {got.unnamed} {got.taken}")
        records = records_of(base, helped_test=["scripts/tool.py"], opens_test=["scripts/tool.py"])
        got = picked(repo, base, records, wide=False)
        check(got.unnamed == {} and stems(got.taken) == {"helped_test"}, f"{got.unnamed} {got.taken}")


def test_an_opener_already_taken_for_another_change_is_said() -> None:
    files = {"scripts/a.py": "A = 1\n", "scripts/b.py": "B = 1\n", "tests/one_test.py": "pass\n",
             "tests/guard_test.py": PROGRAM["tests/guard_test.py"]}
    for extra, opened in (({}, ["scripts/a.py", "scripts/b.py"]),  # taken for a.py, which it only opens
                          ({"tests/one_test.py": 'A = "scripts/a.py"\n'}, ["scripts/b.py"])):  # taken for naming a.py
        with stand_in({**files, **extra}) as (repo, base):
            (repo / "scripts/a.py").write_text("A = 2\n")
            (repo / "scripts/b.py").write_text("B = 2\n")
            got = picked(repo, base, records_of(base, one_test=opened, guard_test=["scripts/b.py"]), wide=False)
            check(got.unnamed.get("scripts/b.py") == 0 and got.met == {"scripts/b.py": 1}, f"{got.unnamed} {got.met}")
            said = sweep_trace.describe(got, seconds={}, jobs=1, untimed=60.0)
            check("sweep: no suite but a guard imports or names scripts/b.py: adds none; 1 that open it already run for "
                  "another change" in said, f"{said}")


def test_a_record_of_what_a_suite_opened_is_used() -> None:
    with stand_in(PROGRAM) as (repo, base):
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        records = records_of(base, far_test=["scripts/middle.py"], runs_test=["scripts/runs.py", "scripts/core.py"],
                             direct_test=["tests/direct_test.py"])
        got = picked(repo, base, records)
        check("tests/far_test.py" not in got.taken, f"it never opened the file, so it is not taken: {got.taken}")
        check(got.taken["tests/runs_test.py"] == f"opened core.py when swept at {base[:8]}", got.taken["tests/runs_test.py"])
        check(got.taken.get("tests/direct_test.py", "").startswith("imports"), "what a suite names itself needs no record")
        check(got.taken.get("tests/helped_test.py", "") == "imports or names core.py (from tests/helpers.py)",
              f"what its own helper names takes it where it has no record: {got.taken}")
        check(got.recorded == 2 and got.static, f"{got.recorded} {got.static}")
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


def test_a_helper_that_clones_the_checkout_counts_for_its_suite() -> None:
    helper = 'import subprocess\nsubprocess.run(["git", "clone", str(ROOT), "x"])\n'
    with stand_in({**PROGRAM, "tests/cloning.py": helper,
                   "tests/far_test.py": "import cloning\nfrom scripts import middle\n"}) as (repo, base):
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        records = records_of(base, far_test=["scripts/middle.py"])
        records["tests/far_test.py"]["git"] = True
        check("tests/far_test.py" in picked(repo, base, records).taken, "its helper read the checkout's git")


def test_a_helper_that_lists_the_program_makes_its_suite_a_guard() -> None:
    top = "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
    helpers = {
        "tests/every_module.py": top + 'def all_of_them():\n    return list((ROOT / "scripts").rglob("*.py"))\n',
        "tests/through_names.py": top + 'DB = ROOT / "scripts" / "db"\nFILE = DB / "one.sql"\n'
                                        'FOUND = list(FILE.parent.glob("*.sql"))\n',
        "tests/staging.py": top + 'def staged(commit):\n    release = ROOT / "out" / commit\n'
                                  '    return list(release.rglob("*"))\n',
        "tests/its_own.py": top + 'FOUND = list((ROOT / "tests" / "fixtures").iterdir())\n',
    }
    suites = {f"tests/uses_{name}_test.py": f"import {name}\n"
              for name in ("every_module", "through_names", "staging", "its_own")}
    with stand_in({**PROGRAM, **helpers, **suites}) as (repo, base):
        (repo / "scripts/brand_new.py").write_text("pass\n")  # nothing names it, and no record can
        records = records_of(base, uses_every_module_test=["tests/every_module.py"])
        got = picked(repo, base, records).taken
        check(got.get("tests/uses_every_module_test.py") == "a guard: lists ROOT / 'scripts' (in tests/every_module.py)",
              f"a helper that lists the program, record or not: {got.get('tests/uses_every_module_test.py')}")
        check("tests/uses_through_names_test.py" in got, "the folder is found through the names it is built from")
        check("tests/uses_staging_test.py" not in got and "tests/uses_its_own_test.py" not in got,
              f"a helper that lists a folder that is not the program is no guard: {sorted(stems(got))}")


def test_a_helper_that_asks_git_or_lists_the_root_or_lists_more_than_one_folder_is_a_guard() -> None:
    top = "from pathlib import Path\nimport subprocess\nROOT = Path(__file__).resolve().parents[1]\n"
    helpers = {
        "tests/asks_git.py": top + 'def all_of_them():\n    return subprocess.run(["git", "-C", str(ROOT), "ls-files"])\n',
        "tests/lists_root.py": top + 'FOUND = list(ROOT.rglob("*.py"))\n',
        "tests/by_parent.py": "from pathlib import Path\nROOT = Path(__file__).resolve().parent.parent\n"
                              'FOUND = list(ROOT.rglob("*.py"))\n',
        "tests/lists_two.py": top + 'A = list((ROOT / "tests" / "fixtures").iterdir())\n'
                                    'B = list((ROOT / "scripts").rglob("*.py"))\n',
    }
    names = [path[len("tests/"):-len(".py")] for path in helpers]
    suites = {f"tests/uses_{name}_test.py": f"import {name}\n" for name in names}
    with stand_in({**PROGRAM, **helpers, **suites}) as (repo, base):
        (repo / "scripts/brand_new.py").write_text("pass\n")
        got = picked(repo, base).taken
        for name in names:
            check(got.get(f"tests/uses_{name}_test.py", "").startswith("a guard: "), f"{name}: {sorted(stems(got))}")


def test_a_program_file_that_has_since_come_to_name_another_is_followed() -> None:
    with stand_in({**PROGRAM, "scripts/runs.py": "def use():\n    return 1\n"}) as (repo, recorded):
        base = commit(repo, {"scripts/runs.py": "import subprocess\nsubprocess.run(['scripts/middle.py'])\n"},
                      "runs now runs middle")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        got = picked(repo, base, records_of(recorded, runs_test=["scripts/runs.py"])).taken
        check("tests/runs_test.py" in got, f"it runs middle now, which leads to core: {sorted(stems(got))}")


def test_a_module_loaded_by_its_bare_name_is_used() -> None:
    loader = ("import importlib\ndef _import_it(name):\n    return importlib.import_module(f'scripts.{name}')\n")
    files = {
        "scripts/__init__.py": "", "scripts/by_wrapper.py": "A = 1\n", "scripts/in_a_loop.py": "B = 1\n",
        "scripts/by_dunder.py": "C = 1\n", "scripts/only_a_word.py": "D = 1\n",
        "scripts/pane.py": loader + "_x = _import_it('by_wrapper')\n",
        "scripts/loop.py": "import importlib\nfor name in ('in_a_loop',):\n    importlib.import_module(name)\n",
        "scripts/words.py": "KINDS = ('only_a_word',)\nimport importlib\nimportlib.import_module('scripts.pane')\n",
        "tests/pane_test.py": "from scripts import pane\n",
        "tests/loop_test.py": "from scripts import loop\n",
        "tests/dunder_test.py": "__import__('by_dunder')\n",
        "tests/words_test.py": "from scripts import words\n",
    }
    with stand_in(files) as (repo, base):
        for changed, suite in (("by_wrapper", "pane_test"), ("in_a_loop", "loop_test"), ("by_dunder", "dunder_test")):
            (repo / f"scripts/{changed}.py").write_text("A = 2\n")
            got = stems(picked(repo, base).taken)
            check(suite in got, f"{changed} is loaded by name: {sorted(got)}")
            git(repo, "checkout", "-q", "--", "scripts")
        (repo / "scripts/only_a_word.py").write_text("D = 2\n")
        check("words_test" not in picked(repo, base).taken and not stems(picked(repo, base).taken),
              "a word that is also a module's name, where nothing loads by a held name, is only a word")


def test_a_shell_path_that_starts_with_a_variable_is_named() -> None:
    files = {
        "scripts/deep/order.py": "A = 1\n", "scripts/journal.py": "B = 1\n", "scripts/data/one.sql": "select 1;\n",
        "scripts/migrate": '#!/bin/sh\npython3 "$SCRIPT_DIR/deep/order.py" x\n',
        "scripts/ctl": '#!/bin/sh\npython3 "${script_dir}/journal.py"\n',
        "scripts/apply": '#!/bin/sh\nfor f in "$root/scripts/data"; do :; done\n',
        "tests/migrate_test.sh": "#!/bin/sh\nscripts/migrate\n",
        "tests/ctl_test.sh": "#!/bin/sh\nscripts/ctl\n",
        "tests/apply_test.sh": "#!/bin/sh\nscripts/apply\n",
    }
    with stand_in(files) as (repo, base):
        for changed, suite in (("deep/order.py", "migrate_test"), ("journal.py", "ctl_test"),
                               ("data/one.sql", "apply_test")):
            (repo / "scripts" / changed).write_text("changed\n")
            got = stems(picked(repo, base).taken)
            check(got == {suite}, f"{changed}: {sorted(got)}")
            git(repo, "checkout", "-q", "--", "scripts")


def test_a_package_is_used_by_whoever_imports_a_module_of_it() -> None:
    files = {"scripts/pkg/__init__.py": "", "scripts/pkg/leaf.py": "A = 1\n", "scripts/alone.py": "B = 1\n",
             "tests/leaf_test.py": "import scripts.pkg.leaf\n", "tests/alone_test.py": "from scripts import alone\n"}
    with stand_in(files) as (repo, base):
        (repo / "scripts/pkg/__init__.py").write_text("raise SystemExit\n")
        got = stems(picked(repo, base).taken)
        check(got == {"leaf_test"}, f"{sorted(got)}")


def test_copying_a_folder_of_the_program_uses_every_file_in_it() -> None:
    top = "from pathlib import Path\nimport shutil\nROOT = Path(__file__).resolve().parents[1]\n"
    files = {**PROGRAM, "scripts/pkg/unnamed.py": "A = 1\n",
             "tests/copies_test.py": top + 'shutil.copytree(ROOT / "scripts" / "pkg", "x")\n',
             "tests/copies_fixtures_test.py": top + 'shutil.copytree(ROOT / "tests" / "pkg", "x")\n'}
    with stand_in(files) as (repo, base):
        (repo / "scripts/pkg/unnamed.py").write_text("A = 2\n")
        got = stems(picked(repo, base).taken)
        check("copies_test" in got and "copies_fixtures_test" not in got, f"{sorted(got)}")


def test_a_record_that_cannot_clear_a_suite_still_takes_it() -> None:
    files = {**PROGRAM, "tests/far_test.py": "pass\n",
             "tests/clones_test.py": 'import subprocess\nsubprocess.run(["git", "clone", str(ROOT), "x"])\n'}
    with stand_in(files) as (repo, recorded):
        base = commit(repo, {"tests/far_test.py": "PASS = 1\n"}, "far_test changed since")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        records = records_of(recorded, clones_test=["scripts/core.py"], far_test=["scripts/core.py"])
        records["tests/clones_test.py"]["git"] = True
        got = picked(repo, base, records).taken
        for name in ("clones_test", "far_test"):
            check(got.get(f"tests/{name}.py") == "opened core.py in an earlier sweep",
                  f"{name} opened it, and nothing it names says so: {got.get(f'tests/{name}.py')}")
        records = records_of(recorded, clones_test=["scripts/other.py"], far_test=["scripts/other.py"])
        check(not {"clones_test", "far_test"} & stems(picked(repo, base, records).taken),
              "what it opened has not changed")


def test_a_record_is_not_used_once_the_suite_or_a_helper_of_it_has_changed() -> None:
    with stand_in({**PROGRAM, "tests/far_test.py": "pass\n", "tests/helped_test.py": "import helpers\n",
                   "tests/helpers.py": "pass\n"}) as (repo, recorded):
        base = commit(repo, {"tests/far_test.py": "from scripts import middle\n",
                             "tests/helpers.py": "from scripts import middle\n"}, "they take up middle")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        records = records_of(recorded, far_test=["tests/far_test.py"], helped_test=["tests/helped_test.py"],
                             apart_test=["tests/apart_test.py"])
        got = picked(repo, base, records)
        check("tests/far_test.py" in got.taken, f"the suite changed since its record: {got.taken}")
        check("tests/helped_test.py" in got.taken, f"its helper changed since its record: {got.taken}")
        check("tests/apart_test.py" not in got.taken and got.recorded == 1, f"an unchanged one keeps its: {got.recorded}")


def test_a_program_file_that_has_since_come_to_use_another_is_followed() -> None:
    before = {**PROGRAM, "scripts/runs.py": "def use():\n    return 1\n", "scripts/leaf.py": "LEAF = 1\n"}
    with stand_in(before) as (repo, recorded):
        base = commit(repo, {"scripts/runs.py": "from scripts import middle\n"}, "runs now uses middle")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        got = picked(repo, base, records_of(recorded, runs_test=["scripts/runs.py"])).taken
        check(got.get("tests/runs_test.py") == "opened runs.py, which has since come to use middle.py",
              f"middle, unchanged and never opened, leads to core: {got}")
        records = records_of(recorded, runs_test=["scripts/runs.py", "scripts/middle.py"])
        check("tests/runs_test.py" not in picked(repo, base, records).taken,
              "it had already opened middle, and did not open core through it")
        git(repo, "checkout", "-q", "--", "scripts/core.py")
        base = commit(repo, {"scripts/runs.py": "from scripts import leaf\n"}, "runs now uses a leaf instead")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        check("tests/runs_test.py" not in picked(repo, base, records_of(recorded, runs_test=["scripts/runs.py"])).taken,
              "what it has come to use does not lead to core")


def test_a_program_file_changed_around_a_use_it_already_had_is_followed() -> None:
    lazy = "def use():\n    from scripts import core\n    return core.VALUE\n"
    with stand_in({**PROGRAM, "scripts/runs.py": lazy}) as (repo, recorded):
        base = commit(repo, {"scripts/runs.py": lazy + "use()\n"}, "runs now calls what it only defined")
        (repo / "scripts/core.py").write_text("VALUE = 2\n")
        got = picked(repo, base, records_of(recorded, runs_test=["scripts/runs.py"])).taken
        check(got.get("tests/runs_test.py") == f"opened runs.py when swept at {recorded[:8]}",
              f"the run it was watched in did not use what it uses now: {got}")


def test_a_new_data_file_is_not_given_to_whoever_reads_another_kind_beside_it() -> None:
    with stand_in({**PROGRAM, "scripts/db/notes.txt": "n\n"}) as (repo, base):
        (repo / "scripts/db/two.sql").write_text("select 2;\n")
        records = records_of(base, far_test=["scripts/db/notes.txt"])
        check("tests/far_test.py" not in picked(repo, base, records).taken, "it reads the text, not the SQL")


def test_a_merge_is_followed_by_its_first_parent() -> None:
    with stand_in({"a": "1"}) as (repo, base):
        git(repo, "checkout", "-q", "-b", "side")
        side = commit(repo, {"b": "2"}, "on the side")
        git(repo, "checkout", "-q", "-")
        main_line = commit(repo, {"c": "3"}, "on the line")
        git(repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
        merge = git(repo, "rev-parse", "HEAD")
        got = sweep_trace.commits_since(repo, base)
        check(got == [main_line, merge], f"first parents only, not {side[:8]}: {got}")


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


def test_a_run_whose_watch_lost_events_is_not_recorded() -> None:
    class Watch:
        def __init__(self, tree) -> None:
            self.lost = tree == Path("lost")

        def reads(self):
            return None if self.lost else {"files": ["a"], "git": False}

        def close(self) -> None:
            pass

    class Trees:
        def __init__(self, name: str) -> None:
            self.name = name

        @contextlib.contextmanager
        def one(self):
            yield Path(self.name)

    cache = Path(tempfile.mkdtemp(prefix="sweep-pick-records."))
    try:
        records = cache / "reads.json"
        with mock.patch.object(sweep_trace, "ReadWatch", Watch), contextlib.redirect_stdout(io.StringIO()):
            for name, tree in (("kept", "here"), ("lost", "lost"), ("later", "here")):
                recorder = sweep_trace.Recorder(records, "c" * 40, Trees(tree), lambda plan, _tree, _watch: plan,
                                                lambda _result: True)
                recorder.run(types.SimpleNamespace(suite=f"tests/{name}_test.py"))
                recorder.save()
        got = sorted(sweep_trace.load_records(records))
        check(got == ["tests/kept_test.py", "tests/later_test.py"],
              f"what was not watched whole is not recorded, and a run keeps what earlier runs recorded: {got}")
    finally:
        shutil.rmtree(cache, ignore_errors=True)


def test_the_time_to_expect_counts_the_jobs_and_the_longest() -> None:
    pick = sweep_pick.Pick({f"tests/{n}_test.py": "changed" for n in "abc"}, 3, {"x": "M"}, 0, 0)
    seconds = {f"tests/{n}_test.py": 120.0 for n in "abc"}

    def said(jobs: int) -> str:
        return next(line for line in sweep_trace.describe(pick, seconds=seconds, jobs=jobs, untimed=60.0) if " min at " in line)

    check("about 2 min at 3 jobs" in said(3) and "about 6 min at 1 jobs" in said(1), f"{said(3)} / {said(1)}")
    check("about 2 min at 8 jobs" in said(8), f"never less than the longest suite: {said(8)}")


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
            done = sweep(repo, cache, "--wide", "value_test")
            check(done.returncode == 2 and "--wide goes with --affected" in done.stderr, done.stderr)
            commit(repo, {"scripts/middle.py": "from scripts import core\n",
                          "tests/reach_test.py": "from scripts import middle\n"}, "reach_test only reaches core")
            (repo / "scripts/core.py").write_text("VALUE = 3\n")
            done = sweep(repo, cache, "--affected", "--against", "HEAD", "--list")
            check("takes value_test" in done.stdout and "takes reach_test" not in done.stdout
                  and "1 more suites only open these files" in done.stdout, f"{done.stdout}{done.stderr}")
            done = sweep(repo, cache, "--affected", "--against", "HEAD", "--list", "--wide")
            check("takes reach_test: reaches core.py (from middle.py)" in done.stdout
                  and "more suites only open" not in done.stdout, f"--wide is passed on: {done.stdout}{done.stderr}")
            git(repo, "reset", "-q", "--hard", "HEAD~1")
            (repo / "scripts/core.py").write_text("VALUE = 1\n")
            done = sweep(repo, cache, "--since", base)
            check(done.returncode != 0 and "committed tree" in done.stderr, f"a dirty tree is not recorded: {done.stderr}")
            git(repo, "checkout", "-q", "--", "scripts/core.py")
            done = sweep(repo, cache, "--since", base, "value_test")
            check(done.returncode == 2 and "--since sweeps everything" in done.stderr, done.stderr)
    finally:
        shutil.rmtree(cache, ignore_errors=True)


def test_since_traces_each_broken_suite_to_its_own_commit() -> None:
    head = "from pathlib import Path\nimport sys\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n" \
           "from scripts import core\n"
    core = "A = {}\nB = {}\nM = '{}'\n"
    files = {"scripts/__init__.py": "", "scripts/core.py": core.format(1, 1, "one"), "scripts/other.py": "O = 1\n",
             "tests/a_test.py": head + "assert core.A == 1, 'a is wrong'\n",
             "tests/redbase_test.py": head + "raise SystemExit('red: ' + core.M)\n",
             "tests/ok_test.py": "pass\n"}
    cache = Path(tempfile.mkdtemp(prefix="sweep-pick-cache."))
    try:
        with stand_in(files) as (repo, base):
            broke = {
                "a_test": commit(repo, {"scripts/core.py": core.format(2, 1, "one"),
                                        "tests/later_test.py": head + "assert core.B == 1, 'later is wrong'\n"},
                                 "breaks a, adds later_test"),
                "redbase_test": commit(repo, {"scripts/core.py": core.format(2, 1, "two")}, "redbase fails otherwise"),
                "later_test": commit(repo, {"scripts/core.py": core.format(2, 2, "two")}, "breaks later"),
                "born_test": commit(repo, {"tests/born_test.py": "raise SystemExit('born red')\n"}, "adds born, red"),
            }
            commit(repo, {"scripts/other.py": "O = 2\n"}, "harmless")
            done = sweep(repo, cache, "--since", base, "--out", str(cache / "out"))
            for name, at in broke.items():
                line = f"sweep: {name} was broken by {git(repo, 'log', '-1', '--format=%h %s', at)}"
                check(line in done.stdout.splitlines(), f"{name}: {done.stdout[-1500:]}{done.stderr[-500:]}")
            check(done.stdout.count(" was broken by ") == 4, done.stdout[-1500:])

            git(repo, "checkout", "-q", "-b", "side", base)
            aside = commit(repo, {"scripts/other.py": "O = 3\n"}, "not behind")
            git(repo, "checkout", "-q", "-")
            done = sweep(repo, cache, "--since", aside)
            check(done.returncode != 0 and "is not behind HEAD" in done.stderr, f"{done.stdout}{done.stderr}")

            done = sweep(repo, cache, "--affected", "--against", base, "--list")
            check("sweep: takes a_test: imports or names core.py" in done.stdout,
                  f"the change since the commit given to --against, not since HEAD: {done.stdout}{done.stderr}")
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
