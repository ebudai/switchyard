"""The test-run boundary: no test touches a live account's home or runtime directory (SYRD-627).

A suite run from a role pane inherits that pane's HOME, XDG directories and
TICKET_BOARD_PANE_* stores. On 2026-10-18 a host-boundary suite running as
namespace root resolved a project's session store to the Audit pane's live
store through those variables. Its fixture then chowned every ancestor of the
record it wrote, from the record up to `/`, to its stand-in owner: the live
home, .local, .local/state and the pane-session store went to subordinate UID
494715, and every Codex pane hook failed.

A suite that maps root in a user namespace calls `isolate()` before it imports
any production module:

* **Disposable environment.** For a run from a pane (HOME unset or live),
  HOME, TMPDIR and the XDG directories point into a fresh root under TMPDIR,
  and TICKET_BOARD_*, PGU_TICKET_BOARD_*, DIRECTORCTL* and TMUX* are removed.
  Every child inherits that, namespace children included, because they inherit
  the environment. A child a suite starts with an environment it prepared on
  purpose keeps it, less any variable pointing into a live root.
* **Guard.** Every Python process of the run refuses, before acting, any chown,
  chmod, rename, mkdir, unlink, link, utime, truncate or write-mode open that
  resolves under the invoking account's real home or its /run/user directory.
  Inside the test's own checkout, writes are allowed but chowns never are. A
  mutating command run through subprocess is refused the same way. Children
  load the guard through `boundary_site/sitecustomize.py` on PYTHONPATH. The
  guard resolves paths with the posix functions directly, so a suite's own
  recorder of os/pathlib lookups never sees it.
* **Inheritance.** Whatever environment a child is started with -- `env=`, a
  cleared one, an emptied or replaced boundary variable -- it gets the run's
  CARRIED_ENV values, from this process's subprocess, os.system, os.exec* and
  os.posix_spawn* and from the native layer's exec. A child may only add: a
  preload after the run's, a live root, a writable root that opens up no live
  root, a later run start.
* **Sentinel.** The owner, group and mode of the home chain, every
  `*-ticket-board` store under ~/.local/state and the runtime directory are
  snapshotted at isolation and checked when the process exits. On drift the
  run fails, naming the suite and every namespace command it ran.

Each refusal and each drift is printed with the responsible command and stack.
`SWITCHYARD_TEST_BOUNDARY_LOG`, if set, receives a copy.
"""

from __future__ import annotations

import ast
import atexit
import builtins
import errno
import hashlib
import io
import os
import posix
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

LIVE_ROOTS_ENV = "SWITCHYARD_TEST_LIVE_ROOTS"
ALLOW_ENV = "SWITCHYARD_TEST_WRITABLE"
DISPOSABLE_ENV = "SWITCHYARD_TEST_DISPOSABLE_ROOT"
LOG_ENV = "SWITCHYARD_TEST_BOUNDARY_LOG"
INVOKER_UID_ENV = "SWITCHYARD_TEST_INVOKER_UID"
WRAPPED_ENV = "SWITCHYARD_TEST_BOUNDARY_WRAPPED"
SITE_DIR = Path(__file__).resolve().parent / "boundary_site"
SHIM_SOURCE = Path(__file__).resolve().with_name("live_boundary_shim.c")
REPOSITORY = Path(__file__).resolve().parents[1]
#: What a role pane carries that names live stores, a live tmux server or the caller's own identity.
SCRUBBED_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL", "XDG_", "TMUX")
SCRUBBED_NAMES = frozenset({"HOME", "TMPDIR"})
MUTATING_COMMANDS = frozenset({"chown", "chgrp", "chmod", "install", "mkdir", "mv", "cp", "rm", "rmdir", "ln", "touch",
                               "tee", "setfacl", "truncate", "rsync", "dd", "mkfifo", "mknod", "unlink", "shred"})
#: Their options that take a separate value which is not a path (a mode, an owner, a size, an ACL).
_MUTATING_VALUE_OPTIONS = frozenset({"-m", "--mode", "-o", "--owner", "-g", "--group", "-s", "--size", "-x", "-M",
                                     "-X", "-Z", "--context", "-S", "--suffix"})
#: Whose first operand is an owner, a group or a mode, not a path.
_SPEC_FIRST = frozenset({"chown", "chgrp", "chmod"})
#: Which write only their destination, not their sources.
_COPIERS = frozenset({"cp", "install", "ln", "rsync"})
_REDIRECT = re.compile(r"^(?:\d*|&)(?:>>?|>\||<>)(.*)$")
HARMLESS = ("/dev/null", "/dev/tty", "/dev/pts/", "/proc/self/")
#: Privilege escalation, service and session control: no test reaches the real ones (SYRD-627). A suite that
#: needs their behaviour brings a fake -- a stand-in on PATH is not refused, only what resolves into the system.
PRIVILEGED_COMMANDS = frozenset({"sudo", "pkexec", "su", "doas", "runuser", "systemctl", "loginctl", "machinectl",
                                 "busctl", "systemd-run"})
#: What these tools may still do for real: ask. Anything else -- stop, kill, terminate, start -- is refused.
QUERY_VERBS = {
    "systemctl": frozenset({"is-active", "is-enabled", "is-failed", "is-system-running", "status", "show", "cat",
                            "list-units", "list-unit-files", "list-timers", "list-sockets", "list-dependencies",
                            "get-default", "show-environment"}),
    "loginctl": frozenset({"list-sessions", "list-users", "list-seats", "show-session", "show-user", "show-seat",
                           "session-status", "user-status", "seat-status"}),
    "machinectl": frozenset({"list", "status", "show", "list-images", "show-image", "image-status"}),
    "busctl": frozenset({"list", "status", "tree", "introspect", "get-property"}),
}
#: Their options that take a separate value, so the value is not mistaken for the verb.
_VALUE_OPTIONS = frozenset({"-p", "--property", "-t", "--type", "-M", "--machine", "-H", "--host", "-n", "--lines",
                            "-o", "--output", "--root", "--state"})
#: Where the real tools live; a stand-in a suite made lives in its own fixture.
SYSTEM_PREFIXES = ("/usr/", "/bin/", "/sbin/", "/lib", "/opt/", "/etc/", "/snap/")
#: Kills by name reach whatever matches, inside the fixture or not.
BROAD_KILL_COMMANDS = frozenset({"pkill", "killall"})
RUN_START_ENV = "SWITCHYARD_TEST_RUN_START"
#: The boundary's own variables. Every child gets the run's values, whatever environment it is started with; it may
#: only add to them (SYRD-627 Audit). The native layer carries the same ones the same way.
CARRIED_ENV = ("LD_PRELOAD", LIVE_ROOTS_ENV, ALLOW_ENV, DISPOSABLE_ENV, LOG_ENV, INVOKER_UID_ENV, RUN_START_ENV)

