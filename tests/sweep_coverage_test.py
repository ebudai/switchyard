#!/usr/bin/env python3
"""Unit tests for per-function Python/SQL recording and by-function picking (SYRD-1261)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import sweep  # noqa: E402
import sweep_coverage  # noqa: E402
import sweep_pick  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")


def _commit_all(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_python_recording_across_subprocess_env_i_and_isolated_mode() -> None:
    """In bwrap, sys.monitoring records functions in the suite AND in `env -i python3 -I -B` subprocesses."""
    if not shutil.which("bwrap"):
        return
    with tempfile.TemporaryDirectory(prefix="sweep-cov-test.") as td:
        root = Path(td) / "repo"
        root.mkdir()
        (root / "scripts").mkdir()
        (root / "tests").mkdir()
        (root / "scripts" / "helper.py").write_text(
            "def used_in_child():\n"
            "    return 42\n\n"
            "def unused_in_child():\n"
            "    return 0\n\n"
            "if __name__ == '__main__':\n"
            "    print(used_in_child())\n",
            encoding="utf-8",
        )
        (root / "tests" / "sample_test.py").write_text(
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            "helper = Path(__file__).resolve().parents[1] / 'scripts' / 'helper.py'\n"
            "done = subprocess.run(['env', '-i', 'PATH=/usr/bin:/bin', sys.executable, '-I', '-B', str(helper)],\n"
            "                      capture_output=True, text=True, check=True)\n"
            "assert done.stdout.strip() == '42', done.stdout\n",
            encoding="utf-8",
        )
        out = Path(td) / "logs"
        out.mkdir()
        cov: dict[str, object] = {}
        p = sweep.plan("sample_test", sandbox=True, root=root)
        assert p.where == "sandbox", p
        res = sweep.run_suite(p, root=root, out=out, timeout=60, record_functions=cov)
        assert res.status == "PASS", (res.status, res.log.read_text(encoding="utf-8", errors="replace"))
        py = cov.get("python", {})
        assert isinstance(py, dict)
        helper_funcs = py.get("scripts/helper.py", [])
        assert "used_in_child" in helper_funcs, helper_funcs
        assert "unused_in_child" not in helper_funcs, helper_funcs


def test_sql_function_parsing_and_inlining_expansion() -> None:
    """SQL parser distinguishes LANGUAGE plpgsql vs inlineable LANGUAGE sql and expands inlined callers."""
    schema = """
-- Table DDL
CREATE TABLE ticket_board.items (id int);

CREATE OR REPLACE FUNCTION ticket_board.is_active(x int)
RETURNS boolean
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT x > 0;
$$;

CREATE OR REPLACE FUNCTION ticket_board.check_item(x int)
RETURNS boolean
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN ticket_board.is_active(x);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.sec_helper(x int)
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
AS $$
    SELECT x > 1;
