#!/usr/bin/env python3
"""SYRD-815: `tests/sweep.py` runs each suite where it can work, cold, and says where and why.

Fake suites in a temporary tree stand in for real ones; the declared lists are the real ones.
"""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sweep  # noqa: E402
import sweep_requirements  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def test_every_declared_suite_exists() -> None:
    host = [s for suites in sweep_requirements.HOST_ONLY.values() for s in suites]
    load = list(sweep_requirements.LOAD_SENSITIVE)
    explicit = list(sweep_requirements.EXPLICIT_ONLY)
    required = [s for suites in sweep_requirements.REQUIRES.values() for s in suites]
    declared = [*host, *load, *explicit, *required]
    missing = [s for s in declared if not (HERE / f"{s}.py").exists() and not (HERE / f"{s}.sh").exists()]
    empty_reasons = [s for s, reason in sweep_requirements.EXPLICIT_ONLY.items() if not reason.strip()]
    dup_req = {req: len(suites) - len(set(suites)) for req, suites in sweep_requirements.REQUIRES.items()
               if len(suites) != len(set(suites))}
    unprobed = sorted(set(sweep_requirements.REQUIRES) - set(sweep.REQUIREMENT_PROBES))
    # Once in each list: a suite may need the host and be load-sensitive there too (uat_panel_browser_test, SYRD-976),
    # or need the host when named explicitly while excluded from --all (vm_kit_test, SYRD-1041).
    check(not missing and not empty_reasons and not dup_req and not unprobed
          and len(host) == len(set(host)) and len(load) == len(set(load)),
          f"every declared suite is a suite of this tree, declared once, with non-empty exclusion reasons and "
          f"probed requirements: missing={missing} empty={empty_reasons} dup_req={dup_req} unprobed={unprobed}")
    check("vm_kit_test" in sweep_requirements.EXPLICIT_ONLY,
          "vm_kit_test is excluded from --all with a declared reason")
    map_auto_suites = {
        p.stem for p in HERE.iterdir()
        if p.is_file() and p.name.endswith(("_test.py", "_test.sh"))
        and p.stem != "sweep_test" and "--map-auto" in p.read_text(encoding="utf-8", errors="replace")
    }
    declared_ns = set(sweep_requirements.REQUIRES["a second uid in a user namespace"])
    check(map_auto_suites <= declared_ns and map_auto_suites <= set(sweep_requirements.HOST_ONLY["user namespaces"]),
          f"every suite using --map-auto is declared in REQUIRES and HOST_ONLY: missing {sorted(map_auto_suites - declared_ns)}")