_roots: list[str] = []
_policy: dict[str, str] = {}
_writable: list[str] = []
_namespace_commands: list[str] = []
_installed = False


# --------------------------------------------------------------------------
# path resolution the suites cannot observe
# --------------------------------------------------------------------------


def _realpath(path: str, depth: int = 0) -> str:
    """realpath through posix.lstat/readlink, so a suite's recorder of os.lstat and Path.resolve sees nothing."""
    parts, out = [p for p in path.split("/") if p], "/"
    for index, part in enumerate(parts):
        if part == ".":
            continue
        if part == "..":
            out = out.rsplit("/", 1)[0] or "/"
            continue
        candidate = out.rstrip("/") + "/" + part
        try:
            info = posix.lstat(candidate)
        except OSError:
            rest = parts[index + 1:]
            return candidate + ("/" + "/".join(rest) if rest else "")
        if stat.S_ISLNK(info.st_mode) and depth < 40:
            target = posix.readlink(candidate)
            out = _realpath(target if target.startswith("/") else out.rstrip("/") + "/" + target, depth + 1)
        else:
            out = candidate
    return out


def _resolve(path: object, dir_fd: int | None = None) -> str:
    try:
        if isinstance(path, int):
            return posix.readlink(f"/proc/self/fd/{path}")
        text = os.fsdecode(path)  # type: ignore[arg-type]
        if dir_fd is not None and not text.startswith("/"):
            text = posix.readlink(f"/proc/self/fd/{dir_fd}").rstrip("/") + "/" + text
        elif not text.startswith("/"):
            text = posix.getcwd().rstrip("/") + "/" + text
        parent, _, name = text.rstrip("/").rpartition("/")
        return _realpath(parent or "/").rstrip("/") + "/" + name
    except Exception:  # noqa: BLE001 - an unresolvable path is judged by nothing, not by a crash
        return ""


def _under(path: str, roots: list[str]) -> bool:
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)


# --------------------------------------------------------------------------
# the guard
# --------------------------------------------------------------------------


def _report(text: str) -> None:
    sys.stderr.write(text)
    sys.stderr.flush()
    log = os.environ.get(LOG_ENV, "")
    if log:
        with _real_open(log, "a") as handle:
            handle.write(text)


def _check(operation: str, path: str, *, chown: bool = False) -> None:
    if not path or path.startswith(HARMLESS) or not _under(path, _roots):
        return
    if not chown and _under(path, _writable):
        return
    _report(f"test boundary: REFUSED {operation} {path} (pid {os.getpid()}, uid {os.getuid()}, "
            f"command {shlex.join(sys.argv)})\n" + "".join(traceback.format_stack(limit=16)[:-2]))
    raise Refused(f"{operation} under a live root", [path])


_real_open = builtins.open
_real = {name: getattr(os, name) for name in ("chown", "lchown", "fchown", "chmod", "lchmod", "fchmod", "rename",
                                               "replace", "mkdir", "rmdir", "unlink", "remove", "symlink", "link",
                                               "open", "utime", "truncate") if hasattr(os, name)}
_real_popen_init = subprocess.Popen.__init__
_real_system = os.system
_real_exec = {name: getattr(os, name) for name in ("execv", "execve", "posix_spawn", "posix_spawnp") if hasattr(os, name)}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _one_path(name: str, *, chown: bool = False):
    real = _real[name]

    def guarded(path, *args, **kwargs):
        _check(name, _resolve(path, kwargs.get("dir_fd")), chown=chown)
        return real(path, *args, **kwargs)

    guarded.__wrapped__ = real  # type: ignore[attr-defined]
    return guarded


def _two_paths(name: str):
    real = _real[name]

    def guarded(src, dst, *args, **kwargs):
        if name != "symlink":  # a link's target is not changed by making the link
            _check(name, _resolve(src, kwargs.get("src_dir_fd")))
        _check(name, _resolve(dst, kwargs.get("dst_dir_fd", kwargs.get("dir_fd"))))
        return real(src, dst, *args, **kwargs)

    guarded.__wrapped__ = real  # type: ignore[attr-defined]
    return guarded


def _os_open(path, flags, mode=0o777, *, dir_fd=None):
    if flags & _WRITE_FLAGS:
        _check("open", _resolve(path, dir_fd))
    return _real["open"](path, flags, mode, dir_fd=dir_fd)


def _open(file, mode="r", *args, **kwargs):
    if not isinstance(file, int) and any(c in mode for c in "wax+"):
        _check("open", _resolve(file))
    return _real_open(file, mode, *args, **kwargs)


def account_tmux_dir(uid: int | None = None) -> str:
    """The invoking account's default tmux socket directory: where its live server listens."""
    if uid is None:
        uid = int(os.environ.get(INVOKER_UID_ENV) or os.getuid())
    return f"/tmp/tmux-{uid}"


#: tmux's global options that take a value; every other leading option is a flag.
_TMUX_VALUED = frozenset({"-S", "-L", "-f", "-c", "-T"})


def tmux_socket(words: list[str], environ: dict[str, str] | os._Environ) -> str:
    """The socket a command line's tmux will reach, decided as tmux decides it, or "" when it runs no tmux.

    -S wins; then $TMUX, unless -L names another socket; then -L's name, or
    `default`, in `$TMUX_TMPDIR/tmux-<uid>`, which is /tmp's without
    TMUX_TMPDIR. Removing TMUX and TMUX_TMPDIR is therefore not isolation: it
    is the account's default socket, its live server (SYRD-627). `env` before
    tmux is read for the variables it sets or clears.
    """
    at = next((i for i, w in enumerate(words) if os.path.basename(w) == "tmux"), None)
    if at is None:
        return ""
    env = dict(environ)
    if words and os.path.basename(words[0]) == "env":
        for word in words[1:at]:
            if word in ("-i", "--ignore-environment", "-"):
                env = {}
            elif "=" in word and not word.startswith("-"):
                name, _, value = word.partition("=")
                env[name] = value
    path = label = ""
    index = at + 1
    while index < len(words) and words[index].startswith("-") and words[index] != "--":
        word = words[index]
        if word in _TMUX_VALUED:
            value = words[index + 1] if index + 1 < len(words) else ""
            path = value if word == "-S" else path
            label = value if word == "-L" else label
            index += 2
            continue
        if word[:2] == "-S" and len(word) > 2:
            path = word[2:]
        elif word[:2] == "-L" and len(word) > 2:
            label = word[2:]
        index += 1
    if path:
        return path
    if not label and env.get("TMUX"):
        return env["TMUX"].split(",")[0]
    base = (env.get("TMUX_TMPDIR") or "/tmp").rstrip("/")
    return f"{base}/tmux-{os.getuid()}/{label or 'default'}"


