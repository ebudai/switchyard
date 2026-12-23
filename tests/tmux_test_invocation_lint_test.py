#!/usr/bin/env python3
"""Source lint for tmux invocations.

Rules:
- tests/ tmux invocations must use an explicit -L or -S socket for isolation.
  Both pin which server is meant and both beat an inherited `TMUX`; a bare
  invocation, or one isolated only by `TMUX_TMPDIR`, resolves to the caller's
  own server instead -- which is how a viewer suite run from a role pane
  disconnected a live desktop twice (SYRD-219).
- a tests/ module that invokes tmux must also isolate the user bus, or every
  pane it opens asks the live tenant's systemd manager for a transient scope
  however private its socket is. `bus_isolation_violations` is that rule; it is
  asserted repository-wide from tmux_user_bus_isolation_test rather than folded
  into `lint_tmux_sources`, whose own aggregate is red on main for unrelated
  reasons (SYRD-55). Importing the isolation applies nothing: it has to be
  called, and called before the suite first starts tmux (SYRD-1087).
- tests/ and scripts/ must never invoke the tmux server-shutdown command
  *unqualified*. Killing a server you named explicitly is how a private
  fixture tears itself down; killing whichever server happens to answer is
  the defect. The rule was an absolute ban, which is why five suites carried
  a violation nobody could clear: the correct teardown was itself forbidden.
- scripts/ may use a project's default tmux socket; the -L test-isolation rule
  does not apply there.

Known non-goals: absolute tmux paths such as "/usr/bin/tmux", subprocess
function aliases such as ``from subprocess import run``, tmux argv variables
not built in Return/Assign/AnnAssign, dynamically assembled tmux subcommands,
and shell=True command strings.
"""

from __future__ import annotations

import ast
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from standalone_test_runner import run_module_tests

TESTS_DIR = ROOT / "tests"
SCRIPTS_DIR = ROOT / "scripts"
SUBPROCESS_TMUX_CALLS = frozenset({"call", "check_call", "check_output", "Popen", "run"})
FORBIDDEN_TMUX_COMMAND = "kill-server"
#: The module that puts a process on a bus reaching no user manager.
BUS_ISOLATION_MODULE = "tmux_bus_isolation"
BUS_ISOLATION_CALL = "isolate_tmux_bus"
#: Modules that apply it on import, so importing one of them is enough. `tmux_bus_isolation` itself is not one: it
#: only defines the call (SYRD-1087).
BUS_ISOLATING_MODULES = frozenset({"standalone_test_runner", "team_launcher_test_helpers", "tmux_socket_cleanup"})


@dataclass(frozen=True)
class TmuxLintViolation:
    path: Path
    line: int
    detail: str


@dataclass(frozen=True)
class TmuxLintTree:
    root: Path
    require_explicit_socket: bool


def _python_source_paths(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if _is_python_source_path(path))