def test_a_suite_isolating_in_main_imports_only_the_standard_library_first() -> None:
    import ast

    loose = {}
    for name in sweep_requirements.ISOLATES_IN_MAIN:
        tree = ast.parse((HERE / f"{name}.py").read_text(encoding="utf-8"))
        imported = [alias.name for node in tree.body if isinstance(node, ast.Import) for alias in node.names]
        imported += [node.module or "." for node in tree.body if isinstance(node, ast.ImportFrom)]
        main = next((node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"), None)
        calls = main is not None and any(isinstance(node, ast.Call) and ast.unparse(node.func) == "live_boundary.isolate"
                                         for node in ast.walk(main))
        extra = [n for n in imported if n.split(".")[0] not in sys.stdlib_module_names]
        if extra or not calls:
            loose[name] = {"module-level imports beyond the standard library": extra, "main() isolates": calls}
    check(not loose and set(sweep_requirements.ISOLATES_IN_MAIN) <= {p.stem for p in HERE.glob("*_test.py")},
          f"a suite declared to isolate in main() exists, imports only the standard library at module level, and "
          f"calls isolate() in main() (SYRD-820): {loose}")


def test_each_suite_is_planned_where_it_can_work() -> None:
    host = sweep.plan("tests/board_ui_delegation_test.py", bwrap="/usr/bin/bwrap")
    check((host.where, host.why) == ("host", "needs user namespaces"), f"a declared suite runs on the host: {host}")
    plain = sweep.plan("schema_test", bwrap="/usr/bin/bwrap")
    check((plain.suite, plain.where, plain.why) == ("tests/schema_test.py", "sandbox", ""),
          f"any other runs in the sandbox, named however it was given: {plain}")
    check(sweep.plan("schema_test", sandbox=False, bwrap="/usr/bin/bwrap").where == "host"
          and sweep.plan("schema_test", bwrap="").why == "bwrap is not installed",
          "--no-sandbox, or no bwrap, runs it on the host and says so")


def _tree(suites: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="sweep-tree."))
    (root / "tests").mkdir()
    for name, body in suites.items():
        (root / "tests" / f"{name}.py").write_text(body)
    return root


def test_the_host_environment_is_cold_and_traversable() -> None:
    root = _tree({"isolating_test": "import live_boundary; live_boundary.isolate()\n", "plain_test": "pass\n",
                  "mentioning_test": "# live_boundary.isolate() is what a pane run needs\npass\n",
                  "late_test": "import scripts.team_launcher as tl\nimport live_boundary\nlive_boundary.isolate()\n"})
    scratch = sweep._scratch()
    pane = {"TICKET_BOARD_PANE_SESSION_DIR": "/live/sessions", "TICKET_BOARD_PANE_STATE_DIR": "/live/state",
            "TICKET_BOARD_SOCKET": "/live/socket", "PGU_TICKET_BOARD_PANE_TARGET": "p:0.0"}
    try:
        with mock.patch.dict(os.environ, pane):
            isolating = sweep.host_env(sweep.Plan("tests/isolating_test.py", "host", "x"), scratch, root)
            plain = sweep.host_env(sweep.Plan("tests/plain_test.py", "host", "x"), scratch, root)
        check(isolating["HOME"] == "" and not any(k.startswith("XDG_") for k in isolating)
              and isolating.get("TICKET_BOARD_PANE_SESSION_DIR") == "/live/sessions"
              and isolating.get("TICKET_BOARD_PANE_STATE_DIR") == "/live/state"
              and "TICKET_BOARD_SOCKET" not in isolating,
              f"a suite that isolates itself gets no HOME, so it makes its own root, and only the live pane's two "
              f"store names, which isolate() reads and removes: {isolating}")
        for name in ("mentioning_test", "late_test"):
            with mock.patch.dict(os.environ, pane):
                env = sweep.host_env(sweep.Plan(f"tests/{name}.py", "host", "x"), scratch, root)
            check(env["HOME"] == str(scratch / "home") and not any(k.startswith("TICKET_BOARD") for k in env),
                  f"{name}: a suite that only mentions isolate(), or calls it after a production import, is no "
                  f"isolating suite: a disposable HOME and no live store name (SYRD-820): {env}")
        check(plain["HOME"] == str(scratch / "home") and not any(k.startswith(("TICKET_BOARD", "PGU_")) for k in plain)
              and set(plain) == {"PATH", "LANG", "PYTHONDONTWRITEBYTECODE", "HOME", "XDG_CONFIG_HOME",
                                 "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "TMPDIR"},
              f"any other gets a disposable HOME and nothing of the pane: {plain}")
        modes = {name: stat.S_IMODE((scratch / name).stat().st_mode) for name in ("", "tmp", "home")}
        check(modes == {"": 0o711, "tmp": 0o1777, "home": 0o700},
              f"another uid can reach the run's temporary directory, and only that: {modes}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


def test_the_sandbox_is_closed() -> None:
    scratch = Path("/tmp/sweep.x")
    argv = sweep.sandbox_argv(sweep.Plan("tests/a_test.py", "sandbox", ""), scratch, Path("/tree"), bwrap="bwrap")
    joined = " ".join(argv)
    check(all(part in joined for part in ("--ro-bind / /", "--tmpfs /run", "--tmpfs /tmp", "--unshare-net",
                                          "--unshare-pid", "--die-with-parent", "--bind /tree /tree", "env -i"))
          and "TICKET_BOARD" not in joined and argv[-2:] == ["-B", "tests/a_test.py"],
          f"the sandbox: read-only host, private /tmp and /run, no network, nothing of the pane: {argv}")


def test_a_sweep_reports_each_suite_and_retries_only_the_declared() -> None:
    root = _tree({
        "green_test": "print('green_test: ok')\n",
        "red_test": "raise SystemExit(1)\n",
        "flaky_test": "import os, pathlib\nmark = pathlib.Path(__file__).with_suffix('.seen')\n"
                      "first = not mark.exists(); mark.touch()\nraise SystemExit(1 if first else 0)\n",
        "flaky_undeclared_test": "import os, pathlib\nmark = pathlib.Path(__file__).with_suffix('.seen')\n"
                                 "first = not mark.exists(); mark.touch()\nraise SystemExit(1 if first else 0)\n",
        "env_test": "import os\nprint(sorted(k for k in os.environ if k.startswith(('TICKET_BOARD', 'PGU_'))))\n",
    })
    out = root / "logs"
    printed = io.StringIO()
    try:
        with mock.patch.object(sweep_requirements, "LOAD_SENSITIVE", ("flaky_test",)), \
                mock.patch.dict(os.environ, {"TICKET_BOARD_PANE_STATE_DIR": "/live/state"}), \
                contextlib.redirect_stdout(printed):
            code = sweep.main(["--root", str(root), "--out", str(out), "--jobs", "2", "green_test", "red_test",
                               "flaky_test", "flaky_undeclared_test", "env_test"])
        lines = {line.split()[0]: line.split()[1] for line in printed.getvalue().splitlines()
                 if not line.startswith("sweep:")}
        check(lines == {"green_test": "PASS", "red_test": "FAIL", "flaky_test": "PASS-ON-RETRY",
                        "flaky_undeclared_test": "FAIL", "env_test": "PASS"} and code == 1,
              f"each suite is reported, a declared load-sensitive one retried alone, and the sweep fails on a red: "
              f"{printed.getvalue()} exit {code}")
        check((out / "flaky_test.retry.log").exists() and "retried alone" in (out / "flaky_test.log").read_text(),
              "the retry keeps its own log and the first run's says it was retried")
        check("[]" in (out / "env_test.log").read_text(), "no pane variable reaches a suite that does not isolate itself")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_it_never_runs_as_root() -> None:
    with mock.patch.object(sweep.os, "geteuid", lambda: 0):
        try:
            sweep.main(["green_test"])
            outcome = "ran"
        except SystemExit as exc:
            outcome = str(exc)
    check("refusing to run as root" in outcome, f"the sweep refuses root: {outcome}")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    return done.stdout.strip()


def _init_git_repo(files: dict[str, str]) -> tuple[Path, str]:
    repo = Path(tempfile.mkdtemp(prefix="sweep-git."))
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Sweep Test")
    _git(repo, "config", "user.email", "sweep-test@example.invalid")
    for rel, body in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> tuple[str, str]:
    for rel, body in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")


def test_all_discovers_py_and_sh_and_reports_exclusions() -> None:
    root = Path(tempfile.mkdtemp(prefix="sweep-all."))
    out = Path(tempfile.mkdtemp(prefix="sweep-all-logs."))
    try:
        (root / "tests").mkdir()
        (root / "tests" / "alpha_test.py").write_text("print('alpha ok')\n", encoding="utf-8")
        (root / "tests" / "beta_test.sh").write_text("#!/usr/bin/env bash\necho beta ok\n", encoding="utf-8")
        (root / "tests" / "helper.py").write_text("raise SystemExit(9)\n", encoding="utf-8")
        (root / "tests" / "explicit_only_test.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
        printed = io.StringIO()
        with mock.patch.object(sweep_requirements, "EXPLICIT_ONLY",
                               {"explicit_only_test": "only makes sense when named explicitly"}), \
                contextlib.redirect_stdout(printed):
            code = sweep.main(["--root", str(root), "--out", str(out), "--jobs", "2", "--all"])
        text = printed.getvalue()
        suite_lines = {line.split()[0]: line.split()[1] for line in text.splitlines()
                       if not line.startswith("sweep:")}
        check(code == 0 and suite_lines == {"alpha_test": "PASS", "beta_test": "PASS"},
              f"--all runs every *_test.py and *_test.sh except declared exclusions and ignores helpers: {text} rc={code}")
        check("sweep: excluded (1):" in text
              and "sweep:   explicit_only_test: only makes sense when named explicitly" in text,
              f"the summary prints each excluded suite and its reason: {text}")
        # Naming an excluded suite explicitly still runs it.
        explicit_out = io.StringIO()
        with mock.patch.object(sweep_requirements, "EXPLICIT_ONLY",
                               {"explicit_only_test": "only makes sense when named explicitly"}), \
                contextlib.redirect_stdout(explicit_out):
            explicit_code = sweep.main(["--root", str(root), "--out", str(out), "--jobs", "1", "explicit_only_test"])
        check(explicit_code == 1 and "explicit_only_test FAIL" in explicit_out.getvalue(),
              f"naming an explicit-only suite directly still runs it: {explicit_out.getvalue()} rc={explicit_code}")
        # Argument validation: --all and named suites are mutually exclusive, and one is required.
        for bad in ([], ["--all", "alpha_test"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    sweep.main(bad)
                    exited = None
                except SystemExit as exc:
                    exited = exc.code
            check(exited == 2, f"bad args {bad!r} exit 2: {exited} {err.getvalue()}")
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)


def test_against_classifies_all_four_results_and_exit_status() -> None:
    repo, base_sha = _init_git_repo({
        "tests/green_test.py": "print('ok')\n",
        "tests/shell_green_test.sh": "#!/usr/bin/env bash\nexit 0\n",
        "tests/broken_test.py": "raise SystemExit(0)\n",
        "tests/also_red_test.py": "raise SystemExit(1)\n",
        "tests/flaky_test.py": "raise SystemExit(0)\n",
        "tests/explicit_only_test.py": "raise SystemExit(1)\n",
    })
    cand_sha, cand_tree = _commit_files(repo, {
        "tests/broken_test.py": "raise SystemExit(1)\n",
        "tests/flaky_test.py": (
            "import pathlib\n"
            "mark = pathlib.Path(__file__).with_suffix('.seen')\n"
            "first = not mark.exists()\n"
            "mark.touch()\n"
            "raise SystemExit(1 if first else 0)\n"
        ),
        "tests/new_red_test.py": "raise SystemExit(1)\n",
        "tests/new_green_test.py": "raise SystemExit(0)\n",
    }, "candidate")
    logs = Path(tempfile.mkdtemp(prefix="sweep-against-logs."))
    try:
        # 1. Full --all --against: covers all four verdicts, exclusion, commit/tree/base summary, and exit 1.
        out1 = logs / "run1"
        printed = io.StringIO()
        with mock.patch.object(sweep_requirements, "EXPLICIT_ONLY",
                               {"explicit_only_test": "explicit test exclusion"}), \
                contextlib.redirect_stdout(printed):
            code = sweep.main(["--root", str(repo), "--out", str(out1), "--jobs", "2", "--all",
                               "--against", base_sha])
        text = printed.getvalue()
        check(code == 1, f"broken here + new here exits 1: rc={code}\n{text}")
        check(f"sweep: commit {cand_sha} tree {cand_tree} base {base_sha}" in text,
              f"summary names commit, tree and base: {text}")
        check("sweep: excluded (1):" in text and "explicit_only_test: explicit test exclusion" in text,
              f"summary names exclusion: {text}")
        check(f"sweep: against {base_sha[:12]} (4 red): 1 broken here, 1 new here, 1 also red there, 1 passed on rerun"
              in text, f"summary counts all four categories: {text}")
        check("sweep:   broken here (1): broken_test" in text
              and "sweep:   new here (1): new_red_test" in text
              and "sweep:   also red there (1): also_red_test" in text
              and "sweep:   passed on rerun (1): flaky_test" in text,
              f"each red suite is classified into its exact category: {text}")
        check((out1 / "broken_test.log").is_file() and (out1 / "against" / "broken_test.log").is_file()
              and (out1 / "rerun" / "broken_test.log").is_file(),
              "broken_test ran on candidate, on base, and was rerun on candidate (fails here twice)")
        worktrees = _git(repo, "worktree", "list", "--porcelain")
        check(worktrees.count("worktree ") == 1, f"temporary base checkout was removed: {worktrees}")

        # 2. Only also-red-there and passed-on-rerun: exit 0!
        (repo / "tests" / "flaky_test.seen").unlink(missing_ok=True)
        out2 = logs / "run2"
        printed2 = io.StringIO()
        with contextlib.redirect_stdout(printed2):
            code2 = sweep.main(["--root", str(repo), "--out", str(out2), "--jobs", "2", "--against", base_sha,
                                "green_test", "also_red_test", "flaky_test"])
        text2 = printed2.getvalue()
        check(code2 == 0 and "0 broken here, 0 new here, 1 also red there, 1 passed on rerun" in text2,
              f"only also-red-there and passed-on-rerun exits 0: rc={code2}\n{text2}")

        # 3. Only new-here red: exit 1!
        out3 = logs / "run3"
        printed3 = io.StringIO()
        with contextlib.redirect_stdout(printed3):
            code3 = sweep.main(["--root", str(repo), "--out", str(out3), "--jobs", "1", "--against", base_sha,
                                "new_red_test"])
        check(code3 == 1 and "0 broken here, 1 new here, 0 also red there, 0 passed on rerun" in printed3.getvalue(),
              f"new red suite alone exits 1: rc={code3}\n{printed3.getvalue()}")

        # 4. Zero red suites: exit 0 and no worktree left.
        out4 = logs / "run4"
        printed4 = io.StringIO()
        with contextlib.redirect_stdout(printed4):
            code4 = sweep.main(["--root", str(repo), "--out", str(out4), "--jobs", "1", "--against", base_sha,
                                "green_test"])
        check(code4 == 0 and f"sweep: against {base_sha[:12]} (0 red):" in printed4.getvalue(),
              f"zero red suites exits 0: rc={code4}\n{printed4.getvalue()}")

        # 5. Naming a .sh suite without its extension resolves to tests/<name>.sh.
        out5 = logs / "run5"
        printed5 = io.StringIO()
        with contextlib.redirect_stdout(printed5):
            code5 = sweep.main(["--root", str(repo), "--out", str(out5), "--jobs", "1", "--against", base_sha,
                                "shell_green_test"])
        check(code5 == 0 and "shell_green_test PASS" in printed5.getvalue(),
              f"naming a .sh suite without extension resolves to .sh: rc={code5}\n{printed5.getvalue()}")

        # 6. Invalid --against ref fails before running any suite.
        out6 = logs / "run6"
        try:
            sweep.main(["--root", str(repo), "--out", str(out6), "--against", "no-such-commit-ref", "green_test"])
            bad_ref = "ran"
        except SystemExit as exc:
            bad_ref = str(exc)
        check("cannot resolve --against" in bad_ref and not out6.exists(),
              f"invalid --against fails fast before starting suites: {bad_ref}")

        # 7. Dirty tree is marked (dirty) in summary, and a post-checkout hook is bypassed by --against.
        hook_ran = logs / "hook-ran.txt"
        hook = repo / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/usr/bin/env bash\necho ran > {str(hook_ran)!r}\n", encoding="utf-8")
        hook.chmod(0o755)
        (repo / "tests" / "untracked_dirty.txt").write_text("dirty\n", encoding="utf-8")
        out7 = logs / "run7"
        printed7 = io.StringIO()
        with contextlib.redirect_stdout(printed7):
            code7 = sweep.main(["--root", str(repo), "--out", str(out7), "--jobs", "1", "--against", base_sha,
                                "also_red_test"])
        check(code7 == 0 and f"tree {cand_tree} (dirty) base {base_sha}" in printed7.getvalue()
              and not hook_ran.exists(),
              f"dirty repo is marked (dirty) and post-checkout hook is disabled: rc={code7} hook={hook_ran.exists()}\n{printed7.getvalue()}")

        # 8. New suite that fails once and passes on rerun -> passed on rerun, exit 0.
        (repo / "tests" / "new_flaky_test.py").write_text(
            "import pathlib\n"
            "mark = pathlib.Path(__file__).with_suffix('.seen')\n"
            "first = not mark.exists()\n"
            "mark.touch()\n"
            "raise SystemExit(1 if first else 0)\n",
            encoding="utf-8",
        )
        out8 = logs / "run8"
        printed8 = io.StringIO()
        with contextlib.redirect_stdout(printed8):
            code8 = sweep.main(["--root", str(repo), "--out", str(out8), "--jobs", "1", "--against", base_sha,
                                "new_flaky_test"])
        check(code8 == 0 and "sweep:   passed on rerun (1): new_flaky_test" in printed8.getvalue(),
              f"new suite that passes on rerun exits 0 as passed on rerun: rc={code8}\n{printed8.getvalue()}")
        check(sweep.budget(3, 2, 20, against=True) > sweep.budget(3, 2, 20, against=False),
              "budget with --against allows for the base comparison round")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(logs, ignore_errors=True)


def test_against_git_suite_works_for_tmp_repo_in_sandbox() -> None:
    repo, base_sha = _init_git_repo({
        "tests/git_probe_test.py": (
            "import subprocess\n"
            "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "print(f'base_head={head}')\n"
            "assert len(head) == 40, head\n"
        ),
    })
    _commit_files(repo, {
        "tests/git_probe_test.py": "raise SystemExit('candidate broke git_probe_test')\n",
    }, "break git probe")
    out = Path(tempfile.mkdtemp(prefix="sweep-git-sandbox."))
    try:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = sweep.main(["--root", str(repo), "--out", str(out), "--jobs", "1", "--against", base_sha,
                               "git_probe_test"])
        text = printed.getvalue()
        base_log = (out / "against" / "git_probe_test.log").read_text(encoding="utf-8")
        check(code == 1 and "sweep:   broken here (1): git_probe_test" in text
              and "different failure on base" not in text and f"base_head={base_sha}" in base_log,
              f"git-using suite passes on base checkout of /tmp repo inside bwrap: rc={code}\n{text}\nlog={base_log}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)


def test_against_compares_failure_reasons_and_uses_base_requirements() -> None:
    repo, base_sha = _init_git_repo({
        "tests/sweep_requirements.py": (
            "HOST_ONLY = {'base_host_test': ('custom base reason',)}\n"
            "ISOLATES_IN_MAIN = {}\n"
            "LOAD_SENSITIVE = ()\n"
            "def host_reason(s):\n"
            "    stem = s.rsplit('/', 1)[-1].removesuffix('.py').removesuffix('.sh')\n"
            "    return 'custom base reason' if stem == 'base_host_test' else ''\n"
            "def load_sensitive(s): return False\n"
            "def isolates_in_main(s): return False\n"
        ),
        "tests/diff_fail_test.py": (
            "import sys\n"
            "print('AssertionError: base failure at /tmp/x/a.py:10 abcdef12', file=sys.stderr)\n"
            "raise SystemExit(1)\n"
        ),
        "tests/same_fail_test.py": (
            "import sys\n"
            "print('FAILED CHECK: mismatch 123 at /tmp/a/b.py deadbeef', file=sys.stderr)\n"
            "raise SystemExit(1)\n"
        ),
        "tests/base_host_test.py": "raise SystemExit(0)\n",
    })
    _commit_files(repo, {
        "tests/sweep_requirements.py": (
            "HOST_ONLY = {}\n"
            "ISOLATES_IN_MAIN = {}\n"
            "LOAD_SENSITIVE = ()\n"
            "def host_reason(s): return ''\n"
            "def load_sensitive(s): return False\n"
            "def isolates_in_main(s): return False\n"
        ),
        "tests/diff_fail_test.py": (
            "import sys\n"
            "print(\"AttributeError: 'Stub' object has no attribute 'selected_plan'\", file=sys.stderr)\n"
            "raise SystemExit(1)\n"
        ),
        "tests/same_fail_test.py": (
            "import sys\n"
            "print('FAILED CHECK: mismatch 456 at /home/u/c.py cafebabe', file=sys.stderr)\n"
            "raise SystemExit(1)\n"
        ),
        "tests/base_host_test.py": "raise SystemExit(1)\n",
    }, "candidate")
    out = Path(tempfile.mkdtemp(prefix="sweep-reasons."))
    try:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = sweep.main(["--root", str(repo), "--out", str(out), "--jobs", "2", "--against", base_sha,
                               "diff_fail_test", "same_fail_test", "base_host_test"])
        text = printed.getvalue()
        check(code == 1, f"different failure reason exits 1: rc={code}\n{text}")
        check("sweep:   broken here (2): base_host_test, diff_fail_test" in text,
              f"different failure on base is broken here, not hidden as also red there: {text}")
        check("sweep:     diff_fail_test (different failure on base):" in text
              and "selected_plan" in text and "base failure at" in text,
              f"both failure lines are printed in the summary: {text}")
        check("sweep:   also red there (1): same_fail_test" in text,
              f"same failure modulo paths/hashes/numbers is also red there: {text}")
        check((out / "against-rerun" / "diff_fail_test.log").is_file(),
              "mismatched failure triggers an alone rerun on the base")
        check("needs custom base reason" in (out / "against" / "base_host_test.log").read_text(encoding="utf-8"),
              "base checkout uses its own tests/sweep_requirements.py")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)


def test_against_does_not_prune_unrelated_worktrees() -> None:
    repo, base_sha = _init_git_repo({"tests/also_red_test.py": "raise SystemExit(1)\n"})
    tmp = Path(tempfile.mkdtemp(prefix="sweep-other-wt."))
    other_wt = tmp / "other"
    moved_wt = tmp / "other-moved"
    out = tmp / "logs"
    try:
        _git(repo, "worktree", "add", "-q", "-b", "other-branch", str(other_wt), base_sha)
        (other_wt / "unpushed.txt").write_text("keep me\n", encoding="utf-8")
        _git(other_wt, "add", "unpushed.txt")
        _git(other_wt, "commit", "-q", "-m", "unpushed commit")
        # Move the sibling worktree away while the sweep runs, then move it back.
        other_wt.rename(moved_wt)
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = sweep.main(["--root", str(repo), "--out", str(out), "--jobs", "1", "--against", base_sha,
                               "also_red_test"])
        moved_wt.rename(other_wt)
        worktrees = _git(repo, "worktree", "list", "--porcelain")
        check(code == 0 and str(other_wt.resolve()) in worktrees and worktrees.count("worktree ") == 2,
              f"unrelated missing worktree is not pruned, while sweep's own worktree is removed: {worktrees}")
        check(_git(other_wt, "rev-parse", "--abbrev-ref", "HEAD") == "other-branch",
              "moved-back worktree is still recognized by git")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_load_sensitive_suite_reruns_truly_alone_after_base_pass() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-ls-alone."))
    busy = tmp / "busy.flag"
    repo, base_sha = _init_git_repo({
        "tests/busy_test.py": "raise SystemExit(0)\n",
        "tests/sensitive_test.py": "raise SystemExit(0)\n",
    })
    _commit_files(repo, {
        "tests/busy_test.py": (
            "import pathlib, time\n"
            f"flag = pathlib.Path({str(busy)!r})\n"
            "flag.write_text('busy')\n"
            "try:\n"
            "    time.sleep(1.5)\n"
            "finally:\n"
            "    flag.unlink(missing_ok=True)\n"
        ),
        "tests/sensitive_test.py": (
            "import pathlib, time\n"
            f"flag = pathlib.Path({str(busy)!r})\n"
            "time.sleep(0.2)\n"
            "raise SystemExit(1 if flag.exists() else 0)\n"
        ),
    }, "candidate")
    out = tmp / "logs"
    try:
        printed = io.StringIO()
        with mock.patch.object(sweep_requirements, "LOAD_SENSITIVE", ("sensitive_test",)), \
                contextlib.redirect_stdout(printed):
            code = sweep.main(["--root", str(repo), "--out", str(out), "--jobs", "2", "--no-sandbox",
                               "--against", base_sha, "busy_test", "sensitive_test"])
        text = printed.getvalue()
        check(code == 0 and "sweep:   passed on rerun (1): sensitive_test" in text
              and (out / "sensitive_test.retry.log").is_file() and (out / "rerun" / "sensitive_test.log").is_file(),
              f"load-sensitive suite that fails while pool runs is rerun truly alone and passes: rc={code}\n{text}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_against_handles_candidate_and_base_timeouts() -> None:
    repo, base_sha = _init_git_repo({
        "tests/hang_cand_test.py": "raise SystemExit(0)\n",
        "tests/hang_both_test.py": "import time; time.sleep(10)\n",
        "tests/fail_vs_timeout_test.py": "import time; time.sleep(10)\n",
    })
    _commit_files(repo, {
        "tests/hang_cand_test.py": "import time; time.sleep(10)\n",
        "tests/fail_vs_timeout_test.py": "import sys; print('AssertionError: broke', file=sys.stderr); raise SystemExit(1)\n",
    }, "candidate")
    logs = Path(tempfile.mkdtemp(prefix="sweep-timeout."))
    try:
        # Without --against: candidate TIMEOUT exits 1.
        p1 = io.StringIO()
        with contextlib.redirect_stdout(p1):
            c1 = sweep.main(["--root", str(repo), "--out", str(logs / "t1"), "--jobs", "1", "--timeout", "0.4",
                             "--no-sandbox", "hang_cand_test"])
        check(c1 == 1 and "hang_cand_test TIMEOUT" in p1.getvalue(),
              f"candidate timeout exits 1 without --against: rc={c1}\n{p1.getvalue()}")

        # With --against: hang_cand_test -> broken here, hang_both_test -> also red there, fail_vs_timeout_test -> broken here (diff reason).
        p2 = io.StringIO()
        with contextlib.redirect_stdout(p2):
            c2 = sweep.main(["--root", str(repo), "--out", str(logs / "t2"), "--jobs", "3", "--timeout", "0.4",
                             "--no-sandbox", "--against", base_sha,
                             "hang_cand_test", "hang_both_test", "fail_vs_timeout_test"])
        t2 = p2.getvalue()
        check(c2 == 1 and "sweep:   broken here (2): fail_vs_timeout_test, hang_cand_test" in t2
              and "sweep:   also red there (1): hang_both_test" in t2
              and "there: TIMEOUT" in t2 and "here:  AssertionError: broke" in t2,
              f"candidate and base timeouts are classified accurately: rc={c2}\n{t2}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(logs, ignore_errors=True)


def test_signal_while_holding_procs_lock_does_not_deadlock() -> None:
    script = (
        "import os, signal, sys\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        "import sweep\n"
        "with sweep._procs_lock:\n"
        "    with sweep._procs_lock:\n"
        "        pass\n"
        "orig = sweep._clean_checkout\n"
        "def hold_and_signal(root, commit):\n"
        "    with sweep._procs_lock:\n"
        "        os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return orig(root, commit)\n"
        "sweep._clean_checkout = hold_and_signal\n"
        "raise SystemExit(sweep.main(sys.argv[1:]))\n"
    )
    repo, base_sha = _init_git_repo({"tests/red_test.py": "raise SystemExit(0)\n"})
    _commit_files(repo, {"tests/red_test.py": "raise SystemExit(1)\n"}, "candidate")
    out = Path(tempfile.mkdtemp(prefix="sweep-rlock."))
    try:
        done = subprocess.run(
            [sys.executable, "-B", "-c", script, "--root", str(repo), "--out", str(out),
             "--jobs", "1", "--no-sandbox", "--against", base_sha, "red_test"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
        )
        check(done.returncode == 128 + signal.SIGTERM,
              f"SIGTERM while main thread holds _procs_lock exits cleanly without deadlock: rc={done.returncode} {done.stderr}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)


def test_against_removes_checkout_after_interrupted_run() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-interrupt."))
    marker = tmp / "checkout-path.txt"
    pid_file = tmp / "child-pid.txt"
    repo, base_sha = _init_git_repo({
        "tests/slow_test.py": (
            "import os, pathlib, time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            f"pathlib.Path({str(marker)!r}).write_text(str(pathlib.Path(__file__).resolve().parents[1]))\n"
            "time.sleep(60)\n"
        ),
    })
    _commit_files(repo, {"tests/slow_test.py": "raise SystemExit(1)\n"}, "candidate fails fast")
    out = tmp / "logs"
    try:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            expected_rc = 128 + sig
            marker.unlink(missing_ok=True)
            pid_file.unlink(missing_ok=True)
            proc = subprocess.Popen(
                [sys.executable, "-B", str(HERE / "sweep.py"), "--root", str(repo), "--out", str(out),
                 "--jobs", "1", "--no-sandbox", "--against", base_sha, "slow_test"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 20.0
                while not marker.is_file() and time.monotonic() < deadline:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                check(marker.is_file(),
                      f"slow_test started inside base checkout before {sig.name}: rc={proc.poll()} "
                      f"stderr={proc.stderr.read() if proc.poll() is not None else ''}")
                checkout = Path(marker.read_text(encoding="utf-8").strip())
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                check(checkout.is_dir() and checkout.parent.name.startswith(".sweep-against."),
                      f"temporary base checkout exists while running: {checkout}")
                proc.send_signal(sig)
                rc = proc.wait(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            check(rc == expected_rc, f"interrupted sweep exits {expected_rc} on {sig.name}, got {rc}")
            check(not checkout.exists() and not checkout.parent.exists(),
                  f"temporary checkout and its parent directory are removed after {sig.name}: {checkout}")
            worktrees = _git(repo, "worktree", "list", "--porcelain")
            check(worktrees.count("worktree ") == 1,
                  f"git worktree metadata cleaned after {sig.name}: {worktrees}")
            try:
                os.kill(child_pid, 0)
                child_alive = True
            except ProcessLookupError:
                child_alive = False
            check(not child_alive, f"running child suite pid {child_pid} was stopped on {sig.name}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_live_drift_does_not_hide_break_or_falsely_call_broken() -> None:
    drift_block = (
        "test boundary: LIVE DRIFT while running tests/suite.py\n"
        "  /run/user/1006/syrd-ticket-board/pane-state/leases/123-456.json: deleted\n"
        "  namespace command: unshare --user --map-auto --map-root-user --mount python3 suite.py\n"
    )
    repo, base_sha = _init_git_repo({
        "tests/drift_broken_test.py": (
            "import sys\n"
            "print('drift_broken_test: 12 checks ok', flush=True)\n"
            f"sys.stderr.write({drift_block!r})\n"
            "sys.stderr.flush()\n"
            "raise SystemExit(97)\n"
        ),
        "tests/drift_only_test.py": "print('drift_only_test: 54 checks ok', flush=True)\n",
    })
    _commit_files(repo, {
        "tests/drift_broken_test.py": (
            "import sys\n"
            "print('RuntimeError: candidate broke this', file=sys.stderr, flush=True)\n"
            f"sys.stderr.write({drift_block!r})\n"
            "sys.stderr.flush()\n"
            "raise SystemExit(97)\n"
        ),
        "tests/drift_only_test.py": (
            "import sys\n"
            "print('drift_only_test: 54 checks ok', flush=True)\n"
            f"sys.stderr.write({drift_block!r})\n"
            "sys.stderr.flush()\n"
            "raise SystemExit(97)\n"
        ),
    }, "candidate")
    logs = Path(tempfile.mkdtemp(prefix="sweep-drift."))
    try:
        # 1. Candidate broke + drift vs base passed + drift -> broken here, exit 1 (never hidden as also red there).
        p1 = io.StringIO()
        with contextlib.redirect_stdout(p1):
            c1 = sweep.main(["--root", str(repo), "--out", str(logs / "d1"), "--jobs", "1", "--no-sandbox",
                             "--against", base_sha, "drift_broken_test"])
        t1 = p1.getvalue()
        check(c1 == 1 and "sweep:   broken here (1): drift_broken_test" in t1 and "also red there" in t1
              and "0 also red there" in t1,
              f"live drift on both trees does not hide a real break as also red there: rc={c1}\n{t1}")

        # 2. Candidate passed its own checks and only hit drift -> drift only (checks passed), exit 0.
        p2 = io.StringIO()
        with contextlib.redirect_stdout(p2):
            c2 = sweep.main(["--root", str(repo), "--out", str(logs / "d2"), "--jobs", "1", "--no-sandbox",
                             "--against", base_sha, "drift_only_test"])
        t2 = p2.getvalue()
        check(c2 == 0 and "0 broken here" in t2
              and "sweep:   drift only (checks passed) (1): drift_only_test" in t2,
              f"drift-only failure after checks passed is reported as drift only, not broken: rc={c2}\n{t2}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(logs, ignore_errors=True)


def test_clean_checkout_placed_beside_root_and_cleans_own_entry() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-place."))
    worktrees_dir = tmp / "worktrees"
    worktrees_dir.mkdir()
    repo = worktrees_dir / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Sweep Test")
    _git(repo, "config", "user.email", "sweep-test@example.invalid")
    (repo / "tests").mkdir()
    (repo / "tests" / "ok_test.py").write_text("pass\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    sibling = worktrees_dir / "sibling"
    try:
        with sweep._clean_checkout(repo, base_sha) as checkout:
            check(checkout.parent.parent.resolve() == worktrees_dir.resolve()
                  and checkout.parent.name.startswith(".sweep-against."),
                  f"base checkout is placed beside root ({worktrees_dir}), not in /tmp: {checkout}")
        # Verify _remove_own_worktree_entry removes only our own orphaned admin entry, keeping sibling worktrees.
        _git(repo, "worktree", "add", "-q", "-b", "sib", str(sibling), base_sha)
        orphan_parent = worktrees_dir / ".sweep-against.manual"
        orphan_parent.mkdir()
        orphan_tree = orphan_parent / "tree"
        _git(repo, "worktree", "add", "--detach", "-q", str(orphan_tree), base_sha)
        shutil.rmtree(orphan_tree)
        sweep.sweep_scratch._remove_own_worktree_entry(repo, orphan_parent, orphan_tree)
        shutil.rmtree(orphan_parent, ignore_errors=True)
        wt_list = _git(repo, "worktree", "list", "--porcelain")
        check(str(sibling.resolve()) in wt_list and str(orphan_tree.resolve()) not in wt_list
              and wt_list.count("worktree ") == 2,
              f"_remove_own_worktree_entry removes only its own orphaned entry: {wt_list}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_base_alone_rerun_recovers_base_flake_on_mismatch() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-base-flake."))
    seen = tmp / "base-seen"
    repo, base_sha = _init_git_repo({
        "tests/base_flake_test.py": (
            "import pathlib, sys\n"
            f"m = pathlib.Path({str(seen)!r})\n"
            "if not m.exists():\n"
            "    m.write_text('1')\n"
            "    print('RuntimeError: base transient flake', file=sys.stderr)\n"
            "    raise SystemExit(1)\n"
            "print('base_flake_test: ok')\n"
        ),
    })
    _commit_files(repo, {
        "tests/base_flake_test.py": (
            "import sys\n"
            "print('RuntimeError: candidate real break', file=sys.stderr)\n"
            "raise SystemExit(1)\n"
        ),
    }, "candidate")
    out = tmp / "logs"
    try:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = sweep.main(["--root", str(repo), "--out", str(out), "--jobs", "1", "--no-sandbox",
                               "--against", base_sha, "base_flake_test"])
        text = printed.getvalue()
        check(code == 1 and "sweep:   broken here (1): base_flake_test" in text
              and "different failure on base" not in text
              and (out / "against-rerun" / "base_flake_test.log").is_file(),
              f"base-alone rerun on mismatch recovers base flake into clean broken here: rc={code}\n{text}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_interrupt_during_worktree_add_leaves_no_checkout_dir() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-wt-int."))
    worktrees_dir = tmp / "worktrees"
    worktrees_dir.mkdir()
    repo = worktrees_dir / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Sweep Test")
    _git(repo, "config", "user.email", "sweep-test@example.invalid")
    (repo / "tests").mkdir()
    (repo / "tests" / "red_test.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    _commit_files(repo, {"tests/red_test.py": "raise SystemExit(1)\n"}, "candidate")
    real_git = shutil.which("git")
    assert real_git is not None
    fake_bin = tmp / "bin"
    fake_bin.mkdir()
    marker = tmp / "worktree-add-started"
    wrapper = fake_bin / "git"
    # Simulate `git worktree add` spawning a child (`git reset --hard`) that keeps writing files into the checkout
    # directory if only the parent git process is terminated.
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ " $* " == *" worktree add "* ]]; then\n'
        '  args=("$@")\n'
        '  checkout="${args[${#args[@]}-2]}"\n'
        f'  {sys.executable!r} -c "import os, pathlib, sys, time; p = pathlib.Path(sys.argv[1]); '
        'end = time.monotonic() + 1.5\n'
        'while time.monotonic() < end:\n'
        '    p.mkdir(parents=True, exist_ok=True)\n'
        '    (p / f\'file_{int(time.monotonic()*1000)}.txt\').write_text(\'x\')\n'
        '    time.sleep(0.02)" "$checkout" &\n'
        f'  echo started > {str(marker)!r}\n'
        '  sleep 30\n'
        '  exit 0\n'
        'fi\n'
        f'exec {real_git!r} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    out = tmp / "logs"
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", str(HERE / "sweep.py"), "--root", str(repo), "--out", str(out),
             "--jobs", "1", "--no-sandbox", "--against", base_sha, "red_test"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            deadline = time.monotonic() + 15.0
            while not marker.is_file() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            check(marker.is_file(), f"git worktree add started before SIGTERM: rc={proc.poll()}")
            time.sleep(0.1)
            sent_at = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=15)
            stop_elapsed = time.monotonic() - sent_at
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        time.sleep(0.25)  # give any surviving child a chance to recreate files in the checkout dir
        leftover_dirs = list(worktrees_dir.glob(".sweep-against.*"))
        check(rc == 128 + signal.SIGTERM and not leftover_dirs,
              f"SIGTERM during git worktree add stops git's whole process group and leaves no .sweep-against.* dir: "
              f"rc={rc} dirs={leftover_dirs}")
        check(stop_elapsed < 2.0,
              f"SIGTERM during git worktree add reaps git promptly instead of waiting 7s: {stop_elapsed:.2f}s")
        worktrees = _git(repo, "worktree", "list", "--porcelain")
        check(worktrees.count("worktree ") == 1, f"no leftover worktree metadata: {worktrees}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_shell_suite_wraps_once_with_prepared_home_and_refuses_rewrap() -> None:
    """SYRD-1068: `live_boundary.py --run` wraps a shell suite once even with a prepared HOME, never sets
    SWITCHYARD_TEST_DISPOSABLE_ROOT for a prepared environment, and fails immediately on a second wrap."""
    tmp = Path(tempfile.mkdtemp(prefix="sweep-syrd1068."))
    try:
        prepared_home = tmp / "home"
        prepared_home.mkdir()
        live_boundary_py = HERE / "live_boundary.py"
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "HOME": str(prepared_home),
            "TMPDIR": str(tmp),
        }

        # 1. Stand-in shell suite matching the real shell suites' guard, with its own count limit so today's
        #    unpatched code fails fast instead of looping until timeout.
        entries_file = tmp / "entries"
        body_file = tmp / "body"
        standin = tmp / "standin_test.sh"
        standin.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "entries=$(( $(cat \"$1\" 2>/dev/null || echo 0) + 1 ))\n"
            "printf '%s\\n' \"$entries\" > \"$1\"\n"
            "if [ \"$entries\" -gt 3 ]; then\n"
            "  echo \"FAIL: relaunched $entries times without stopping\" >&2\n"
            "  exit 99\n"
            "fi\n"
            "if [ -z \"${SWITCHYARD_TEST_BOUNDARY_WRAPPED:-}\" ]; then\n"
            f"  exec {sys.executable!r} {str(live_boundary_py)!r} --run -- bash \"${{BASH_SOURCE[0]}}\" \"$@\"\n"
            "fi\n"
            "body=$(( $(cat \"$2\" 2>/dev/null || echo 0) + 1 ))\n"
            "printf '%s\\n' \"$body\" > \"$2\"\n"
            "printf 'disposable=%s\\nwrapped=%s\\nlive_roots=%s\\n' "
            "\"${SWITCHYARD_TEST_DISPOSABLE_ROOT:-}\" "
            "\"${SWITCHYARD_TEST_BOUNDARY_WRAPPED:-}\" "
            "\"${SWITCHYARD_TEST_LIVE_ROOTS:-}\"\n",
            encoding="utf-8",
        )
        standin.chmod(0o755)
        done = subprocess.run(
            ["bash", str(standin), str(entries_file), str(body_file)],
            env=clean_env, capture_output=True, text=True, timeout=30,
        )
        lines = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
        check(done.returncode == 0
              and entries_file.read_text(encoding="utf-8").strip() == "2"
              and body_file.read_text(encoding="utf-8").strip() == "1",
              f"stand-in shell suite with prepared HOME wraps once and runs its body once: "
              f"rc={done.returncode} entries={entries_file.read_text(encoding='utf-8').strip()!r} "
              f"body={body_file.read_text(encoding='utf-8').strip() if body_file.exists() else None!r} "
              f"stderr={done.stderr!r}")
        check(lines.get("disposable") == "" and lines.get("wrapped") == "1" and bool(lines.get("live_roots")),
              f"prepared HOME is not disguised as a disposable root, while the wrap marker and guard are set: {lines}")

        # 2. A wrapped command that tries to wrap itself again (e.g. checking SWITCHYARD_TEST_DISPOSABLE_ROOT)
        #    fails immediately with a clear message instead of looping to its count limit.
        rewrap_entries = tmp / "rewrap_entries"
        rewrap = tmp / "rewrap_test.sh"
        rewrap.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "entries=$(( $(cat \"$1\" 2>/dev/null || echo 0) + 1 ))\n"
            "printf '%s\\n' \"$entries\" > \"$1\"\n"
            "if [ \"$entries\" -gt 3 ]; then\n"
            "  echo \"FAIL: relaunched $entries times without stopping\" >&2\n"
            "  exit 99\n"
            "fi\n"
            "if [ -z \"${SWITCHYARD_TEST_DISPOSABLE_ROOT:-}\" ]; then\n"
            f"  exec {sys.executable!r} {str(live_boundary_py)!r} --run -- bash \"${{BASH_SOURCE[0]}}\" \"$@\"\n"
            "fi\n"
            "echo unexpected-body\n",
            encoding="utf-8",
        )
        rewrap.chmod(0o755)
        bad = subprocess.run(
            ["bash", str(rewrap), str(rewrap_entries)],
            env=clean_env, capture_output=True, text=True, timeout=30,
        )
        check(bad.returncode != 0 and bad.returncode != 99
              and rewrap_entries.read_text(encoding="utf-8").strip() == "2"
              and "refusing to wrap command again" in bad.stderr
              and "SWITCHYARD_TEST_BOUNDARY_WRAPPED" in bad.stderr,
              f"a second live_boundary.py --run fails at once with a clear message: "
              f"rc={bad.returncode} entries={rewrap_entries.read_text(encoding='utf-8').strip()!r} "
              f"stderr={bad.stderr!r}")

        # 3. Both real shell suites are declared as needing user namespaces so a sweep runs them on the host.
        for suite in ("tests/syrd_85_activation_cache_safe_directory_test.sh",
                      "tests/ticket_board_release_mode_test.sh"):
            planned = sweep.plan(suite, bwrap="/usr/bin/bwrap")
            check((planned.where, planned.why) == ("host", "needs user namespaces"),
                  f"{suite} needs user namespaces in a sweep: {planned}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_declared_requirements_missing_vs_present() -> None:
    """SYRD-1064: red suites with a missing probed requirement are reported as 'could not run here' (never
    'also red there') without changing exit status; when the requirement is present, failures compare normally."""
    reqs_py = (
        "HOST_ONLY = {}\n"
        "ISOLATES_IN_MAIN = {}\n"
        "LOAD_SENSITIVE = ()\n"
        "EXPLICIT_ONLY = {}\n"
        "REQUIRES = {\n"
        "    'a second uid in a user namespace': (\n"
        "        'ns_red_both_test',\n"
        "        'ns_green_test',\n"
        "        'ns_broken_here_test',\n"
        "        'ns_timeout_test',\n"
        "        'ns_and_root_test',\n"
        "    ),\n"
        "    'root': ('root_only_test', 'ns_and_root_test'),\n"
        "    'unprobed capability': ('unprobed_req_test',),\n"
        "}\n"
        "def host_reason(s): return ''\n"
        "def load_sensitive(s): return False\n"
        "def isolates_in_main(s): return False\n"
        "def explicit_only_reason(s): return ''\n"
        "def requirements(s):\n"
        "    stem = s.rsplit('/', 1)[-1].removesuffix('.py').removesuffix('.sh')\n"
        "    return tuple(req for req, suites in REQUIRES.items() if stem in suites)\n"
    )
    repo, base_sha = _init_git_repo({
        "tests/sweep_requirements.py": reqs_py,
        "tests/ns_red_both_test.py": "import sys; print('ns fail', file=sys.stderr); raise SystemExit(1)\n",
        "tests/ns_green_test.py": "print('ok')\n",
        "tests/ns_broken_here_test.py": "print('ok')\n",
        "tests/ns_timeout_test.py": "import time; time.sleep(10)\n",
        "tests/ns_and_root_test.py": "import sys; print('need root too', file=sys.stderr); raise SystemExit(1)\n",
        "tests/unprobed_req_test.py": "print('ok')\n",
        "tests/root_only_test.py": "import sys; print('need root', file=sys.stderr); raise SystemExit(1)\n",
    })
    _commit_files(repo, {
        "tests/ns_broken_here_test.py": "import sys; print('candidate broke it', file=sys.stderr); raise SystemExit(1)\n",
        "tests/unprobed_req_test.py": "import sys; print('candidate broke unprobed', file=sys.stderr); raise SystemExit(1)\n",
    }, "candidate")
    logs = Path(tempfile.mkdtemp(prefix="sweep-reqs."))
    try:
        # 1. Requirement missing: red suites with missing requirement -> could not run here, never also red there,
        #    probed once per run, exit 0; passing suite stays PASS.
        probe_calls = {"ns": 0, "root": 0}

        def fake_ns_missing() -> bool:
            probe_calls["ns"] += 1
            return False

        def fake_root_missing() -> bool:
            probe_calls["root"] += 1
            return False

        out1 = logs / "missing-against"
        p1 = io.StringIO()
        with mock.patch.dict(sweep.REQUIREMENT_PROBES, {
            "a second uid in a user namespace": fake_ns_missing,
            "root": fake_root_missing,
        }), contextlib.redirect_stdout(p1):
            c1 = sweep.main(["--root", str(repo), "--out", str(out1), "--jobs", "2", "--no-sandbox",
                             "--against", base_sha,
                             "ns_red_both_test", "ns_green_test", "ns_broken_here_test", "root_only_test"])
        t1 = p1.getvalue()
        check(c1 == 0, f"missing requirement alone does not fail exit status: rc={c1}\n{t1}")
        check(probe_calls == {"ns": 1, "root": 1}, f"each requirement is probed once per run: {probe_calls}")
        check("sweep: could not run here (3):" in t1
              and "sweep:   a second uid in a user namespace (2): ns_broken_here_test, ns_red_both_test" in t1
              and "sweep:   root (1): root_only_test" in t1,
              f"missing-requirement reds are listed by requirement: {t1}")
        check("0 also red there" in t1 and "3 could not run here" in t1
              and "ns_green_test PASS" in t1
              and not (out1 / "against" / "ns_red_both_test.log").exists(),
              f"never counted as also red there or rerun on base, and green suite stays PASS: {t1}")

        # 2. Without --against, missing-requirement red also exits 0 and reports could not run here.
        out2 = logs / "missing-plain"
        p2 = io.StringIO()
        with mock.patch.dict(sweep.REQUIREMENT_PROBES, {"root": lambda: False}), \
                contextlib.redirect_stdout(p2):
            c2 = sweep.main(["--root", str(repo), "--out", str(out2), "--jobs", "1", "--no-sandbox",
                             "root_only_test"])
        t2 = p2.getvalue()
        check(c2 == 0 and "sweep: could not run here (1):" in t2 and "sweep:   root (1): root_only_test" in t2,
              f"without --against, missing requirement exits 0 and prints could not run here: rc={c2}\n{t2}")

        # 3. Requirement present: real failures compare as today (broken here -> rc 1, also red there -> rc 0).
        out3 = logs / "present-against"
        p3 = io.StringIO()
        with mock.patch.dict(sweep.REQUIREMENT_PROBES, {"a second uid in a user namespace": lambda: True}), \
                contextlib.redirect_stdout(p3):
            c3 = sweep.main(["--root", str(repo), "--out", str(out3), "--jobs", "2", "--no-sandbox",
                             "--against", base_sha, "ns_broken_here_test", "ns_red_both_test"])
        t3 = p3.getvalue()
        check(c3 == 1 and "could not run here" not in t3
              and "sweep:   broken here (1): ns_broken_here_test" in t3
              and "sweep:   also red there (1): ns_red_both_test" in t3,
              f"when requirement is present, failures are compared normally: rc={c3}\n{t3}")

        # 4. TIMEOUT with missing requirement -> could not run here, exit 0; two requirements (first present,
        #    second missing) -> could not run here under the second; unprobed requirement -> treated as present.
        out4 = logs / "timeout-multi-unprobed"
        p4 = io.StringIO()
        with mock.patch.dict(sweep.REQUIREMENT_PROBES, {
            "a second uid in a user namespace": lambda: False,
            "root": lambda: False,
        }), contextlib.redirect_stdout(p4):
            c4 = sweep.main(["--root", str(repo), "--out", str(out4), "--jobs", "1", "--timeout", "0.3",
                             "--no-sandbox", "--against", base_sha, "ns_timeout_test"])
        t4 = p4.getvalue()
        check(c4 == 0 and "ns_timeout_test TIMEOUT" in t4
              and "sweep: could not run here (1):" in t4
              and "sweep:   a second uid in a user namespace (1): ns_timeout_test" in t4
              and "0 also red there" in t4,
              f"TIMEOUT with missing requirement is reported as could not run here with exit 0: rc={c4}\n{t4}")

        out5 = logs / "two-reqs"
        p5 = io.StringIO()
        with mock.patch.dict(sweep.REQUIREMENT_PROBES, {
            "a second uid in a user namespace": lambda: True,
            "root": lambda: False,
        }), contextlib.redirect_stdout(p5):
            c5 = sweep.main(["--root", str(repo), "--out", str(out5), "--jobs", "1", "--no-sandbox",
                             "--against", base_sha, "ns_and_root_test"])
        t5 = p5.getvalue()
        check(c5 == 0 and "sweep: could not run here (1):" in t5
              and "sweep:   root (1): ns_and_root_test" in t5,
              f"suite with two requirements checks both (first present, second missing): rc={c5}\n{t5}")

        out6 = logs / "unprobed"
        p6 = io.StringIO()
        with contextlib.redirect_stdout(p6):
            c6 = sweep.main(["--root", str(repo), "--out", str(out6), "--jobs", "1", "--no-sandbox",
                             "--against", base_sha, "unprobed_req_test"])
        t6 = p6.getvalue()
        check(c6 == 1 and "could not run here" not in t6
              and "sweep:   broken here (1): unprobed_req_test" in t6
              and sweep.probe_requirements(["unprobed capability"]) == {"unprobed capability": True},
              f"requirement with no probe counts as present and never hides a failure: rc={c6}\n{t6}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(logs, ignore_errors=True)


def test_real_second_uid_probe_and_interrupt_during_probe() -> None:
    """SYRD-1064: test real _probe_second_uid_userns via stand-in unshare on PATH, and verify SIGTERM during a
    slow probe exits 143 cleanly and withdraws the board budget declaration."""
    tmp = Path(tempfile.mkdtemp(prefix="sweep-probe."))
    try:
        fake_bin = tmp / "bin"
        fake_bin.mkdir()
        argv_log = tmp / "argv.txt"
        unshare = fake_bin / "unshare"

        # 1. Real probe: exit 0 -> True with --map-auto; exit 1 -> False; missing unshare -> False.
        for rc, expected in ((0, True), (1, False)):
            argv_log.unlink(missing_ok=True)
            unshare.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {str(argv_log)!r}\nexit {rc}\n",
                               encoding="utf-8")
            unshare.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": f"{fake_bin}:/usr/bin:/bin"}):
                got = sweep._probe_second_uid_userns()
            args = argv_log.read_text(encoding="utf-8").splitlines()
            check(got is expected and "--map-auto" in args and "--user" in args,
                  f"real probe with unshare rc={rc}: got={got} expected={expected} args={args}")
        with mock.patch.dict(os.environ, {"PATH": str(tmp / "empty-path")}):
            check(sweep._probe_second_uid_userns() is False, "missing unshare on PATH returns False")

        # 2. SIGTERM while probing withdraws the board lease and exits 143 with no traceback.
        repo, _ = _init_git_repo({
            "tests/sweep_requirements.py": (
                "HOST_ONLY = {}\nISOLATES_IN_MAIN = {}\nLOAD_SENSITIVE = ()\nEXPLICIT_ONLY = {}\n"
                "REQUIRES = {'a second uid in a user namespace': ('ns_test',)}\n"
                "def host_reason(s): return ''\n"
                "def load_sensitive(s): return False\n"
                "def isolates_in_main(s): return False\n"
                "def explicit_only_reason(s): return ''\n"
                "def requirements(s): return ('a second uid in a user namespace',)\n"
            ),
            "tests/ns_test.py": "print('ok')\n",
        })
        state_dir = tmp / "pane-state"
        state_dir.mkdir()
        marker = tmp / "probe-started"
        unshare.write_text(f"#!/bin/sh\necho $$ > {str(marker)!r}\nsleep 30\n", encoding="utf-8")
        unshare.chmod(0o755)
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
               "TICKET_BOARD_PANE_STATE_DIR": str(state_dir)}
        proc = subprocess.Popen(
            [sys.executable, "-B", str(HERE / "sweep.py"), "--root", str(repo), "--out", str(tmp / "logs"),
             "--jobs", "1", "--no-sandbox", "ns_test"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 15.0
            while not marker.is_file() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            check(marker.is_file(), f"slow unshare probe started before SIGTERM: rc={proc.poll()}")
            leases_before = list((state_dir / "leases").glob("*.json")) if (state_dir / "leases").is_dir() else []
            check(len(leases_before) == 1, f"budget lease declared before interrupt: {leases_before}")
            proc.send_signal(signal.SIGTERM)
            _, stderr = proc.communicate(timeout=15)
            rc = proc.returncode
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            shutil.rmtree(repo, ignore_errors=True)
        leases_after = list((state_dir / "leases").glob("*.json")) if (state_dir / "leases").is_dir() else []
        check(rc == 128 + signal.SIGTERM and "Traceback" not in stderr and not leases_after,
              f"SIGTERM during probe exits 143 cleanly and withdraws lease: rc={rc} leases={leases_after} stderr={stderr!r}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_base_cache_reuses_results_and_no_base_cache_ignores_them() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-cache."))
    cache_dir = tmp / "xdg-cache"
    repo = _tree({"red_test": "import sys; print('same boom'); sys.exit(1)\n"})
    try:
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "base")
        base_sha = _git(repo, "rev-parse", "HEAD")
        (repo / "marker.txt").write_text("candidate\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "candidate")

        orig_clean = sweep._clean_checkout
        checkout_calls = 0

        @contextlib.contextmanager
        def _counting_checkout(root: Path, commit: str):
            nonlocal checkout_calls
            checkout_calls += 1
            with orig_clean(root, commit) as co:
                yield co

        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}), \
                mock.patch.object(sweep, "_clean_checkout", side_effect=_counting_checkout):
            out1 = io.StringIO()
            with contextlib.redirect_stdout(out1):
                rc1 = sweep.main(["--root", str(repo), "--out", str(tmp / "logs1"),
                                  "--jobs", "1", "--no-sandbox", "--against", base_sha, "--all"])
            check(rc1 == 0 and checkout_calls == 1 and "sweep: reused 0 base results" in out1.getvalue(),
                  f"first sweep populates base cache: rc={rc1} checkouts={checkout_calls} out={out1.getvalue()!r}")

            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc2 = sweep.main(["--root", str(repo), "--out", str(tmp / "logs2"),
                                  "--jobs", "1", "--no-sandbox", "--against", base_sha, "--all"])
            check(rc2 == 0 and checkout_calls == 1 and "sweep: reused 1 base result" in out2.getvalue()
                  and (tmp / "logs2" / "against" / "red_test.log").is_file(),
                  f"second sweep reuses base result without checking out base: rc={rc2} checkouts={checkout_calls} out={out2.getvalue()!r}")

            out3 = io.StringIO()
            with contextlib.redirect_stdout(out3):
                rc3 = sweep.main(["--root", str(repo), "--out", str(tmp / "logs3"),
                                  "--jobs", "1", "--no-sandbox", "--no-base-cache", "--against", base_sha, "--all"])
            check(rc3 == 0 and checkout_calls == 2 and "sweep: reused 0 base results" in out3.getvalue(),
                  f"--no-base-cache ignores saved base results: rc={rc3} checkouts={checkout_calls} out={out3.getvalue()!r}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_base_cache_key_invalidation_and_pruning() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-cache-key."))
    try:
        cache_dir = tmp / "cache"
        log_src = tmp / "src.log"
        log_src.write_text("# tests/a_test.py: host\nboom\n", encoding="utf-8")
        p = sweep.Plan("tests/a_test.py", "host", "")
        res = sweep.Result(p, "FAIL", 1.2, log_src)
        base_key = sweep._base_cache_key(
            base_tree="tree1", suite="tests/a_test.py", where="host",
            sweep_hash="sh1", reqs_hash="rh1", timeout=1500.0, python_version="3.12.0", account="1000:1000",
        )
        sweep._save_base_cache(cache_dir, "tree1", base_key, res)
        loaded = sweep._load_base_cache(cache_dir, "tree1", base_key, p, tmp / "hit.log")
        check(loaded is not None and loaded.status == "FAIL" and (tmp / "hit.log").read_text() == log_src.read_text(),
              f"exact key hits base cache: {loaded}")

        # Each part of the key must invalidate the entry.
        variants = [
            {"base_tree": "tree2"},
            {"suite": "tests/b_test.py"},
            {"where": "sandbox"},
            {"sweep_hash": "sh2"},
            {"reqs_hash": "rh2"},
            {"timeout": 300.0},
            {"python_version": "3.13.0"},
            {"account": "2000:2000"},
        ]
        for change in variants:
            kwargs = {
                "base_tree": "tree1", "suite": "tests/a_test.py", "where": "host",
                "sweep_hash": "sh1", "reqs_hash": "rh1", "timeout": 1500.0,
                "python_version": "3.12.0", "account": "1000:1000",
                **change,
            }
            vkey = sweep._base_cache_key(**kwargs)
            miss = sweep._load_base_cache(cache_dir, str(kwargs["base_tree"]), vkey, p, tmp / "miss.log")
            check(miss is None, f"changing {change} invalidates base cache: {miss}")

        # Interrupted and drift-only results are never saved.
        interrupted_key = sweep._base_cache_key(
            base_tree="tree1", suite="tests/int_test.py", where="host",
            sweep_hash="sh1", reqs_hash="rh1", timeout=1500.0, python_version="3.12.0", account="1000:1000",
        )
        sweep._save_base_cache(cache_dir, "tree1", interrupted_key, sweep.Result(p, "INTERRUPTED", 0.5, log_src))
        check(sweep._load_base_cache(cache_dir, "tree1", interrupted_key, p, tmp / "int.log") is None,
              "INTERRUPTED result is never saved")

        drift_log = tmp / "drift.log"
        drift_log.write_text("# tests/a_test.py: host\na_test: 1 checks ok\ntest boundary: LIVE DRIFT\n  /x\n",
                             encoding="utf-8")
        drift_key = sweep._base_cache_key(
            base_tree="tree1", suite="tests/drift_test.py", where="host",
            sweep_hash="sh1", reqs_hash="rh1", timeout=1500.0, python_version="3.12.0", account="1000:1000",
        )
        sweep._save_base_cache(cache_dir, "tree1", drift_key, sweep.Result(p, "FAIL", 0.5, drift_log))
        check(sweep._load_base_cache(cache_dir, "tree1", drift_key, p, tmp / "d.log") is None,
              "drift-only result is never saved")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_base_cache_real_sweep_invalidation_timeout_flake_and_pruning() -> None:
    import json
    tmp = Path(tempfile.mkdtemp(prefix="sweep-cache-real."))
    cache_dir = tmp / "xdg-cache"
    base_cache_root = cache_dir / "switchyard" / "sweep-base-cache"
    # Pre-populate old base trees to verify real-sweep pruning.
    for idx in range(sweep.MAX_CACHED_BASES + 2):
        d = base_cache_root / f"oldtree{idx:02d}"
        d.mkdir(parents=True, exist_ok=True)
        os.utime(d, (1000 + idx, 1000 + idx))

    flake_marker = tmp / "base-flake-once"
    repo = _tree({
        "red_test": "import sys; print('same boom'); sys.exit(1)\n",
        "slow_test": "import time; time.sleep(0.8); print('ok')\n",
        "flake_test": (
            f"from pathlib import Path; import sys\n"
            f"m = Path({str(flake_marker)!r})\n"
            f"if not m.exists():\n"
            f"    m.write_text('seen')\n"
            f"    print('transient boom')\n"
            f"    sys.exit(1)\n"
            f"print('ok')\n"
        ),
    })
    (repo / "tests" / "sweep_requirements.py").write_text(
        "def host_reason(s): return ''\n"
        "def load_sensitive(s): return False\n"
        "def isolates_in_main(s): return False\n"
        "def explicit_only_reason(s): return ''\n"
        "def requirements(s): return ()\n",
        encoding="utf-8",
    )
    try:
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "base")
        base_sha = _git(repo, "rev-parse", "HEAD")
        base_tree = _git(repo, "rev-parse", f"{base_sha}^{{tree}}")

        # Candidate: slow_test hangs (3s), flake_test always fails with the same line as base's 1-time flake.
        (repo / "tests" / "slow_test.py").write_text("import time; time.sleep(3.0)\n")
        (repo / "tests" / "flake_test.py").write_text("import sys; print('transient boom'); sys.exit(1)\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "candidate")

        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}):
            # 1. Sweep red_test -> populates cache with real non-empty sweep_hash and reqs_hash, and prunes old trees.
            out_r1 = io.StringIO()
            with contextlib.redirect_stdout(out_r1):
                rc_r1 = sweep.main(["--root", str(repo), "--out", str(tmp / "r1"),
                                    "--jobs", "1", "--no-sandbox", "--against", base_sha, "red_test"])
            remaining_trees = [p.name for p in base_cache_root.iterdir() if p.is_dir()]
            saved_files = list((base_cache_root / base_tree).glob("red_test-*.json"))
            saved_key = json.loads(saved_files[0].read_text(encoding="utf-8"))["key"] if saved_files else {}
            check(rc_r1 == 0 and len(remaining_trees) == sweep.MAX_CACHED_BASES and base_tree in remaining_trees
                  and len(str(saved_key.get("sweep_hash", ""))) == 64
                  and len(str(saved_key.get("reqs_hash", ""))) == 64,
                  f"real sweep writes non-empty hashes and prunes old trees: trees={len(remaining_trees)} key={saved_key}")

            # 2. A modified copy of sweep.py must NOT reuse the cached red_test result.
            alt_dir = tmp / "alt-sweep"
            alt_dir.mkdir()
            for fname in (*sweep.TOOL_FILES, "sweep_requirements.py", "live_boundary.py"):
                shutil.copy2(HERE / fname, alt_dir / fname)
            with (alt_dir / "sweep.py").open("a", encoding="utf-8") as fh:
                fh.write("\n# modified sweep tool\n")
            alt_proc = subprocess.run(
                [sys.executable, "-B", str(alt_dir / "sweep.py"), "--root", str(repo), "--out", str(tmp / "alt"),
                 "--jobs", "1", "--no-sandbox", "--against", base_sha, "red_test"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                env={**os.environ, "XDG_CACHE_HOME": str(cache_dir), "PYTHONPATH": str(HERE.parent)},
            )
            check(alt_proc.returncode == 0 and "sweep: reused 0 base results" in alt_proc.stdout,
                  f"modified sweep.py invalidates base cache: rc={alt_proc.returncode} out={alt_proc.stdout!r} err={alt_proc.stderr!r}")

            # 3. Saved timeout at --timeout 0.3 must NOT hide a hang at --timeout 1.5.
            out_t1 = io.StringIO()
            with contextlib.redirect_stdout(out_t1):
                rc_t1 = sweep.main(["--root", str(repo), "--out", str(tmp / "t1"),
                                    "--jobs", "1", "--timeout", "0.3", "--no-sandbox", "--against", base_sha, "slow_test"])
            out_t2 = io.StringIO()
            with contextlib.redirect_stdout(out_t2):
                rc_t2 = sweep.main(["--root", str(repo), "--out", str(tmp / "t2"),
                                    "--jobs", "1", "--timeout", "1.5", "--no-sandbox", "--against", base_sha, "slow_test"])
            check(rc_t1 == 0 and rc_t2 == 1 and "1 broken here" in out_t2.getvalue()
                  and "sweep: reused 0 base results" in out_t2.getvalue(),
                  f"--timeout is in the key (saved timeout does not hide hang): rc1={rc_t1} rc2={rc_t2} out2={out_t2.getvalue()!r}")

            # 4. A 1-time base flake is NEVER stored as red; both sweep 1 and sweep 2 report broken here.
            out_f1 = io.StringIO()
            with contextlib.redirect_stdout(out_f1):
                rc_f1 = sweep.main(["--root", str(repo), "--out", str(tmp / "f1"),
                                    "--jobs", "1", "--no-sandbox", "--against", base_sha, "flake_test"])
            out_f2 = io.StringIO()
            with contextlib.redirect_stdout(out_f2):
                rc_f2 = sweep.main(["--root", str(repo), "--out", str(tmp / "f2"),
                                    "--jobs", "1", "--no-sandbox", "--against", base_sha, "flake_test"])
            check(rc_f1 == 1 and rc_f2 == 1 and "1 broken here" in out_f1.getvalue()
                  and "1 broken here" in out_f2.getvalue(),
                  f"1-time base flake is not stored as red: rc1={rc_f1} rc2={rc_f2} out1={out_f1.getvalue()!r} out2={out_f2.getvalue()!r}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_a_red_base_result_is_saved_only_when_both_runs_fail_with_the_same_line() -> None:
    # The base suite fails once with line A, once with line B, then always passes; the candidate always fails
    # `boom`. A equals the candidate's line (confirmed in the pool) or differs from it (confirmed alone). Either
    # way two base runs that disagree save nothing, so the next sweep runs the base again and finds the break.
    for first, second in (("boom", "other trouble"), ("alpha", "boom")):
        tmp = Path(tempfile.mkdtemp(prefix="sweep-cache-confirm."))
        cache_dir = tmp / "xdg-cache"
        runs = tmp / "base-runs"
        repo = _tree({
            "two_reds_test": (
                f"from pathlib import Path; import sys\n"
                f"m = Path({str(runs)!r})\n"
                f"n = len(m.read_text()) if m.exists() else 0\n"
                f"m.write_text('x' * (n + 1))\n"
                f"lines = {[first, second]!r}\n"
                f"if n < len(lines):\n"
                f"    print(lines[n])\n"
                f"    sys.exit(1)\n"
                f"print('ok')\n"
            ),
        })
        try:
            _git(repo, "init")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "base")
            base_sha = _git(repo, "rev-parse", "HEAD")
            base_tree = _git(repo, "rev-parse", f"{base_sha}^{{tree}}")
            (repo / "tests" / "two_reds_test.py").write_text("import sys; print('boom'); sys.exit(1)\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "candidate")

            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}):
                argv = ["--root", str(repo), "--jobs", "1", "--no-sandbox", "--against", base_sha, "two_reds_test"]
                with contextlib.redirect_stdout(io.StringIO()):
                    sweep.main([*argv, "--out", str(tmp / "one")])
                base_runs = len(runs.read_text()) if runs.exists() else 0
                tree_dir = cache_dir / "switchyard" / "sweep-base-cache" / base_tree
                saved = [p.read_text(encoding="utf-8") for p in tree_dir.glob("two_reds_test-*.json")]
                check(base_runs == 2 and saved == [],
                      f"base fails {first!r} then {second!r}: run twice, nothing saved: runs={base_runs} saved={saved}")

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = sweep.main([*argv, "--out", str(tmp / "two")])
                text = out.getvalue()
                check(rc == 1 and "sweep:   broken here (1): two_reds_test" in text
                      and "sweep: reused 0 base results" in text,
                      f"the next sweep after {first!r} then {second!r} runs the base again: broken here: rc={rc}\n{text}")
        finally:
            shutil.rmtree(repo, ignore_errors=True)
            shutil.rmtree(tmp, ignore_errors=True)


def test_base_cache_reruns_on_differing_failure_or_suspected_break() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sweep-cache-rerun."))
    cache_dir = tmp / "xdg-cache"
    repo = _tree({
        "diff_test": "import sys; print('base failure'); sys.exit(1)\n",
        "pass_test": "print('base ok')\n",
    })
    try:
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "base")
        base_sha = _git(repo, "rev-parse", "HEAD")

        # Candidate changes diff_test's failure line and breaks pass_test.
        (repo / "tests" / "diff_test.py").write_text("import sys; print('candidate failure'); sys.exit(1)\n")
        (repo / "tests" / "pass_test.py").write_text("import sys; print('broken now'); sys.exit(1)\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "candidate")

        orig_clean = sweep._clean_checkout
        checkout_calls = 0

        @contextlib.contextmanager
        def _counting_checkout(root: Path, commit: str):
            nonlocal checkout_calls
            checkout_calls += 1
            with orig_clean(root, commit) as co:
                yield co

        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}), \
                mock.patch.object(sweep, "_clean_checkout", side_effect=_counting_checkout):
            out1 = io.StringIO()
            with contextlib.redirect_stdout(out1):
                rc1 = sweep.main(["--root", str(repo), "--out", str(tmp / "logs1"),
                                  "--jobs", "1", "--no-sandbox", "--against", base_sha, "--all"])
            check(rc1 == 1 and checkout_calls == 1 and "2 broken here" in out1.getvalue(),
                  f"first sweep classifies both as broken here: rc={rc1} out={out1.getvalue()!r}")

            # Second sweep must NOT trust cached PASS (suspected break) or cached differing FAIL;
            # it must check out base and rerun both.
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc2 = sweep.main(["--root", str(repo), "--out", str(tmp / "logs2"),
                                  "--jobs", "1", "--no-sandbox", "--against", base_sha, "--all"])
            check(rc2 == 1 and checkout_calls == 2 and "sweep: reused 0 base results" in out2.getvalue()
                  and "2 broken here" in out2.getvalue(),
                  f"second sweep reruns base for differing failure and suspected break: rc={rc2} checkouts={checkout_calls} out={out2.getvalue()!r}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_base_cache_concurrent_writes_are_safe() -> None:
    import concurrent.futures
    tmp = Path(tempfile.mkdtemp(prefix="sweep-cache-conc."))
    try:
        cache_dir = tmp / "cache"
        p = sweep.Plan("tests/c_test.py", "host", "")
        key = sweep._base_cache_key(
            base_tree="tree_conc", suite="tests/c_test.py", where="host",
            sweep_hash="sh", reqs_hash="rh", python_version="3.12.0", account="1000:1000",
        )

        def _writer(i: int) -> None:
            log = tmp / f"w{i}.log"
            log.write_text(f"# tests/c_test.py: host\nwriter {i}\n" + ("x" * 4096), encoding="utf-8")
            sweep._save_base_cache(cache_dir, "tree_conc", key, sweep.Result(p, "FAIL", float(i), log))

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_writer, i) for i in range(16)]
            for f in futs:
                f.result()

        loaded = sweep._load_base_cache(cache_dir, "tree_conc", key, p, tmp / "final.log")
        leftovers = list((cache_dir / "tree_conc").glob(".tmp.*"))
        check(loaded is not None and loaded.status == "FAIL" and not leftovers,
              f"concurrent cache writes leave valid entry and no temp files: loaded={loaded} leftovers={leftovers}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_choose_jobs_alone_under_load_and_override() -> None:
    check(sweep.choose_jobs(cpus=32, load=0.0) == 16, f"alone on 32 cores: {sweep.choose_jobs(cpus=32, load=0.0)}")
    check(sweep.choose_jobs(cpus=32, load=16.0) == 8, f"under load 16 on 32 cores: {sweep.choose_jobs(cpus=32, load=16.0)}")
    check(sweep.choose_jobs(cpus=32, load=40.0) == 8, f"saturated 32-core host floors at 8: {sweep.choose_jobs(cpus=32, load=40.0)}")
    check(sweep.choose_jobs(cpus=4, load=10.0) == 1, f"saturated small host floors at 1: {sweep.choose_jobs(cpus=4, load=10.0)}")
    with mock.patch.object(os, "cpu_count", return_value=32), \
            mock.patch.object(os, "getloadavg", return_value=(16.0, 16.0, 16.0)):
        check(sweep.choose_jobs() == 8, f"choose_jobs() reads os.getloadavg(): {sweep.choose_jobs()}")
    with mock.patch.object(os, "cpu_count", return_value=32), \
            mock.patch.object(os, "getloadavg", return_value=(0.0, 0.0, 0.0)):
        check(sweep.choose_jobs() == 16, f"choose_jobs() reads os.getloadavg() when idle: {sweep.choose_jobs()}")

    tmp = Path(tempfile.mkdtemp(prefix="sweep-jobs."))
    repo = _tree({"ok_test": "print('ok')\n"})
    try:
        declared_jobs: list[int] = []
        orig_declare = sweep.declare

        def _capture_declare(suites: int, jobs: int, timeout: float, argv: list[str], *, against: bool = False):
            declared_jobs.append(jobs)
            return None

        with mock.patch.object(sweep, "choose_jobs", return_value=12), \
                mock.patch.object(sweep, "declare", side_effect=_capture_declare):
            out_auto = io.StringIO()
            with contextlib.redirect_stdout(out_auto):
                rc1 = sweep.main(["--root", str(repo), "--out", str(tmp / "logs1"), "--no-sandbox", "ok_test"])
            check(rc1 == 0 and "sweep: chose 12 jobs" in out_auto.getvalue() and declared_jobs == [12],
                  f"auto jobs printed and passed to declare: rc={rc1} declared={declared_jobs} out={out_auto.getvalue()!r}")

            out_override = io.StringIO()
            with contextlib.redirect_stdout(out_override):
                rc2 = sweep.main(["--root", str(repo), "--out", str(tmp / "logs2"), "--jobs", "5",
                                  "--no-sandbox", "ok_test"])
            check(rc2 == 0 and "sweep: chose " not in out_override.getvalue() and declared_jobs == [12, 5],
                  f"--jobs overrides auto selection and passes to declare: rc={rc2} declared={declared_jobs}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_suite_gets_default_sigint_and_sigquit_when_sweep_runs_in_background() -> None:
    """SYRD-1251: a sweep started with `&` in a shell script inherits SIG_IGN for SIGINT and SIGQUIT; a suite
    must still receive SIG_DFL for both."""
    tmp = Path(tempfile.mkdtemp(prefix="sweep-signals."))
    repo = tmp / "repo"
    (repo / "tests").mkdir(parents=True)
    suite = repo / "tests" / "sig_check_test.py"
    suite.write_text(
        "import signal, subprocess\n"
        "assert signal.getsignal(signal.SIGINT) != signal.SIG_IGN, 'SIGINT was ignored'\n"
        "assert signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL, f'SIGQUIT was {signal.getsignal(signal.SIGQUIT)}'\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        "child.send_signal(signal.SIGQUIT)\n"
        "assert child.wait(timeout=5) == -signal.SIGQUIT, child.returncode\n",
        encoding="utf-8",
    )
    try:
        script = (
            f"python3 {HERE / 'sweep.py'} --root {repo} --out {tmp / 'logs'} "
            f"--no-sandbox sig_check_test &\nwait $!\n"
        )
        done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30)
        check(done.returncode == 0,
              f"backgrounded sweep gives suite default SIGINT and SIGQUIT: rc={done.returncode} "
              f"out={done.stdout[-400:]!r} err={done.stderr[-400:]!r}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    # Point the whole suite at a temporary XDG_CACHE_HOME so running sweep_test.py by hand
    # never writes to or prunes the account's live sweep-base-cache.
    real_cache = sweep.default_base_cache_dir()
    real_before = sorted(p.name for p in real_cache.iterdir()) if real_cache.is_dir() else None
    tmp_cache = Path(tempfile.mkdtemp(prefix="sweep-test-xdg-cache."))
    try:
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp_cache)}):
            for name, value in list(globals().items()):
                if name.startswith("test_") and callable(value):
                    value()
    finally:
        shutil.rmtree(tmp_cache, ignore_errors=True)
    real_after = sorted(p.name for p in real_cache.iterdir()) if real_cache.is_dir() else None
    check(real_before == real_after,
          f"running sweep_test.py leaves the live base cache untouched: before={real_before} after={real_after}")
    print(f"sweep_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
