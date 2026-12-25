#!/usr/bin/env python3
"""Source lint for owner-correct team-launcher git subprocesses."""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from standalone_test_runner import run_module_tests

TEAM_LAUNCHER = ROOT / "scripts" / "team_launcher.py"
#: Every production module that defines or runs `git_*_args` builders. The
#: worktree and control-repository builders moved out of the launcher into
#: `project_worktrees.py` (SYRD-291), and the launcher-checkout builders into
#: `launcher_checkout.py` (SYRD-292), with their call sites, and are held to the
#: same chokepoint there.
GIT_LINTED_MODULES = (
    TEAM_LAUNCHER,
    ROOT / "scripts" / "project_worktrees.py",
    ROOT / "scripts" / "launcher_checkout.py",
    # The chokepoint itself and its project helpers' call sites (SYRD-293).
    ROOT / "scripts" / "owner_git.py",
    # The deploy-ref builders and the readonly resolution that runs them
    # (SYRD-361).
    ROOT / "scripts" / "tenant_release_target.py",
)
GIT_CHOKEPOINT = "run_owner_correct_git"
#: A fetch's way to the chokepoint, which tries again while another git process updates the same ref (SYRD-1168).
#: A fetch run straight through the chokepoint would fail the start again, so its builders may only go here.
FETCH_CHOKEPOINT = "run_owner_correct_fetch"


