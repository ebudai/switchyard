"""Which suites a change touches (SYRD-1119), for `tests/sweep.py --affected`.

Part of `tests/sweep.py`. A suite is taken when it is changed or new, when it imports or names a changed file, itself or
through its own test helpers (another suite it borrows a rig from is not one), or when it finds files by listing the
checkout, itself or with a lint suite's scan (a guard).

A suite that only opens or reaches a changed file is counted and left to the next full sweep; `--wide` takes it too
(SYRD-1233). Nor does a changed file that only a test helper of a suite names take it, where a record shows it never
opened it (SYRD-1241).

What a suite opens is read from what a recorded full sweep saw it open (`sweep_trace`), or, for a suite with no usable
record, from everything its imports and names lead to, its test helpers' among them, and from any changed file an
unusable record of it saw it open. In doubt, it is counted.

A changed file that only guards name, or nothing does, takes a few of the suites that open it: those that open the
fewest other files of its kind, so the ones most about it.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
import re
import subprocess
import warnings

from sweep_reads import _contents

_TOKEN = re.compile(r"[\w./@-]+")
_DOTTED = re.compile(r"(?:scripts|tests)(?:\.\w+)+")
#: What a shell path that starts with a variable names below it: `"$SCRIPT_DIR/ticket_board/x.py"`.
_VARIABLE_PATH = re.compile(r"\$\{?\w+\}?/([\w./@-]+)")
_MODULE_NAME = re.compile(r"[A-Za-z_]\w*(?:\.\w+)*")
_LOADERS = {"import_module", "__import__"}
#: An import written in code a program hands to a Python of its own (`python -c`, a written module).
_CODE_IMPORT = re.compile(r"(?:^|[;\n])[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import[ \t]+([\w \t,()]+)|import[ \t]+([\w.]+))")
_GLOBS = {"glob", "rglob", "iterdir", "walk", "listdir", "scandir"}
_GIT_LISTS = {"ls-files", "ls-tree", "grep"}
#: Code of a suite's own that takes the checkout's current files out of git, and runs that copy: what it was seen to
#: open then says nothing about what it ran. Taking an older commit to compare against is not this.
_COPIES_CHECKOUT = re.compile(r"[\"']clone[\"'][^)\]]*?\b(?:ROOT|REPO|REPO_ROOT|__file__)\b"
                              r"|\bgit\s+clone\b[^\n]*\$\{?(?:ROOT|REPO)\b|[\"']archive[\"'],\s*[\"']HEAD[\"']")
#: The programs that do the same to the checkout they are run from.
_INSTALLERS = {"install", "scripts/install-switchyard"}
_NO_EDGES = (".md", ".json", ".sql", ".txt", ".png", ".jpg", ".html", ".css")
SUITE_RE = re.compile(r"tests/[^/]+_test\.(?:py|sh)")
#: For a changed file that no suite but a guard names, how many of the suites that open it are taken, and how many
#: that is over all such files of one change.
OPENERS_A_FILE, OPENERS_IN_ALL = 20, 40


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if done.returncode != 0:
        raise SystemExit(f"sweep: git {' '.join(args)} failed in {root}: {done.stderr.strip()}")
    return done.stdout


def changes(root: Path, base: str) -> dict[str, str]:
    """Every path that differs between `base` and the working tree, new untracked files included: path -> A, M or D."""
    fields = _git(root, "diff", "--name-status", "--no-renames", "-z", base).split("\0")[:-1]
    changed = {path: status[0] for status, path in zip(fields[0::2], fields[1::2])}
    for path in _git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        if path:
            changed[path] = "A"
    return changed


@dataclass
class _Source:
    imports: set[str]
    names: set[str]
    lists: str = ""  # how it finds files of the checkout by listing, if it does
    lists_program: str = ""  # the same, where what it lists is the program: what a helper's listing counts for
    copies: bool = False


class Tree:
    """The files of a checkout and what each one imports or names."""

    def __init__(self, root: Path, changed: Iterable[str] = ()) -> None:
        self.root = root
        listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
        # A removed file is kept among the names: whoever still names it is what its removal breaks.
        self.files = {path for path in listed if path} | set(changed)
        self.by_name: dict[str, list[str]] = {}
        self.folders: dict[str, list[str]] = {}
        for path in self.files:
            self.by_name.setdefault(path.rsplit("/", 1)[-1], []).append(path)
            parts = path.split("/")[:-1]
            for depth in range(len(parts)):
                self.folders.setdefault("/".join(parts[:depth + 1]), []).append(path)
        #: Folders naming which means every file in them: the ones that hold no program.
        self.data_folders: dict[str, list[str]] = {}
        for folder, inside in self.folders.items():
            if not any(path.endswith(".py") for path in inside):
                self.data_folders.setdefault(folder.rsplit("/", 1)[-1], []).extend(inside)
        self._sources: dict[str, _Source] = {}
        self._users: tuple[dict[str, list[str]], dict[str, set[str]]] | None = None

    def text(self, path: str) -> str:
        try:
            return (self.root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _module(self, dotted: str, user: str) -> str | None:
        relative = dotted.replace(".", "/")
        here = user.rsplit("/", 1)[0] + "/" if "/" in user else ""
        for prefix in (here, "", "tests/", "scripts/", "scripts/ticket_board/"):
            for suffix in (".py", "/__init__.py"):
                if prefix + relative + suffix in self.files:
                    return prefix + relative + suffix
        return None

    def _named(self, value: str) -> set[str]:
        """The files a piece of text names: by path, by a path's tail, by module, or whole by file name."""
        found: set[str] = set()
        for token in _TOKEN.findall(value):
            token = token.removeprefix("./").rstrip(".")
            if token in self.files:
                found.add(token)
            elif "/" in token:
                tail = token.rsplit("/", 1)[-1]
                found.update(path for path in self.by_name.get(tail, ())
                             if token.endswith("/" + path) or path.endswith("/" + token.lstrip("/")))
                if token.strip("/") in self.folders:
                    found.update(self.data_folders.get(tail, ()))
            elif _DOTTED.fullmatch(token):
                module = self._module(token, "")
                if module:
                    found.add(module)
        for rest in _VARIABLE_PATH.findall(value):
            rest = rest.rstrip(".")
            tail = rest.rsplit("/", 1)[-1]
            found.update(path for path in self.by_name.get(tail, ()) if path == rest or path.endswith("/" + rest))
            if any(folder == rest or folder.endswith("/" + rest) for folder in self.folders):
                found.update(self.data_folders.get(tail, ()))
        whole = value.strip()
        if "." in whole or "-" in whole or "_" in whole:
            found.update(self.by_name.get(whole, ()))
        return found

    def _last_part(self, value: str) -> set[str]:
        """What the last part of a built path names: `ROOT / "scripts" / "switchyard"`, `DOCS / "onboarding"`."""
        return set(self.by_name.get(value, ())) | set(self.data_folders.get(value, ())) | self._named(value)

    def source(self, path: str) -> _Source:
        known = self._sources.get(path)
        if known is None:
            known = self._sources[path] = self._read(path)
        return known

    def _read(self, path: str) -> _Source:
        return _Source(set(), set()) if path.endswith(_NO_EDGES) else self.read_text_of(path, self.text(path))

    def read_text_of(self, path: str, text: str) -> _Source:
        """What `text`, as the file `path`, imports or names."""
        first = text.split("\n", 1)[0]
        if path.endswith(".py") or (first.startswith("#!") and "python" in first):
            try:
                with warnings.catch_warnings():  # a file's own warnings are its suite's to report
                    warnings.simplefilter("ignore")
                    parsed = ast.parse(text)
                return self._read_python(path, parsed, text)
            except (SyntaxError, ValueError):
                return _Source(set(), self._named(text))
        names: set[str] = set()
        if path.endswith(".sh") or first.startswith("#!") or path == "install":
            for line in text.splitlines():
                if not line.lstrip().startswith("#"):
                    names |= self._named(line)
        names.discard(path)
        return _Source(set(), names, copies=bool(_COPIES_CHECKOUT.search(text)))

    def _read_python(self, path: str, parsed: ast.Module, text: str) -> _Source:
        imports: set[str] = set()
        names: set[str] = set()
        in_tests = path.startswith("tests/")
        skip: set[int] = set()  # docstrings, and the inner parts of a path built in steps
        nodes = list(ast.walk(parsed))  # once: walking is most of what a pick costs
        for node in nodes:
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                    skip.add(id(first.value))

        def add_import(dotted: str) -> None:
            module = self._module(dotted, path) if dotted else None
            if module:
                imports.add(module)
                # Importing a module runs the `__init__` of each package it is in.
                parts = module.split("/")[:-1]
                packages = ("/".join(parts[:depth + 1]) + "/__init__.py" for depth in range(len(parts)))
                imports.update(package for package in packages if package in self.files)

        # A file that loads a module whose name it holds in a variable can load any module it names.
        by_name = any(isinstance(node, ast.Call) and _called(node) in _LOADERS and node.args
                      and not isinstance(node.args[0], ast.Constant) for node in nodes)

        values = _assigned(nodes)[1] if in_tests else {}

        for node in nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add_import(alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    base = ".".join(path.split("/")[:-node.level] + ([base] if base else []))
                add_import(base)
                for alias in node.names:
                    add_import(f"{base}.{alias.name}" if base else alias.name)
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                if isinstance(node.left, ast.BinOp):
                    skip.add(id(node.left))
                part = node.right
                if id(node) not in skip and isinstance(part, ast.Constant) and isinstance(part.value, str):
                    names |= self._last_part(part.value)
            elif isinstance(node, ast.Call):
                called = _called(node)
                # A loader of the program's own: `_import_tb("claude_sdk_stop")`.
                if "import" in called and node.args:
                    part = node.args[0]
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        add_import(part.value)
                # A suite that copies a folder of the program to run the copy uses every file in it.
                if in_tests and called == "copytree" and node.args:
                    names.update(self.folders.get(_folder(node.args[0], path, values) or "", ()))
                if called in ("join", "joinpath", "Path") and node.args:
                    part = node.args[-1]
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        names |= self._last_part(part.value)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                value = node.value
                if by_name and _MODULE_NAME.fullmatch(value):
                    add_import(value)
                if "import " in value:
                    for found in _CODE_IMPORT.finditer(value):
                        add_import(found[1] or found[3])
                        for name in re.findall(r"\w+", found[2] or ""):
                            add_import(f"{found[1]}.{name}")
                # In the program, a path written in a sentence is help for a reader, not a file it opens.
                if in_tests or not any(c.isspace() for c in value.strip()):
                    names |= self._named(value)
        imports.discard(path)
        names.discard(path)
        lists, lists_program = _lists(path, nodes) if in_tests else ("", "")
        return _Source(imports, names, lists=lists, lists_program=lists_program,
                       copies=bool(_COPIES_CHECKOUT.search(text)))

    def reaching(self, targets: Iterable[str], *, through_program: bool) -> dict[str, str]:
        """Every file that leads to one of `targets`, each with the next file on its way there. Without
        `through_program`, only a step a test helper takes is followed further, and another suite is no helper: what
        borrows its rig does not run its tests."""
        users, importers = self.users()
        found: dict[str, str] = {target: "" for target in targets}
        waiting = sorted(found)
        first = set(waiting)
        for used in waiting:  # grows as it is read
            if not through_program and used not in first \
                    and (not used.startswith("tests/") or SUITE_RE.fullmatch(used)):
                continue
            # A suite that only names another (a list of suites) does not run it; one that imports it does.
            named = through_program or used in first or not SUITE_RE.fullmatch(used)
            for user in sorted(users.get(used, ()) if named else importers.get(used, ())):
                if user not in found:
                    found[user] = used
                    waiting.append(user)
        return found

    def users(self) -> tuple[dict[str, list[str]], dict[str, set[str]]]:
        """For each file, who imports or names it, and who imports it."""
        if self._users is None:
            users: dict[str, list[str]] = {}
            importers: dict[str, set[str]] = {}
            for path in self.files:
                source = self.source(path)
                for used in source.imports | source.names:
                    users.setdefault(used, []).append(path)
                for used in source.imports:
                    importers.setdefault(used, set()).add(path)
            self._users = users, importers
        return self._users

    def own(self, suite: str) -> list[str]:
        """`suite` and the test helpers it leads to, a suite it imports among them."""
        seen, waiting = {suite}, [suite]
        for path in waiting:
            source = self.source(path)
            helpers = {used for used in source.names if not SUITE_RE.fullmatch(used)}
            for used in source.imports | helpers:
                if used.startswith("tests/") and used not in seen:
                    seen.add(used)
                    waiting.append(used)
        return waiting


def _called(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _folder(node: ast.AST, path: str, values: dict[str, ast.AST], depth: int = 40) -> str | None:
    """The path in the checkout that an expression of `path` stands for ('' is its root), or None if not known."""
    def of(inner: ast.AST) -> str | None:
        return _folder(inner, path, values, depth - 1) if depth else None

    def above(found: str | None, steps: int) -> str | None:
        for _ in range(steps):
            found = None if not found else found.rpartition("/")[0]
        return found

    if isinstance(node, ast.Name):
        return path if node.id == "__file__" else of(values[node.id]) if node.id in values else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("resolve", "absolute"):
        return of(node.func.value)
    if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("Path", "str") and len(node.args) == 1:
        return of(node.args[0])
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        return above(of(node.value), 1)
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents" \
            and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
        return above(of(node.value.value), node.slice.value + 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and isinstance(node.right, ast.Constant):
        left = of(node.left)
        return None if left is None else f"{left}/{node.right.value}".strip("/")
    return None


def _assigned(nodes: list[ast.AST]) -> tuple[set[str], dict[str, ast.AST]]:
    """The names a file builds from its own place, and what each was first given."""
    rooted: set[str] = set()
    values: dict[str, ast.AST] = {}

    def is_rooted(node: ast.AST) -> bool:
        return any(isinstance(n, ast.Name) and (n.id == "__file__" or n.id in rooted) for n in ast.walk(node))

    assigned = [node for node in nodes if isinstance(node, ast.Assign)]
    for _ in range(3):
        for node in assigned:
            if is_rooted(node.value):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        rooted.add(target.id)
                        values.setdefault(target.id, node.value)
    return rooted, values


def _lists(path: str, nodes: list[ast.AST]) -> tuple[str, str]:
    """How a test file finds files of its own checkout by listing them, or ''; and the same where what it lists is the
    program (the root, or under `scripts/`)."""
    rooted, values = _assigned(nodes)

    def is_rooted(node: ast.AST) -> bool:
        return any(isinstance(n, ast.Name) and (n.id == "__file__" or n.id in rooted) for n in ast.walk(node))

    found = ""
    for node in nodes:
        if isinstance(node, ast.Constant) and node.value in _GIT_LISTS:
            return "asks git which files there are", "asks git which files there are"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _GLOBS:
            listed = node.func.value
            if isinstance(listed, ast.Name) and listed.id == "os" and node.args:
                listed = node.args[0]
            if is_rooted(listed) and ".venv" not in ast.unparse(listed):
                how = f"lists {ast.unparse(listed)[:60]}"
                folder = _folder(listed, path, values)
                if folder is not None and (folder == "" or folder.split("/")[0] == "scripts"):
                    return how, how
                found = found or how
    return found, ""


@dataclass
class _Since:
    """What has happened between the commit a record was made at and the base, as it bears on that record."""

    moved: set[str]  # the files that differ
    affected: set[str]  # the targets, and the moved files that now import or name one
    gained: dict[str, set[str]]  # a moved program file -> what it imports or names now and did not then
    came_or_went: set[str]  # files added or removed since: the record cannot say whether a suite would open one


def _since(tree: Tree, targets: set[str], recorded: str, base: str) -> _Since | None:
    """None when the recorded commit is not known here: a record of it then says nothing."""
    done = subprocess.run(["git", "-C", str(tree.root), "diff", "--name-status", "--no-renames", "-z", recorded, base],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if done.returncode != 0:
        return None
    fields = done.stdout.split("\0")[:-1]
    status = {path: state[0] for state, path in zip(fields[0::2], fields[1::2])}
    moved = {path for path in status if path in tree.files}
    affected = set(targets)
    while True:
        more = {path for path in moved - affected if (tree.source(path).imports | tree.source(path).names) & affected}
        if not more:
            break
        affected |= more
    program = sorted(path for path in moved if not path.startswith("tests/") and not path.endswith(_NO_EDGES))
    then = {path: tree.read_text_of(path, text) for path, text in _contents(tree.root, recorded, program)}
    gained = {}
    for path in program:
        now, before = tree.source(path), then.get(path, _Source(set(), set()))
        gained[path] = (now.imports | now.names) - (before.imports | before.names)
    return _Since(moved, affected, gained, {path for path, state in status.items() if state != "M"})


@dataclass
class Pick:
    taken: dict[str, str]  # suite -> why, in the order of the suites given
    total: int
    changed: dict[str, str]
    recorded: int  # suites judged by a record
    static: int  # suites judged by everything they reach, for want of one
    wide: bool = False
    left: int = 0  # suites that only open or reach a changed file, and are not taken
    unnamed: dict[str, int] = field(default_factory=dict)  # a changed file only guards name -> openers taken for it
    met: dict[str, int] = field(default_factory=dict)  # of those with none taken -> openers that run for another change


def _short(path: str) -> str:
    return path.removeprefix("scripts/")


def _way(found: dict[str, str], suite: str) -> str:
    """How `suite` gets to a changed file, from `Tree.reaching`."""
    steps = []
    at = found[suite]
    while at:
        steps.append(at)
        at = found[at]
    if len(steps) == 1:
        return _short(steps[0])
    return f"{_short(steps[-1])} (from {_short(steps[0])}{', ' + str(len(steps) - 2) + ' steps' if len(steps) > 2 else ''})"


def _guard(tree: Tree, suite: str, own: list[str]) -> str:
    """Why `suite` guards the whole checkout, or ''."""
    lists = tree.source(suite).lists
    if lists or suite.endswith("_lint_test.py"):
        return f"a guard: {lists or 'lint'}"
    helper = next((path for path in own if path != suite and tree.source(path).lists_program), "")
    if helper:
        return f"a guard: {tree.source(helper).lists_program} (in {helper})"
    lint = next((path for path in sorted(tree.source(suite).imports) if path.endswith("_lint_test.py")), "")
    return f"a guard: scans with {lint}" if lint else ""


def _same_kind(path: str, other: str) -> bool:
    return path != other and Path(path).parent == Path(other).parent and Path(path).suffix == Path(other).suffix


def _openers(tree: Tree, path: str, suites: list[str], records: dict[str, dict], beside: set[str]) -> list[str]:
    """The suites of `suites` that open or reach `path`, the most about it first: by the fewest other files of its kind
    a record saw them open, then, without a record that saw it, by the fewest steps to it."""
    reached = tree.reaching([path], through_program=True)
    near = {other for other in beside if _same_kind(path, other)}
    ranked = []
    for suite in suites:
        seen = set(records.get(suite, {}).get("files", ()))
        if path in seen or seen & near:
            ranked.append((0, sum(_same_kind(path, other) for other in seen), suite))
        elif suite in reached:
            steps, at = 0, reached[suite]
            while at:
                steps, at = steps + 1, reached[at]
            ranked.append((1, steps, suite))
    return [suite for *_, suite in sorted(ranked)]


def pick(root: Path, base: str, suites: list[str], records: dict[str, dict] | None = None, *,
         wide: bool = False) -> Pick:
    """The suites of `suites` that the change from `base` to the working tree of `root` touches, each with why. With
    `wide`, those that only open or reach a changed file too."""
    changed = changes(root, base)
    tree = Tree(root, changed)
    targets = set(changed)
    records = records or {}
    each = {target: tree.reaching([target], through_program=False) for target in sorted(targets)}
    direct = tree.reaching(targets, through_program=False)
    whole: dict[str, str] | None = None
    since: dict[str, _Since | None] = {}
    taken: dict[str, str] = {}
    opening: dict[str, str] = {}  # what only opens or reaches a changed file
    cleared: set[str] = set()  # what a helper names a changed file for, and a record says never opened it
    guards: set[str] = set()
    recorded = static = 0
    # A data file new to a folder is found by whoever reads the ones beside it.
    beside = {path for new, status in changed.items() if status == "A" and not new.endswith((".py", ".sh"))
              and not new.startswith(("docs/", "tests/")) and "/" in new
              for path in tree.folders.get(new.rsplit("/", 1)[0], ()) if path.endswith(Path(new).suffix)}
    for suite in suites:
        if not changed:
            break
        own = tree.own(suite)
        guard = _guard(tree, suite, own)
        if guard:
            guards.add(suite)
        if suite in changed:
            taken[suite] = "new" if changed[suite] == "A" else "changed"
            continue
        named = (tree.source(suite).imports | tree.source(suite).names) & targets
        if named:
            taken[suite] = f"imports or names {_short(min(named))}"
            continue
        if guard:
            taken[suite] = guard
            continue
        helped = {target for target, found in each.items() if suite in found}  # what only a helper of its own names
        record = records.get(suite)
        seen = set(record.get("files", ())) if record else set()
        known = None
        if record and not (record.get("git") and (_INSTALLERS & seen
                                                  or any(tree.source(path).copies for path in own))):
            commit = str(record.get("commit", ""))
            if commit not in since:
                since[commit] = _since(tree, targets, commit, base)
            known = since[commit]
        # A suite or helper that has changed since may now do what it did not do when it was watched.
        if known is not None and not known.moved & set(own):
            recorded += 1
            opened = seen & (known.affected | beside)
            # A helper names what it may never open (a stand-in folder): the record says which, of a file that was
            # there to open both then and now.
            if helped & (seen | known.came_or_went | {path for path in targets if changed[path] != "M"}):
                taken[suite] = f"imports or names {_way(direct, suite)}"
                continue
            if opened:
                opening[suite] = f"opened {_short(min(opened))} when swept at {commit[:8]}"
                if not helped:
                    continue
            steps = {(path, step) for path in seen & set(known.gained) for step in known.gained[path] - seen}
            if steps:
                if whole is None:
                    whole = tree.reaching(targets, through_program=True)
                leading = sorted((path, step) for path, step in steps if step in whole)
                if leading and helped:
                    opening.pop(suite, None)
                    taken[suite] = f"imports or names {_way(direct, suite)}"
                elif leading:
                    path, step = leading[0]
                    opening[suite] = f"opened {_short(path)}, which has since come to use {_short(step)}"
            if helped and suite not in taken:
                cleared.add(suite)
            continue
        if helped:
            taken[suite] = f"imports or names {_way(direct, suite)}"
            continue
        static += 1
        if whole is None:
            whole = tree.reaching(targets, through_program=True)
        if suite in whole:
            opening[suite] = f"reaches {_way(whole, suite)}"
        elif seen & (targets | beside):
            opening[suite] = f"opened {_short(min(seen & (targets | beside)))} in an earlier sweep"

    # A changed file that only guards name, or nothing does, would otherwise go by with no suite of what it does.
    unnamed: dict[str, list[str]] = {}
    for path in [] if wide else sorted(targets):
        # (not a document: no suite tests prose it does not name)
        namers = set(tree.reaching([path], through_program=False)) & set(suites) - guards - cleared
        if not path.startswith(("tests/", "docs/")) and not namers:
            unnamed[path] = _openers(tree, path, list(opening), records, beside)
    added = dict.fromkeys(unnamed, 0)
    fallback: dict[str, str] = {}
    for turn in range(OPENERS_A_FILE):  # one each in turn, so no file takes the whole number
        for path, openers in unnamed.items():
            if turn < len(openers) and len(fallback) < OPENERS_IN_ALL and openers[turn] not in fallback:
                fallback[openers[turn]] = f"opens {_short(path)}, which only guards name, if any"
                added[path] += 1
    every = {**(opening if wide else fallback), **taken}
    # Where none is added for a file, those that open it and run for another change.
    ran = [suite for suite in every if suite not in guards]
    met = {path: len(_openers(tree, path, ran, records, beside)) for path, count in added.items() if not count}
    return Pick({suite: every[suite] for suite in suites if suite in every}, len(suites), changed, recorded, static,
                wide, len(set(opening) - set(every)), added, met)
