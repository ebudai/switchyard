"""Per-function Python and SQL coverage recording and function-level test picking (SYRD-1261).

Part of `tests/sweep.py` (trial). Everything here is opt-in (`--record-functions`, `--by-function`); without those
options, `tests/sweep.py` behaves exactly as before.

Recording:
- Python: `sys.monitoring` (`PY_START` returning `DISABLE` so each executed code object fires once per process).
  In the bwrap sandbox, a patched copy of an existing `.pth` file in `site-packages` is `--ro-bind`ed over the
  original, so every Python process -- including subprocesses started with `env -i` or `python3 -I` -- loads the hook
  without polluting `os.environ` or `sys.path`. On the host, `PYTHONPATH` and `SWITCHYARD_SWEEP_COV_HOOK` carry it.
  Not recorded: Python subprocesses killed with `SIGKILL`, or ended with `SIGTERM` when the process installs no
  handler that exits cleanly through `atexit` (installing a generic `SIGTERM` handler in the hook breaks tests that
  expect default signal death).
- SQL: `tests/temporary_cluster.py` enables `-c track_functions=all` when `sys._sweep_cov_sql_dir` is set and dumps
  `pg_stat_user_functions` (`calls > 0`) from every non-template database right before cluster shutdown.
  Not recorded: `LANGUAGE sql` functions that PostgreSQL inlines into their callers (expanded to callers at pick time).
- Shell: kept by file, as today.

Picking (`--by-function`):
- Maps `git diff -U0` hunks to enclosing Python functions (via AST) and SQL functions (via `CREATE [OR REPLACE]
  FUNCTION` blocks).
- Whatever coverage cannot know keeps today's rule: guards that list the checkout, suites that read a file as text
  rather than running it, changes outside functions (module-level code, tables, non-function grants), shell, docs,
  and suites with no usable function record. New functions go by their callers, falling back to today's rule if none
  were recorded.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
import warnings

import sweep_pick
from sweep_queue import write_atomically

COV_HOOK_ENV = "SWITCHYARD_SWEEP_COV_HOOK"
SQL_COV_ATTR = "_sweep_cov_sql_dir"
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_CREATE_FUNC_RE = re.compile(
    r"(?i)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+([a-zA-Z0-9_.\"]+)"
)
_FUNC_GRANT_RE = re.compile(
    r"(?i)^\s*(?:GRANT|REVOKE)\s+.*?\bON\s+FUNCTION\s+([a-zA-Z0-9_.\"]+)"
)
_SQL_TRIVIAL_RE = re.compile(
    r"(?i)^\s*(?:--.*|BEGIN\s*;|COMMIT\s*;|SET\s+[^;]+;|COMMENT\s+ON\s+FUNCTION\b[^;]+;)?\s*$"
)


def add_arguments(parser) -> None:
    """Register the opt-in trial CLI flags on `tests/sweep.py`'s parser."""
    parser.add_argument("--record-functions", action="store_true",
                        help="record which Python and SQL functions each passing suite ran (trial, SYRD-1261)")
    parser.add_argument("--by-function", action="store_true",
                        help="with --affected: print the by-function pick beside today's (trial, SYRD-1261)")
    parser.add_argument("--functions-file", type=Path, default=None, metavar="FILE",
                        help="where to read/write per-function records (default: sweep-functions.json in cache)")


class FunctionRecorder:
    """Thread-safe collector for `--record-functions` during a sweep."""

    def __init__(self, path: Path, commit: str) -> None:
        import threading
        self.path, self.commit = path, commit
        self._lock = threading.Lock()
        self.seen: dict[str, dict] = {}

    def record(self, suite: str, cov_out: dict[str, object]) -> None:
        with self._lock:
            self.seen[suite] = {
                "commit": self.commit,
                "python": cov_out.get("python", {}),
                "sql": cov_out.get("sql", []),
            }

    def save(self) -> None:
        if self.seen:
            save_function_records(self.path, self.seen)
            print(f"sweep: recorded functions for {len(self.seen)} suites in {self.path}")


def default_functions_path(base_cache_dir: Path) -> Path:
    """Where each suite's last recorded Python and SQL functions are kept."""
    return base_cache_dir.parent / "sweep-functions.json"