def _shared_tmux_dir(socket: str) -> str:
    """The host's shared default tmux directory (/tmp/tmux-<uid>, any uid) that `socket` lies in, or ''.

    The account's own is where its live server listens. Any other is one a namespace root (uid 0, 1, ...) or another
    identity would create on the host, owned on disk by the invoking or a subordinate UID -- which real root's tmux,
    or that account's, then refuses as unsafe."""
    resolved, own = _resolve(socket), _realpath(account_tmux_dir())
    if _under(resolved, [own]):
        return own
    directory = os.path.dirname(resolved)
    if os.path.dirname(directory) == _realpath("/tmp") and re.fullmatch(r"tmux-\d+", os.path.basename(directory)):
        return directory
    return ""

class Refused(PermissionError):
    """A command the boundary will not run. Raised inside the guard only: the caller sees the command fail."""

    def __init__(self, why: str, words: list[str]) -> None:
        super().__init__(errno.EACCES, f"test boundary: {why} is refused", words[0] if words else "")
        self.why = why


#: What a refused command exits with, as a shell does for a command it cannot run.
REFUSED_STATUS = 126


def _check_tmux(words: list[str], environ) -> None:
    socket = tmux_socket(words, environ)
    directory = _shared_tmux_dir(socket) if socket else ""
    if directory:
        _refuse_command(words, f"tmux on {socket}, in the host's shared tmux directory {directory}")


def _refuse_command(words: list[str], why: str) -> None:
    _report(f"test boundary: REFUSED {why}: {shlex.join(words)} (run by {shlex.join(sys.argv)})\n"
            + "".join(traceback.format_stack(limit=16)[:-2]))
    raise Refused(why, words)


def _kill_targets(arguments: list[str]) -> list[str]:
    """The targets of a `kill` command line: what follows its signal, as kill parses it."""
    args = list(arguments)
    if args and args[0] in ("-s", "-n"):
        args = args[2:]
    elif args and args[0].startswith("-") and args[0] != "--" and not args[0][1:].isdigit():
        args = args[1:]  # -TERM, -SIGKILL
    elif args and args[0].startswith("-") and args[0][1:].isdigit() and len(args) > 1:
        args = args[1:]  # -9 with a target after it: a signal number
    if args and args[0] == "--":
        args = args[1:]
    return args


_ESCALATORS = frozenset({"sudo", "doas", "pkexec", "runuser"})
_WRAPPERS = frozenset({"env", "timeout", "nice", "nohup", "setsid", "stdbuf", "unshare", "ionice", "chrt"})


def _program(words: list[str]) -> tuple[str, str, list[str]]:
    """The command a line really runs, past leading assignments, wrappers (env, timeout, ...) and their options,
    assignments and durations: its name, the word that names it, and its arguments."""
    index = 0
    while index < len(words) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[index]):
        index += 1
    while index < len(words):
        name = os.path.basename(words[index])
        if name not in _WRAPPERS:
            return name, words[index], words[index + 1:]
        index += 1
        while index < len(words) and (words[index].startswith("-") or "=" in words[index]
                                      or words[index].rstrip("smhd").replace(".", "").isdigit()):
            index += 1
    return "", "", []


def _escalated(arguments: list[str]) -> list[str]:
    """The command line sudo (doas, ...) is given, past its own options."""
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        index += 2 if arguments[index] in ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U") else 1
    return arguments[index:]


def _effective(words: list[str]) -> list[str]:
    """The command line that really runs, past wrappers and any sudo: [program, *arguments]."""
    for _ in range(4):
        name, word, rest = _program(words)
        if name not in _ESCALATORS:
            return [word, *rest] if word else []
        words = _escalated(rest)
    return words


def _is_real(word: str, environ) -> bool:
    """Whether `word` runs a tool installed in the system, not a stand-in a suite put on PATH."""
    path = word if "/" in word else shutil.which(word, path=(os.environ if environ is None else environ).get("PATH"))
    return bool(path) and _realpath(path).startswith(SYSTEM_PREFIXES)


def _verb(arguments: list[str]) -> str:
    """The first argument that is not an option or an option's value: systemctl's, loginctl's ... verb."""
    skip = False
    for word in arguments:
        if skip:
            skip = False
        elif word in _VALUE_OPTIONS:
            skip = True
        elif not word.startswith("-"):
            return word
    return ""


def _mutation_targets(words: list[str]) -> list[tuple[str, str]]:
    """What a command line would write: (operation, path as written) for each redirection target and each path
    operand of a mutating command, past wrappers and sudo."""
    targets, plain = [], []
    index = 0
    while index < len(words):
        match = _REDIRECT.match(words[index])
        if match and not words[index].startswith("<"):
            target = match.group(1) or (words[index + 1] if index + 1 < len(words) else "")
            index += 1 if match.group(1) else 2
            if target and not target.startswith("&"):
                targets.append(("redirect", target))
            continue
        plain.append(words[index])
        index += 1
    effective = _effective(plain)
    program = os.path.basename(effective[0]) if effective else ""
    if program in MUTATING_COMMANDS:
        operands, skip = [], False
        for word in effective[1:]:
            if skip:
                skip = False
            elif word in _MUTATING_VALUE_OPTIONS:
                skip = True
            elif program == "dd":
                if word.startswith("of="):
                    operands.append(word[3:])
            elif not word.startswith("-") or word == "-":
                operands.append(word)
        if program in _SPEC_FIRST and operands and not any(w.startswith("--reference") for w in effective):
            operands = operands[1:]
        if program in _COPIERS and not (program == "install" and "-d" in effective):
            # Only the destination is written: `-t DIR`, or the last operand. (mv also removes its sources.)
            target = next((effective[i + 1] for i, w in enumerate(effective[:-1]) if w in ("-t", "--target-directory")),
                          None) or next((w.split("=", 1)[1] for w in effective if w.startswith("--target-directory=")),
                                        None)
            operands = [target] if target else operands[-1:]
        targets += [(f"exec {program}", operand) for operand in operands if operand != "-"]
    return targets


def _check_mutations(words: list[str], cwd: str) -> None:
    """Refuse a command line that would write under a live root -- relative paths resolved against `cwd`."""
    effective = _effective([w for w in words if not _REDIRECT.match(w)])
    program = os.path.basename(effective[0]) if effective else ""
    chown = program in {"chown", "chgrp"} or (program == "install" and any(
        w in ("-o", "-g") or w.startswith(("--owner", "--group")) for w in effective))
    for operation, target in _mutation_targets(words):
        path = target if target.startswith("/") else os.path.join(cwd, target)
        _check(operation, _resolve(path), chown=chown and operation != "redirect")


