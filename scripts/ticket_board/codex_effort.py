"""Start Codex in a role's pane with the role's effort in the form that Codex takes (SYRD-1147).

The launcher writes a Codex role's effort as `-c model_reasoning_effort="<level>"`, which every Codex reads and
codex-cli 0.180.0 calls deprecated. Its interactive program has no flag for the effort (nor has 0.181.0-alpha.22);
it can layer a profile, `$CODEX_HOME/<name>.config.toml`, over the shared `config.toml`. So this runs in the pane,
as the pane's own account, asks the Codex it is about to start for its `--help`, and becomes that Codex by exec with

* `--effort <level>`, where the help lists that flag;
* else `--profile <name>`, where the help lists profile files, with the role's level in a file of the role's own;
* else, or whenever the level would not be certain to apply, the `-c` form as it was given.

The profile's name ends in the level, so a process's command line says what it was started with. Codex writes what a
person changes in the pane (its `[tui]` table) into the profile, so a start changes only the effort in it, and a new
level takes the role's file along under its new name.

Codex also writes there what it was told to trust: folders (`[projects]`) and hooks (`[hooks.state]`). Those answers are
the project's: the other roles' Codex and Switchyard's checks read them from the shared `config.toml` alone. So a pane
that has such a question to ask starts without a profile, and an answer the shared file has too is taken out of the
profile, which would outrank it when it is older.

`-c` is kept, and works as it always did, when:

* the role's own arguments name a `--profile`: Codex takes only one, and `-c` still outranks it;
* the project's `.codex/config.toml` sets the effort: it outranks a profile, but not `-c` (measured, 0.180.0);
* Codex has not been told whether to trust the folder, or a hook of the account's `hooks.json` waits for approval;
* the pane runs as root, or the Codex home is another account's: nothing is written there;
* the file cannot be written, or one of that name is not Switchyard's.

Standard library only, and `codex_hook_trust.py` beside it: the pane runs this file by its path, and the board's
listener imports `effort_in`.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

sys.dont_write_bytecode = True

KEY = "model_reasoning_effort"
SUFFIX = ".config.toml"
#: The first line of a profile Switchyard wrote, which names the pane it is for. Only such a file is changed or removed.
MARK = "# Written by Switchyard for the pane {pane}: its effort is set here at every start (SYRD-1147)."
#: A Codex that never answers `--help` is started with `-c` after this; 0.180.0 answers in 0.02 s. A runtime switch
#: watches the pane for `RuntimeHandover.settle_seconds` from its registration, and has to see Codex itself in it.
HELP_TIMEOUT_SECONDS = 2.0
_LEVEL = re.compile(r"[a-z]+")
_OUR_NAME = re.compile(r"switchyard-[A-Za-z0-9_-]+-([a-z]+)")


class KeepConfigForm(Exception):
    """Why this start keeps the `-c` form."""


def pane_command(pane: str, command: Sequence[str], *, python: str = "python3") -> list[str]:
    """`command`, started through this file when it gives Codex an effort; otherwise as it is."""
    words = [str(word) for word in command]
    if not split_effort(words)[0]:
        return words
    return [python, "-I", str(Path(__file__).resolve()), "--pane", pane, "--", *words]


def _assignment(words: Sequence[str], index: int) -> tuple[str, int]:
    """(the `key=value` of a `-c` at `index`, how many words it takes); ('', 1) when there is none."""
    word = words[index]
    if word in ("-c", "--config") and index + 1 < len(words):
        return words[index + 1], 2
    if word.startswith("--config="):
        return word.removeprefix("--config="), 1
    return "", 1


def split_effort(words: Sequence[str]) -> tuple[str, list[str], int]:
    """(the effort `-c` gives, the words without it, where the first one stood). The last one counts, as for Codex."""
    level, rest, at, index = "", [], -1, 0
    while index < len(words):
        assignment, width = _assignment(words, index)
        key, sep, value = assignment.partition("=")
        if sep and key.strip() == KEY:
            level = value.strip().strip("\"'")
            at = len(rest) if at < 0 else at
        else:
            rest.extend(words[index:index + width])
        index += width
    return level, rest, at


def option_value(words: Sequence[str], long: str, short: str) -> str | None:
    """The value of an option in `words`, or None when it is not there."""
    for index, word in enumerate(words):
        if word in (long, short):
            return words[index + 1] if index + 1 < len(words) else ""
        if word.startswith(long + "="):
            return word.removeprefix(long + "=")
        if word.startswith(short) and not word.startswith("--") and len(word) > 2:
            return word[2:].removeprefix("=")
    return None


def effort_in(words: Sequence[str]) -> str | None:
    """The level a running Codex's command line names through one of these profiles; None for any other profile."""
    named = _OUR_NAME.fullmatch(option_value(words, "--profile", "-p") or "")
    return named.group(1) if named else None


