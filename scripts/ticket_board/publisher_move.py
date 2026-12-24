"""Move an approved candidate onto a main that went on without it, or say why it cannot be (SYRD-1137).

Audit approves a change on the main of that moment. When other work lands first, the change is still the approved one
if main touched none of its files, it applies without a conflict, and its patch-id is the same: then nothing is left
to review, and the Publisher puts it on the new main itself. Everything else goes back to the implementer.

Every commit is made anew, in the Publisher's scratch repository, from the approved commit's own bytes: author,
message and trailers are kept exactly, the parent and tree are the new ones, the committer is the Publisher, and a
signature, which no longer covers it, is dropped. The implementer's branch and worktree are never touched.

Two candidates that each touch a migration share no file, but their numbers and their order can clash, and only a
person can tell: those go back too.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Sequence

#: How many times one attempt puts a candidate on a main that keeps moving, before it goes back.
MOVE_TRIES = 3
#: A database migration, in the layouts the common tools use.
MIGRATION = re.compile(r"(^|/)(migrations?|migrate|alembic/versions)/", re.IGNORECASE)
_SHA = re.compile(r"[0-9a-f]{40}")
#: Commit headers that sign or embed something the new commit is not.
_DROPPED = (b"gpgsig", b"gpgsig-sha256", b"mergetag")


class CannotMove(Exception):
    """The candidate goes back. `parent_only`: for main having moved, and for nothing about the work."""

    def __init__(self, why: str, *, kind: str = "lineage", parent_only: bool = True):
        super().__init__(why)
        self.kind, self.parent_only = kind, parent_only


class MainMoved(Exception):
    """Public main moved, by the Publisher's own doing, before this push could land."""

    def __init__(self, before: str, after: str):
        super().__init__(f"{before} -> {after}")
        self.before, self.after = before, after


