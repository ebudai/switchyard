#!/usr/bin/env python3
"""The tenant's real board, as root's own records name it, proven by the kernel on the connection (SYRD-694).

`privileged_helper.board_url_for` takes a project's board URL from the tenant's registered configuration, which the
tenant account can rewrite, and every role shares that account. A sibling role can therefore point the helper at a
board of its own that names the sibling's pane as the control role. For an action that mints durable proof that is
not good enough, so this finds the board from root's side only:

- **Which board.** The board's systemd unit, `/etc/systemd/system/<project>-ticket-board.service`, is root's. It is
  read through descriptors from `/`, refusing a link at any component, and it and every directory above it must be
  root's and writable by nobody else. Its `User=` is the board's service account, and the `--unix-socket` in its
  `ExecStart=` is where the board listens. Nothing comes from the tenant's configuration.
- **That it is that board.** The helper connects to that socket, and the kernel (`SO_PEERCRED`) says who answered:
  the peer must be the unit's service account, and the unit's own main process as systemd reports it. A process
  the tenant started is neither, whatever it listens on.
- **What it says.** The board's answers are read over that one proven connection, as HTTP.

Root's other readers of a tenant board (`start`, `resume-provision`, `replace-window`, `adopt-workflow`,
`release-status`, `deploy-release`) ask through `board_connection_factory` and `board_opener`: as root, the socket the
unit names, answered by its service account in its main process (`unit_connection`), and never the address the
tenant's configuration names (SYRD-769).

**A project in its own VM** (SYRD-907) has no board unit on the host: its board runs in the VM, and the VM runner
serves its port on the host's loopback at the same number. Its host-side status record names the port and the prefix
(`vm_board_address`), and `unit_board_address` reads it only when the host has no unit for the project at all, so a
unit that is there but not root's is refused as before, never passed over.

Deliberately dependency-free: the helper polkit runs as root imports this from its own staged copy.
"""

from __future__ import annotations

import errno
import http.client
import io
import json
import os
import pwd
import re
import shlex
import socket
import stat
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

UNIT_DIR = Path("/etc/systemd/system")
#: Whose the unit and every directory above it must be. A suite points this and `ANCHOR` at a tree of its own.
TRUSTED_OWNER_UID = 0
ANCHOR = Path("/")
SHARED_WRITE = stat.S_IWGRP | stat.S_IWOTH
PROJECT = re.compile(r"[a-z][a-z0-9-]{0,31}")
MAX_UNIT_BYTES = 64 << 10
MAX_ANSWER_BYTES = 8 << 20
TIMEOUT_SECONDS = 15.0
#: Where the board says which build it runs, and nothing else, whatever its size (SYRD-703). A build id is a commit
#: or a release's own short name, so its answer has a cap of its own, far below a snapshot's.
BUILD_PATH = "/api/build"
MAX_BUILD_ANSWER_BYTES = 4 << 10
BUILD_ID = re.compile(r"[0-9A-Za-z._-]{1,128}")
#: How an exact release from before SYRD-703, which has no BUILD_PATH, says its build: `/api/client-config`, a few
#: short fields. It also carries the board's write token, so only `build_id` is taken from it, and nothing else of
#: the answer is kept, returned or said. A release with no such bounded answer is refused, never read from its whole
#: snapshot (the Director's decision on SYRD-703).
COMPAT_BUILD_PATH = "/api/client-config"
MAX_COMPAT_ANSWER_BYTES = 16 << 10
MAX_SERVER_SOURCE_BYTES = 4 << 20


#: The VM runner's host-side status records (`project_vm_status`, SYRD-905): a directory only root can make in
#: root's /var/lib, which root's host setup gives the VM account.
VM_STATUS_DIR = Path("/var/lib/switchyard-vm-status")
VM_STATUS_SCHEMA = "switchyard.project-vm-status.v1"
TICKET_PREFIX = re.compile(r"[A-Z][A-Z0-9]{0,15}")
MAX_VM_RECORD_BYTES = 256 << 10


class BoardIdentityError(Exception):
    """The board cannot be found or proven from root's own records; the message says which and why."""


def _check(fd: int, where: str, owner_uid: int, *, directory: bool) -> None:
    info = os.fstat(fd)
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise BoardIdentityError(f"{where} is not a {'directory' if directory else 'regular file'}")
    if info.st_uid != owner_uid or info.st_mode & SHARED_WRITE:
        raise BoardIdentityError(f"{where} is not owned by uid {owner_uid} and writable only by it")