@dataclass(frozen=True)
class GitOwnershipLintViolation:
    path: Path
    line: int
    detail: str


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _is_git_args_builder(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = _call_name(node.func)
    return name.startswith("git_") and name.endswith("_args")


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


#: `git_fetch_*_ref_args`: a builder whose command is `git fetch`.
FETCH_BUILDER = re.compile(r"git_fetch_\w+_ref_args")


def _is_error_message_join(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Allow `' '.join(git_*_args(...))` only inside an f-string in a return/raise with no enclosing call."""
    join_call = parents.get(node)
    if not (
        isinstance(join_call, ast.Call)
        and isinstance(join_call.func, ast.Attribute)
        and join_call.func.attr == "join"
        and isinstance(join_call.func.value, ast.Constant)
        and isinstance(join_call.func.value.value, str)
    ):
        return False
    in_fstring = False
    cur = parents.get(join_call)
    while cur is not None:
        if isinstance(cur, ast.Call):
            return False
        if isinstance(cur, ast.JoinedStr):
            in_fstring = True
        if isinstance(cur, (ast.Return, ast.Raise)):
            return in_fstring
        if isinstance(cur, ast.stmt):
            return False
        cur = parents.get(cur)
    return False


def git_owner_chokepoint_violations(source: str, path: Path) -> list[GitOwnershipLintViolation]:
    tree = ast.parse(source, filename=str(path))
    parents = _parent_map(tree)
    violations: list[GitOwnershipLintViolation] = []
    for node in ast.walk(tree):
        if not _is_git_args_builder(node):
            continue
        parent = parents.get(node)
        chokepoint = FETCH_CHOKEPOINT if FETCH_BUILDER.fullmatch(_call_name(node.func)) else GIT_CHOKEPOINT
        if isinstance(parent, ast.Call) and _call_name(parent.func) == chokepoint:
            continue
        if _is_error_message_join(node, parents):
            continue
        violations.append(
            GitOwnershipLintViolation(
                path=path,
                line=node.lineno,
                detail=f"git argv builder must be executed through {chokepoint}()",
            )
        )
    return violations


def lint_team_launcher_git_calls(path: Path = TEAM_LAUNCHER) -> list[GitOwnershipLintViolation]:
    # Production modules only (GIT_LINTED_MODULES): tests use the builders as
    # expected argv fixtures.
    return git_owner_chokepoint_violations(path.read_text(encoding="utf-8"), path)


def _format_violations(violations: list[GitOwnershipLintViolation]) -> str:
    return "\n".join(f"{violation.path}:{violation.line}: {violation.detail}" for violation in violations)


def test_raw_runner_git_args_call_is_reported() -> None:
    source = "def fetch(runner, config):\n    return runner(git_fetch_worktree_ref_args(config))\n"
    violations = git_owner_chokepoint_violations(source, Path("bad.py"))
    assert len(violations) == 1
    assert FETCH_CHOKEPOINT in violations[0].detail


def test_owner_chokepoint_git_args_call_is_allowed() -> None:
    source = "def clean(runner, config):\n    return run_owner_correct_git(git_clean_shared_checkout_args(config), runner=runner)\n"
    assert git_owner_chokepoint_violations(source, Path("good.py")) == []


def test_a_fetch_goes_through_the_chokepoint_that_waits_for_another_fetch() -> None:
    for chokepoint, reported in ((FETCH_CHOKEPOINT, 0), (GIT_CHOKEPOINT, 1)):
        source = f"def fetch(runner, config):\n    return {chokepoint}(git_fetch_control_ref_args(config), runner=runner)\n"
        assert len(git_owner_chokepoint_violations(source, Path("fetch.py"))) == reported, chokepoint
    source = "def clean(runner, config):\n    return run_owner_correct_fetch(git_clean_shared_checkout_args(config), runner=runner)\n"
    assert len(git_owner_chokepoint_violations(source, Path("clean.py"))) == 1
    assert not FETCH_BUILDER.fullmatch("git_control_fetch_refspec_args"), "a `git config`, not a fetch"


def test_keyword_git_args_call_is_reported() -> None:
    source = "def fetch(runner, config):\n    return runner(args=git_fetch_worktree_ref_args(config))\n"
    violations = git_owner_chokepoint_violations(source, Path("bad.py"))
    assert len(violations) == 1


def test_sudo_list_starred_git_args_call_is_reported() -> None:
    source = "def fetch(runner, user, config):\n    return runner(['sudo', '-u', user, *git_fetch_worktree_ref_args(config)])\n"
    violations = git_owner_chokepoint_violations(source, Path("bad.py"))
    assert len(violations) == 1


def test_sudo_list_concat_git_args_call_is_reported() -> None:
    source = "def fetch(runner, config):\n    return runner(['sudo'] + git_fetch_worktree_ref_args(config))\n"
    violations = git_owner_chokepoint_violations(source, Path("bad.py"))
    assert len(violations) == 1


def test_assigned_git_args_builder_is_reported() -> None:
    source = "def fetch(runner, config):\n    argv = git_fetch_worktree_ref_args(config)\n    return runner(argv)\n"
    violations = git_owner_chokepoint_violations(source, Path("bad.py"))
    assert len(violations) == 1


def test_returned_git_args_builder_is_reported() -> None:
    source = "def build(config):\n    return git_fetch_worktree_ref_args(config)\n"
    violations = git_owner_chokepoint_violations(source, Path("bad.py"))
    assert len(violations) == 1


def test_joined_git_args_in_returned_fstring_is_allowed() -> None:
    source = "def err(config):\n    return '', f\"`{' '.join(git_fetch_worktree_ref_args(config))}` failed\"\n"
    assert git_owner_chokepoint_violations(source, Path("good.py")) == []


def test_joined_git_args_in_runner_call_is_reported() -> None:
    source = "def fetch(runner, config):\n    return runner(' '.join(git_fetch_worktree_ref_args(config)), shell=True)\n"
    violations = git_owner_chokepoint_violations(source, Path("bad.py"))
    assert len(violations) == 1


def test_joined_git_args_assigned_to_variable_is_reported() -> None:
    source = "def fetch(runner, config):\n    cmd = ' '.join(git_fetch_worktree_ref_args(config))\n    return runner(cmd, shell=True)\n"
    violations = git_owner_chokepoint_violations(source, Path("bad.py"))
    assert len(violations) == 1


def test_literal_git_command_is_outside_builder_lint_scope() -> None:
    source = "def status(runner, path):\n    return runner(['git', '-C', path, 'status'])\n"
    assert git_owner_chokepoint_violations(source, Path("literal.py")) == []


def test_team_launcher_git_calls_use_owner_chokepoint() -> None:
    violations = [violation for path in GIT_LINTED_MODULES for violation in lint_team_launcher_git_calls(path)]
    assert violations == [], _format_violations(violations)


def test_every_module_that_defines_a_git_builder_is_linted() -> None:
    """A builder moved to a new module must not leave the lint behind (SYRD-291)."""
    defining = sorted(
        path for path in (ROOT / "scripts").rglob("*.py")
        if any(
            isinstance(node, ast.FunctionDef) and node.name.startswith("git_") and node.name.endswith("_args")
            for node in ast.parse(path.read_text(encoding="utf-8")).body
        )
    )
    assert defining, "no git_*_args builder found at all; the scan itself is broken"
    unlinted = [path for path in defining if path not in GIT_LINTED_MODULES]
    assert unlinted == [], f"git_*_args builders outside the lint's scope: {unlinted}"


def main() -> int:
    run_module_tests(globals())
    print("team_launcher_git_ownership_lint_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