$$;
"""
    funcs = sweep_coverage.parse_sql_functions(schema)
    by_name = {f.name: f for f in funcs}
    assert set(by_name) == {"ticket_board.is_active", "ticket_board.check_item", "ticket_board.sec_helper"}
    assert by_name["ticket_board.is_active"].may_be_inlined is True
    assert by_name["ticket_board.check_item"].may_be_inlined is False
    assert by_name["ticket_board.sec_helper"].may_be_inlined is False

    # Suppose PG inlined is_active so only check_item was recorded in pg_stat_user_functions.
    recorded = {"ticket_board.check_item"}
    effective, unrecorded = sweep_coverage.expand_sql_targets({"ticket_board.is_active"}, funcs, recorded)
    assert effective == {"ticket_board.check_item"}, (effective, unrecorded)
    assert not unrecorded

    report = sweep_coverage.inlined_sql_report(schema, recorded)
    assert report["inlined_not_counted"] == ["ticket_board.is_active"], report


def test_pick_by_function_narrows_and_keeps_safeguards() -> None:
    """By-function pick narrows to suites running the changed function, catches subprocess-only callers,
    keeps text-readers and guards, and falls back on module-level changes."""
    with tempfile.TemporaryDirectory(prefix="sweep-pick-fn.") as td:
        root = Path(td)
        _init_repo(root)
        (root / "scripts").mkdir()
        (root / "tests").mkdir()
        (root / "scripts" / "mod.py").write_text(
            "CONST = 1\n\n"
            "def alpha():\n"
            "    return 1\n\n"
            "def beta():\n"
            "    return 2\n",
            encoding="utf-8",
        )
        # Suite A names mod.py and runs alpha()
        (root / "tests" / "a_test.py").write_text("import scripts.mod as m\nassert m.alpha() == 1\n", encoding="utf-8")
        # Suite B names mod.py and runs beta()
        (root / "tests" / "b_test.py").write_text("import scripts.mod as m\nassert m.beta() == 2\n", encoding="utf-8")
        # Suite C does NOT name mod.py (calls it through a subprocess) and runs alpha()
        (root / "tests" / "c_test.py").write_text("assert True\n", encoding="utf-8")
        # Suite D reads mod.py as text without running it
        (root / "tests" / "d_test.py").write_text(
            "from pathlib import Path\nassert 'alpha' in (Path(__file__).parents[1] / 'scripts' / 'mod.py').read_text()\n",
            encoding="utf-8",
        )
        base = _commit_all(root, "base")

        func_records = {
            "tests/a_test.py": {"commit": base, "python": {"scripts/mod.py": ["<module>", "alpha"]}, "sql": []},
            "tests/b_test.py": {"commit": base, "python": {"scripts/mod.py": ["<module>", "beta"]}, "sql": []},
            "tests/c_test.py": {"commit": base, "python": {"scripts/mod.py": ["<module>", "alpha"]}, "sql": []},
            "tests/d_test.py": {"commit": base, "python": {}, "sql": []},
        }
        read_records = {
            "tests/a_test.py": {"commit": base, "files": ["scripts/mod.py"], "git": False},
            "tests/b_test.py": {"commit": base, "files": ["scripts/mod.py"], "git": False},
            "tests/c_test.py": {"commit": base, "files": ["scripts/mod.py"], "git": False},
            "tests/d_test.py": {"commit": base, "files": ["scripts/mod.py"], "git": False},
        }
        suites = ["tests/a_test.py", "tests/b_test.py", "tests/c_test.py", "tests/d_test.py"]

        # 1. Function-only change in alpha(): picks a_test (ran alpha), c_test (subprocess ran alpha!),
        #    d_test (reads mod.py without running it), and DROPS b_test (only ran beta).
        (root / "scripts" / "mod.py").write_text(
            "CONST = 1\n\n"
            "def alpha():\n"
            "    return 10\n\n"
            "def beta():\n"
            "    return 2\n",
            encoding="utf-8",
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/a_test.py" in fp.taken, fp.taken
        assert "tests/c_test.py" in fp.taken, fp.taken
        assert "tests/d_test.py" in fp.taken, fp.taken
        assert "tests/b_test.py" not in fp.taken, fp.taken
        # Today's pick misses c_test!
        assert "tests/c_test.py" not in fp.today.taken, fp.today.taken

        # 2. Module-level change (CONST = 2): falls back to today's file rule -> picks b_test too!
        (root / "scripts" / "mod.py").write_text(
            "CONST = 2\n\n"
            "def alpha():\n"
            "    return 1\n\n"
            "def beta():\n"
            "    return 2\n",
            encoding="utf-8",
        )
        fp2 = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/a_test.py" in fp2.taken, fp2.taken
        assert "tests/b_test.py" in fp2.taken, fp2.taken
        assert "tests/d_test.py" in fp2.taken, fp2.taken
        assert "scripts/mod.py" in fp2.analysis.fallback_files, fp2.analysis


def test_pick_by_function_edge_cases() -> None:
    """Covers Audit findings 3a-3e: new override methods, import+function edits, default args/decorators,
    suites that inspect source/pg_get_functiondef while also running code, and changed suite files imported by others."""
    with tempfile.TemporaryDirectory(prefix="sweep-pick-edges.") as td:
        root = Path(td)
        _init_repo(root)
        (root / "scripts").mkdir()
        (root / "scripts" / "ticket_board").mkdir()
        (root / "tests").mkdir()
        base_mod = (
            "import json\n"
            "from os import path\n\n"
            "def dec(fn):\n"
            "    return fn\n\n"
            "class Base:\n"
            "    def hello(self):\n"
            "        return 1\n\n"
            "class Sub(Base):\n"
            "    def other(self):\n"
            "        return 2\n\n"
            "@dec\n"
            "def alpha(x=1):\n"
            "    return path.sep\n\n"
            "def beta():\n"
            "    return json.dumps(1)\n"
        )
        (root / "scripts" / "mod.py").write_text(base_mod, encoding="utf-8")
        base_sql = (
            "CREATE OR REPLACE FUNCTION ticket_board.fn_a() RETURNS int LANGUAGE plpgsql AS $$\n"
            "BEGIN RETURN 1; END;\n$$;\n"
            "CREATE OR REPLACE FUNCTION ticket_board.fn_b() RETURNS int LANGUAGE plpgsql AS $$\n"
            "BEGIN RETURN 2; END;\n$$;\n"
        )
        (root / "scripts" / "ticket_board" / "schema.sql").write_text(base_sql, encoding="utf-8")
        (root / "tests" / "a_test.py").write_text(
            "import scripts.mod as m\nassert m.Sub().hello() == 1\nassert m.alpha()\n", encoding="utf-8"
        )
        (root / "tests" / "b_test.py").write_text(
            "import inspect, scripts.mod as m\nassert m.beta()\nassert 'alpha' in inspect.getsource(m.alpha)\n",
            encoding="utf-8",
        )
        (root / "tests" / "sql_inspect_test.py").write_text(
            "from pathlib import Path\n"
            "SCHEMA = Path(__file__).parents[1] / 'scripts' / 'ticket_board' / 'schema.sql'\n"
            "SQL = \"SELECT pg_get_functiondef('ticket_board.fn_a()'::regprocedure)\"\n",
            encoding="utf-8",
        )
        (root / "tests" / "helper_suite_test.py").write_text(
            "class Board:\n"
            "    def act(self):\n"
            "        return 1\n\n"
            "def test_private():\n"
            "    assert Board().act() == 1\n",
            encoding="utf-8",
        )
        (root / "tests" / "caller_test.py").write_text(
            "import helper_suite_test as h\nassert h.Board().act() == 1\n", encoding="utf-8"
        )
        # 3d (SQL text reader). Suite that runs SQL AND reads schema.sql text naming fn_a (without pg_proc/pg_get_functiondef)
        (root / "tests" / "sql_text_reader_test.py").write_text(
            "from pathlib import Path\n"
            "SCHEMA = (Path(__file__).parents[1] / 'scripts' / 'ticket_board' / 'schema.sql').read_text()\n"
            "assert 'fn_a' in SCHEMA\n",
            encoding="utf-8",
        )
        (root / "tests" / "sql_loader_only_test.py").write_text(
            "from pathlib import Path\n"
            "SCHEMA = (Path(__file__).parents[1] / 'scripts' / 'ticket_board' / 'schema.sql').read_text()\n"
            "assert 'CREATE' in SCHEMA\n",
            encoding="utf-8",
        )
        base = _commit_all(root, "base")

        func_records = {
            "tests/a_test.py": {
                "commit": base,
                "python": {"scripts/mod.py": ["<module>", "Base", "Sub", "Base.hello", "alpha"]},
                "sql": ["ticket_board.fn_a"],
            },
            "tests/b_test.py": {
                "commit": base,
                "python": {"scripts/mod.py": ["<module>", "Base", "Sub", "beta"]},
                "sql": [],
            },
            "tests/c_subproc_test.py": {
                "commit": base,
                "python": {"scripts/mod.py": ["<module>", "alpha"]},
                "sql": [],
            },
            "tests/sql_inspect_test.py": {
                "commit": base,
                "python": {},
                "sql": ["ticket_board.fn_b"],  # ran fn_b, inspects fn_a via pg_get_functiondef
            },
            "tests/sql_text_reader_test.py": {
                "commit": base,
                "python": {},
                "sql": ["ticket_board.fn_b"],  # ran fn_b, reads schema.sql text naming fn_a
            },
            "tests/sql_loader_only_test.py": {
                "commit": base,
                "python": {},
                "sql": ["ticket_board.fn_b"],  # ran fn_b, reads schema.sql only to load it
            },
            "tests/helper_suite_test.py": {
                "commit": base,
                "python": {"tests/helper_suite_test.py": ["<module>", "Board", "Board.act", "test_private"]},
                "sql": [],
            },
            "tests/caller_test.py": {
                "commit": base,
                "python": {"tests/helper_suite_test.py": ["<module>", "Board", "Board.act"]},
                "sql": [],
            },
        }
        (root / "tests" / "c_subproc_test.py").write_text("assert True\n", encoding="utf-8")
        base = _commit_all(root, "add_subproc")
        for rec in func_records.values():
            rec["commit"] = base
        read_records = {s: {"commit": base, "files": [s], "git": False} for s in func_records}
        suites = sorted(func_records)

        # 3a. New override method added to Sub in existing file -> fallback to file rule (picks a_test)
        (root / "scripts" / "mod.py").write_text(
            base_mod.replace("        return 2\n", "        return 2\n\n    def hello(self):\n        return 9\n"),
            encoding="utf-8",
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/a_test.py" in fp.taken, fp.taken

        # 3b + Audit R2 #1: Import line removed together with alpha() edit -> keeps BOTH file rule (b_test)
        # AND function hits (c_subproc_test, which does not name mod.py but ran alpha()).
        (root / "scripts" / "mod.py").write_text(
            base_mod.replace("from os import path\n", "").replace("return path.sep", "return '/'"),
            encoding="utf-8",
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/a_test.py" in fp.taken and "tests/b_test.py" in fp.taken, fp.taken
        assert "tests/c_subproc_test.py" in fp.taken, fp.taken

        # 3c. Default argument / decorator changed -> fallback to file rule (picks both a_test and b_test)
        (root / "scripts" / "mod.py").write_text(
            base_mod.replace("def alpha(x=1):", "def alpha(x=UNDEFINED):"), encoding="utf-8"
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/b_test.py" in fp.taken, fp.taken
        (root / "scripts" / "mod.py").write_text(
            base_mod.replace("@dec\n", "@other_dec\n"), encoding="utf-8"
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/b_test.py" in fp.taken, fp.taken

        # 3d (Python). Function-only edit in alpha() still picks b_test because b_test calls inspect.getsource
        (root / "scripts" / "mod.py").write_text(
            base_mod.replace("return path.sep", "return '/'"), encoding="utf-8"
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/b_test.py" in fp.taken, fp.taken
        (root / "scripts" / "mod.py").write_text(base_mod, encoding="utf-8")

        # 3d (SQL). Function-only edit in fn_a() still picks sql_inspect_test (pg_get_functiondef) AND
        # sql_text_reader_test (reads schema.sql text naming fn_a), while dropping sql_loader_only_test.
        (root / "scripts" / "ticket_board" / "schema.sql").write_text(
            base_sql.replace("RETURN 1;", "RETURN 10;"), encoding="utf-8"
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/sql_inspect_test.py" in fp.taken, fp.taken
        assert "tests/sql_text_reader_test.py" in fp.taken, fp.taken
        assert "tests/sql_loader_only_test.py" not in fp.taken, fp.taken
        (root / "scripts" / "ticket_board" / "schema.sql").write_text(base_sql, encoding="utf-8")

        # 3e. Changed helper function in a suite file picks other suites that ran it; private test edit does not.
        (root / "tests" / "helper_suite_test.py").write_text(
            "class Board:\n"
            "    def act(self):\n"
            "        return 99\n\n"
            "def test_private():\n"
            "    assert Board().act() == 1\n",
            encoding="utf-8",
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/caller_test.py" in fp.taken, fp.taken
        (root / "tests" / "helper_suite_test.py").write_text(
            "class Board:\n"
            "    def act(self):\n"
            "        return 1\n\n"
            "def test_private():\n"
            "    assert Board().act() == 2\n",
            encoding="utf-8",
        )
        fp = sweep_coverage.pick_by_function(root, base, suites, func_records, read_records)
        assert "tests/helper_suite_test.py" in fp.taken, fp.taken
        assert "tests/caller_test.py" not in fp.taken, fp.taken


def test_default_sweep_unchanged_without_new_flags() -> None:
    """Without --by-function or --record-functions, sweep CLI behavior and argument checks are unchanged."""
    done = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "sweep.py"), "--by-function", "--all"],
        capture_output=True, text=True,
    )
    assert done.returncode == 2, (done.returncode, done.stderr)
    assert "--by-function goes with --affected" in done.stderr, done.stderr


def main() -> int:
    test_python_recording_across_subprocess_env_i_and_isolated_mode()
    test_sql_function_parsing_and_inlining_expansion()
    test_pick_by_function_narrows_and_keeps_safeguards()
    test_pick_by_function_edge_cases()
    test_default_sweep_unchanged_without_new_flags()
    print("OK: sweep_coverage_test (5 checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