def _check_command(words: list[str], environ=None, depth: int = 0, functions: frozenset = frozenset(),
                   cwd: str | None = None) -> None:
    """Privileged and service commands, kills by name, kills of everything or of a foreign process group, and writes
    under a live root (relative to `cwd`, the current directory by default).

    `functions` are names the enclosing shell script defines for itself, which are not the system's tools."""
    cwd = cwd or os.getcwd()
    _check_mutations(words, cwd)
    name, word, rest = _program(words)
    real = word not in functions and _is_real(word, environ)
    if name in PRIVILEGED_COMMANDS and _verb(rest) not in QUERY_VERBS.get(name, ()) and real:
        _refuse_command(words, f"the real {name}")
    if name in BROAD_KILL_COMMANDS and real:
        _refuse_command(words, f"{name}, which kills by name")
    if name in _ESCALATORS and depth < 4:
        # A stand-in sudo runs what it is given: that command is checked as if run directly.
        inner = _escalated(rest)
        _check_tmux(inner, os.environ if environ is None else environ)
        _check_command(inner, environ, depth + 1, functions, cwd)
    if name == "kill":
        for target in _kill_targets(rest):
            if target.startswith("-") and target[1:].isdigit() and (target == "-1" or not _ours(int(target[1:]))):
                _refuse_command(words, "a kill of every process or of a process group not this run's")
    # Shell scripts are checked as they execute by the native guard. Interpreting
    # script text here both diverges from the shell and rejects safe constructs.


def _stat_fields(pid: int) -> list[str]:
    try:
        with _real_open(f"/proc/{pid}/stat") as handle:
            return handle.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return []


def _ours(pid: int) -> bool:
    """Whether a process belongs to this run: a descendant of it, or started since it isolated itself."""
    fields = _stat_fields(pid)
    if not fields:
        return True  # nothing there to harm
    start = _run_start()
    if start and int(fields[19]) >= start:
        return True
    me, cursor = os.getpid(), pid
    for _ in range(64):
        if cursor == me:
            return True
        parent = _stat_fields(cursor)
        if not parent or int(parent[1]) <= 1:
            return False
        cursor = int(parent[1])
    return False


_real_kill = os.kill
_real_killpg = os.killpg


def _kill(pid, sig):
    if sig != 0 and (pid == -1 or (pid < -1 and not _ours(-pid))):
        _refuse_command(["kill", f"-{sig}", str(pid)], "kill of every process or of a process group not this run's")
    return _real_kill(pid, sig)  # (a refusal raises Refused, a PermissionError: what kill raises for EPERM)


def _killpg(pgid, sig):
    if sig != 0 and not _ours(pgid):
        _refuse_command(["killpg", str(pgid), str(sig)], "a signal to a process group not this run's")
    return _real_killpg(pgid, sig)


def _run_start() -> int:
    """The run's start: the one it was given, or a later one this process has set since (never an earlier one)."""
    return max((int(v) for v in (_policy.get(RUN_START_ENV, ""), os.environ.get(RUN_START_ENV, "")) if v.isdigit()),
               default=0)


def _opens_live(item: str) -> bool:
    """Whether a writable root a child names would open up a live root of this run."""
    if not item.startswith("/"):
        return True
    named = (os.path.normpath(item), _realpath(item))
    return any(_under(n, [r]) or _under(r, [n]) for n in named for r in _roots)


def carried(environ) -> dict[str, str]:
    """`environ` behind this run's boundary: the run's own values of CARRIED_ENV, whatever `environ` says.

    A child may only add: another preload after the run's, another live root, a writable root that opens up no live
    root, a later run start. An omitted, emptied or replaced value is the run's again.
    """
    env = {os.fsdecode(k): os.fsdecode(v) for k, v in environ.items()}
    for name, own in _policy.items():
        theirs = env.get(name, "")
        if name in ("LD_PRELOAD", LIVE_ROOTS_ENV, ALLOW_ENV):
            items = own.split(":")
            extra = [i for i in dict.fromkeys(theirs.split(":"))
                     if i and i not in items and not (name == ALLOW_ENV and _opens_live(i))]
            env[name] = ":".join(filter(None, [own, *extra]))
        elif name == RUN_START_ENV:
            env[name] = str(max(_run_start(), int(theirs) if theirs.isdigit() else 0))
        else:
            env[name] = own
    return env


def _carried_differs(environ) -> dict[str, str] | None:
    env = carried(environ)
    return env if any(environ.get(name) != env.get(name) for name in _policy) else None


def _execv(path, args):
    return _real_exec["execve"](path, args, carried(os.environ))


def _execve(path, args, env):
    return _real_exec["execve"](path, args, carried(env))


def _spawner(name: str):
    real = _real_exec[name]

    def spawn(path, argv, env, *rest, **kwargs):
        return real(path, argv, carried(os.environ if env is None else env), *rest, **kwargs)

    return spawn


def _popen_init(self, args, *rest, **kwargs):
    argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
    words = [os.fsdecode(a) if isinstance(a, (str, bytes, os.PathLike)) else str(a) for a in argv]
    environ = kwargs.get("env")
    cwd = os.fsdecode(kwargs["cwd"]) if kwargs.get("cwd") is not None else os.getcwd()
    try:
        if len(words) == 1 and kwargs.get("shell"):
            # Every command of the script, not only its first.
            _check_command(["sh", "-c", words[0]], environ, cwd=cwd)
            try:
                words = shlex.split(words[0])
            except ValueError:
                pass
            _check_tmux(words, os.environ if environ is None else environ)
        else:
            _check_tmux(words, os.environ if environ is None else environ)
            _check_command(words, environ, cwd=cwd)
    except Refused as refused:
        # The command fails as one that cannot run would, its reason on its stderr: a suite that copes with a tool
        # failing copes with this, and the tool itself never runs.
        script = f"echo {shlex.quote(f'test boundary: refused {refused.why}')} >&2; exit {REFUSED_STATUS}"
        kwargs.pop("executable", None)
        return _real_popen_init(self, script if kwargs.get("shell") else ["/bin/sh", "-c", script], *rest, **kwargs)
    if words and os.path.basename(words[0]) == "unshare":
        _namespace_commands.append(shlex.join(words))
    if _policy:
        env = carried(environ) if environ is not None else _carried_differs(os.environ)
        if env is not None:
            kwargs["env"] = env
    return _real_popen_init(self, args, *rest, **kwargs)


def _system(command):
    try:
        words = shlex.split(os.fsdecode(command))
    except ValueError:
        words = []
    try:
        _check_tmux(words, os.environ)
        _check_command(["sh", "-c", os.fsdecode(command)])
    except Refused:
        return REFUSED_STATUS << 8  # the wait status of a command that exited 126
    if _policy and (env := _carried_differs(os.environ)) is not None:
        os.environ.update({name: env[name] for name in _policy})  # the shell inherits this process's environment
    return _real_system(command)