def _is_python_source_path(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.suffix == ".py":
        return True
    try:
        with path.open("rb") as handle:
            first_line = handle.readline(200)
    except OSError:
        return False
    return first_line.startswith(b"#!") and b"python" in first_line.lower()


def _subprocess_call_name(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Attribute):
        return None
    if not isinstance(node.value, ast.Name) or node.value.id != "subprocess":
        return None
    if node.attr not in SUBPROCESS_TMUX_CALLS:
        return None
    return node.attr


@dataclass(frozen=True)
class TmuxArgvShape:
    starts_with_tmux: bool
    has_explicit_socket: bool
    literal_args: tuple[str, ...]


def _literal_string_value(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _literal_string_value(node.left)
        right = _literal_string_value(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _literal_string_constants(node: ast.AST) -> list[str]:
    literal_value = _literal_string_value(node)
    if literal_value is not None:
        return [literal_value]
    if isinstance(node, (ast.List, ast.Tuple)):
        values: list[str] = []
        for element in node.elts:
            literal_element = _literal_string_value(element)
            if literal_element is not None:
                values.append(literal_element)
        return values
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [*_literal_string_constants(node.left), *_literal_string_constants(node.right)]
    return []


#: The two ways an invocation pins which server it means. Both beat an
#: inherited `TMUX`, which is the whole point: measured from inside a live
#: pane, a bare `tmux` and a `TMUX_TMPDIR`-only `tmux` both resolve to the
#: pane's own server, while `-L` and `-S` resolve where they say (SYRD-219).
SOCKET_FLAGS = ("-L", "-S")


def _names_a_socket(literals: list[str]) -> bool:
    return any(flag in literals for flag in SOCKET_FLAGS)


def _names_tmux(node: ast.AST) -> bool:
    """`tmux`, a path to it, or a name that holds it (`REAL_TMUX`, `self.tmux_bin`): a test that resolves the real
    binary by absolute path -- as a PATH wrapper needs it to -- is checked like one that names it (SYRD-814)."""
    literal = _literal_string_value(node)
    if literal is not None:
        return literal == "tmux" or literal.endswith("/tmux")
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    return "tmux" in name.lower()


def _tmux_argv_shape(node: ast.AST, *, concatenated: bool = False) -> TmuxArgvShape | None:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _tmux_argv_shape(node.left, concatenated=True)
        if left is None:
            return None
        return TmuxArgvShape(
            starts_with_tmux=left.starts_with_tmux,
            has_explicit_socket=left.has_explicit_socket
            or _names_a_socket(_literal_string_constants(node.right)),
            literal_args=(*left.literal_args, *_literal_string_constants(node.right)),
        )
    if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
        return None
    first = node.elts[0]
    if not _names_tmux(first):
        return None
    literals = _literal_string_constants(node)
    # A name-led sequence is an argv once anything follows the name as an argument -- a string, a starred
    # `*args`, or a list added to it (`[REAL_TMUX, *args]`, `[tmux_bin] + argv`: a helper that forwards its
    # arguments, the shape that most needs its socket checked; Audit of SYRD-814). Only a bare pair such as
    # `return tmux, table`, which returns a function, is not.
    starred = any(isinstance(element, ast.Starred) for element in node.elts[1:])
    if _literal_string_value(first) is None and not literals and not starred and not concatenated:
        return None
    return TmuxArgvShape(
        starts_with_tmux=True,
        # `tmux -V` prints the client's version and asks no server anything.
        has_explicit_socket=_names_a_socket(literals) or literals[-1:] == ["-V"] and len(literals) <= 2,
        literal_args=tuple(literals),
    )


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _is_tmux_argv_builder(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    parent = parents.get(node)
    return (
        isinstance(parent, (ast.Return, ast.Assign, ast.AnnAssign))
        and getattr(parent, "value", None) is node
    )


def tmux_subprocess_violations(source: str, path: Path) -> list[TmuxLintViolation]:
    tree = ast.parse(source, filename=str(path))
    violations: list[TmuxLintViolation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        call_name = _subprocess_call_name(node.func)
        if call_name is None:
            continue
        argv = _tmux_argv_shape(node.args[0])
        if argv is None or not argv.starts_with_tmux:
            continue
        if argv.has_explicit_socket:
            continue
        violations.append(
            TmuxLintViolation(
                path=path,
                line=node.lineno,
                detail=f"subprocess.{call_name} tmux argv lacks explicit -L socket",
            )
        )
    return violations


def tmux_argv_builder_violations(source: str, path: Path) -> list[TmuxLintViolation]:
    tree = ast.parse(source, filename=str(path))
    parents = _parent_map(tree)
    violations: list[TmuxLintViolation] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple, ast.BinOp)):
            continue
        if not _is_tmux_argv_builder(node, parents):
            continue
        argv = _tmux_argv_shape(node)
        if argv is None or not argv.starts_with_tmux or argv.has_explicit_socket:
            continue
        violations.append(
            TmuxLintViolation(
                path=path,
                line=node.lineno,
                detail="tmux argv builder lacks explicit -L socket",
            )
        )
    return violations


def _imported_module_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module.split(".")[0])
            names.update(alias.name for alias in node.names)
    return names


def _invokes_tmux(tree: ast.AST) -> bool:
    """Whether this module actually runs tmux, rather than naming it."""
    parents = _parent_map(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args and _subprocess_call_name(node.func):
            shape = _tmux_argv_shape(node.args[0])
            if shape is not None and shape.starts_with_tmux:
                return True
        if isinstance(node, (ast.List, ast.Tuple, ast.BinOp)) and _is_tmux_argv_builder(node, parents):
            shape = _tmux_argv_shape(node)
            if shape is not None and shape.starts_with_tmux:
                return True
    imported = _imported_module_names(tree)
    return bool(imported & {"tmux_socket_cleanup"}) or "run_isolated_tmux" in imported


def _called_name(node: ast.Call) -> str:
    return getattr(node.func, "id", None) or getattr(node.func, "attr", None) or ""


def _applies_bus_isolation(statement: ast.stmt) -> bool:
    """The call itself, as a statement of its own, or an import of a module that makes it on import."""
    if isinstance(statement, (ast.Import, ast.ImportFrom)):
        return bool(_imported_module_names(statement) & BUS_ISOLATING_MODULES)
    value = statement.value if isinstance(statement, (ast.Expr, ast.Assign, ast.AnnAssign)) else None
    return isinstance(value, ast.Call) and _called_name(value) == BUS_ISOLATION_CALL


def _nodes_run_by(statement: ast.AST) -> list[ast.AST]:
    """The statement's own nodes, in source order: a `def`, `class` or `lambda` body does not run with it."""
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return []
    return [statement, *(node for child in ast.iter_child_nodes(statement) for node in _nodes_run_by(child))]


def _starts_tmux(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    if isinstance(node, ast.Call):
        if _called_name(node) == "run_isolated_tmux":
            return True
        if not node.args or not _subprocess_call_name(node.func):
            return False
        shape = _tmux_argv_shape(node.args[0])
    elif isinstance(node, (ast.List, ast.Tuple, ast.BinOp)) and _is_tmux_argv_builder(node, parents):
        shape = _tmux_argv_shape(node)
    else:
        return False
    # `tmux -V` starts no server.
    return shape is not None and shape.starts_with_tmux and shape.literal_args[-1:] != ("-V",)


def _first_reached(tree: ast.Module) -> tuple[bool, int] | None:
    """Which the module reaches first as it runs: the isolation (True) or a tmux start (False), with its line.

    Follows the top-level statements and, where one calls a function of this module by name, that function's body,
    so `main()` and the helpers it calls are read in the order they run. None when neither is reached: a call that
    sits in a function nothing calls by name isolates nothing.
    """
    parents = _parent_map(tree)
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    entered: set[str] = set()

    def walk(statements: list[ast.stmt]) -> tuple[bool, int] | None:
        for statement in statements:
            if _applies_bus_isolation(statement):
                return True, statement.lineno
            for node in _nodes_run_by(statement):
                if _starts_tmux(node, parents):
                    return False, node.lineno
                name = node.func.id if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) else ""
                if name in functions and name not in entered:
                    entered.add(name)
                    found = walk(functions[name].body)
                    if found:
                        return found
        return None

    return walk(tree.body)


def bus_isolation_violations(source: str, path: Path) -> list[TmuxLintViolation]:
    """A module that starts tmux panes must not be able to reach a user bus."""
    tree = ast.parse(source, filename=str(path))
    if not _invokes_tmux(tree):
        return []
    reached = _first_reached(tree)
    if reached is not None and reached[0]:
        return []
    return [
        TmuxLintViolation(
            path=path,
            line=reached[1] if reached else 1,
            detail=(
                f"invokes tmux without isolating the user bus first; import {BUS_ISOLATION_MODULE} "
                f"and call {BUS_ISOLATION_CALL}() before the first tmux start, or import a module that does"
            ),
        )
    ]


def forbidden_server_shutdown_violations(source: str, path: Path) -> list[TmuxLintViolation]:
    tree = ast.parse(source, filename=str(path))
    violations: list[TmuxLintViolation] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple, ast.BinOp)):
            continue
        argv = _tmux_argv_shape(node)
        if argv is None or not argv.starts_with_tmux:
            continue
        if FORBIDDEN_TMUX_COMMAND in argv.literal_args and not argv.has_explicit_socket:
            violations.append(
                TmuxLintViolation(
                    path=path,
                    line=node.lineno,
                    detail=(
                        "tmux server shutdown without an explicit -L/-S socket is "
                        "forbidden in tests/ and scripts/"
                    ),
                )
            )
    return violations


def lint_tmux_sources(
    trees: tuple[TmuxLintTree, ...] = (
        TmuxLintTree(TESTS_DIR, require_explicit_socket=True),
        TmuxLintTree(SCRIPTS_DIR, require_explicit_socket=False),
    ),
) -> list[TmuxLintViolation]:
    violations: list[TmuxLintViolation] = []
    for tree in trees:
        for path in _python_source_paths(tree.root):
            source = path.read_text(encoding="utf-8")
            found: list[TmuxLintViolation] = []
            if tree.require_explicit_socket:
                found.extend(tmux_subprocess_violations(source, path))
                found.extend(tmux_argv_builder_violations(source, path))
            found.extend(forbidden_server_shutdown_violations(source, path))
            violations.extend(without_data_argv(found, source))
    return violations


#: A tmux argv a test hands to a boundary checker as data, never runs (SYRD-814: live_boundary's own cases).
DATA_ARGV_MARKER = "tmux-lint: argv-as-data"


def without_data_argv(violations: list[TmuxLintViolation], source: str) -> list[TmuxLintViolation]:
    """The findings, less those on a line that says its tmux argv is data: that line only, never the next."""
    lines = source.splitlines()
    return [v for v in violations if not (0 < v.line <= len(lines) and DATA_ARGV_MARKER in lines[v.line - 1])]


def lint_test_sources(tests_dir: Path = TESTS_DIR) -> list[TmuxLintViolation]:
    return lint_tmux_sources((TmuxLintTree(tests_dir, require_explicit_socket=True),))


def _format_violations(violations: list[TmuxLintViolation]) -> str:
    return "\n".join(f"{violation.path}:{violation.line}: {violation.detail}" for violation in violations)


def test_subprocess_tmux_without_socket_is_reported() -> None:
    source = "import subprocess\nsubprocess.run(['tmux', 'new-session', '-d'])\n"
    violations = tmux_subprocess_violations(source, Path("bad_test.py"))
    assert len(violations) == 1
    assert "lacks explicit -L" in violations[0].detail


def test_subprocess_tmux_with_socket_is_allowed() -> None:
    source = "import subprocess\nsubprocess.run(['tmux', '-L', 'scratch', 'new-session', '-d'])\n"
    assert tmux_subprocess_violations(source, Path("good_test.py")) == []


def test_subprocess_tmux_with_starred_args_requires_socket() -> None:
    source = "import subprocess\nsubprocess.run(['tmux', *args])\n"
    violations = tmux_subprocess_violations(source, Path("bad_test.py"))
    assert len(violations) == 1
    assert "lacks explicit -L" in violations[0].detail


def test_subprocess_tmux_list_concat_requires_socket() -> None:
    source = "import subprocess\nsubprocess.run(['tmux'] + args)\n"
    violations = tmux_subprocess_violations(source, Path("bad_test.py"))
    assert len(violations) == 1
    assert "lacks explicit -L" in violations[0].detail


def test_returned_tmux_argv_builder_requires_socket() -> None:
    source = "def tmux_args(args):\n    return ['tmux', *args]\n"
    violations = tmux_argv_builder_violations(source, Path("bad_test.py"))
    assert len(violations) == 1
    assert "builder lacks explicit -L" in violations[0].detail


def test_assigned_tmux_argv_builder_requires_socket() -> None:
    source = "def run(args):\n    isolated_args = ['tmux', *args]\n"
    violations = tmux_argv_builder_violations(source, Path("bad_test.py"))
    assert len(violations) == 1
    assert "builder lacks explicit -L" in violations[0].detail


def test_tmux_argv_builder_with_socket_is_allowed() -> None:
    source = "def tmux_args(server, args):\n    return ['tmux', '-L', server, *args]\n"
    assert tmux_argv_builder_violations(source, Path("good_test.py")) == []


def test_assertion_tmux_literals_are_not_builder_violations() -> None:
    source = "def test_calls():\n    assert runner.calls[0] == ['tmux', 'has-session', '-t', 'pgu-ops']\n"
    assert tmux_argv_builder_violations(source, Path("good_test.py")) == []


def test_tmux_without_bus_isolation_is_reported() -> None:
    source = "import subprocess\nsubprocess.run(['tmux', '-L', 's', 'new-session', '-d'])\n"
    violations = bus_isolation_violations(source, Path("bad_test.py"))
    assert len(violations) == 1
    assert "isolating the user bus" in violations[0].detail


def test_tmux_with_direct_bus_isolation_is_allowed() -> None:
    source = (
        "import subprocess\n"
        "from tmux_bus_isolation import isolate_tmux_bus\n"
        "isolate_tmux_bus()\n"
        "subprocess.run(['tmux', '-L', 's', 'new-session', '-d'])\n"
    )
    assert bus_isolation_violations(source, Path("good_test.py")) == []


def test_tmux_through_an_isolating_helper_is_allowed() -> None:
    source = (
        "from team_launcher_test_helpers import *\n"
        "import subprocess\n"
        "subprocess.run(['tmux', '-L', 's', 'new-session', '-d'])\n"
    )
    assert bus_isolation_violations(source, Path("good_test.py")) == []


_IMPORT_ISOLATION = "from tmux_bus_isolation import isolate_tmux_bus\n"
_START_TMUX = "subprocess.run(['tmux', '-L', 's', 'new-session', '-d'])\n"


def _bus_findings(body: str) -> list[int]:
    return [violation.line for violation in bus_isolation_violations("import subprocess\n" + body, Path("x_test.py"))]


def test_importing_the_isolation_without_calling_it_is_reported() -> None:
    assert _bus_findings(_IMPORT_ISOLATION + _START_TMUX) == [3]
    assert _bus_findings("import tmux_bus_isolation\n" + _START_TMUX) == [3]


def test_bus_isolation_after_the_first_tmux_start_is_reported() -> None:
    assert _bus_findings(_IMPORT_ISOLATION + _START_TMUX + "isolate_tmux_bus()\n") == [3]
    late_in_main = (_IMPORT_ISOLATION + "def start():\n    " + _START_TMUX
                    + "def main():\n    start()\n    isolate_tmux_bus()\nraise SystemExit(main())\n")
    assert _bus_findings(late_in_main) == [4]
    late_helper = _START_TMUX + "import tmux_socket_cleanup\n"
    assert _bus_findings(late_helper) == [2]


def test_bus_isolation_in_a_function_nothing_runs_is_reported() -> None:
    uncalled = _IMPORT_ISOLATION + "def setup():\n    isolate_tmux_bus()\n" + _START_TMUX
    assert _bus_findings(uncalled) == [5]
    never_run = _IMPORT_ISOLATION + "def test_x():\n    " + _START_TMUX + "def setup():\n    isolate_tmux_bus()\n"
    assert _bus_findings(never_run) == [1]


def test_bus_isolation_reached_through_main_is_allowed() -> None:
    in_main = ("def child():\n    pass\n"
               "def start():\n    " + _START_TMUX
               + "def main():\n    child()\n    from tmux_bus_isolation import isolate_tmux_bus\n"
               "    isolate_tmux_bus()\n    start()\n"
               "if __name__ == '__main__':\n    raise SystemExit(main())\n")
    assert _bus_findings(in_main) == []
    through_setup = (_IMPORT_ISOLATION + "def setup():\n    isolate_tmux_bus()\n"
                     "def main():\n    setup()\n    " + _START_TMUX + "main()\n")
    assert _bus_findings(through_setup) == []


def test_a_version_probe_before_isolation_is_allowed() -> None:
    probe = "subprocess.run(['tmux', '-L', 's', '-V'])\n"
    assert _bus_findings(_IMPORT_ISOLATION + probe + "isolate_tmux_bus()\n" + _START_TMUX) == []


def test_every_module_trusted_to_isolate_on_import_does() -> None:
    for name in sorted(BUS_ISOLATING_MODULES):
        reached = _first_reached(ast.parse((TESTS_DIR / f"{name}.py").read_text(encoding="utf-8")))
        assert reached is not None and reached[0], (name, reached)


def test_a_module_that_only_names_tmux_needs_no_isolation() -> None:
    source = "def test_calls():\n    assert runner.calls[0] == ['tmux', 'has-session', '-t', 'x']\n"
    assert bus_isolation_violations(source, Path("good_test.py")) == []


def test_forbidden_server_shutdown_is_reported() -> None:
    source = f"command = ['tmux', '{FORBIDDEN_TMUX_COMMAND}']\n"
    violations = forbidden_server_shutdown_violations(source, Path("bad_test.py"))
    assert len(violations) == 1
    assert "server shutdown" in violations[0].detail


def test_forbidden_server_shutdown_matches_resolved_string_literals() -> None:
    source = 'command = ["tmux", "kill" "-server"]\n'
    violations = forbidden_server_shutdown_violations(source, Path("bad_test.py"))
    assert len(violations) == 1
    assert "server shutdown" in violations[0].detail


def test_forbidden_server_shutdown_ignores_non_tmux_literals() -> None:
    source = f'FORBIDDEN_TMUX_COMMAND = "{FORBIDDEN_TMUX_COMMAND}"\n'
    assert forbidden_server_shutdown_violations(source, Path("good_test.py")) == []


def test_lint_scans_nested_tests_and_helpers() -> None:
    with tempfile.TemporaryDirectory(prefix="tmux-lint-scan.") as tmp:
        tmp_path = Path(tmp)
        nested = tmp_path / "nested"
        nested.mkdir()
        helper = tmp_path / "helper.py"
        helper.write_text("def tmux_args(args):\n    return ['tmux', *args]\n", encoding="utf-8")
        nested_test = nested / "x_test.py"
        nested_test.write_text("import subprocess\nsubprocess.run(['tmux'] + args)\n", encoding="utf-8")

        violations = lint_test_sources(tmp_path)
        paths = {violation.path for violation in violations}
        assert helper in paths
        assert nested_test in paths


def test_lint_scans_scripts_for_forbidden_server_shutdown() -> None:
    with tempfile.TemporaryDirectory(prefix="tmux-lint-scripts.") as tmp:
        tmp_path = Path(tmp)
        scripts_dir = tmp_path / "scripts"
        tests_dir = tmp_path / "tests"
        scripts_dir.mkdir()
        tests_dir.mkdir()
        script = scripts_dir / "team_launcher.py"
        script.write_text(f"def tmux_args():\n    return ['tmux', '{FORBIDDEN_TMUX_COMMAND}']\n", encoding="utf-8")

        violations = lint_tmux_sources(
            (
                TmuxLintTree(tests_dir, require_explicit_socket=True),
                TmuxLintTree(scripts_dir, require_explicit_socket=False),
            )
        )

        assert len(violations) == 1
        assert violations[0].path == script
        assert "server shutdown" in violations[0].detail


def test_lint_scans_extensionless_python_scripts_for_forbidden_server_shutdown() -> None:
    with tempfile.TemporaryDirectory(prefix="tmux-lint-scripts.") as tmp:
        tmp_path = Path(tmp)
        scripts_dir = tmp_path / "scripts"
        tests_dir = tmp_path / "tests"
        scripts_dir.mkdir()
        tests_dir.mkdir()
        script = scripts_dir / "ticket-board-verify-resume"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "def tmux_args():\n"
            "    return ['tmux', 'kill' '-server']\n",
            encoding="utf-8",
        )

        violations = lint_tmux_sources(
            (
                TmuxLintTree(tests_dir, require_explicit_socket=True),
                TmuxLintTree(scripts_dir, require_explicit_socket=False),
            )
        )

        assert len(violations) == 1
        assert violations[0].path == script
        assert "server shutdown" in violations[0].detail


