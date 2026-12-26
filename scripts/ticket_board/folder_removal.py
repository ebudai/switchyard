"""Remove a folder of our own that nobody uses any more, and nothing else (SYRD-1153).

`users` says what still uses a folder; `remove` removes one that nothing does. Both are for folders in `/tmp`, where any
account can put a name, so the path is never trusted twice:

* Every part of the path is opened from `/` without following a link. The folder that was opened is the one that is
  checked, emptied and removed: one put in its place meanwhile is not touched, whether it is a link or a folder.
* It must belong to the account that asks.
* A folder with another filesystem mounted in it stays.
* A folder is in use when a process has its working directory, root, program, an open file or a mapped file in it, names
  it in its command line or environment, or has it, or a part of it, mounted somewhere (a sandbox), and when a socket in it
  is open. A process of another account is judged by its command line alone: the folders this is for are closed to it.

Run as a program it reads a JSON list of `{"path": ..., "words": [...]}` and prints one JSON result for each. The listener
runs it so: several gigabytes take seconds to remove, and no notice should wait for that. It imports nothing of
Switchyard's, so it can.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

#: What `remove` did. Everything but REMOVED and PARTLY left the folder as it was.
REMOVED, GONE, IN_USE, REFUSED, PARTLY = "removed", "gone", "in use", "refused", "partly removed"
_STEP = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class Outcome:
    path: str
    outcome: str
    bytes: int = 0
    why: str = ""


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _unescaped(field: bytes) -> bytes:
    """A mountinfo path as it is: the kernel writes a space, tab, newline and backslash in octal."""
    for code, char in ((b"\\040", b" "), (b"\\011", b"\t"), (b"\\012", b"\n"), (b"\\134", b"\\")):
        field = field.replace(code, char)
    return field


def _mounts(pid: str, proc: Path) -> list[tuple[bytes, bytes, bytes]]:
    """(filesystem, the part of it that is mounted, where) of every mount a process sees."""
    found = []
    for line in _read(proc / pid / "mountinfo").splitlines():
        fields = line.split(b" ")
        if len(fields) > 4:
            found.append((fields[2], _unescaped(fields[3]), _unescaped(fields[4])))
    return found


def _within(path: bytes, folder: bytes) -> bool:
    return path == folder or path.startswith(folder.rstrip(b"/") + b"/")


def _place(folder: bytes, proc: Path) -> tuple[bytes, bytes] | None:
    """The folder as its filesystem names it, which is how another process's mount of it is recognised."""
    best = None
    for mount in _mounts("self", proc):  # of two mounted at the same place, the later one covers the other
        if _within(folder, mount[2]) and (best is None or len(mount[2]) >= len(best[2])):
            best = mount
    if best is None:
        return None
    return best[0], os.path.normpath(best[1] + b"/" + folder[len(best[2].rstrip(b"/")):]).replace(b"//", b"/")


def _use(pid: str, folder: bytes, place: tuple[bytes, bytes] | None, words: list[bytes], proc: Path) -> str:
    entry = proc / pid
    if folder in _read(entry / "cmdline"):
        return "names it in its command line"
    links = [(name, entry / name) for name in ("cwd", "root", "exe")]
    try:
        links += [("an open file", entry / "fd" / number) for number in os.listdir(entry / "fd")]
    except OSError:
        pass
    for name, link in links:
        try:
            target = os.readlink(os.fsencode(link))
        except OSError:
            continue
        if _within(target.removesuffix(b" (deleted)"), folder):
            return f"has its {name} in it" if name != "an open file" else "has a file in it open"
    environ = _read(entry / "environ")
    if folder in environ or any(word in environ for word in words):
        return "names it in its environment"
    if folder in _read(entry / "maps"):
        return "has a file in it mapped"
    for filesystem, part, where in _mounts(pid, proc):
        if _within(where, folder) or (place is not None and filesystem == place[0] and _within(part, place[1])):
            return "has it mounted"
    return ""


def users(path: str | Path, words: Iterable[str] = (), *, proc: Path = Path("/proc")) -> str:
    """The first use of the folder found, in words, or "" when nothing uses it. A process with one of `words` in its
    environment uses it too. This process itself is left out."""
    folder, me = os.fsencode(os.path.normpath(path)), str(os.getpid())
    place, wanted = _place(folder, proc), [os.fsencode(word) for word in words if word]
    for pid in sorted((name for name in os.listdir(proc) if name.isdigit() and name != me), key=int):
        if use := _use(pid, folder, place, wanted, proc):
            # Any account can choose its program's name, and this is printed and logged: only plain characters.
            program = _read(proc / pid / "comm").strip().decode("utf-8", "replace").encode("unicode_escape").decode("ascii")
            return f"process {pid} ({program}) {use}"
    if folder + b"/" in _read(proc / "net" / "unix"):
        return "a socket in it is open"
    return ""