def install_guard(roots: list[str], writable: list[str]) -> None:
    """Refuse every change under `roots` (writes allowed, chowns never, under `writable`). Idempotent."""
    global _installed
    _roots[:] = [_realpath(r) for r in roots if r]
    _writable[:] = [_realpath(w) for w in writable if w]
    own = {name: os.environ[name] for name in CARRIED_ENV if name in os.environ}
    _policy.update({name: value for name, value in carried(own).items() if name in CARRIED_ENV})
    if _installed:
        return
    for name in ("chown", "lchown", "fchown"):
        if name in _real:
            setattr(os, name, _one_path(name, chown=True))
    for name in ("chmod", "lchmod", "fchmod", "mkdir", "rmdir", "unlink", "remove", "utime", "truncate"):
        if name in _real:
            setattr(os, name, _one_path(name))
    for name in ("rename", "replace", "symlink", "link"):
        setattr(os, name, _two_paths(name))
    os.open = _os_open
    builtins.open = _open
    io.open = _open
    subprocess.Popen.__init__ = _popen_init
    os.system = _system
    os.execv, os.execve = _execv, _execve  # os.execl*, os.execvp* and os.spawn* come through these
    for name in ("posix_spawn", "posix_spawnp"):
        if name in _real_exec:
            setattr(os, name, _spawner(name))
    os.kill = _kill
    os.killpg = _killpg
    _installed = True


def install_guard_from_env() -> None:
    """In a child: the roots the isolating process recorded."""
    roots = [r for r in os.environ.get(LIVE_ROOTS_ENV, "").split(":") if r]
    if roots:
        install_guard(roots, [w for w in os.environ.get(ALLOW_ENV, "").split(":") if w])


def install_native_guard(directory: Path) -> Path:
    """Build and preload the syscall boundary for this isolated run.

    Python's guard still rejects dangerous direct argv before a command starts,
    with status 126 and a Python stack.  Shell scripts are deliberately not
    interpreted here: their real, expanded filesystem and process operations
    are checked by this interposer when they reach libc.
    """
    compiler = next((path for name in ("cc", "gcc", "clang") if (path := shutil.which(name))), None)
    if compiler is None:
        raise RuntimeError("test boundary: cc, gcc or clang is required to build the native guard")
    target = directory / "live-boundary.so"
    command = [compiler, "-std=c11", "-fPIC", "-shared", "-Wall", "-Wextra", "-Werror", "-Wconversion",
               "-Wshadow", "-Wformat=2", "-Wundef", "-Wstrict-prototypes", "-o", str(target),
               str(SHIM_SOURCE), "-ldl"]
    built = subprocess.run(command, capture_output=True, text=True, check=False)
    if built.returncode:
        detail = built.stderr.strip() or built.stdout.strip() or f"compiler exited {built.returncode}"
        raise RuntimeError(f"test boundary: native guard did not build: {detail}")
    target.chmod(0o755)
    inherited = [item for item in os.environ.get("LD_PRELOAD", "").split(":") if item and item != str(target)]
    os.environ["LD_PRELOAD"] = ":".join([str(target), *inherited])
    return target


def keep_reachable(new_root: Path | str) -> None:
    """Before a namespace suite chroots into `new_root`: bind this run's native guard there at its own path, so every
    process started inside still loads it, and ld.so prints no preload warning into the output the suite reads
    (SYRD-819). Only the guard's file is bound, read as it is; nothing of the live home is."""
    for item in os.environ.get("LD_PRELOAD", "").split(":"):
        if item.endswith("/live-boundary.so") and os.path.isfile(item):
            inside = Path(new_root) / item.lstrip("/")
            inside.parent.mkdir(parents=True, exist_ok=True)
            inside.touch()
            subprocess.run(["mount", "--bind", item, str(inside)], check=True)


#: What may run before a suite's module-level isolate() call, and nothing else (SYRD-824). These compute or extend its
#: import path, or read the environment; none runs code of the suite's, a helper's or the product's. Keyed by the
#: call's dotted name, through what the suite's own standard-library imports bound.
_PRE_ISOLATE_CALLS = frozenset({
    "str", "int", "len", "pathlib.Path", "sys.path.insert", "sys.path.append", "os.environ.get", "os.getenv",
    "os.path.join", "os.path.dirname", "os.path.abspath", "os.path.realpath",
})
#: A path's own methods, which name a path and run nothing.
_PRE_ISOLATE_METHODS = frozenset({"resolve", "absolute", "joinpath", "with_name", "with_suffix"})
_PRE_ISOLATE_BUILTINS = frozenset({"str", "int", "len"})


def _is_isolate_call(statement: ast.stmt) -> bool:
    call = statement.value if isinstance(statement, ast.Expr) else None
    return (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "isolate"
            and isinstance(call.func.value, ast.Name) and call.func.value.id == "live_boundary")


