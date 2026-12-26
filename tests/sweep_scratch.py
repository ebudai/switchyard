"""The folders a sweep works in, and removing those a killed sweep left (SYRD-1153).

Each suite runs in a `/tmp/sweep.*` folder and each base checkout is in a `.sweep-against.*` one. The sweep removes its own,
but one that is killed cannot. So every such folder holds a lock file that the sweep keeps locked: the kernel drops the lock
when the sweep ends, however it ends. Each sweep starts by removing the folders whose lock nobody holds, unless a process
still uses them (`folder_removal`): a suite can outlive its sweep.

The lock file is the last thing to go, whoever removes the folder: a removal that is killed, or cannot finish, leaves one
that the next sweep still knows. Only a kill between the lock file and the folder itself, two calls apart, leaves an empty one.

A folder without a lock file is never touched. A sweep from before this made it, and nothing says whether that still runs.
"""

from __future__ import annotations

from collections.abc import Callable
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from scripts.ticket_board import folder_removal

LOCK = ".sweep-lock"
SUITE, CHECKOUT = "sweep.", ".sweep-against."
_held: dict[str, int] = {}


def make(prefix: str, parent: Path) -> Path:
    """A new folder that this process holds until `discard`, or until it ends."""
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent)))
    unnamed = folder / f"{LOCK}.new"  # locked before it has its name, so that no other sweep finds it unlocked
    fd = os.open(unnamed, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    unnamed.rename(folder / LOCK)
    _held[str(folder)] = fd
    return folder


def discard(folder: Path) -> None:
    """Remove a folder of this process's own. What cannot go now stays with its lock file, for the next sweep."""
    folder_removal.remove(os.path.realpath(folder), last=LOCK, whoever_uses_it=True)
    fd = _held.pop(str(folder), None)
    if fd is not None:
        os.close(fd)


def remove_left_behind(prefix: str, parent: Path, *, before: Callable[[Path], None] | None = None) -> list[Path]:
    """Remove the folders of sweeps that ended without doing so, and say which. `before` runs ahead of each removal."""
    removed = []
    for folder in sorted(parent.glob(f"{prefix}*")):
        if str(folder) in _held or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            fd = os.open(folder / LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue  # no lock file, or another account's
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if folder_removal.users(folder):
                continue
            if before is not None:
                before(folder)
            if folder_removal.remove(folder, last=LOCK).outcome == folder_removal.REMOVED:
                removed.append(folder)
        except BlockingIOError:
            continue  # its sweep is still running
        finally:
            os.close(fd)
    return removed


def git_common_dir(root: Path) -> Path | None:
    """Common `.git` directory for `root` (resolving linked worktree `.git` files), or None."""
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if not dot_git.is_file():
        return None
    try:
        line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not line.startswith("gitdir:"):
        return None
    raw = line.partition(":")[2].strip()
    gitdir = Path(raw).resolve() if os.path.isabs(raw) else (root / raw).resolve()
    commondir = gitdir / "commondir"
    if commondir.is_file():
        try:
            rel = commondir.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return gitdir
        return Path(rel).resolve() if os.path.isabs(rel) else (gitdir / rel).resolve()
    return gitdir


def _remove_own_worktree_entry(root: Path, parent: Path, checkout: Path) -> None:
    """Remove only this checkout's worktree admin entry if `worktree remove` did not, never pruning others."""
    common = git_common_dir(root)
    worktrees_dir = common / "worktrees" if common is not None else None
    if worktrees_dir is None or not worktrees_dir.is_dir():
        return
    resolved_parent = parent.resolve()
    resolved_dot_git = (checkout / ".git").resolve()
    for entry in list(worktrees_dir.iterdir()):
        gitdir_file = entry / "gitdir"
        if not gitdir_file.is_file():
            continue
        try:
            target = Path(gitdir_file.read_text(encoding="utf-8", errors="replace").strip()).resolve()
        except OSError:
            continue
        if target == resolved_dot_git or target.is_relative_to(resolved_parent):
            shutil.rmtree(entry, ignore_errors=True)


def checkout_base(root: Path) -> Path:
    """Where base checkouts of `root` go."""
    return root.parent if root.parent.is_dir() and os.access(root.parent, os.W_OK | os.X_OK) else Path("/tmp")


def unregister_checkout(root: Path, parent: Path) -> None:
    checkout = parent / "tree"
    subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(checkout)],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    _remove_own_worktree_entry(root, parent, checkout)


def clean_up(root: Path) -> None:
    """What every sweep does first."""
    remove_left_behind(SUITE, Path("/tmp"))
    remove_left_behind(CHECKOUT, checkout_base(root), before=lambda left: unregister_checkout(root, left))