def _read_unit(path: Path, *, owner_uid: int, anchor: Path) -> str:
    absolute, anchor = Path(os.path.abspath(str(path))), Path(os.path.abspath(str(anchor)))
    if anchor not in absolute.parents:
        raise BoardIdentityError(f"{absolute} is not under {anchor}")
    fd = os.open(str(anchor), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    walked = anchor
    try:
        _check(fd, str(walked), owner_uid, directory=True)
        for component in absolute.parent.relative_to(anchor).parts:
            walked = walked / component
            try:
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise BoardIdentityError(f"{walked} is a link or not a directory") from None
                raise BoardIdentityError(f"{walked} cannot be opened ({exc.strerror})") from None
            os.close(fd)
            fd = child
            _check(fd, str(walked), owner_uid, directory=True)
        try:
            file_fd = os.open(absolute.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        except OSError as exc:
            raise BoardIdentityError(f"{absolute} cannot be opened without following a link ({exc.strerror})") from None
        with os.fdopen(file_fd, "rb") as handle:
            _check(handle.fileno(), str(absolute), owner_uid, directory=False)
            return handle.read(MAX_UNIT_BYTES).decode("utf-8", "replace")
    finally:
        os.close(fd)


def _read_vm_record_with_owner(path: Path, *, owner_uid: int, anchor: Path) -> tuple[str, int]:
    """(text, status-dir owner uid) for a VM record, read through descriptors: every directory above the status
    directory root's and writable by nobody else; the status directory writable only by its owner (whom root gave
    it to); the record that owner's, likewise."""
    absolute, anchor = Path(os.path.abspath(str(path))), Path(os.path.abspath(str(anchor)))
    status_dir = absolute.parent
    if anchor not in status_dir.parents:
        raise BoardIdentityError(f"{absolute} is not under {anchor}")
    fd = os.open(str(anchor), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    walked = anchor
    try:
        _check(fd, str(walked), owner_uid, directory=True)
        for component in [*status_dir.parent.relative_to(anchor).parts, status_dir.name]:
            walked = walked / component
            try:
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise BoardIdentityError(f"{walked} is a link or not a directory") from None
                raise BoardIdentityError(f"{walked} cannot be opened ({exc.strerror})") from None
            os.close(fd)
            fd = child
            if walked != status_dir:
                _check(fd, str(walked), owner_uid, directory=True)
        holder = os.fstat(fd).st_uid  # root made the directory where only root can, and gave it to this account
        _check(fd, str(status_dir), holder, directory=True)
        try:
            file_fd = os.open(absolute.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        except OSError as exc:
            raise BoardIdentityError(f"{absolute} cannot be opened without following a link ({exc.strerror})") from None
        with os.fdopen(file_fd, "rb") as handle:
            _check(handle.fileno(), str(absolute), holder, directory=False)
            return handle.read(MAX_VM_RECORD_BYTES).decode("utf-8", "replace"), holder
    finally:
        os.close(fd)


def _read_vm_record(path: Path, *, owner_uid: int, anchor: Path) -> str:
    """The record, read through descriptors: every directory above the status directory root's and writable by nobody
    else; the status directory writable only by its owner (whom root gave it to); the record that owner's, likewise."""
    return _read_vm_record_with_owner(path, owner_uid=owner_uid, anchor=anchor)[0]


def vm_board_address_with_owner(project: str, *, status_dir: Path | None = None, owner_uid: int | None = None,
                                anchor: Path | None = None) -> tuple[int, str, int]:
    """(board loopback port, ticket prefix, VM status directory owner uid) for a project in its own VM (SYRD-1018)."""
    unit_name(project)  # the same check of the slug
    path = (status_dir or VM_STATUS_DIR) / f"{project}.json"
    text, holder = _read_vm_record_with_owner(path, owner_uid=TRUSTED_OWNER_UID if owner_uid is None else owner_uid,
                                              anchor=anchor or ANCHOR)
    try:
        record = json.loads(text)
    except ValueError:
        raise BoardIdentityError(f"{path} is not a VM status record") from None
    if not isinstance(record, dict) or record.get("schema") != VM_STATUS_SCHEMA or record.get("slug") != project:
        raise BoardIdentityError(f"{path} is not {project}'s VM status record")
    port, board = record.get("board_port"), record.get("board")
    prefix = board.get("ticket_prefix") if isinstance(board, dict) else None
    if type(port) is not int or not 0 < port < 65536:
        raise BoardIdentityError(f"{path} names no board port")
    if not isinstance(prefix, str) or not TICKET_PREFIX.fullmatch(prefix):
        raise BoardIdentityError(f"{path} names no ticket prefix yet: the VM's board has not answered its runner")
    return port, prefix, holder


def vm_board_address(project: str, *, status_dir: Path | None = None, owner_uid: int | None = None,
                     anchor: Path | None = None) -> tuple[int, str]:
    """(the board's loopback TCP port, its ticket prefix) for a project in its own VM, from the VM runner's host-side
    status record (SYRD-907): the port the runner serves on the host's 127.0.0.1, the prefix its board told it."""
    port, prefix, _holder = vm_board_address_with_owner(project, status_dir=status_dir, owner_uid=owner_uid,
                                                        anchor=anchor)
    return port, prefix


def unit_name(project: str) -> str:
    if not PROJECT.fullmatch(project or ""):
        raise BoardIdentityError(f"{project!r} is not a project")
    return f"{project}-ticket-board.service"


def unit_endpoint(project: str, *, unit_dir: Path | None = None, owner_uid: int | None = None,
                  anchor: Path | None = None) -> tuple[str, str]:
    """(the board's Unix socket, its service account), from root's unit for this project alone."""
    unit = (unit_dir or UNIT_DIR) / unit_name(project)
    text = _read_unit(unit, owner_uid=TRUSTED_OWNER_UID if owner_uid is None else owner_uid,
                      anchor=anchor or ANCHOR)
    user, exec_start = "", ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("User="):
            user = stripped[len("User="):].strip()
        elif stripped.startswith("ExecStart="):
            exec_start = stripped[len("ExecStart="):].strip()
    try:
        argv = shlex.split(exec_start)
    except ValueError:
        argv = []
    sockets = [argv[i + 1] for i, token in enumerate(argv[:-1]) if token == "--unix-socket"]
    if len(sockets) != 1 or not sockets[0].startswith("/") or os.path.normpath(sockets[0]) != sockets[0]:
        raise BoardIdentityError(f"{unit} does not name exactly one absolute --unix-socket for its board")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user) or user == "root":
        raise BoardIdentityError(f"{unit} names no service account (User=) for its board")
    return sockets[0], user


def unit_service_accounts(project: str, *, unit_dir: Path | None = None, owner_uid: int | None = None,
                          anchor: Path | None = None) -> tuple[set[str], list[str]]:
    """The accounts root's units for this project's board and its canary run as (`User=`), and why a unit that exists
    could not be read as root's (SYRD-757). A unit that is not there names nobody and is no problem."""
    found: set[str] = set()
    problems: list[str] = []
    for name in (unit_name(project), f"{project}-ticket-board-canary.service"):
        path = (unit_dir or UNIT_DIR) / name
        if not os.path.lexists(path):
            continue
        try:
            text = _read_unit(path, owner_uid=TRUSTED_OWNER_UID if owner_uid is None else owner_uid,
                              anchor=anchor or ANCHOR)
        except (BoardIdentityError, OSError) as exc:
            problems.append(str(exc))
            continue
        found.update(line.strip()[len("User="):].strip() for line in text.splitlines()
                     if line.strip().startswith("User="))
    return found - {""}, problems


def unit_board_address(project: str, *, unit_dir: Path | None = None, owner_uid: int | None = None,
                       anchor: Path | None = None) -> tuple[int, str]:
    """(the board's loopback TCP port, its ticket prefix), from root's unit for this project alone (SYRD-714); for a
    project with no unit on this host, from its VM's status record (`vm_board_address`, SYRD-907)."""
    unit = (unit_dir or UNIT_DIR) / unit_name(project)
    if not os.path.lexists(unit):
        try:
            return vm_board_address(project, owner_uid=owner_uid, anchor=anchor)
        except BoardIdentityError as vm_refusal:
            raise BoardIdentityError(f"{unit} does not exist, and no project VM's record names {project}'s board: "
                                     f"{vm_refusal}") from None
    text = _read_unit(unit, owner_uid=TRUSTED_OWNER_UID if owner_uid is None else owner_uid, anchor=anchor or ANCHOR)
    argv: list[str] = []
    prefix = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("ExecStart="):
            try:
                argv = shlex.split(stripped[len("ExecStart="):])
            except ValueError:
                argv = []
        elif stripped.startswith("Environment="):
            try:
                words = shlex.split(stripped[len("Environment="):])
            except ValueError:
                words = []
            prefix = next((w.partition("=")[2] for w in words if w.startswith("TICKET_BOARD_TICKET_PREFIX=")), prefix)
    hosts = [argv[i + 1] for i, token in enumerate(argv[:-1]) if token == "--host"]
    ports = [argv[i + 1] for i, token in enumerate(argv[:-1]) if token == "--port"]
    if hosts != ["127.0.0.1"] or len(ports) != 1 or not ports[0].isdigit() or not 0 < int(ports[0]) < 65536:
        raise BoardIdentityError(f"{unit} does not name exactly one --host 127.0.0.1 and --port for its board")
    if not re.fullmatch(r"[A-Z][A-Z0-9]{0,15}", prefix):
        raise BoardIdentityError(f"{unit} names no ticket prefix (TICKET_BOARD_TICKET_PREFIX) for its board")
    return int(ports[0]), prefix


def unit_main_pid(unit: str, *, runner: Callable[..., Any] = subprocess.run) -> int:
    """The unit's main process as systemd knows it; 0 when it is not running."""
    try:
        done = runner(["systemctl", "show", "--property=MainPID", "--value", unit], capture_output=True, text=True,
                      timeout=TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    value = (getattr(done, "stdout", "") or "").strip()
    return int(value) if value.isdigit() else 0


@dataclass(frozen=True)
class EffectiveUnit:
    user: str
    argv: tuple[str, ...]
    main_pid: int
    release_commit: str


def _show_values(unit: str, *, runner: Callable[..., Any]) -> dict[str, str]:
    properties = ("User", "ExecStart", "EnvironmentFiles", "DropInPaths", "MainPID", "Environment",
                  "PassEnvironment", "WorkingDirectory", "NeedDaemonReload")
    try:
        done = runner(
            ["systemctl", "show", unit, *(f"--property={name}" for name in properties), "--no-pager"],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BoardIdentityError(f"cannot inspect {unit}'s effective service definition ({exc})") from None
    if getattr(done, "returncode", 1) != 0:
        detail = (getattr(done, "stderr", "") or "").strip() or "systemctl show failed"
        raise BoardIdentityError(f"cannot inspect {unit}'s effective service definition ({detail[:200]})")
    values: dict[str, str] = {}
    for line in (getattr(done, "stdout", "") or "").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key] = value.strip()
    return values


def _shown_argv(value: str) -> tuple[str, ...]:
    """Parse systemd's scalar or ``ExecCommand`` rendering of ExecStart."""
    raw = value.strip()
    match = re.search(r"(?:^|[;{]\s*)argv\[\]=(.*?)(?:\s*;|\s*}$)", raw)
    if match:
        raw = match.group(1).strip()
    try:
        return tuple(shlex.split(raw))
    except ValueError:
        return ()


#: Every variable root's exact-release board unit sets (`release_units.render_board_unit` over the provisioned
#: template), and nothing else. A name outside it can choose code or what the board claims to be --
#: `LD_PRELOAD`, `PYTHONPATH`, `TICKET_BOARD_PYTHON`, `TICKET_BOARD_BUILD_ID` -- so a unit that sets one is not
#: the reviewed unit, whatever its ExecStart says.
BOARD_ENVIRONMENT = frozenset({
    "PYTHONUNBUFFERED", "HOME", "PGHOST", "PGDATABASE", "PGUSER",
    "TICKET_BOARD_DIRECTORCTL", "TICKET_BOARD_PROJECT", "TICKET_BOARD_PROCESS_AUTHORITY",
    "TICKET_BOARD_PROJECT_NAME", "TICKET_BOARD_TICKET_PREFIX", "TICKET_BOARD_COMMIT_GIT_DIR",
    "TICKET_BOARD_SOCKET", "TICKET_BOARD_TENANT_USER", "TICKET_BOARD_SOCKET_GROUP", "TICKET_BOARD_ROLE_ACCOUNTS",
    "TICKET_BOARD_DATABASE_URL", "TICKET_BOARD_DRAFT_ROLES", "TICKET_BOARD_IMPLEMENTER_ROLES",
    "TICKET_BOARD_ASSIGNEES", "TICKET_BOARD_CALLER_ROLES", "TICKET_BOARD_OPERATION_ALLOWED_ROLES",
})
#: What the live process may not carry beyond those. Systemd adds its own names (PATH, LANG, LC_*, INVOCATION_ID,
#: the directory and credential variables...), which vary by version, so the live check refuses these families
#: rather than listing systemd's.
LIVE_CODE_PREFIXES = ("LD_", "PYTHON", "GIT_", "GCONV_", "TICKET_BOARD_")


def _shown_environment(value: str, unit: str) -> dict[str, str]:
    try:
        words = shlex.split(value)
    except ValueError:
        raise BoardIdentityError(f"{unit}'s effective Environment cannot be parsed") from None
    environment: dict[str, str] = {}
    for word in words:
        key, separator, item = word.partition("=")
        if not separator or not key or key in environment:
            raise BoardIdentityError(f"{unit}'s effective Environment has a malformed or repeated entry")
        environment[key] = item
    return environment


def _trusted_environment(environment: dict[str, str], release: Path, unit: str) -> None:
    unknown = sorted(set(environment) - BOARD_ENVIRONMENT)
    if unknown:
        raise BoardIdentityError(f"{unit}'s effective Environment sets {', '.join(unknown)}, which the "
                                 "exact-release board unit does not")
    # Unset, the board runs its own release's directorctl (`runtime_paths.directorctl_path`); set, it must be that.
    directorctl = str(release / "scripts" / "directorctl")
    if environment.get("TICKET_BOARD_DIRECTORCTL", directorctl) != directorctl:
        raise BoardIdentityError(f"{unit}'s TICKET_BOARD_DIRECTORCTL is not {directorctl}")
    if environment.get("PYTHONUNBUFFERED", "1") != "1":
        raise BoardIdentityError(f"{unit} sets PYTHONUNBUFFERED to something other than 1")
    home = environment.get("HOME")
    if home is not None and (not home.startswith("/var/lib/") or os.path.normpath(home) != home):
        raise BoardIdentityError(f"{unit}'s HOME {home} is not the board's own /var/lib state")


def _trusted_exec(argv: tuple[str, ...], *, trusted_release: Callable[[str], str]) -> str:
    if len(argv) < 6 or argv[1:4] != ("-E", "-s", "-B"):
        raise BoardIdentityError("the board's effective ExecStart does not isolate Python with -E -s -B")
    script = Path(argv[4])
    if script.name != "ticket-board.py" or script.parent.name != "scripts":
        raise BoardIdentityError("the board's effective ExecStart does not run ticket-board.py from an exact release")
    release = script.parent.parent
    commit = release.name
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise BoardIdentityError(f"the board executes {script}, not a commit-named root release")
    try:
        expected = Path(trusted_release(commit))
    except Exception as exc:  # the resolver's refusal is the useful boundary message
        raise BoardIdentityError(str(exc)) from None
    if release != expected:
        raise BoardIdentityError(f"the board executes {release}, not root's trusted release {expected}")
    python = Path(argv[0])
    if not python.is_absolute():
        raise BoardIdentityError("the board's Python executable is not an absolute root-controlled path")
    try:
        info = os.lstat(script)
        python_info = os.stat(python)
    except OSError as exc:
        raise BoardIdentityError(f"the board's executable files cannot be inspected ({exc.strerror})") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != TRUSTED_OWNER_UID
            or info.st_mode & SHARED_WRITE):
        raise BoardIdentityError(f"the board program {script} is not a root-owned, non-writable regular file")
    if (not stat.S_ISREG(python_info.st_mode) or python_info.st_uid != TRUSTED_OWNER_UID
            or python_info.st_mode & SHARED_WRITE):
        raise BoardIdentityError(f"the board's Python {python} is not root-owned and non-writable")
    return commit


def effective_unit(
    project: str, *, runner: Callable[..., Any] = subprocess.run,
    proc_root: Path = Path("/proc"), trusted_release: Callable[[str], str] | None = None,
) -> EffectiveUnit:
    """Attest systemd's effective unit and the exact argv its live process has."""
    if trusted_release is None:
        from .privileged_operations import trusted_release_root
        trusted_release = trusted_release_root
    unit = unit_name(project)
    values = _show_values(unit, runner=runner)
    if values.get("EnvironmentFiles"):
        raise BoardIdentityError(f"{unit} still loads EnvironmentFiles; tenant environment is not board authority")
    if values.get("DropInPaths"):
        raise BoardIdentityError(f"{unit} has drop-ins, so its execution definition is not the reviewed unit")
    if values.get("NeedDaemonReload") != "no":
        raise BoardIdentityError(f"{unit}'s file differs from what systemd loaded (NeedDaemonReload), so its "
                                 "effective definition is not the reviewed unit")
    if values.get("PassEnvironment"):
        raise BoardIdentityError(f"{unit} passes the manager's environment through (PassEnvironment)")
    user = values.get("User", "")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user) or user == "root":
        raise BoardIdentityError(f"{unit} names no service account (User=) for its board")
    argv = tuple(value.replace("%d", f"/run/credentials/{unit}")
                 for value in _shown_argv(values.get("ExecStart", "")))
    release_commit = _trusted_exec(argv, trusted_release=trusted_release)
    release = Path(argv[4]).parent.parent
    if values.get("WorkingDirectory") != str(release):
        raise BoardIdentityError(f"{unit}'s effective WorkingDirectory is not its exact release {release}")
    environment = _shown_environment(values.get("Environment", ""), unit)
    _trusted_environment(environment, release, unit)
    pid_text = values.get("MainPID", "")
    pid = int(pid_text) if pid_text.isdigit() else 0
    if not pid:
        raise BoardIdentityError(f"{unit} is not running")
    try:
        live = tuple(part.decode("utf-8") for part in (proc_root / str(pid) / "cmdline").read_bytes().split(b"\0") if part)
    except (OSError, UnicodeDecodeError) as exc:
        raise BoardIdentityError(f"cannot read {unit}'s live command for process {pid} ({exc})") from None
    if live != argv:
        raise BoardIdentityError(f"{unit}'s live process {pid} does not execute its effective ExecStart")
    # The live process can predate a reload that changed only its environment, so it is read as well.
    try:
        live_cwd = os.readlink(proc_root / str(pid) / "cwd")
        live_environment = dict(
            part.decode("utf-8").partition("=")[::2]
            for part in (proc_root / str(pid) / "environ").read_bytes().split(b"\0") if part
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise BoardIdentityError(f"cannot read {unit}'s live directory and environment for process {pid} "
                                 f"({exc})") from None
    if live_cwd != str(release):
        raise BoardIdentityError(f"{unit}'s live process {pid} does not run in its exact release {release}")
    for key in BOARD_ENVIRONMENT | set(live_environment):
        if key in BOARD_ENVIRONMENT:
            if live_environment.get(key) != environment.get(key):
                raise BoardIdentityError(f"{unit}'s live process {pid} has a {key} its effective unit does not set")
        elif key.startswith(LIVE_CODE_PREFIXES):
            raise BoardIdentityError(f"{unit}'s live process {pid} carries {key}, which the board unit does not set")
    return EffectiveUnit(user, argv, pid, release_commit)


def _check_peer(sock: socket.socket, path: str, project: str, user: str, expected_uid: int, expected_pid: int) -> None:
    """The kernel's word on who answered `sock`: the board's service account, and its unit's main process."""
    pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    if uid != expected_uid:
        raise BoardIdentityError(f"{path} is answered by uid {uid}, not {project}'s board account {user}")
    if not expected_pid or pid != expected_pid:
        raise BoardIdentityError(f"{path} is answered by process {pid}, not {unit_name(project)}'s main process "
                                 f"({expected_pid or 'not running'})")


class _ProvenConnection(http.client.HTTPConnection):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__("localhost", timeout=TIMEOUT_SECONDS)
        self.sock = sock

    def connect(self) -> None:  # the socket is connected, and proven, already
        return None


def _release_serves_build(release: Path) -> bool:
    """Whether the board code in root's trusted `release` answers BUILD_PATH: read from the release itself, never from
    the board, so a board that should answer it cannot choose the snapshot instead (SYRD-703)."""
    server = release / "scripts" / "ticket_board" / "server.py"
    try:
        fd = os.open(str(server), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise BoardIdentityError(f"cannot read the board code {server} ({exc.strerror})") from None
    try:
        _check(fd, str(server), TRUSTED_OWNER_UID, directory=False)
        source = b""
        while chunk := os.read(fd, 1 << 16):
            source += chunk
            if len(source) > MAX_SERVER_SOURCE_BYTES:
                raise BoardIdentityError(f"the board code {server} is larger than {MAX_SERVER_SOURCE_BYTES} bytes")
    finally:
        os.close(fd)
    return f'parsed.path == "{BUILD_PATH}"'.encode() in source


def board_get_for(project: str, *, unit_dir: Path | None = None, owner_uid: int | None = None,
                  anchor: Path | None = None, main_pid: Callable[[str], int] = unit_main_pid,
                  service_uid: Callable[[str], int] = lambda user: pwd.getpwnam(user).pw_uid,
                  runtime_unit: Callable[[str], EffectiveUnit] | None = None,
                  ) -> Callable[[str, str], Any]:
    """A `board_get(board_url, path)` that asks only the board root's unit names, each answer over a connection the
    kernel shows that board's own process holds. `board_url` is ignored: nothing the caller says chooses it."""
    path, disk_user = unit_endpoint(project, unit_dir=unit_dir, owner_uid=owner_uid, anchor=anchor)
    # Explicit ``main_pid`` remains the narrow test seam SYRD-694 shipped.  The
    # production path attests the effective unit and live command instead.
    if runtime_unit is not None or main_pid is unit_main_pid:
        runtime = (runtime_unit or effective_unit)(project)
        user, expected_pid, expected_build = runtime.user, runtime.main_pid, runtime.release_commit
        release = Path(runtime.argv[4]).parent.parent if len(runtime.argv) > 4 else None
        if user != disk_user:
            raise BoardIdentityError(f"{unit_name(project)}'s effective User={user} differs from its root unit")
    else:
        user, expected_pid, expected_build, release = disk_user, main_pid(unit_name(project)), "", None
    try:
        expected_uid = service_uid(user)
    except KeyError:
        raise BoardIdentityError(f"{project}'s board account {user} does not exist") from None

    def exchange(request_path: str, read: Callable[[http.client.HTTPResponse], Any]) -> Any:
        if not request_path.startswith("/api/"):
            raise BoardIdentityError(f"refusing to ask {project}'s board for {request_path!r}")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(TIMEOUT_SECONDS)
            try:
                sock.connect(path)
            except OSError as exc:
                raise BoardIdentityError(f"{project}'s board socket {path} does not answer ({exc.strerror})") from None
            _check_peer(sock, path, project, user, expected_uid, expected_pid)
            connection = _ProvenConnection(sock)
            connection.request("GET", request_path, headers={"Host": "localhost", "Connection": "close"})
            return read(connection.getresponse())
        finally:
            sock.close()

    def request(request_path: str, limit: int = MAX_ANSWER_BYTES) -> Any:
        def read(response: http.client.HTTPResponse) -> Any:
            body = response.read(limit + 1)
            if response.status == 404:
                return None
            if response.status != 200:
                raise BoardIdentityError(f"{project}'s board answered {request_path} with HTTP {response.status}")
            if len(body) > limit:
                raise BoardIdentityError(f"{project}'s board answered {request_path} with more than {limit} bytes")
            try:
                return json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise BoardIdentityError(f"{project}'s board answered {request_path} with no JSON") from None

        return exchange(request_path, read)

    if expected_build:
        asked, identity = BUILD_PATH, request(BUILD_PATH, MAX_BUILD_ANSWER_BYTES)
        if identity is None:
            if release is None:
                raise BoardIdentityError(f"{project}'s board answered {BUILD_PATH} with HTTP 404, and its effective "
                                         "unit names no release to tell whether it should")
            if _release_serves_build(release):
                raise BoardIdentityError(f"{project}'s board answered {BUILD_PATH} with HTTP 404, though its release "
                                         f"{release} serves it")
            asked, identity = COMPAT_BUILD_PATH, request(COMPAT_BUILD_PATH, MAX_COMPAT_ANSWER_BYTES)
            if identity is None:
                raise BoardIdentityError(f"{project}'s board answered {COMPAT_BUILD_PATH} with HTTP 404: its release "
                                         f"predates {BUILD_PATH} and has no bounded build answer to repair from")
        build = identity.get("build_id") if isinstance(identity, dict) else None
        identity = None  # the compatibility answer carries the write token: nothing of it outlives its build
        if not isinstance(build, str) or not BUILD_ID.fullmatch(build):
            raise BoardIdentityError(f"{project}'s board answered {asked} with no well-formed build id")
        if build != expected_build and asked == COMPAT_BUILD_PATH:
            # Not repeated: a well-formed build id can be the write token that answer also carries (Audit on SYRD-703).
            raise BoardIdentityError(f"{project}'s board process reports a build other than its effective root release "
                                     f"{expected_build} (from {COMPAT_BUILD_PATH}, not repeated here)")
        if build != expected_build:
            raise BoardIdentityError(
                f"{project}'s board process reports build {build}, not its effective "
                f"root release {expected_build}"
            )

    def get(_board_url: str, request_path: str, limit: int = MAX_ANSWER_BYTES) -> Any:
        return request(request_path, min(limit, MAX_ANSWER_BYTES))

    return get


def board_post_for(project: str, *, unit_dir: Path | None = None, owner_uid: int | None = None,
                   anchor: Path | None = None, main_pid: Callable[[str], int] = unit_main_pid,
                   service_uid: Callable[[str], int] = lambda user: pwd.getpwnam(user).pw_uid,
                   runtime_unit: Callable[[str], EffectiveUnit] | None = None,
                   ) -> Callable[[str, dict[str, Any], int], Any]:
    """A `board_post(path, payload, limit)` over the same kernel-proven Unix socket as `board_get_for` (SYRD-1018)."""
    path, disk_user = unit_endpoint(project, unit_dir=unit_dir, owner_uid=owner_uid, anchor=anchor)
    if runtime_unit is not None or main_pid is unit_main_pid:
        runtime = (runtime_unit or effective_unit)(project)
        user, expected_pid = runtime.user, runtime.main_pid
        if user != disk_user:
            raise BoardIdentityError(f"{unit_name(project)}'s effective User={user} differs from its root unit")
    else:
        user, expected_pid = disk_user, main_pid(unit_name(project))
    try:
        expected_uid = service_uid(user)
    except KeyError:
        raise BoardIdentityError(f"{project}'s board account {user} does not exist") from None

    def post(request_path: str, payload: dict[str, Any], limit: int = MAX_ANSWER_BYTES) -> Any:
        if not request_path.startswith("/api/"):
            raise BoardIdentityError(f"refusing to post to {project}'s board at {request_path!r}")
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        cap = min(limit, MAX_ANSWER_BYTES)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(TIMEOUT_SECONDS)
            try:
                sock.connect(path)
            except OSError as exc:
                raise BoardIdentityError(f"{project}'s board socket {path} does not answer ({exc.strerror})") from None
            _check_peer(sock, path, project, user, expected_uid, expected_pid)
            connection = _ProvenConnection(sock)
            connection.request("POST", request_path, body=encoded, headers={
                "Host": "localhost", "Content-Type": "application/json",
                "Content-Length": str(len(encoded)), "Connection": "close",
            })
            response = connection.getresponse()
            body = response.read(cap + 1)
            if response.status == 404:
                return None
            if response.status not in (200, 201):
                raise BoardIdentityError(f"{project}'s board answered POST {request_path} with HTTP {response.status}")
            if len(body) > cap:
                raise BoardIdentityError(f"{project}'s board answered POST {request_path} with more than {cap} bytes")
            try:
                return json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise BoardIdentityError(f"{project}'s board answered POST {request_path} with no JSON") from None
        finally:
            sock.close()

    return post


# -- root's readers of a tenant board (SYRD-769) ----------------------------------------------------------------------
def geteuid() -> int:
    """This process's effective uid, asked when a reader chooses its board: 0 is root. A suite names its own."""
    return os.geteuid()


def unit_connection(project: str, timeout: float = TIMEOUT_SECONDS, *, unit_dir: Path | None = None,
                    owner_uid: int | None = None, anchor: Path | None = None,
                    main_pid: Callable[[str], int] | None = None,
                    service_uid: Callable[[str], int] = lambda user: pwd.getpwnam(user).pw_uid,
                    ) -> http.client.HTTPConnection:
    """An HTTP connection to the board root's unit names for `project`, on the socket that unit names, answered (the
    kernel says) by the unit's service account in the unit's own main process. Nothing the tenant configures chooses
    it.

    OSError when nothing answers on that socket, as for any socket; BoardIdentityError when the unit cannot be read as
    root's, or something other than its board answers there."""
    path, user = unit_endpoint(project, unit_dir=unit_dir, owner_uid=owner_uid, anchor=anchor)
    try:
        expected_uid = service_uid(user)
    except KeyError:
        raise BoardIdentityError(f"{project}'s board account {user} does not exist") from None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        try:
            sock.connect(path)
        except OSError as exc:
            raise OSError(exc.errno, f"{project}'s board socket {path} does not answer ({exc.strerror})") from None
        _check_peer(sock, path, project, user, expected_uid, (main_pid or unit_main_pid)(unit_name(project)))
    except BaseException:
        sock.close()
        raise
    connection = _ProvenConnection(sock)
    connection.timeout = timeout
    return connection


def board_connection_factory(config: Any, given: Callable[[str, float], Any] | None = None,
                             ) -> Callable[[str, float], Any] | None:
    """The `connection_factory(socket_path, timeout)` a reader of `config.project`'s board uses: the caller's own,
    when it names one; as root, `unit_connection` (the socket path the reader passes, the tenant configuration's, is
    not used); otherwise None, and the reader connects to its configured socket as before."""
    if given is not None:
        return given
    if geteuid() != 0:
        return None
    project = str(config.project)
    return lambda _socket_path, timeout: unit_connection(project, timeout)


#: The routes root's URL readers ask of a tenant board, and nothing else (SYRD-769). Each reader appends its own route
#: to the tenant's `board_url`; root asks that route alone, so nothing the tenant wrote before it -- a path, a query --
#: chooses what is asked. The board's answers are trusted only per route: `/api/image/...` serves the bytes of files
#: the tenant owner writes, so root must choose the question as well as the board. No route is a suffix of another.
#: Each answers in a size that does not grow with the board's tickets, so the cap below holds on any board: the build
#: id is `BUILD_PATH`, and the whole `/api/board` -- 26.7 MB on syrd -- is not root's to ask (SYRD-777).
ROOT_READ_ROUTES = (
    BUILD_PATH,
    "/api/workflow",
    "/api/runtime-assignments",
    "/api/provider-fallbacks",
    "/api/complexity-report",
)


def board_opener(config: Any, given: Callable[[str], Any] | None = None) -> Callable[[str], Any] | None:
    """The `opener(url)` a reader written against `urlopen` uses, chosen as `board_connection_factory` chooses: as
    root, it GETs over `unit_connection` exactly the one of `ROOT_READ_ROUTES` the url ends with -- the route the
    reader appended -- and refuses a url that ends with none; nothing else of the url, the tenant configuration's, is
    used or asked. A non-200 answer is OSError naming the status alone, never the board's reason phrase, and so is
    every refusal, as `urlopen`'s readers expect."""
    if given is not None:
        return given
    if geteuid() != 0:
        return None
    project = str(config.project)

    def open_url(url: str) -> io.BytesIO:
        target = next((route for route in ROOT_READ_ROUTES if str(url).endswith(route)), "")
        try:
            if not target:
                raise BoardIdentityError(f"refusing to ask {project}'s board anything but {', '.join(ROOT_READ_ROUTES)}")
            connection = unit_connection(project)
            try:
                connection.request("GET", target, headers={"Connection": "close"})
                response = connection.getresponse()
                body = response.read(MAX_ANSWER_BYTES + 1)
            finally:
                connection.close()
        except BoardIdentityError as exc:
            raise OSError(str(exc)) from None
        except http.client.HTTPException as exc:  # its words can be the board's raw status line: not repeated
            raise OSError(f"{project}'s board answered {target} with no valid HTTP ({type(exc).__name__})") from None
        if response.status != 200:
            raise OSError(f"{project}'s board answered {target} with HTTP {response.status}")
        if len(body) > MAX_ANSWER_BYTES:
            raise OSError(f"{project}'s board answered {target} with more than {MAX_ANSWER_BYTES} bytes")
        return io.BytesIO(body)

    return open_url