class _BeforeIsolate:
    """Judges each statement before a suite's isolate(): true only for one that runs nothing but the allow-list."""

    def __init__(self) -> None:
        self.bound: dict[str, str] = {}  # a name an import bound, and what it is

    def _dotted(self, node: ast.expr) -> str:
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return ""
        root = self.bound.get(node.id, node.id if node.id in _PRE_ISOLATE_BUILTINS else "")
        return ".".join([root, *reversed(parts)]) if root else ""

    def call(self, node: ast.Call) -> bool:
        if not (all(map(self.expr, node.args)) and all(self.expr(keyword.value) for keyword in node.keywords)):
            return False
        if self._dotted(node.func) in _PRE_ISOLATE_CALLS:
            return True
        return (isinstance(node.func, ast.Attribute) and node.func.attr in _PRE_ISOLATE_METHODS
                and self.expr(node.func.value))

    def expr(self, node: ast.expr | None) -> bool:
        if node is None or isinstance(node, (ast.Constant, ast.Name)):
            return True
        if isinstance(node, ast.Call):
            return self.call(node)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return all(map(self.expr, node.elts))
        if isinstance(node, (ast.BoolOp, ast.JoinedStr)):
            return all(map(self.expr, node.values))
        if isinstance(node, ast.Dict):
            return all(map(self.expr, [*node.keys, *node.values]))
        if isinstance(node, ast.BinOp):
            return self.expr(node.left) and self.expr(node.right)
        if isinstance(node, ast.Compare):
            return self.expr(node.left) and all(map(self.expr, node.comparators))
        if isinstance(node, ast.Subscript):
            return self.expr(node.value) and self.expr(node.slice)
        if isinstance(node, (ast.Attribute, ast.UnaryOp, ast.Starred, ast.FormattedValue)):
            return self.expr(getattr(node, "value", None) or getattr(node, "operand", None)) and (
                not isinstance(node, ast.FormattedValue) or self.expr(node.format_spec))
        return False  # a lambda, a comprehension, a walrus, an await: not what a suite needs before isolate()

    def target(self, node: ast.expr) -> bool:
        if isinstance(node, (ast.Tuple, ast.List)):
            return all(map(self.target, node.elts))
        # A fresh name only: rebinding an import, a builtin the allow-list trusts, or live_boundary would change what
        # the calls above, or the isolate() call itself, reach.
        return (isinstance(node, ast.Name) and node.id not in self.bound and node.id not in _PRE_ISOLATE_BUILTINS
                and node.id != "live_boundary")

    def statement(self, node: ast.stmt) -> bool:
        if isinstance(node, ast.Expr):
            return isinstance(node.value, ast.Constant) or (isinstance(node.value, ast.Call) and self.call(node.value))
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "live_boundary" and alias.asname is None:
                    self.bound["live_boundary"] = "live_boundary"
                    continue
                name = alias.asname or alias.name.split(".")[0]
                if alias.name.split(".")[0] not in sys.stdlib_module_names or name == "live_boundary":
                    return False
                self.bound[name] = alias.name if alias.asname else name
            return True
        if isinstance(node, ast.ImportFrom):
            if node.level or (node.module or "").split(".")[0] not in sys.stdlib_module_names:
                return False
            for alias in node.names:
                if alias.name == "*" or (alias.asname or alias.name) == "live_boundary":
                    return False
                self.bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
            return True
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            return node.value is not None and self.expr(node.value) and all(map(self.target, targets))
        if isinstance(node, ast.If):
            return self.expr(node.test) and all(map(self.statement, [*node.body, *node.orelse]))
        if isinstance(node, ast.For):
            return (not node.orelse and self.target(node.target) and self.expr(node.iter)
                    and all(map(self.statement, node.body)))
        return False  # a def, a class, a with, a try, a del, ...: anything else runs first


def isolates_first(source: str) -> bool:
    """Whether a suite's source calls `live_boundary.isolate()` as a module-level statement before it runs anything
    but an allow-list (SYRD-820, SYRD-824).

    Read from the syntax, never the text, and closed: before the call, only standard-library imports, `import
    live_boundary` itself, assignments to fresh names of literals and allow-listed calls (`_PRE_ISOLATE_CALLS`, a
    path's own methods), and `if`/`for` around those. Anything else counts as running first: any other call, so
    `exec`, `runpy` and `importlib`'s spec loading; any import beyond the standard library; any definition; and a
    rebinding of an import or of `live_boundary`. A mention in a comment, a string or a function body is no call."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    judge = _BeforeIsolate()
    for statement in tree.body:
        if _is_isolate_call(statement):
            return judge.bound.get("live_boundary") == "live_boundary"
        if not judge.statement(statement):
            return False
    return False


# --------------------------------------------------------------------------
# the sentinel
# --------------------------------------------------------------------------


def _stores(root: str) -> list[str]:
    """Every entry of each project ticket-board store directly under `root`, recursively."""
    try:
        names = sorted(n for n in posix.listdir(root) if n.endswith("-ticket-board"))
    except OSError:
        return []
    paths, stack = [], [f"{root}/{name}" for name in reversed(names)]
    while stack:
        path = stack.pop()
        paths.append(path)
        try:
            if stat.S_ISDIR(posix.lstat(path).st_mode):
                stack.extend(f"{path}/{child}" for child in sorted(posix.listdir(path), reverse=True))
        except OSError:
            continue
    return paths


def _entries(home: str, runtime: str) -> tuple[list[str], list[str]]:
    """The chain (the home's ancestors of the stores, and the runtime directory) and every entry of the project
    ticket-board stores under ~/.local/state and the runtime directory."""
    chain = [home, f"{home}/.local", f"{home}/.local/state", runtime]
    return chain, _stores(f"{home}/.local/state") + _stores(runtime)


def _digest(path: str, size: int) -> str:
    if size > 1 << 20:
        return ""
    try:
        descriptor = posix.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return ""
    try:
        digest = hashlib.sha256()
        while chunk := posix.read(descriptor, 1 << 16):
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        posix.close(descriptor)


def snapshot(home: str, runtime: str) -> dict[str, tuple]:
    """Each entry's identity. The chain: owner, group, mode and inode (live activity changes a home's times). A store
    entry: also its type, size, change time and, for a file, its contents."""
    out = {}
    chain, stores = _entries(home, runtime)
    for path in chain:
        try:
            info = posix.lstat(path)
        except OSError:
            continue
        out[path] = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), info.st_ino)
    for path in stores:
        try:
            info = posix.lstat(path)
        except OSError:
            continue
        kind = "d" if stat.S_ISDIR(info.st_mode) else "f" if stat.S_ISREG(info.st_mode) else "l" \
            if stat.S_ISLNK(info.st_mode) else "o"
        content = _digest(path, info.st_size) if kind == "f" else ""
        if kind == "l":
            try:
                content = posix.readlink(path)
            except OSError:
                content = ""
        out[path] = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), info.st_ino, kind,
                     info.st_size if kind != "d" else 0, info.st_ctime_ns if kind != "d" else 0, content)
    return out


#: The records a live pane's own hooks keep rewriting in its project's store, relative to that store: its pane
#: state and the tool activity beside it (SYRD-695; SYRD-815), its session record (and what supersedes it), its
#: resume log and its provider state -- each named for the role whose directory it is in.
_LIVE_RECORD = r"(?:pane-state/{p}-[\w.-]+_\d+\.\d+(?:\.activity)?\.json" \
               r"|pane-sessions/{p}-[\w.-]+_\d+\.\d+\.json(?:\.superseded(?:\.\d+)?)?" \
               r"|pane-sessions/roles/(?P<role>[\w.-]+)/{p}-(?P=role)_\d+\.\d+\.(?:json(?:\.superseded(?:\.\d+)?|\.startup-exit)?|resume\.log)" \
               r"|pane-sessions/roles/(?P<owner>[\w.-]+)/(?P=owner)\.provider-state\.json" \
               r"|pane-sessions/conversation-owners/[\w.-]+" \
               r"|pane-sessions/session-scratchpads/known\.json)"


def live_stores(environ, *, home: str | None = None, runtime: str | None = None, project: str = "syrd") -> list[str]:
    """The ticket-board stores the live project writes in: read from the pane variables when started from a pane,
    or this project's own stores (`project`) under `home/.local/state` and `runtime` when started without pane
    variables (as a batch does, SYRD-1251). Never another project's stores."""
    stores = []
    for name in ("TICKET_BOARD_PANE_SESSION_DIR", "TICKET_BOARD_PANE_STATE_DIR"):
        value = environ.get(name, "")
        match = re.match(r"^(/.+?/([\w.-]+)-ticket-board)(?:/|$)", value)
        if match:
            stores.append(match.group(1))
    if not stores and project:
        for root in (f"{home}/.local/state" if home else "", runtime or ""):
            if root:
                stores.append(f"{root}/{project}-ticket-board")
    return sorted(set(stores))


