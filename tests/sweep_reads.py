"""What a base run read, and so whether its result still holds for a later commit of the base (SYRD-1112).

Part of `tests/sweep.py`.
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import re
import struct
import subprocess

#: What a base run's sources must not hold for its result to outlive a change in the files they do not read: a way to
#: find files by listing (a new file would then be found), or to read them out of git rather than the checkout.
_LISTING_RE = re.compile(r"\b(?:glob|rglob|iglob|iterdir|listdir|scandir|walk|copytree|ls-files|ls-tree)\b|[\"'](?:ls|find)[\"']")
_GIT_READS = "clone|fetch|archive|show|cat-file|ls-tree|ls-files|grep|diff|log|blame|worktree"
_HISTORY_RE = re.compile(rf"[\"'](?:{_GIT_READS})[\"']|\bgit\b[^\"'\n]*\b(?:{_GIT_READS})\b")


def _contents(root: Path, tree: str, names: list[str]) -> list[tuple[str, str]]:
    """The text of each of `names` in `tree`, by one `git cat-file`; a name the tree lacks (the run made it) is left out."""
    done = subprocess.run(["git", "-C", str(root), "cat-file", "--batch"], capture_output=True,
                          input="".join(f"{tree}:{name}\n" for name in names).encode("utf-8"))
    found: list[tuple[str, str]] = []
    data, at = done.stdout if done.returncode == 0 else b"", 0
    for name in names:
        end = data.find(b"\n", at)
        if end < 0:
            break
        header, at = data[at:end].split(), end + 1
        if header[-1] == b"missing":
            continue
        size = int(header[-1])
        if header[1] == b"blob":
            found.append((name, data[at:at + size].decode("utf-8", errors="replace")))
        at += size + 1
    return found


def _source_of(path: str) -> str:
    """The source a `__pycache__` file stands for: an import with bytecode to hand opens that and not the source."""
    folder, _, name = path.rpartition("/")
    if not name.endswith(".pyc") or folder.rpartition("/")[2] != "__pycache__":
        return path
    parent = folder.rpartition("/")[0]
    return f"{parent}/{name.split('.')[0]}.py" if parent else f"{name.split('.')[0]}.py"


class ReadWatch:
    """Which files of a checkout a run opened, which of its folders it listed, and whether it opened its `.git` -- by
    inotify, so a shell, a child or a user namespace is seen alike."""

    _OPEN, _ISDIR, _OVERFLOW = 0x20, 0x40000000, 0x4000

    def __init__(self, tree: Path) -> None:
        self.tree = tree
        self.fd = -1
        self.folders: dict[int, str] = {}

    def start(self) -> None:
        if self.fd >= 0:
            return
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        except (OSError, AttributeError):
            return
        if fd < 0:
            return
        for folder in (Path(here) for here, _dirs, _files in os.walk(self.tree)):
            if ".git" in folder.relative_to(self.tree).parts:
                continue
            wd = libc.inotify_add_watch(fd, os.fsencode(folder), self._OPEN)
            if wd < 0:
                os.close(fd)
                return
            self.folders[wd] = "" if folder == self.tree else str(folder.relative_to(self.tree))
        self.fd = fd

    def reads(self) -> dict[str, object] | None:
        """What was read, or None when that is not known for certain."""
        if self.fd < 0:
            return None
        files: set[str] = set()
        listed: set[str] = set()
        git = False
        try:
            while True:
                try:
                    data = os.read(self.fd, 1 << 16)
                except BlockingIOError:
                    break
                at = 0
                while at < len(data):
                    wd, mask, _cookie, length = struct.unpack_from("iIII", data, at)
                    name = os.fsdecode(data[at + 16:at + 16 + length].rstrip(b"\0"))
                    at += 16 + length
                    if mask & self._OVERFLOW:
                        return None
                    if wd not in self.folders:
                        continue
                    folder = self.folders[wd]
                    path = f"{folder}/{name}" if folder and name else name or folder
                    if path == ".git":
                        git = True
                    elif mask & self._ISDIR:
                        listed.add(path)
                    else:
                        files.add(_source_of(path))
        except OSError:
            return None
        finally:
            self.close()
        return {"files": sorted(files), "listed": sorted(listed), "git": git}

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def unread_change(root: Path, old_tree: str, new_tree: str, reads: object) -> bool:
    """Whether a run that read `reads` of `old_tree` would have read the same of `new_tree`. In doubt, False."""
    if not isinstance(reads, dict):
        return False
    done = subprocess.run(["git", "-C", str(root), "diff", "--name-status", "--no-renames", "-z", old_tree, new_tree],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if done.returncode != 0:
        return False
    fields = done.stdout.split("\0")[:-1]
    changed = list(zip(fields[0::2], fields[1::2]))
    files = {str(f) for f in reads.get("files", [])}
    listed = {str(f) for f in reads.get("listed", [])}
    if any(not path.startswith(("tests/", "docs/")) or path in files for _status, path in changed):
        return False
    sources: list[str] = []
    listing = False
    # Every program the run opened, wherever it lives: a suite lists and reads git through `scripts/` as well.
    for name, text in _contents(root, old_tree, sorted(files)):
        if name.endswith((".py", ".sh")) or text.startswith("#!"):
            sources.append(text)
            shell = name.endswith(".sh") or (text.startswith("#!") and "sh" in text.split("\n", 1)[0].rsplit("/", 1)[-1])
            listing = listing or shell or bool(_LISTING_RE.search(text))
    if reads.get("git") and any(_HISTORY_RE.search(text) for text in sources):
        return False
    for status, path in changed:
        if status == "M":
            continue
        # Added or removed: a run that names it looks for it, and one that lists its folder to find files would see it.
        if any(re.search(rf"\b{re.escape(Path(path).stem)}\b", text) for text in sources):
            return False
        if listing and any(str(folder) in listed for folder in Path(path).parents if str(folder) != "."):
            return False
    return True
