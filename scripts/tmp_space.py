"""`switchyard status` says when `/tmp` is nearly full, and what fills it (SYRD-1153).

On most hosts `/tmp` is memory. When it is full, suites, panes and provider CLIs of every project on the host fail at once,
and nothing they print names the reason. Nothing is said, and nothing measured, below `NEARLY_FULL`.

What fills it is measured only as far as this account can read. The rest is given as one amount, with the accounts that own
the largest number of entries there: `sudo switchyard status` can look inside. Folders whose names differ only in their
random end (`copilot-version.x8fk2a1q`) are one line.

Any account can choose a name there, and root may be the one who reads this: names are shown in plain ASCII, everything else
in them escaped, so that none can break the output, add a line to it or steer the terminal.
"""

from __future__ import annotations

import os
import pwd
import re
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

NEARLY_FULL = 0.80
#: How long measuring may take. What is found by then is said to be at least that much.
MEASURE_SECONDS = 15.0
LARGEST = 6
TMP = Path("/tmp")
_RANDOM_END = re.compile(r"[._-][A-Za-z0-9_]{6,}\Z")


def _account(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"


def _kind(name: str, uid: int) -> str:
    if name == f"claude-{uid}":
        return "Claude Code sessions' scratchpads"
    shared = _RANDOM_END.sub("", name)
    return f"{shared}{name[len(shared)]}*" if shared and shared != name else name


def _shown(name: str) -> str:
    return name.encode("unicode_escape").decode("ascii")


def _size(path: str, device: int, until: float) -> tuple[int, bool, bool]:
    """(bytes, whether all of it could be read, whether there was time for all of it), without leaving the filesystem."""
    total, readable, waiting = 0, True, [path]
    while waiting:
        if time.monotonic() > until:
            return total, readable, False
        try:
            with os.scandir(waiting.pop()) as entries:
                for entry in entries:
                    try:
                        found = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if found.st_dev != device:
                        continue
                    total += found.st_blocks * 512 // max(1, found.st_nlink if not stat.S_ISDIR(found.st_mode) else 1)
                    if stat.S_ISDIR(found.st_mode):
                        waiting.append(entry.path)
        except PermissionError:
            readable = False
        except OSError:
            continue
    return total, readable, True


def _in_memory(path: Path) -> bool:
    try:
        mounts = [line.split() for line in Path("/proc/mounts").read_text(encoding="utf-8").splitlines()]
    except OSError:
        return False
    return any(len(fields) > 2 and fields[1] == str(path) and fields[2] == "tmpfs" for fields in mounts)


def report(path: Path = TMP, *, statvfs: Callable[[Path], Any] = os.statvfs) -> dict[str, Any] | None:
    """How full it is and what fills it, or None while there is room."""
    try:
        space = statvfs(path)
        device = os.stat(path).st_dev
        names = os.listdir(path)
    except OSError:
        return None
    if not space.f_blocks:
        return None
    total, free = space.f_blocks * space.f_frsize, space.f_bavail * space.f_frsize
    files = 1 - space.f_ffree / space.f_files if space.f_files else 0.0
    if max(1 - free / total, files) < NEARLY_FULL:
        return None
    until, complete = time.monotonic() + MEASURE_SECONDS, True
    kinds: dict[tuple[str, int], dict[str, Any]] = {}
    unread: dict[int, int] = {}
    for name in sorted(names, key=lambda name: (not name.startswith("claude-"), name)):  # what has filled it before goes first
        try:
            found = os.lstat(path / name)
        except OSError:
            continue
        size, readable = found.st_blocks * 512, True
        if stat.S_ISDIR(found.st_mode) and found.st_dev == device:
            inner, readable, in_time = _size(str(path / name), device, until)
            size, complete = size + inner, complete and in_time
        if not readable:
            unread[found.st_uid] = unread.get(found.st_uid, 0) + 1
        one = kinds.setdefault((_kind(name, found.st_uid), found.st_uid),
                               {"what": _shown(_kind(name, found.st_uid)), "account": _account(found.st_uid), "entries": 0, "bytes": 0})
        one["entries"] += 1
        one["bytes"] += size
    largest = sorted(kinds.values(), key=lambda one: (-one["bytes"], one["what"]))
    return {
        "path": str(path), "in_memory": _in_memory(path), "total_bytes": total, "used_bytes": total - free,
        "used_share": round(1 - free / total, 3), "files_share": round(files, 3),
        "largest": [one for one in largest[:LARGEST] if one["bytes"]],
        "unmeasured_bytes": max(0, total - free - sum(one["bytes"] for one in kinds.values())),
        "unreadable_accounts": [_account(uid) for uid, _count in sorted(unread.items(), key=lambda item: -item[1])],
        "measured_in_time": complete,
    }


def _human(size: int) -> str:
    return f"{size / 1024 ** 3:.1f} GiB" if size >= 1024 ** 3 else f"{size / 1024 ** 2:.0f} MiB"


def lines(found: dict[str, Any] | None) -> list[str]:
    if found is None:
        return []
    memory = ", which is memory," if found["in_memory"] else ""
    if found["used_share"] >= NEARLY_FULL:
        how = f"{found['used_share']:.0%} full: {_human(found['used_bytes'])} of {_human(found['total_bytes'])}"
    else:
        how = f"nearly out of room for more files ({found['files_share']:.0%} of them used)"
    said = [f"switchyard: WARNING: {found['path']}{memory} is {how}. When it is full, the panes and provider CLIs of every "
            "project on this host fail."]
    for one in found["largest"]:
        count = f"{one['entries']} entries, " if one["entries"] > 1 else ""
        said.append(f"switchyard:   {_human(one['bytes'])}  {one['what']} ({count}{one['account']})")
    if found["unmeasured_bytes"] >= 1024 ** 2 and (found["unreadable_accounts"] or not found["measured_in_time"]):
        why = [] if found["measured_in_time"] else [f"not measured within {MEASURE_SECONDS:.0f} seconds"]
        if found["unreadable_accounts"]:
            why.append("only readable by " + ", ".join(found["unreadable_accounts"][:LARGEST])
                       + "; `sudo switchyard status` says what it is")
        said.append(f"switchyard:   {_human(found['unmeasured_bytes'])}  {', or '.join(why)}")
    return said