def lease_stores(runtime: str) -> list[str]:
    """Every existing `*-ticket-board` store under `runtime`, where live roles create and withdraw execution leases
    (SYRD-1251). Only `pane-state/leases/` files are excused there, never role records of another project."""
    if not runtime:
        return []
    try:
        return sorted(f"{runtime}/{entry}" for entry in posix.listdir(runtime) if entry.endswith("-ticket-board"))
    except OSError:
        return []


#: Execution-budget leases a live role's `switchyard-bounded` or `sweep.py` creates and withdraws on exit (SYRD-1251).
_LIVE_LEASE = r"pane-state/leases/\d+-\d+\.json"


def _live_lease(path: str, stores) -> bool:
    return any(path.startswith(store + "/") and re.fullmatch(_LIVE_LEASE, path[len(store) + 1:]) for store in stores)


def _live_record(path: str, stores) -> bool:
    for store in stores:
        slug = re.escape(os.path.basename(store)[:-len("-ticket-board")])
        if path.startswith(store + "/") and re.fullmatch(_LIVE_RECORD.format(p=slug), path[len(store) + 1:]):
            return True
    return False


def drift(before: dict[str, tuple], after: dict[str, tuple], uid: int, live: tuple | list = (),
          *, leases: tuple | list = ()) -> list[str]:
    """Every change to what was there -- owner, group, mode, identity, size, change time, contents -- every deletion
    and every addition, whoever owns it.

    Two narrow exceptions for concurrent live activity, neither of which ever excuses an owner, group or mode change:
    - the live pane's own records (`_LIVE_RECORD`) in its own project's stores (`live`, from `live_stores`), which may
      change contents or be added, never disappear;
    - execution-budget leases (`pane-state/leases/<pid>-<ts>.json`) in `live` or any runtime store in `leases` (from
      `lease_stores`), which may be created, rewritten or withdrawn when a bounded command ends (SYRD-1251)."""
    lease_roots = (*live, *leases)
    problems = []
    for path in sorted(before):
        if path not in after:
            if not _live_lease(path, lease_roots):
                problems.append(f"{path}: deleted")
        elif after[path] != before[path]:
            ownership = after[path][:3] != before[path][:3]
            if ownership or not (_live_record(path, live) or _live_lease(path, lease_roots)):
                problems.append(f"{path}: {_describe(before[path], after[path])}")
    for path in sorted(set(after) - set(before)):
        if after[path][0] != uid or not (_live_record(path, live) or _live_lease(path, lease_roots)):
            problems.append(f"{path}: new, owned by {after[path][0]}:{after[path][1]}")
    return problems


def _describe(old: tuple, new: tuple) -> str:
    names = ("owner", "group", "mode", "inode", "type", "size", "ctime", "contents")
    return ", ".join(f"{name} {old[i]!r} -> {new[i]!r}" if name != "contents" else "contents changed"
                     for i, name in enumerate(names) if i < len(old) and i < len(new) and old[i] != new[i])


def _start_ticks(pid: int) -> str:
    try:
        with _real_open(f"/proc/{pid}/stat") as handle:
            return handle.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError, ValueError):
        return ""


def tmux_snapshot(tmux_dir: str) -> dict[str, int]:
    """Each tmux server listening in `tmux_dir`, by socket name: the inode of its listening socket.

    Read from the kernel's table of listening sockets, never by contacting a server, and never from the files: tmux
    leaves its socket file behind when the server exits. A server that stops drops out; one that restarts changes
    inode."""
    out = {}
    try:
        with _real_open("/proc/net/unix") as handle:
            lines = handle.read().splitlines()[1:]
    except OSError:
        return out
    prefix = tmux_dir.rstrip("/") + "/"
    for line in lines:
        fields = line.split(None, 7)
        if len(fields) == 8 and fields[7].startswith(prefix) and "/" not in fields[7][len(prefix):] \
                and int(fields[3], 16) & 0x10000:  # __SO_ACCEPTCON: listening
            out[fields[7][len(prefix):]] = int(fields[6])
    return out

class Sentinel:
    def __init__(self, home: str, runtime: str, uid: int, *, tmux: str = "", tmux_dir: str | None = None,
                 live: tuple | list = (), leases: tuple | list = ()) -> None:
        self.home, self.runtime, self.uid = home, runtime, uid
        self.live, self.leases = tuple(live), tuple(leases)
        self.before = snapshot(home, runtime)
        self.tmux_dir = tmux_dir if tmux_dir is not None else account_tmux_dir(uid)
        self.sockets = tmux_snapshot(self.tmux_dir)
        # The live server the run was started from, when it was started from one: its socket, pid and start.
        socket, _, rest = tmux.partition(",")
        pid = rest.split(",")[0] if rest else ""
        self.server = (socket, int(pid), _start_ticks(int(pid))) if socket and pid.isdigit() else None

    def problems(self) -> list[str]:
        problems = drift(self.before, snapshot(self.home, self.runtime), self.uid, self.live, leases=self.leases)
        now = tmux_snapshot(self.tmux_dir)
        problems += [f"{self.tmux_dir}/{name}: tmux server {'gone' if name not in now else 'replaced'}"
                     for name, inode in sorted(self.sockets.items()) if now.get(name) != inode]
        if self.server is not None:
            socket, pid, ticks = self.server
            if not ticks or _start_ticks(pid) != ticks:
                problems.append(f"tmux server {pid} on {socket}, which this run was started from, is gone")
        return problems


    def server_exiting(self, problems: list[str]) -> bool:
        """True when the recorded server's socket is already gone/replaced but its pid has not finished exiting yet."""
        if self.server is None:
            return False
        socket, pid, ticks = self.server
        if not ticks or _start_ticks(pid) != ticks:
            return False
        return any(p.startswith(f"{socket}: tmux server ") for p in problems)


def _verify_at_exit(sentinel: Sentinel) -> None:
    problems = sentinel.problems()
    for step in range(25):
        if problems and not sentinel.server_exiting(problems):
            break
        if not problems and step >= 5:
            break
        # A server told to stop exits, and removes its socket, after the client that told it has returned.
        time.sleep(0.2)
        problems = sentinel.problems()
    if not problems:
        return
    _report("test boundary: LIVE DRIFT while running " + shlex.join(sys.argv) + "\n"
            + "".join(f"  {p}\n" for p in problems[:50])
            + "".join(f"  namespace command: {c}\n" for c in _namespace_commands))
    sys.stdout.flush()
    os._exit(97)