def load_function_records(path: Path) -> dict[str, dict]:
    """What each suite was last seen to run: suite -> {commit, python: {file: [fn...]}, sql: [schema.fn...]}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(suite): entry
        for suite, entry in data.items()
        if isinstance(entry, dict) and entry.get("commit")
    }


def save_function_records(path: Path, seen: dict[str, dict]) -> None:
    if not seen:
        return
    merged = {**load_function_records(path), **seen}
    write_atomically(path, json.dumps(merged, sort_keys=True, separators=(",", ":")))


# ---------------------------------------------------------------------------
# Recording hook (injected per suite into scratch)
# ---------------------------------------------------------------------------

_HOOK_TEMPLATE = '''"""Per-suite sys.monitoring function recorder (SYRD-1261)."""
import atexit as _atexit
import os as _os
import signal as _signal
import sys as _sys

_ROOT_PREFIX = {root_prefix!r}
_ROOT_LEN = len(_ROOT_PREFIX)
_PY_DIR = {py_dir!r}
_SQL_DIR = {sql_dir!r}
setattr(_sys, {sql_attr!r}, _SQL_DIR)

if not getattr(_sys, "_sweep_cov_installed", False):
    _sys._sweep_cov_installed = True
    _seen = set()
    _mon = getattr(_sys, "monitoring", None)
    _tool_id = None
    if _mon is not None:
        for _cand in (4, 3, 2, 1):
            try:
                if _mon.get_tool(_cand) is None:
                    _mon.use_tool_id(_cand, "switchyard_sweep_cov")
                    _tool_id = _cand
                    break
            except ValueError:
                continue
    if _tool_id is not None:
        _DISABLE = _mon.DISABLE
        _abspath = _os.path.abspath

        def _on_start(code, _offset):
            fn = code.co_filename
            if fn:
                if fn[0] != "/":
                    fn = _abspath(fn)
                if fn.startswith(_ROOT_PREFIX):
                    qn = code.co_qualname
                    loc = qn.find(".<locals>.")
                    if loc >= 0:
                        qn = qn[:loc]
                    _seen.add((fn[_ROOT_LEN:], qn))
            return _DISABLE

        _mon.register_callback(_tool_id, _mon.events.PY_START, _on_start)
        _mon.set_events(_tool_id, _mon.events.PY_START)

        def _flush():
            if not _seen:
                return
            try:
                lines = "".join(f"{{p}}\\t{{q}}\\n" for p, q in _seen).encode("utf-8", "replace")
                path = f"{{_PY_DIR}}/{{_os.getpid()}}-{{id(_seen)}}.tsv"
                fd = _os.open(path, _os.O_CREAT | _os.O_WRONLY | _os.O_TRUNC, 0o644)
                try:
                    _os.write(fd, lines)
                finally:
                    _os.close(fd)
            except OSError:
                pass

        _atexit.register(_flush)

        if hasattr(_os, "register_at_fork"):
            def _after_fork():
                _seen.clear()
            try:
                _os.register_at_fork(after_in_child=_after_fork)
            except RuntimeError:
                pass
'''


def _find_system_pth() -> Path | None:
    """Find an existing `.pth` file in stdlib site-packages that bwrap can `--ro-bind` over."""
    purelib = sysconfig.get_path("purelib")
    if not purelib:
        return None
    sp = Path(purelib)
    if not sp.is_dir():
        return None
    for candidate in sorted(sp.glob("*.pth")):
        if candidate.is_file():
            return candidate
    return None


class CoverageSession:
    """Per-suite scratch files and collection for Python + SQL function recording."""

    def __init__(self, scratch: Path, root: Path) -> None:
        self.root = root.resolve()
        self.cov_dir = scratch / "cov"
        self.py_dir = self.cov_dir / "py"
        self.sql_dir = self.cov_dir / "sql"
        self.site_dir = self.cov_dir / "site"
        for d, mode in ((self.cov_dir, 0o755), (self.py_dir, 0o1777),
                        (self.sql_dir, 0o1777), (self.site_dir, 0o755)):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(mode)
        self.hook_path = self.cov_dir / "hook.py"
        root_prefix = str(self.root).rstrip("/") + "/"
        self.hook_path.write_text(
            _HOOK_TEMPLATE.format(
                root_prefix=root_prefix,
                py_dir=str(self.py_dir),
                sql_dir=str(self.sql_dir),
                sql_attr=SQL_COV_ATTR,
            ),
            encoding="utf-8",
        )
        self.hook_path.chmod(0o644)
        self._pth_target = _find_system_pth()
        self._pth_override: Path | None = None
        if self._pth_target is not None:
            orig_lines = [
                line for line in self._pth_target.read_text(encoding="utf-8", errors="replace").splitlines()
                if "_sweep_cov_hook" not in line
            ]
            orig = "\n".join(orig_lines).rstrip("\n")
            loader = (
                f"import importlib.util as _u; "
                f"_s = _u.spec_from_file_location('_sweep_cov_hook', {str(self.hook_path)!r}); "
                f"(_s.loader.exec_module(_u.module_from_spec(_s)) if _s and _s.loader else None)"
            )
            self._pth_override = self.cov_dir / self._pth_target.name
            self._pth_override.write_text(f"{orig}\n{loader}\n", encoding="utf-8")
            self._pth_override.chmod(0o644)

        sc = self.site_dir / "sitecustomize.py"
        sc.write_text(
            "import importlib.util as _u, os as _os, sys as _sys\n"
            f"_s = _u.spec_from_file_location('_sweep_cov_hook', {str(self.hook_path)!r})\n"
            "if _s and _s.loader:\n"
            "    _s.loader.exec_module(_u.module_from_spec(_s))\n"
            "if _os.environ.get('SWITCHYARD_TEST_LIVE_ROOTS'):\n"
            f"    _tests = {str(self.root / 'tests')!r}\n"
            "    if _tests not in _sys.path:\n"
            "        _sys.path.append(_tests)\n"
            "    import live_boundary\n"
            "    live_boundary.install_guard_from_env()\n",
            encoding="utf-8",
        )
        sc.chmod(0o644)

    def bwrap_binds(self) -> list[str]:
        if self._pth_target is not None and self._pth_override is not None:
            return ["--ro-bind", str(self._pth_override), str(self._pth_target)]
        return []

    def patch_host_env(self, env: dict[str, str]) -> None:
        env[COV_HOOK_ENV] = str(self.hook_path)
        existing = env.get("PYTHONPATH", "")
        parts = [p for p in existing.split(":") if p]
        if str(self.site_dir) not in parts:
            parts.append(str(self.site_dir))
        env["PYTHONPATH"] = ":".join(parts)

    def patch_sandbox_env(self, env: dict[str, str]) -> None:
        # When bwrap binds the .pth file, no env var is needed at all (even env -i / python3 -I works).
        # Fall back to PYTHONPATH only if no .pth file existed on the host.
        if not self.bwrap_binds():
            self.patch_host_env(env)

    def collect(self) -> dict[str, object]:
        py_funcs: dict[str, set[str]] = {}
        if self.py_dir.is_dir():
            for entry in self.py_dir.iterdir():
                if not entry.is_file() or not entry.name.endswith(".tsv"):
                    continue
                try:
                    text = entry.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for line in text.splitlines():
                    rel, sep, qn = line.partition("\t")
                    if sep and rel and qn:
                        py_funcs.setdefault(rel, set()).add(qn)
        sql_funcs: set[str] = set()
        if self.sql_dir.is_dir():
            for entry in self.sql_dir.iterdir():
                if not entry.is_file():
                    continue
                try:
                    text = entry.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for line in text.splitlines():
                    name = line.strip()
                    if name:
                        sql_funcs.add(name)
        return {
            "python": {path: sorted(names) for path, names in sorted(py_funcs.items())},
            "sql": sorted(sql_funcs),
        }


# ---------------------------------------------------------------------------
# SQL function parsing & PostgreSQL inlining analysis
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SqlFunction:
    name: str  # schema.funcname (normalized lowercase)
    short_name: str
    start_line: int  # 1-indexed inclusive
    end_line: int  # 1-indexed inclusive
    language: str  # "plpgsql", "sql", etc.
    security_definer: bool
    has_set: bool
    body: str

    @property
    def may_be_inlined(self) -> bool:
        """PostgreSQL can inline non-SECURITY DEFINER, non-SET LANGUAGE sql functions."""
        return self.language == "sql" and not self.security_definer and not self.has_set


def _normalize_sql_name(raw: str, default_schema: str = "ticket_board") -> str:
    clean = raw.replace('"', "").strip().lower()
    if "." not in clean:
        return f"{default_schema}.{clean}"
    return clean


def parse_sql_functions(text: str, *, default_schema: str = "ticket_board") -> list[SqlFunction]:
    """Parse `CREATE [OR REPLACE] FUNCTION ... $$ ... $$ LANGUAGE ...;` blocks with 1-indexed line spans."""
    lines = text.splitlines()
    n = len(lines)
    funcs: list[SqlFunction] = []
    i = 0
    while i < n:
        m = _CREATE_FUNC_RE.match(lines[i])
        if not m:
            i += 1
            continue
        start = i + 1
        raw_name = m.group(1)
        # Scan until the terminating `;` outside dollar-quoted body.
        in_dollar: str | None = None
        end = start
        j = i
        while j < n:
            line = lines[j]
            pos = 0
            terminated = False
            while pos < len(line):
                if in_dollar is None:
                    # Skip SQL line comment
                    if line[pos:pos + 2] == "--":
                        break
                    dm = re.match(r"\$([A-Za-z_0-9]*)\$", line[pos:])
                    if dm:
                        in_dollar = dm.group(0)
                        pos += len(in_dollar)
                        continue
                    if line[pos] == ";":
                        end = j + 1
                        terminated = True
                        break
                    pos += 1
                else:
                    idx = line.find(in_dollar, pos)
                    if idx < 0:
                        break
                    pos = idx + len(in_dollar)
                    in_dollar = None
            if terminated:
                break
            j += 1
        else:
            end = n
        block = "\n".join(lines[i:end])
        lang_m = re.search(r"(?i)\bLANGUAGE\s+([A-Za-z0-9_]+)", block)
        language = lang_m.group(1).lower() if lang_m else ""
        sec_def = bool(re.search(r"(?i)\bSECURITY\s+DEFINER\b", block))
        # SET configuration_parameter TO / = inside CREATE FUNCTION header/footer (outside body)
        parts = re.split(r"\$[A-Za-z_0-9]*\$", block)
        outer = " ".join(parts[0::2])
        has_set = bool(re.search(r"(?i)\bSET\s+[A-Za-z_][A-Za-z0-9_]*\s*(?:=|TO)\b", outer))
        norm = _normalize_sql_name(raw_name, default_schema)
        funcs.append(SqlFunction(
            name=norm,
            short_name=norm.split(".", 1)[-1],
            start_line=start,
            end_line=end,
            language=language,
            security_definer=sec_def,
            has_set=has_set,
            body=block,
        ))
        i = end
    return funcs


def sql_callers_map(funcs: list[SqlFunction]) -> dict[str, set[str]]:
    """Map each SQL function name to the set of SQL functions whose body calls it."""
    by_short: dict[str, set[str]] = {}
    for f in funcs:
        by_short.setdefault(f.short_name, set()).add(f.name)
    callers: dict[str, set[str]] = {}
    call_re = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(")
    for f in funcs:
        for called_short in set(call_re.findall(f.body.lower())):
            for target in by_short.get(called_short, ()):
                if target != f.name:
                    callers.setdefault(target, set()).add(f.name)
    return callers


def expand_sql_targets(target_funcs: set[str], schema_funcs: list[SqlFunction],
                       recorded_sql_all: set[str]) -> tuple[set[str], set[str]]:
    """Expand changed SQL functions: if a function may be inlined by PostgreSQL, also include its transitive SQL
    callers (so suites that call an inlined `LANGUAGE sql` helper through a `plpgsql` function are still picked).
    Returns `(effective_targets, unrecorded_targets)`."""
    by_name: dict[str, list[SqlFunction]] = {}
    for f in schema_funcs:
        by_name.setdefault(f.name, []).append(f)
    callers = sql_callers_map(schema_funcs)
    effective: set[str] = set()
    unrecorded: set[str] = set()
    for name in target_funcs:
        defs = by_name.get(name, ())
        may_inline = any(f.may_be_inlined for f in defs) or not defs
        group = {name}
        if may_inline or name not in recorded_sql_all:
            # BFS up SQL callers
            waiting = [name]
            while waiting:
                cur = waiting.pop()
                for caller in callers.get(cur, ()):
                    if caller not in group:
                        group.add(caller)
                        waiting.append(caller)
        if group & recorded_sql_all:
            effective |= (group & recorded_sql_all)
        else:
            unrecorded.add(name)
    return effective, unrecorded


def inlined_sql_report(schema_text: str, recorded_sql_all: set[str]) -> dict[str, list[str]]:
    """Report SQL functions in `schema.sql` that PostgreSQL may inline and that were not counted in
    `pg_stat_user_functions` across a sweep."""
    funcs = parse_sql_functions(schema_text)
    # Keep the latest definition of each function name in schema.sql
    latest: dict[str, SqlFunction] = {}
    for f in funcs:
        latest[f.name] = f
    inlineable = sorted(name for name, f in latest.items() if f.may_be_inlined)
    inlined_uncounted = sorted(name for name in inlineable if name not in recorded_sql_all)
    inlineable_counted = sorted(name for name in inlineable if name in recorded_sql_all)
    non_inlineable_counted = sorted(name for name, f in latest.items()
                                    if not f.may_be_inlined and name in recorded_sql_all)
    non_inlineable_uncounted = sorted(name for name, f in latest.items()
                                      if not f.may_be_inlined and name not in recorded_sql_all)
    return {
        "inlineable_total": inlineable,
        "inlined_not_counted": inlined_uncounted,
        "inlineable_counted": inlineable_counted,
        "plpgsql_or_non_inlineable_counted": non_inlineable_counted,
        "plpgsql_or_non_inlineable_not_counted": non_inlineable_uncounted,
    }


# ---------------------------------------------------------------------------
# Python AST line-to-function mapping & git diff analysis
# ---------------------------------------------------------------------------

def _is_python_file(path: str, text: str) -> bool:
    if path.endswith(".py"):
        return True
    first = text.split("\n", 1)[0]
    return first.startswith("#!") and "python" in first


def _python_line_map(text: str) -> tuple[dict[int, str], set[int], set[int], set[str]] | None:
    """For a Python source file, return:
    - line_to_func: line -> enclosing top-level/method qualname (or '' if outside any def)
    - import_lines: line numbers covered by top-level Import/ImportFrom statements
    - docstring_lines: line numbers covered by module/class/function docstrings
    - all_funcs: set of all top-level/method qualnames defined in the file
    Returns None on SyntaxError."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    line_to_func: dict[int, str] = {}
    import_lines: set[int] = set()
    docstring_lines: set[int] = set()
    all_funcs: set[str] = set()

    def mark_docstring(node: ast.AST) -> None:
        body = getattr(node, "body", None)
        if body:
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                for ln in range(first.lineno, (first.end_lineno or first.lineno) + 1):
                    docstring_lines.add(ln)

    mark_docstring(tree)
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for ln in range(stmt.lineno, (stmt.end_lineno or stmt.lineno) + 1):
                import_lines.add(ln)

    def _def_time_lines(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[int]:
        """Lines in a function definition that execute at import/class-definition time, not on call."""
        lines: set[int] = set()
        for expr in node.decorator_list:
            lines.update(range(expr.lineno, (expr.end_lineno or expr.lineno) + 1))
        for expr in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            lines.update(range(expr.lineno, (expr.end_lineno or expr.lineno) + 1))
        if node.returns is not None:
            lines.update(range(node.returns.lineno, (node.returns.end_lineno or node.returns.lineno) + 1))
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                    *(a for a in (node.args.vararg, node.args.kwarg) if a is not None)):
            if arg.annotation is not None:
                lines.update(range(arg.annotation.lineno, (arg.annotation.end_lineno or arg.annotation.lineno) + 1))
        return lines

    def visit_scope(body: list[ast.stmt], prefix: str, in_func: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                mark_docstring(node)
                qn = in_func if in_func else (f"{prefix}.{node.name}" if prefix else node.name)
                if not in_func:
                    all_funcs.add(qn)
                skip = _def_time_lines(node) if not in_func else set()
                start = node.lineno
                if in_func and node.decorator_list:
                    start = min(start, *(d.lineno for d in node.decorator_list))
                end = node.end_lineno or node.lineno
                for ln in range(start, end + 1):
                    if ln not in skip:
                        line_to_func[ln] = qn
                visit_scope(node.body, qn, qn)
            elif isinstance(node, ast.ClassDef):
                mark_docstring(node)
                cls_name = f"{prefix}.{node.name}" if prefix else node.name
                visit_scope(node.body, cls_name, in_func)

    visit_scope(tree.body, "", "")
    return line_to_func, import_lines, docstring_lines, all_funcs


def _git_output(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else ""


def _git_file_text(root: Path, rev: str, path: str) -> str:
    done = subprocess.run(["git", "-C", str(root), "show", f"{rev}:{path}"],
                          stdin=subprocess.DEVNULL, capture_output=True)
    return done.stdout.decode("utf-8", errors="replace") if done.returncode == 0 else ""


def _diff_hunks(root: Path, base: str, path: str, *, target: str | None = None) -> list[tuple[int, int, int, int]]:
    """Return list of (old_start, old_count, new_start, new_count) from `git diff -U0`."""
    args = ["diff", "-U0", "--no-renames", base]
    if target is not None:
        args.append(target)
    args.extend(["--", path])
    out = _git_output(root, *args)
    hunks: list[tuple[int, int, int, int]] = []
    for line in out.splitlines():
        m = _HUNK_RE.match(line)
        if m:
            old_s = int(m.group(1))
            old_c = int(m.group(2)) if m.group(2) is not None else 1
            new_s = int(m.group(3))
            new_c = int(m.group(4)) if m.group(4) is not None else 1
            hunks.append((old_s, old_c, new_s, new_c))
    return hunks


def _is_comment_or_blank(lines: list[str], ln: int) -> bool:
    if ln < 1 or ln > len(lines):
        return True
    s = lines[ln - 1].strip()
    return not s or s.startswith("#")


def _is_sql_comment_or_blank(lines: list[str], ln: int) -> bool:
    if ln < 1 or ln > len(lines):
        return True
    s = lines[ln - 1].strip()
    return not s or s.startswith("--")


@dataclass
class DiffAnalysis:
    changed_py_funcs: set[tuple[str, str]] = field(default_factory=set)  # (path, qualname)
    new_py_funcs: set[tuple[str, str]] = field(default_factory=set)  # subset of changed_py_funcs
    changed_sql_funcs: set[str] = field(default_factory=set)  # schema.funcname
    py_files_by_func: set[str] = field(default_factory=set)  # python files handled at function granularity
    sql_files_by_func: set[str] = field(default_factory=set)  # sql files handled at function granularity
    fallback_files: set[str] = field(default_factory=set)  # files requiring today's file-level rule
    notes: dict[str, str] = field(default_factory=dict)  # path -> classification note


def analyze_diff(root: Path, base: str, changed: dict[str, str], *, target: str | None = None) -> DiffAnalysis:
    """Classify every changed file into changed Python functions, changed SQL functions, or file-level fallback."""
    result = DiffAnalysis()
    for path, status in sorted(changed.items()):
        old_text = _git_file_text(root, base, path) if status != "A" else ""
        if status == "D":
            new_text = ""
        elif target is None:
            try:
                new_text = (root / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                new_text = ""
        else:
            new_text = _git_file_text(root, target, path)

        if path.endswith(".sql"):
            _analyze_sql_file(root, base, target, path, status, old_text, new_text, result)
        elif _is_python_file(path, new_text or old_text):
            _analyze_py_file(root, base, target, path, status, old_text, new_text, result)
        else:
            result.fallback_files.add(path)
            result.notes[path] = "non-python/sql (file rule)"
    return result


def _analyze_py_file(root: Path, base: str, target: str | None, path: str, status: str,
                     old_text: str, new_text: str, out: DiffAnalysis) -> None:
    if status == "A":
        # New Python file: new code goes by the functions that call it (which are modified in other files).
        # Parse its functions; if nothing else in the diff calls/imports it, pick_by_function will fall back.
        parsed = _python_line_map(new_text)
        if parsed is None:
            out.fallback_files.add(path)
            out.notes[path] = "new python file (syntax error, file rule)"
            return
        _lmap, _imp, _doc, all_funcs = parsed
        out.py_files_by_func.add(path)
        for qn in all_funcs:
            out.new_py_funcs.add((path, qn))
        out.notes[path] = f"new python file ({len(all_funcs)} functions; goes by callers)"
        return
    if status == "D":
        out.fallback_files.add(path)
        out.notes[path] = "deleted python file (file rule)"
        return

    old_parsed = _python_line_map(old_text)
    new_parsed = _python_line_map(new_text)
    if old_parsed is None or new_parsed is None:
        out.fallback_files.add(path)
        out.notes[path] = "python syntax error (file rule)"
        return
    old_map, old_imp, old_doc, old_funcs = old_parsed
    new_map, new_imp, new_doc, new_funcs = new_parsed
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    hunks = _diff_hunks(root, base, path, target=target)
    if not hunks:
        out.py_files_by_func.add(path)
        out.notes[path] = "no diff hunks"
        return

    funcs_hit: set[str] = set()
    outside_real = False
    for old_s, old_c, new_s, new_c in hunks:
        for ln in range(old_s, old_s + old_c):
            fn = old_map.get(ln, "")
            if fn:
                funcs_hit.add(fn)
            elif ln in old_imp or (ln not in old_doc and not _is_comment_or_blank(old_lines, ln)):
                outside_real = True
        for ln in range(new_s, new_s + new_c):
            fn = new_map.get(ln, "")
            if fn:
                funcs_hit.add(fn)
            elif ln in new_imp or (ln not in new_doc and not _is_comment_or_blank(new_lines, ln)):
                outside_real = True

    if outside_real:
        out.fallback_files.add(path)
        for qn in funcs_hit:
            out.changed_py_funcs.add((path, qn))
            if qn not in old_funcs:
                out.new_py_funcs.add((path, qn))
        extra = f" + {len(funcs_hit)} fn" if funcs_hit else ""
        out.notes[path] = f"module-level python change{extra} (file rule + functions)"
        return

    out.py_files_by_func.add(path)
    for qn in funcs_hit:
        out.changed_py_funcs.add((path, qn))
        if qn not in old_funcs:
            out.new_py_funcs.add((path, qn))
    out.notes[path] = f"python functions: {', '.join(sorted(funcs_hit)) or '(comments/docstrings only)'}"


def _analyze_sql_file(root: Path, base: str, target: str | None, path: str, status: str,
                      old_text: str, new_text: str, out: DiffAnalysis) -> None:
    # 1. rbac.sql: if every changed line is GRANT/REVOKE ON FUNCTION (or comment/blank), pick by those functions.
    if path.endswith("/rbac.sql") or path == "rbac.sql":
        if status != "M":
            out.fallback_files.add(path)
            out.notes[path] = "rbac.sql added/deleted (file rule)"
            return
        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()
        hunks = _diff_hunks(root, base, path, target=target)
        grant_funcs: set[str] = set()
        non_func_grant = False
        for old_s, old_c, new_s, new_c in hunks:
            for lines, s, c in ((old_lines, old_s, old_c), (new_lines, new_s, new_c)):
                for ln in range(s, s + c):
                    if _is_sql_comment_or_blank(lines, ln):
                        continue
                    m = _FUNC_GRANT_RE.match(lines[ln - 1])
                    if m:
                        grant_funcs.add(_normalize_sql_name(m.group(1)))
                    else:
                        non_func_grant = True
        if non_func_grant or not grant_funcs:
            out.fallback_files.add(path)
            out.changed_sql_funcs |= grant_funcs
            out.notes[path] = "rbac.sql non-function grant (file rule)"
        else:
            out.sql_files_by_func.add(path)
            out.changed_sql_funcs |= grant_funcs
            out.notes[path] = f"rbac.sql function grants: {', '.join(sorted(grant_funcs))}"
        return

    # 2. New migration file: if it ONLY contains CREATE [OR REPLACE] FUNCTION + function grants/comments/BEGIN/COMMIT,
    #    handle by those functions; if it has DDL (CREATE/ALTER TABLE, etc.) or DML, fall back to file rule.
    if "/migrations/" in path and status == "A":
        funcs = parse_sql_functions(new_text)
        covered: set[int] = set()
        for f in funcs:
            covered.update(range(f.start_line, f.end_line + 1))
        lines = new_text.splitlines()
        outside_ddl = False
        in_grant_do = False
        for idx, line in enumerate(lines, 1):
            if idx in covered or _SQL_TRIVIAL_RE.match(line) or _FUNC_GRANT_RE.match(line):
                continue
            stripped = line.strip()
            # Many migrations wrap GRANT EXECUTE ON FUNCTION in `DO $$ BEGIN IF EXISTS (...) THEN GRANT ... END IF; END $$;`
            if re.match(r"(?i)^DO\s+\$\$", stripped):
                in_grant_do = True
                continue
            if in_grant_do:
                if re.match(r"(?i)^END\s*\$\$\s*;", stripped):
                    in_grant_do = False
                    continue
                if re.search(r"(?i)\b(?:CREATE|ALTER|DROP|INSERT|UPDATE|DELETE)\b", stripped):
                    outside_ddl = True
                    break
                continue
            outside_ddl = True
            break
        if outside_ddl or not funcs:
            out.fallback_files.add(path)
            out.changed_sql_funcs |= {f.name for f in funcs}
            out.notes[path] = "migration with DDL/DML outside functions (file rule)"
        else:
            out.sql_files_by_func.add(path)
            names = {f.name for f in funcs}
            out.changed_sql_funcs |= names
            out.notes[path] = f"function-only migration: {', '.join(sorted(names))}"
        return

    # 3. Modified SQL file (typically schema.sql)
    if status != "M":
        out.fallback_files.add(path)
        out.notes[path] = "sql added/deleted (file rule)"
        return

    old_funcs = parse_sql_functions(old_text)
    new_funcs = parse_sql_functions(new_text)
    old_map: dict[int, str] = {}
    for f in old_funcs:
        for ln in range(f.start_line, f.end_line + 1):
            old_map[ln] = f.name
    new_map: dict[int, str] = {}
    for f in new_funcs:
        for ln in range(f.start_line, f.end_line + 1):
            new_map[ln] = f.name
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    hunks = _diff_hunks(root, base, path, target=target)
    sql_hit: set[str] = set()
    outside_sql = False
    for old_s, old_c, new_s, new_c in hunks:
        for ln in range(old_s, old_s + old_c):
            fn = old_map.get(ln, "")
            if fn:
                sql_hit.add(fn)
            elif not _is_sql_comment_or_blank(old_lines, ln):
                m = _FUNC_GRANT_RE.match(old_lines[ln - 1])
                if m:
                    sql_hit.add(_normalize_sql_name(m.group(1)))
                else:
                    outside_sql = True
        for ln in range(new_s, new_s + new_c):
            fn = new_map.get(ln, "")
            if fn:
                sql_hit.add(fn)
            elif not _is_sql_comment_or_blank(new_lines, ln):
                m = _FUNC_GRANT_RE.match(new_lines[ln - 1])
                if m:
                    sql_hit.add(_normalize_sql_name(m.group(1)))
                else:
                    outside_sql = True

    if outside_sql:
        out.fallback_files.add(path)
        out.changed_sql_funcs |= sql_hit
        out.notes[path] = "sql change outside functions (file rule + functions)"
    else:
        out.sql_files_by_func.add(path)
        out.changed_sql_funcs |= sql_hit
        out.notes[path] = f"sql functions: {', '.join(sorted(sql_hit)) or '(comments only)'}"


# ---------------------------------------------------------------------------
# By-function picker
# ---------------------------------------------------------------------------

@dataclass
class FunctionPick:
    taken: dict[str, str]  # suite -> why
    today: sweep_pick.Pick
    analysis: DiffAnalysis
    recorded_suites: int
    unrecorded_suites: int
    unmatched_funcs: list[str] = field(default_factory=list)


def _changes_between(root: Path, base: str, target: str | None) -> dict[str, str]:
    if target is None:
        return sweep_pick.changes(root, base)
    fields = sweep_pick._git(root, "diff", "--name-status", "--no-renames", "-z", base, target).split("\0")[:-1]
    return {path: status[0] for status, path in zip(fields[0::2], fields[1::2])}


def pick_by_function(
    root: Path,
    base: str,
    suites: list[str],
    func_records: dict[str, dict],
    read_records: dict[str, dict] | None = None,
    *,
    target: str | None = None,
    today: sweep_pick.Pick | None = None,
    only_files: set[str] | None = None,
    tree: sweep_pick.Tree | None = None,
) -> FunctionPick:
    """Pick suites by the Python and SQL functions they ran, keeping today's rule for everything coverage cannot know."""
    read_records = read_records or {}
    changed = _changes_between(root, base, target)
    if only_files is not None:
        changed = {p: s for p, s in changed.items() if p in only_files}
    if tree is None:
        tree = sweep_pick.Tree(root, changed)
    else:
        for p in changed:
            if p not in tree.files:
                tree.files.add(p)
                tree.by_name.setdefault(p.rsplit("/", 1)[-1], []).append(p)
    if today is None:
        if target is None and only_files is None:
            today = sweep_pick.pick(root, base, suites, read_records, wide=False)
        else:
            today = _pick_for_subset(root, base, target or "HEAD", suites, read_records, changed, tree)
    if not changed:
        return FunctionPick({}, today, DiffAnalysis(), 0, 0)

    analysis = analyze_diff(root, base, changed, target=target)

    # Collect all recorded SQL functions across the sweep for inlining expansion
    recorded_sql_all: set[str] = set()
    for rec in func_records.values():
        recorded_sql_all.update(rec.get("sql") or ())

    # Parse schema.sql for SQL inlining/caller expansion
    schema_text = ""
    if analysis.changed_sql_funcs:
        if target is None:
            schema_path = root / "scripts/ticket_board/schema.sql"
            if schema_path.is_file():
                schema_text = schema_path.read_text(encoding="utf-8", errors="replace")
        else:
            schema_text = _git_file_text(root, target, "scripts/ticket_board/schema.sql")
    schema_funcs = parse_sql_functions(schema_text) if schema_text else []
    effective_sql, unrecorded_sql = expand_sql_targets(analysis.changed_sql_funcs, schema_funcs, recorded_sql_all)

    # Check which changed Python functions were actually recorded by at least one suite.
    recorded_py_all: set[tuple[str, str]] = set()
    for rec in func_records.values():
        py_map = rec.get("python") or {}
        for p, fns in py_map.items():
            for fn in fns:
                recorded_py_all.add((p, fn))

    # Existing (non-new) changed Python functions that NO suite in func_records ever ran -> fall back to file rule
    # for that file, so we never silently drop uncovered code.
    unmatched: list[str] = []
    fallback_files = set(analysis.fallback_files)
    existing_changed = analysis.changed_py_funcs - analysis.new_py_funcs
    for pair in sorted(existing_changed):
        if pair not in recorded_py_all:
            # Skip fallback for a changed suite's own test-only function if no other suite ever ran it.
            if pair[0].startswith("tests/") and sweep_pick.SUITE_RE.fullmatch(pair[0]):
                continue
            unmatched.append(f"{pair[0]}:{pair[1]}")
            fallback_files.add(pair[0])
    # New methods (which may override base methods polymorphically) always fall back to file rule;
    # any new top-level function or new file also falls back if no existing function changed to call it.
    for path, qn in sorted(analysis.new_py_funcs):
        if path.startswith("tests/") and sweep_pick.SUITE_RE.fullmatch(path):
            if "." in qn:
                fallback_files.add(path)
            continue
        if "." in qn or not existing_changed:
            fallback_files.add(path)
    for path in sorted(analysis.py_files_by_func):
        if changed.get(path) == "A" and not existing_changed:
            if not (path.startswith("tests/") and sweep_pick.SUITE_RE.fullmatch(path)):
                fallback_files.add(path)
    # Unrecorded SQL functions (neither directly recorded nor called by a recorded SQL function) -> fall back to schema.sql
    for sql_fn in sorted(unrecorded_sql):
        unmatched.append(f"sql:{sql_fn}")
        for sql_p in analysis.sql_files_by_func:
            fallback_files.add(sql_p)

    # Precompute today's pick for fallback_files ONLY (if any)
    fallback_pick: dict[str, str] = {}
    if fallback_files:
        fb_changed = {p: changed[p] for p in fallback_files if p in changed}
        fb_res = _pick_for_subset(root, base, target, suites, read_records, fb_changed, tree)
        fallback_pick = fb_res.taken

    # Which suites are guards?
    guards: dict[str, str] = {}
    own_cache: dict[str, list[str]] = {}
    for suite in suites:
        own = tree.own(suite)
        own_cache[suite] = own
        g = sweep_pick._guard(tree, suite, own)
        if g:
            guards[suite] = g

    # Check commit staleness for func_records
    since_cache: dict[str, set[str] | None] = {}

    def _moved_since(rec_commit: str) -> set[str] | None:
        if rec_commit not in since_cache:
            if not rec_commit:
                since_cache[rec_commit] = None
            else:
                out = _git_output(root, "diff", "--name-only", "--no-renames", rec_commit, base)
                # Verify rec_commit exists
                ok = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{rec_commit}^{{commit}}"],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                since_cache[rec_commit] = set(out.splitlines()) if ok.returncode == 0 else None
        return since_cache[rec_commit]

    taken: dict[str, str] = {}
    recorded_suites = 0
    unrecorded_suites = 0

    for suite in suites:
        if suite in changed:
            taken[suite] = "new" if changed[suite] == "A" else "changed"
            continue
        if suite in guards:
            taken[suite] = guards[suite]
            continue

        rec = func_records.get(suite)
        usable = False
        if rec is not None:
            # For replay on historical commits (target is not None), we use the current recorded map
            # as long as the suite itself exists in func_records (a replay measures the recorded sweep against past commits).
            if target is not None:
                usable = True
            else:
                moved = _moved_since(str(rec.get("commit", "")))
                if moved is not None and not (moved & set(own_cache[suite])):
                    usable = True

        if not usable:
            unrecorded_suites += 1
            if suite in today.taken:
                taken[suite] = f"{today.taken[suite]} (no function record)"
            continue

        recorded_suites += 1
        reasons: list[str] = []

        # 1. File-level fallback changes (shell, docs, module-level code, DDL, uncovered functions)
        if suite in fallback_pick:
            reasons.append(fallback_pick[suite])

        # 2. Changed Python functions actually executed by this suite
        py_map = rec.get("python") or {}
        py_hits = [
            f"{sweep_pick._short(p)}:{qn}"
            for p, qn in sorted(analysis.changed_py_funcs)
            if qn in py_map.get(p, ())
        ]
        if py_hits:
            more = f" (+{len(py_hits) - 1} more)" if len(py_hits) > 1 else ""
            reasons.append(f"ran {py_hits[0]}{more}")

        # 3. Changed SQL functions actually executed by this suite
        sql_set = set(rec.get("sql") or ())
        sql_hits = sorted(effective_sql & sql_set)
        if sql_hits:
            more = f" (+{len(sql_hits) - 1} more)" if len(sql_hits) > 1 else ""
            reasons.append(f"ran SQL {sql_hits[0]}{more}")

        # 4. Suites that READ or inspect a changed .py or .sql file's source/definitions
        if not reasons:
            src_info = tree.source(suite)
            direct_names = src_info.imports | src_info.names
            read_files = set(read_records.get(suite, {}).get("files", ()))
            suite_text: str | None = None

            def _suite_text() -> str:
                nonlocal suite_text
                if suite_text is None:
                    try:
                        suite_text = (root / suite).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        suite_text = ""
                return suite_text

            for p in sorted(analysis.py_files_by_func):
                if (p in direct_names or p in read_files) and p not in py_map:
                    reasons.append(f"reads {sweep_pick._short(p)} without running it")
                    break
                if p in src_info.names:
                    reasons.append(f"names {sweep_pick._short(p)} as a file")
                    break
                if p in direct_names and ("getsource" in _suite_text() or "getsourcelines" in _suite_text()):
                    reasons.append(f"inspects source of {sweep_pick._short(p)}")
                    break
            if not reasons and analysis.sql_files_by_func:
                for p in sorted(analysis.sql_files_by_func):
                    if p in direct_names and not sql_set:
                        reasons.append(f"reads {sweep_pick._short(p)} without running SQL")
                        break
                if not reasons and suite in today.taken:
                    st = _suite_text()
                    if "pg_get_functiondef" in st or "pg_proc" in st:
                        reasons.append("inspects SQL function definitions (pg_proc/pg_get_functiondef)")
                    else:
                        for fn in sorted(analysis.changed_sql_funcs):
                            bare = fn.split(".", 1)[-1]
                            if bare and bare in st:
                                reasons.append(f"reads SQL text naming {bare}")
                                break

        if reasons:
            taken[suite] = "; ".join(reasons)

    ordered = {s: taken[s] for s in suites if s in taken}
    return FunctionPick(ordered, today, analysis, recorded_suites, unrecorded_suites, unmatched)


def _pick_today_at_target(root: Path, base: str, target: str, suites: list[str],
                          read_records: dict[str, dict], changed: dict[str, str]) -> sweep_pick.Pick:
    tree = sweep_pick.Tree(root, changed)
    return _pick_for_subset(root, base, target, suites, read_records, changed, tree)


def _pick_for_subset(root: Path, base: str, target: str | None, suites: list[str],
                     read_records: dict[str, dict], subset_changed: dict[str, str],
                     tree: sweep_pick.Tree) -> sweep_pick.Pick:
    """Run today's file-level picking logic for a specific subset of changed files (without modifying sweep_pick)."""
    # Reuse sweep_pick's exact logic by temporarily passing a lightweight monkey-patched changes/Tree,
    # or running the exact file-level selection rules directly.
    targets = set(subset_changed)
    if not targets:
        return sweep_pick.Pick({}, len(suites), {}, 0, 0)
    each = {t: tree.reaching([t], through_program=False) for t in sorted(targets)}
    direct = tree.reaching(targets, through_program=False)
    whole: dict[str, str] | None = None
    taken: dict[str, str] = {}
    opening: dict[str, str] = {}
    cleared: set[str] = set()
    guards: set[str] = set()
    beside = {
        path
        for new, status in subset_changed.items()
        if status == "A" and not new.endswith((".py", ".sh"))
        and not new.startswith(("docs/", "tests/")) and "/" in new
        for path in tree.folders.get(new.rsplit("/", 1)[0], ())
        if path.endswith(Path(new).suffix)
    }
    for suite in suites:
        own = tree.own(suite)
        guard = sweep_pick._guard(tree, suite, own)
        if guard:
            guards.add(suite)
        if suite in subset_changed:
            taken[suite] = "new" if subset_changed[suite] == "A" else "changed"
            continue
        named = (tree.source(suite).imports | tree.source(suite).names) & targets
        if named:
            taken[suite] = f"imports or names {sweep_pick._short(min(named))}"
            continue
        if guard:
            taken[suite] = guard
            continue
        helped = {t for t, found in each.items() if suite in found}
        rec = read_records.get(suite)
        seen = set(rec.get("files", ())) if rec else set()
        if rec and not (rec.get("git") and (sweep_pick._INSTALLERS & seen
                                            or any(tree.source(p).copies for p in own))):
            if helped & (seen | {p for p in targets if subset_changed[p] != "M"}):
                taken[suite] = f"imports or names {sweep_pick._way(direct, suite)}"
                continue
            if seen & (targets | beside):
                opening[suite] = f"opened {sweep_pick._short(min(seen & (targets | beside)))}"
            if helped and suite not in taken:
                cleared.add(suite)
            continue
        if helped:
            taken[suite] = f"imports or names {sweep_pick._way(direct, suite)}"
            continue
        if whole is None:
            whole = tree.reaching(targets, through_program=True)
        if suite in whole:
            opening[suite] = f"reaches {sweep_pick._way(whole, suite)}"
        elif seen & (targets | beside):
            opening[suite] = f"opened {sweep_pick._short(min(seen & (targets | beside)))}"

    unnamed: dict[str, list[str]] = {}
    for path in sorted(targets):
        namers = set(tree.reaching([path], through_program=False)) & set(suites) - guards - cleared
        if not path.startswith(("tests/", "docs/")) and not namers:
            unnamed[path] = sweep_pick._openers(tree, path, list(opening), read_records, beside)
    added = dict.fromkeys(unnamed, 0)
    fallback: dict[str, str] = {}
    for turn in range(sweep_pick.OPENERS_A_FILE):
        for path, openers in unnamed.items():
            if turn < len(openers) and len(fallback) < sweep_pick.OPENERS_IN_ALL and openers[turn] not in fallback:
                fallback[openers[turn]] = f"opens {sweep_pick._short(path)}, which only guards name, if any"
                added[path] += 1
    every = {**fallback, **taken}
    return sweep_pick.Pick(
        {s: every[s] for s in suites if s in every},
        len(suites), subset_changed, 0, 0, False, len(set(opening) - set(every)), added, {},
    )


def estimate_seconds(suites: Iterable[str], times: dict[str, float], jobs: int, untimed: float) -> float:
    ts = [times.get(s, untimed) for s in suites]
    return max(max(ts, default=0.0), sum(ts) / max(1, jobs))


def describe_by_function(fp: FunctionPick, *, seconds: dict[str, float], jobs: int, untimed: float) -> list[str]:
    """Print the by-function pick with reasons, beside today's pick."""
    lines = [f"sweep: [by-function] takes {Path(suite).stem}: {why}" for suite, why in fp.taken.items()]
    fn_est = estimate_seconds(fp.taken, seconds, jobs, untimed)
    td_est = estimate_seconds(fp.today.taken, seconds, jobs, untimed)
    only_fn = sorted(Path(s).stem for s in set(fp.taken) - set(fp.today.taken))
    only_td = sorted(Path(s).stem for s in set(fp.today.taken) - set(fp.taken))
    lines.append(
        f"sweep: [by-function] {len(fp.today.changed)} changed files -> {len(fp.taken)} of {fp.today.total} suites "
        f"(~{fn_est / 60:.1f} min at {jobs} jobs) vs today's {len(fp.today.taken)} (~{td_est / 60:.1f} min)"
    )
    lines.append(
        f"sweep: [by-function] {fp.recorded_suites} suites judged by function coverage, "
        f"{fp.unrecorded_suites} without a usable record"
    )
    if only_fn:
        lines.append(f"sweep: [by-function] added over today ({len(only_fn)}): {', '.join(only_fn[:20])}"
                     + (f" ... (+{len(only_fn) - 20} more)" if len(only_fn) > 20 else ""))
    if only_td:
        lines.append(f"sweep: [by-function] dropped from today ({len(only_td)}): {', '.join(only_td[:20])}"
                     + (f" ... (+{len(only_td) - 20} more)" if len(only_td) > 20 else ""))
    if fp.unmatched_funcs:
        lines.append(f"sweep: [by-function] uncovered functions fell back to file rule ({len(fp.unmatched_funcs)}): "
                     + ", ".join(fp.unmatched_funcs[:10]))
    return lines