def takes(help_text: str) -> str:
    """`flag`, `profile` or `config`: how the Codex that printed `help_text` takes an effort."""
    if re.search(r"^\s+(?:-\w, )?--effort[ =]<", help_text, re.MULTILINE):
        return "flag"
    # An older `--profile` named a table inside config.toml. Only the one that reads a file of its own will do.
    section = re.search(r"^\s+(?:-\w, )?--profile[ =]<.*(?:\n(?!\s+-).*)*", help_text, re.MULTILINE)
    return "profile" if section and "<name>.config.toml" in " ".join(section.group(0).split()) else "config"


def read_help(words: Sequence[str]) -> str:
    """What the Codex about to start says of itself: `codex resume --help` for a resume. Empty when it does not say."""
    asked = [words[0], *(["resume"] if "resume" in words[1:2] else []), "--help"]
    try:
        done = subprocess.run(asked, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, errors="replace", timeout=HELP_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _toml(path: Path) -> dict:
    import tomllib

    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def outranked_by(workdir: Path, codex_home: Path) -> Path | None:
    """The project configuration that may set an effort over a profile's: in the directory Codex works in or one above
    it. Codex does not read the one in the checkout a linked worktree belongs to (measured, 0.180.0)."""
    for folder in (workdir, *workdir.parents):
        config = folder / ".codex" / "config.toml"
        if config.parent.resolve() != codex_home.resolve() and KEY in _toml(config):
            return config
    return None


def trust_answered(workdir: Path, codex_home: Path) -> bool:
    """Whether Codex opens `workdir` without asking to trust it: outside git, or once the shared config.toml has an entry
    for the folder itself or for the root of the ordinary checkout it is in, a linked worktree's too (measured, 0.156.1
    and 0.180.0; `first_run_setup._codex_trust_path_candidates`)."""
    marker = next((folder / ".git" for folder in (workdir, *workdir.parents) if (folder / ".git").exists()), None)
    if marker is None:
        return True
    folders = [workdir]
    if marker.is_file():
        git_dir = marker.parent / marker.read_text(encoding="utf-8").removeprefix("gitdir:").strip()
        marker = (git_dir / (git_dir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    if marker.name == ".git":
        folders.append(marker.parent)
    projects = _toml(codex_home / "config.toml").get("projects") or {}
    return any("trust_level" in projects.get(str(folder), {}) for folder in folders)


def _hook_trust() -> Any:
    """`codex_hook_trust.py`, by its path: the pane runs this file with nothing of Switchyard's to import."""
    spec = importlib.util.spec_from_file_location("switchyard_codex_hook_trust", Path(__file__).with_name("codex_hook_trust.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hooks_approved(codex_home: Path) -> bool:
    """Whether the shared config.toml approves every hook of the account as it is now, so that Codex has none to ask about."""
    trust = _hook_trust()
    approved = trust.codex_trusted_hashes(codex_home=codex_home)
    return all(approved.get(key) == current for _, key, current in trust.codex_command_hook_trust_entries(codex_home=codex_home))


#: The table an answer is in, less its last name, which is the hook or the folder; and the answer's key.
ANSWERS = ((("hooks", "state"), "trusted_hash"), (("projects",), "trust_level"))


def _answers(document: Any, table: Sequence[str]) -> dict:
    for name in table:
        document = document.get(name) or {}
    return document


def _table(line: str) -> tuple[str, ...]:
    """The names in a table's header line; () for any other line."""
    import tomllib

    names: list[str] = []
    try:
        document = tomllib.loads(line) if line.lstrip().startswith("[") else {}
    except tomllib.TOMLDecodeError:
        document = {}
    while isinstance(document, dict) and document:
        (name, document), = document.items()
        names.append(name)
    return tuple(names)


def profile_text(existing: str, pane: str, level: str, shared: Mapping[str, Any] | None = None) -> str:
    """`existing` with the effort set to `level`, less the answers `shared` has too, and nothing else changed."""
    import tomllib

    wanted = {**tomllib.loads(existing), KEY: level}
    for table, key in ANSWERS:
        for name in _answers(shared or {}, table):
            _answers(wanted, table).get(name, {}).pop(key, None)
    mark, inside = MARK.format(pane=pane), ()
    lines = [mark, f'{KEY} = "{level}"']
    for line in existing.splitlines():
        if line.lstrip().startswith("["):
            inside = _table(line)
        dropped = [KEY] if not inside else [
            key for table, key in ANSWERS if inside[:-1] == table and inside[-1] in _answers(shared or {}, table)]
        if line != mark and not any(re.match(rf"\s*{key}\s*=", line) for key in dropped):
            lines.append(line)
    text = "\n".join(lines) + "\n"
    if tomllib.loads(text) != wanted:
        raise KeepConfigForm("its profile cannot be changed without changing more than the effort")
    return text


def write_profile(codex_home: Path, pane: str, level: str) -> str:
    """Put `level` in the profile of `pane` and return the profile's name; the pane's profile for another level becomes it."""
    prefix = f"switchyard-{re.sub(r'[^A-Za-z0-9_-]', '-', pane)}-"
    path = codex_home / f"{prefix}{level}{SUFFIX}"
    mark = MARK.format(pane=pane)
    ours: list[tuple[int, Path, str]] = []
    for found in codex_home.glob(f"{prefix}*{SUFFIX}"):
        text = "" if found.is_symlink() or not found.is_file() else found.read_text(encoding="utf-8")
        if text.split("\n", 1)[0] == mark:  # not another pane's, whose name may begin with this one's
            ours.append((found.stat().st_mtime_ns, found, text))
        elif found == path:
            raise KeepConfigForm(f"{path} is not the one Switchyard writes for this pane")
    text = profile_text(max(ours)[2] if ours else "", pane, level, _toml(codex_home / "config.toml"))
    fd, name = tempfile.mkstemp(prefix=".switchyard-", suffix=".tmp", dir=codex_home)  # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise
    for _, old, _ in ours:
        if old != path:
            old.unlink(missing_ok=True)
    return path.name.removesuffix(SUFFIX)


def started_with(words: Sequence[str], *, pane: str, help_text: str, environ: Mapping[str, str], cwd: Path) -> list[str]:
    """`words` with the effort in the form this Codex takes; KeepConfigForm, or any error, when `-c` is to stay."""
    level, rest, at = split_effort(words)
    form = takes(help_text)
    if not level or form == "config":
        return list(words)
    if not _LEVEL.fullmatch(level):
        raise KeepConfigForm(f"{level!r} is not an effort level")
    if form == "flag":
        return [*rest[:at], "--effort", level, *rest[at:]]
    if option_value(rest, "--profile", "-p") is not None:
        raise KeepConfigForm("the role's own arguments name a profile, and Codex takes only one")
    codex_home = Path(environ.get("CODEX_HOME") or Path(environ["HOME"]) / ".codex")
    if os.geteuid() == 0 or codex_home.stat().st_uid != os.geteuid():
        raise KeepConfigForm(f"{codex_home} is written only by the account it belongs to, and never by root")
    workdir = (cwd / (option_value(rest, "--cd", "-C") or "")).resolve()
    if not trust_answered(workdir, codex_home):
        raise KeepConfigForm(f"Codex has not been told whether to trust {workdir}, and its answer belongs in config.toml")
    if not hooks_approved(codex_home):
        raise KeepConfigForm("hooks wait for approval in Codex's /hooks, and the answer belongs in config.toml")
    outranks = outranked_by(workdir, codex_home)
    if outranks is not None:
        raise KeepConfigForm(f"{outranks} sets {KEY}, which outranks a profile")
    return [*rest[:at], "--profile", write_profile(codex_home, pane, level), *rest[at:]]


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) < 4 or arguments[0] != "--pane" or arguments[2] != "--":
        print("usage: codex_effort.py --pane PANE -- codex [arguments]", file=sys.stderr)
        return 2
    pane, words = arguments[1], arguments[3:]
    try:
        command = started_with(words, pane=pane, help_text=read_help(words), environ=os.environ, cwd=Path.cwd())
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with the new form, the old one starts the role
        print(f"switchyard: {pane} keeps -c {KEY}: {exc}", file=sys.stderr)
        command = words
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        print(f"switchyard: {pane}: cannot start {command[0]}: {exc}", file=sys.stderr)
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