def _remove(root: Path) -> None:
    """Remove the disposable root; give back first anything a namespace child left owned by a subordinate id."""
    try:
        shutil.rmtree(root)
        return
    except OSError:
        pass
    if shutil.which("unshare"):
        subprocess.run(["unshare", "--user", "--map-auto", "--map-root-user", "chown", "-R", "-h", "0:0", str(root)],
                       capture_output=True, check=False)
    shutil.rmtree(root, ignore_errors=True)


# --------------------------------------------------------------------------
# isolation
# --------------------------------------------------------------------------


def isolate() -> Path | None:
    """Put this run behind the boundary; returns its disposable root, or None when it made none.

    A run from a pane -- HOME unset or live -- gets the whole treatment: a
    disposable environment, the guard and the sentinel. An environment a suite
    prepared on purpose for a child it starts (HOME already a fixture's) is kept
    as given: only a variable pointing into a live root is removed, and the guard
    is installed. The live roots come from the account database, never from the
    environment, so a fixture's HOME is never mistaken for one.
    """
    existing = os.environ.get(DISPOSABLE_ENV, "")
    if existing:
        install_guard_from_env()
        return Path(existing)
    uid = os.getuid()
    os.environ.setdefault(INVOKER_UID_ENV, str(uid))
    # Processes started from here on are this run's: a signal to their group is the run's own business.
    os.environ.setdefault(RUN_START_ENV, (_stat_fields(os.getpid()) or [""] * 20)[19])
    live_tmux = os.environ.get("TMUX", "")
    home = pwd.getpwuid(uid).pw_dir
    runtime = f"/run/user/{uid}"
    live = live_stores(os.environ, home=home, runtime=runtime)  # read before the pane variables are removed
    leases = lease_stores(runtime)
    roots = [home, runtime]
    resolved = [_realpath(r) for r in roots]
    inherited = os.environ.get("HOME", "")
    if inherited and not _under(_realpath(inherited), resolved):
        for name in list(os.environ):
            value = os.environ[name]
            if (name in SCRUBBED_NAMES or name.startswith(SCRUBBED_PREFIXES)) and value.startswith("/") \
                    and _under(_realpath(value), resolved):
                del os.environ[name]
        # And never the account's own tmux: TMUX naming it is dropped, and a TMUX_TMPDIR is always set, since
        # without one tmux falls back to the account's default socket (SYRD-627).
        if os.environ.get("TMUX", "").startswith(account_tmux_dir(uid) + "/"):
            del os.environ["TMUX"]
        os.environ.pop("TMUX_PANE", None)
        tmux_tmpdir = os.environ.get("TMUX_TMPDIR", "")
        if not tmux_tmpdir or _under(_realpath(tmux_tmpdir), resolved) or tmux_tmpdir.rstrip("/") == "/tmp":
            private = tempfile.mkdtemp(prefix="sytx.")
            os.environ["TMUX_TMPDIR"] = private
            atexit.register(shutil.rmtree, private, True)
        native = Path(tempfile.mkdtemp(prefix="sylb."))
        native.chmod(0o711)
        atexit.register(shutil.rmtree, native, True)
        writable = [str(REPOSITORY)]
        os.environ.update({LIVE_ROOTS_ENV: ":".join(roots), ALLOW_ENV: ":".join(writable)})
        install_native_guard(native)
        install_guard(roots, writable)
        return None
    parent = os.environ.get("TMPDIR") or "/tmp"
    if _under(_realpath(parent), resolved):
        parent = "/tmp"  # a TMPDIR under a live root is no place for a disposable one
    # Short names: a PostgreSQL socket path made under it must stay within the 107 bytes a Unix socket allows.
    root = Path(tempfile.mkdtemp(prefix="sytb.", dir=parent))
    names = {"HOME": "h", "TMPDIR": "t", "XDG_CONFIG_HOME": "c", "XDG_STATE_HOME": "s", "XDG_CACHE_HOME": "k",
             "XDG_DATA_HOME": "d", "XDG_RUNTIME_DIR": "r", "TMUX_TMPDIR": "x"}
    for leaf in names.values():
        (root / leaf).mkdir(mode=0o700)
    # TMPDIR stands in for /tmp, which other identities a suite runs (a namespace's stand-in owner) can reach: the
    # root is traversable and TMPDIR sticky and open, as /tmp is. The home, state and runtime leaves stay private.
    os.chmod(root, 0o711)
    os.chmod(root / names["TMPDIR"], 0o1777)
    for name in list(os.environ):
        if name in SCRUBBED_NAMES or name.startswith(SCRUBBED_PREFIXES):
            del os.environ[name]
    writable = [str(REPOSITORY)]
    os.environ.update({name: str(root / leaf) for name, leaf in names.items()})
    os.environ.update({
        LIVE_ROOTS_ENV: ":".join(roots), ALLOW_ENV: ":".join(writable), DISPOSABLE_ENV: str(root),
        "PYTHONPATH": os.pathsep.join([str(SITE_DIR), *filter(None, [os.environ.get("PYTHONPATH", "")])]),
    })
    for name, value in (("GIT_AUTHOR_NAME", "Switchyard Test"), ("GIT_AUTHOR_EMAIL", "test@switchyard.invalid"),
                        ("GIT_COMMITTER_NAME", "Switchyard Test"), ("GIT_COMMITTER_EMAIL", "test@switchyard.invalid")):
        os.environ.setdefault(name, value)
    tempfile.tempdir = None
    install_native_guard(root)
    install_guard(roots, writable)
    sentinel = Sentinel(home, runtime, uid, tmux=live_tmux, live=live, leases=leases)
    atexit.register(_remove, root)
    atexit.register(_verify_at_exit, sentinel)  # atexit runs last-registered first: verify, then remove
    return root

def main(argv: list[str]) -> int:
    """`live_boundary.py --run -- <command>`: run a non-Python suite behind the same boundary (its shell suites)."""
    if len(argv) < 3 or argv[0] != "--run" or argv[1] != "--":
        sys.stderr.write("usage: live_boundary.py --run -- <command> [args...]\n")
        return 2
    if os.environ.get(WRAPPED_ENV):
        sys.stderr.write(
            f"test boundary: refusing to wrap command again ({WRAPPED_ENV} is already set): "
            f"{shlex.join(argv[2:])}\n"
        )
        return 2
    isolate()
    os.environ[WRAPPED_ENV] = "1"
    status = subprocess.run(argv[2:], check=False).returncode
    # A signal that ends the command leaves as 128+n, as a shell passes it on (SYRD-1313): a negative status would
    # otherwise become an exit code of 256-n.
    return 128 - status if status < 0 else status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