class GitFailed(Exception):
    """A local git command failed for a reason that is not an answer."""

    def __init__(self, what: str, result: subprocess.CompletedProcess[bytes]):
        said = (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip()
        super().__init__(f"{what} failed: {said[:600] or f'git exited {result.returncode} with no output'}")


#: (git arguments, standard input) -> the result, in bytes: file names and messages need not be UTF-8.
Raw = Callable[[Sequence[str], bytes], "subprocess.CompletedProcess[bytes]"]


def _run(raw: Raw, what: str, args: Sequence[str], stdin: bytes = b"") -> bytes:
    result = raw(args, stdin)
    if result.returncode != 0:
        raise GitFailed(what, result)
    return result.stdout


def _commits(raw: Raw, since: str, until: str) -> list[str]:
    return _run(raw, "listing commits", ["rev-list", f"{since}..{until}"]).decode("ascii").split()


def touched(raw: Raw, since: str, until: str) -> set[str]:
    """Every path a commit after `since`, up to `until`, changed; a rename is both of its names."""
    listed = _run(raw, "listing the changed files",
                  ["diff-tree", "--stdin", "-r", "-m", "-z", "--no-commit-id", "--name-only", "--no-renames"],
                  "".join(f"{c}\n" for c in _commits(raw, since, until)).encode("ascii"))
    return {os.fsdecode(name) for name in listed.split(b"\0") if name}


def patch_ids(raw: Raw, commits: Sequence[str]) -> dict[str, str]:
    """Each commit's stable patch-id. A commit that changes nothing has none."""
    patches = _run(raw, "reading the changes", ["diff-tree", "--stdin", "-r", "-p", "--binary", "--full-index", "--no-renames"],
                   "".join(f"{c}\n" for c in commits).encode("ascii"))
    ids = _run(raw, "working out the patch-ids", ["patch-id", "--stable"], patches).decode("ascii")
    return {commit: patch for patch, commit in (line.split() for line in ids.splitlines())}


def _merged(raw: Raw, base: str, onto: str, commit: str) -> tuple[str, list[str]]:
    """The tree of `commit`'s change on `onto`, and the files it conflicts in."""
    result = raw(["merge-tree", "--write-tree", "--no-messages", "--name-only", "-z", f"--merge-base={base}", onto, commit], b"")
    fields = result.stdout.split(b"\0")
    tree = fields[0].decode("ascii", "replace")
    if result.returncode not in (0, 1) or not _SHA.fullmatch(tree):
        raise GitFailed("applying the change", result)
    return tree, sorted({os.fsdecode(name) for name in fields[1:] if name}) if result.returncode else []


def _replayed(raw: Raw, commit: str, tree: str, parent: str, committer: str) -> str:
    """`commit` again with another tree and parent: the same author, message and trailers, byte for byte."""
    head, _, message = _run(raw, "reading the commit", ["cat-file", "commit", commit]).partition(b"\n\n")
    kept: list[bytes] = []
    keeping = True
    for line in head.split(b"\n"):
        name = line.split(b" ", 1)[0]
        if not line.startswith(b" "):  # a line that does is the header above it, continued
            keeping = name not in _DROPPED
        if name == b"tree":
            line = b"tree " + tree.encode("ascii")
        elif name == b"parent":
            line = b"parent " + parent.encode("ascii")
        elif name == b"committer":
            line = f"committer {committer} {int(time.time())} +0000".encode("utf-8")
        if keeping:
            kept.append(line)
    made = _run(raw, "writing the commit", ["hash-object", "-t", "commit", "-w", "--stdin"],
                b"\n".join(kept) + b"\n\n" + message)
    return made.decode("ascii").strip()


def _named(paths: Sequence[str]) -> str:
    return ", ".join(paths[:20]) + (", ..." if len(paths) > 20 else "")


def was_main(raw: Raw, commit: str, tip: str) -> bool:
    """Whether `commit` was once the tip main is now `tip` of; the side of a merge never was."""
    walked = _run(raw, "walking main", ["rev-list", "--first-parent", "--parents", f"{commit}..{tip}"]).decode("ascii").splitlines()
    return bool(walked) and walked[-1].split()[1:2] == [commit]


def move(raw: Raw, chain: Sequence[str], parent: str, tip: str, *, committer: str) -> dict[str, Any]:
    """`chain` -- the approved commit, or the recorded documentation pair's, bottom first, the lowest on `parent` --
    put on `tip`. Returns the record of it; raises CannotMove. Nothing outside the scratch repository is written.

    Where main holds the whole change already, the record names the commits on main that carry it (`held`)."""
    ours, theirs = touched(raw, parent, chain[-1]), touched(raw, parent, tip)
    made: list[str] = []
    below, on, conflict = parent, tip, []
    for commit in chain:
        tree, conflict = _merged(raw, below, on, commit)
        if conflict:
            break
        on = _replayed(raw, commit, tree, on, committer)
        made.append(on)
        below = commit
    tree_of = lambda commit: _run(raw, "reading a tree", ["rev-parse", f"{commit}^{{tree}}"]).decode("ascii").strip()  # noqa: E731
    approved = patch_ids(raw, chain)
    record = {"approved": chain[-1], "from": parent, "onto": tip, "held": False}
    if not conflict and ours and tree_of(on) == tree_of(tip):
        there: dict[str, str] = {}
        for commit, patch in patch_ids(raw, _commits(raw, parent, tip)).items():
            there.setdefault(patch, commit)
        carried = [there.get(approved.get(commit, "")) for commit in chain]
        if not all(carried):
            raise CannotMove("main already holds everything it changes, though no commit there is this same change: "
                             "nothing is left to publish. Submit what is still missing, or submit without a commit and "
                             "say which commits on main carry the work", kind="already", parent_only=False)
        return {**record, "held": True, "published": carried[-1], "tree": tree_of(carried[-1]),
                "patch_id": approved[chain[-1]],
                "commits": [{"approved": c, "published": p, "patch_id": approved[c]} for c, p in zip(chain, carried)]}
    both = sorted(ours & theirs)
    if both:
        raise CannotMove(f"Paths both changed: {_named(both)}")
    migrations = [sorted(p for p in side if MIGRATION.search(p)) for side in (ours, theirs)]
    if all(migrations):
        raise CannotMove("Both touch database migrations, whose numbers and order can clash: "
                         f"{_named(migrations[0])} here, {_named(migrations[1])} on main")
    if conflict:
        raise CannotMove(f"It does not apply there without a conflict: {_named(conflict)}")
    after = patch_ids(raw, made)
    for commit, moved in zip(chain, made):
        if approved.get(commit) != after.get(moved):
            raise CannotMove(f"There it is no longer the same change: the patch-id of {commit[:12]} is "
                             f"{approved.get(commit, 'none')}, and would be {after.get(moved, 'none')}")
    return {**record, "published": made[-1], "tree": tree_of(made[-1]), "patch_id": approved.get(chain[-1], ""),
            "commits": [{"approved": c, "published": m, "patch_id": approved.get(c, "")} for c, m in zip(chain, made)]}


def committer(ticket: str) -> str:
    """Who made the new commit, in the form the roles' own commits have."""
    project = ticket.rpartition("-")[0]
    return f"{project} publisher <publisher@{project.lower()}.switchyard.invalid>"


def scratch(git: Any, repo: Path) -> Raw:
    return lambda args, stdin: git.raw(*args, repo=repo, stdin=stdin)


def sentence(moved: dict[str, Any], branch: str) -> str:
    """What the evidence says of a candidate that is not itself what main carries."""
    pairs = moved["commits"]
    listed = "; ".join(f"{one['approved']} is {one['published']} (patch-id {one['patch_id'] or 'none, it changes nothing'})"
                       for one in pairs)
    if moved["held"]:
        return (f" The approved {moved['approved']}, built on {moved['from']}, was not published a second time: "
                f"{branch} already holds the same change. On {branch}, {listed}. The sign-offs stand, and the ticket's "
                "commit is now the one that is there.")
    return (f" Audit approved it as {moved['approved']} on {moved['from']}. {branch} had moved on to {moved['onto']}, "
            f"which touches no file of it, so the Publisher moved it there: same author, message and change. {listed}. "
            "The sign-offs stand, and the ticket's commit is now the published one.")