def test_scripts_tmux_without_socket_is_allowed() -> None:
    with tempfile.TemporaryDirectory(prefix="tmux-lint-scripts.") as tmp:
        scripts_dir = Path(tmp) / "scripts"
        scripts_dir.mkdir()
        script = scripts_dir / "team_launcher.py"
        script.write_text("def tmux_args(role):\n    return ['tmux', 'kill-session', '-t', role]\n", encoding="utf-8")

        assert lint_tmux_sources((TmuxLintTree(scripts_dir, require_explicit_socket=False),)) == []


def test_tmux_by_path_or_by_name_needs_a_socket_too() -> None:
    source = ("import subprocess\n"
              "REAL_TMUX = '/usr/bin/tmux'\n"
              "subprocess.run([REAL_TMUX, 'new-session', '-d'])\n"
              "subprocess.run(['/usr/bin/tmux', 'ls'])\n"
              "subprocess.run([REAL_TMUX, '-L', 'mine', 'ls'])\n"
              "subprocess.run([REAL_TMUX, '-V'])\n"
              "def forwards(*args):\n    return subprocess.run([REAL_TMUX, *args])\n"
              "def forwards_tuple(*argv):\n    return subprocess.run((tmux_bin, *argv))\n"
              "def added(argv):\n    return subprocess.run([tmux_bin] + list(argv))\n"
              "def pinned(*args):\n    return subprocess.run([REAL_TMUX, '-L', 'mine', *args])\n"
              "def pair():\n    return tmux, table\n")
    with tempfile.TemporaryDirectory(prefix="tmux-lint-path.") as tmp:
        tests_dir = Path(tmp) / "tests"
        tests_dir.mkdir()
        (tests_dir / "path_test.py").write_text(source, encoding="utf-8")
        found = lint_tmux_sources((TmuxLintTree(tests_dir, require_explicit_socket=True),))
    assert sorted({v.line for v in found if "socket" in v.detail}) == [3, 4, 8, 10, 12], _format_violations(found)


def test_argv_marked_as_data_is_allowed_on_its_own_line_only() -> None:
    source = ("CASES = (\n"
              "    (['tmux', 'kill-server'], {}),  # tmux-lint: argv-as-data\n"
              "    (['tmux', 'kill-server'], {}),\n"
              ")\n")
    with tempfile.TemporaryDirectory(prefix="tmux-lint-data.") as tmp:
        tests_dir = Path(tmp) / "tests"
        tests_dir.mkdir()
        (tests_dir / "boundary_test.py").write_text(source, encoding="utf-8")
        found = lint_tmux_sources((TmuxLintTree(tests_dir, require_explicit_socket=True),))
    assert [v.line for v in found] == [3], _format_violations(found)


def test_tests_do_not_use_unisolated_tmux() -> None:
    violations = lint_tmux_sources()
    assert violations == [], _format_violations(violations)


def main() -> int:
    run_module_tests(globals())
    print("tmux_test_invocation_lint_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