def _open(path: str) -> list[int]:
    """Descriptors of every folder on the way to `path`, `/` first. OSError when a part is missing, or is a link."""
    opened = [os.open("/", _STEP)]
    try:
        for name in Path(path).parts[1:]:
            opened.append(os.open(name, _STEP, dir_fd=opened[-1]))
    except OSError:
        _close(opened)
        raise
    return opened


def _close(opened: list[int]) -> None:
    for fd in opened:
        os.close(fd)


def _measure(fd: int, device: int) -> tuple[int, str]:
    """What the folder takes, with every folder in it made ours to empty; and why it must stay, if it must."""
    size = 0
    for _name, folders, files, here in os.fwalk(".", dir_fd=fd):
        for name in folders + files:
            try:
                found = os.stat(name, dir_fd=here, follow_symlinks=False)
            except OSError:
                continue
            if found.st_nlink == 1 or stat.S_ISDIR(found.st_mode):
                size += found.st_blocks * 512
            if not stat.S_ISDIR(found.st_mode):
                continue
            if found.st_dev != device:
                return size, "another filesystem is mounted in it"
            if found.st_uid == os.geteuid() and stat.S_IMODE(found.st_mode) & 0o700 != 0o700:
                try:
                    inner = os.open(name, _STEP, dir_fd=here)
                except OSError:
                    continue
                try:
                    os.chmod(f"/proc/self/fd/{inner}", 0o700)
                finally:
                    os.close(inner)
    return size, ""


def _empty(fd: int, last: str) -> None:
    for name in os.listdir(fd):
        if name == last:
            continue
        try:
            if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                shutil.rmtree(name, ignore_errors=True, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
        except OSError:
            continue  # what is left is counted by the caller


def remove(path: str | Path, words: Iterable[str] = (), *, with_empty_parent: bool = False, last: str = "",
           whoever_uses_it: bool = False) -> Outcome:
    """Remove the folder if it is ours and nobody uses it; its parent too when asked and that leaves it empty.

    The file `last` in it goes only when nothing else is left, so a folder it marks is still marked after a removal that
    was cut short or could not finish. `whoever_uses_it` is for the folder's own maker, who need not ask."""
    text = os.fspath(path)
    if not os.path.isabs(text) or os.path.normpath(text) != text or len(Path(text).parts) < 3:
        return Outcome(text, REFUSED, why="not a full path to a folder")
    try:
        opened = _open(text)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return Outcome(text, GONE)
        return Outcome(text, REFUSED, why="a part of its path is a link or not a folder"
                       if exc.errno in (errno.ENOTDIR, errno.ELOOP) else str(exc.strerror))
    inside = -1
    try:
        found = os.fstat(opened[-1])
        if found.st_uid != os.geteuid():
            return Outcome(text, REFUSED, why="it belongs to another account")
        if use := "" if whoever_uses_it else users(text, words):
            return Outcome(text, IN_USE, why=use)
        if stat.S_IMODE(found.st_mode) & 0o700 != 0o700:
            os.chmod(f"/proc/self/fd/{opened[-1]}", 0o700)
        inside = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=opened[-1])
        size, stays = _measure(inside, found.st_dev)
        if stays:
            return Outcome(text, REFUSED, why=stays)
        _empty(inside, last)
        if left := [name for name in os.listdir(inside) if name != last]:
            return Outcome(text, PARTLY, size, f"{len(left)} entries in it could not be removed")
        if last:
            try:
                os.unlink(last, dir_fd=inside)
            except FileNotFoundError:
                pass
        try:
            now = os.stat(os.path.basename(text), dir_fd=opened[-2], follow_symlinks=False)
            if (now.st_dev, now.st_ino) == (found.st_dev, found.st_ino):
                os.rmdir(os.path.basename(text), dir_fd=opened[-2])
        except FileNotFoundError:
            pass
        except OSError:
            if last:  # something was put in it at the last moment, so it still needs its mark
                os.close(os.open(last, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=inside))
            raise
        if with_empty_parent:
            try:
                os.rmdir(Path(text).parent.name, dir_fd=opened[-3])
            except OSError:
                pass  # something else is in it
        return Outcome(text, REMOVED, size)
    except (OSError, RecursionError) as exc:
        return Outcome(text, PARTLY, why=str(exc))
    finally:
        _close(opened + ([inside] if inside >= 0 else []))


def main() -> int:
    os.nice(10)
    for one in json.load(sys.stdin):
        done = remove(one["path"], one.get("words") or (), with_empty_parent=bool(one.get("with_empty_parent")))
        print(json.dumps(asdict(done)), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
