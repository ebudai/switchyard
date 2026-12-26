"""Reads and refreshes of the board's trusted commit cache.

Every function takes the root-configured repository paths explicitly and runs
local git against them. The only network use is refresh_commit_repos fetching
each repository from its own configured origin, bounded by a timeout; no
caller can name a remote. That fetch is the cache owner's, run by the tenant's
listener (commit_refresh), never by the board service, whose boundary keeps
the cache read-only (SYRD-872). TicketBoardApp keeps commit_hash policy, publication
authority and every database transaction.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pwd
import re
import subprocess
import time
from pathlib import Path
from typing import Iterator

from .commit_cache_reader import CacheReader, cache_reader
from .fetch_contention import FETCH_CONTENTION, FETCH_REFS_NOT_UPDATED

#: Where a publication proves itself (SYRD-118). The privileged publisher writes
#: this namespace into the tenant's trusted commit cache only after it has
#: pushed and read the exact commit back from the public remote, so a ref here
#: is the board's own sight of a completed publication. `refs/heads/<ref>` in
#: the same repository is not: `switchyard-request-publication` creates that
#: locally when the ask is filed, and accepting it would prove only that
#: somebody asked.
PUBLISHED_REF_NAMESPACE = "refs/remotes/origin"
#: The Publisher's mark in a trusted cache: a symbolic ref to the tracking ref of the integration branch, which
#: only the Publisher moves, to a tip whose provenance it proved (SYRD-754; publisher.INTEGRATION_REF).
INTEGRATION_REF = "refs/publisher/integration"
#: The lock, in a trusted cache's git directory, that the Publisher's changes to that cache and the board's
#: refresh of it are made under, so neither runs inside the other (SYRD-754).
INTEGRATION_LOCK = "switchyard-integration.lock"
#: How long the board's refresh waits for the Publisher before it leaves that cache alone this time.
LOCK_WAIT_SECONDS = 10.0


@contextlib.contextmanager
def integration_lock(git_dir: Path, wait: float = LOCK_WAIT_SECONDS) -> Iterator[bool]:
    """Hold the cache's integration lock: yields True when held, False when it could not be taken in `wait`
    seconds or the lock file can neither be created nor opened (an account that cannot create a file in the git
    directory cannot write its refs either). An exclusive flock, on whatever descriptor could be opened."""
    path = Path(git_dir) / INTEGRATION_LOCK
    fd = -1
    for flags in (os.O_RDWR | os.O_CREAT, os.O_RDONLY):
        try:
            fd = os.open(path, flags | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
            break
        except OSError:
            continue
    if fd < 0:
        yield False
        return
    try:
        deadline, held = time.monotonic() + wait, False
        while not held:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield held
    finally:
        os.close(fd)
#: How long the board will wait for its own copy of the repository to catch up
#: with a commit somebody has just published. Short enough that a submission
#: does not hang on an unreachable forge, long enough for an ordinary fetch.
COMMIT_REFRESH_TIMEOUT_SECONDS = 30
#: How long, in one refresh, a fetch that lost a ref to another git process is tried again (SYRD-1172), and the
#: pause between tries. The service gives up at `commit_refresh.wait_bound`, never under 4 s after its ask, and the
#: ask may wait 2 s of that for this refresh to start, so the retries take one second and no more.
REFRESH_CONTENTION_SECONDS = 1.0
REFRESH_CONTENTION_PAUSE = 0.1
#: Branch names this will hand to git. The board already refuses anything else
#: when the ask is filed; asked again here so no ref shape can become an
#: argument to the command that is supposed to be reading it.
PUBLISHABLE_REF = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]*(?:/[0-9A-Za-z][0-9A-Za-z._-]*)*")


def commit_repo_git_args(commit_git_dir: Path) -> list[str]:
    """A cache command prefix with no discovered repository or configured program."""
    try:
        return cache_reader(commit_git_dir).command_prefix()
    except (ValueError, PermissionError):
        raise ValueError(f"commit_hash verification repository not found: {commit_git_dir}") from None


def _git_env() -> dict[str, str]:
    env = CacheReader.environment()
    # Fetch may dispatch a transport helper. Neither the tenant repository nor
    # the board service's inherited process environment chooses one.
    env.update(
        PATH="/usr/bin:/bin",
        GIT_ASKPASS="/bin/false",
        GIT_TERMINAL_PROMPT="0",
        GIT_SSH="/usr/bin/ssh",
        GIT_SSH_COMMAND="/usr/bin/ssh",
        GIT_ALLOW_PROTOCOL="https:ssh:file",
    )
    return env


def denied_at(commit_git_dir: Path) -> Path | None:
    """The directory this process may not search on the way to `commit_git_dir`, if that is why it cannot see it.

    `Path.exists()` says False for a repository behind a directory the board's account cannot search, exactly as
    for one that is not there, so "not found" was all a tenant was told when a chmod of its project state directory
    set the ACL mask to nothing and took the board service's traverse away (SYRD-682). Read from the walk itself,
    as this account, along the path every link it can reach leads to, so the directory named is the one refused.
    """
    walked = Path(os.path.realpath(commit_git_dir))
    current = Path(walked.anchor)
    for part in walked.parts[1:]:
        child = current / part
        try:
            os.lstat(child)
        except PermissionError:
            return current
        except OSError:
            return None
        current = child
    return None


def missing_repository_refusal(missing: list[Path], *, project: str) -> str:
    """Why no configured repository could be opened: absent, or there and closed to this board."""
    denied = [(path, denied_at(path)) for path in missing]
    closed = [f"{path} (this board's account, {_account()}, may not search {where})"
              for path, where in denied if where is not None]
    if not closed:
        return f"commit_hash verification repository not found: {', '.join(str(path) for path in missing)}"
    return (
        f"commit_hash verification repository cannot be reached: {'; '.join(closed)}. This is a permission "
        "problem, not a missing repository. A chmod of the project state directory can take away the board "
        "service's ACL traverse there (its mask becomes ---); "
        f"`pkexec switchyard repair-boundary {project}` shows the repair, and `--apply` makes it."
    )


def _account() -> str:
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return f"uid {os.geteuid()}"


def readable_commit_repos(commit_git_dirs: tuple[Path, ...]) -> bool:
    for commit_git_dir in commit_git_dirs:
        try:
            commit_repo_git_args(commit_git_dir)
        except ValueError:
            continue
        return True
    return False


def cache_ref_commit(commit_git_dirs: tuple[Path, ...], refname: str) -> str:
    candidate = refname.strip()
    if not PUBLISHABLE_REF.fullmatch(candidate) or ".." in candidate:
        return ""
    for commit_git_dir in commit_git_dirs:
        try:
            git_args = commit_repo_git_args(commit_git_dir)
        except ValueError:
            continue
        resolved = subprocess.run(
            [*git_args, "rev-parse", "--verify", "--quiet", "--end-of-options",
             f"{candidate}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
            env=_git_env(),
        )
        if resolved.returncode == 0 and resolved.stdout.strip():
            return resolved.stdout.strip().lower()
    return ""


def published_ref_commit(commit_git_dirs: tuple[Path, ...], ref: str) -> str:
    """Resolve one published ref in the tenant's trusted commit cache.

    Local git against the root-configured repositories and nothing else: no
    remote is named, contacted, or taken at its word, so this stays safe to
    re-run and cannot be pointed at a remote of the caller's choosing.
    """
    return cache_ref_commit(commit_git_dirs, f"{PUBLISHED_REF_NAMESPACE}/{ref}")


def published_ref_absence(commit_git_dirs: tuple[Path, ...], ref: str, commit: str) -> str:
    """Why the proof is missing, said precisely enough to act on."""
    local = cache_ref_commit(commit_git_dirs, f"refs/heads/{ref}")
    if local == commit:
        return (
            f"the trusted commit cache has no {PUBLISHED_REF_NAMESPACE}/{ref}. Its local "
            f"refs/heads/{ref} is at {commit[:12]}, but that branch is what filing the "
            "request creates, not evidence that anything reached the remote."
        )
    return f"the trusted commit cache has no {PUBLISHED_REF_NAMESPACE}/{ref}."


def resolve_known_commit(commit_git_dirs: tuple[Path, ...], value: str) -> tuple[str, list[Path]]:
    """The commit as this board's own copies of the repository resolve it."""
    missing_repos: list[Path] = []
    for commit_git_dir in commit_git_dirs:
        try:
            git_args = commit_repo_git_args(commit_git_dir)
        except ValueError:
            missing_repos.append(commit_git_dir)
            continue
        proc = subprocess.run(
            [*git_args, "cat-file", "-e", f"{value}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
            env=_git_env(),
        )
        if proc.returncode != 0:
            continue
        resolved = subprocess.run(
            [*git_args, "rev-parse", "--verify", f"{value}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
            env=_git_env(),
        )
        if resolved.returncode == 0 and resolved.stdout.strip():
            return resolved.stdout.strip(), missing_repos
    return "", missing_repos


def _owner_uid(git_dir: Path) -> int | None:
    """The account that owns a repository's git directory, or None when it cannot be read."""
    try:
        return os.stat(git_dir).st_uid
    except OSError:
        return None


def refresh_commit_repos(commit_git_dirs: tuple[Path, ...]) -> bool:
    """Fetch each verification repository this account owns from its own configured remote.

    The tenant's listener runs this when the board asks (commit_refresh); the board service never does. A fetch runs
    the repository's own hooks and follows its own config, which the owner writes (SYRD-872). So it runs only where
    the running account is that owner: a listed repository anyone else owns -- pgu's read-only
    `/data/git/switchyard.git`, eric's, which the board reads in place -- is skipped before its lock is taken and
    before any git runs in it, whatever its lock file allows (SYRD-878).

    Bounded and credential-free by construction: the remote is whatever that
    repository already names -- for a tenant's cache, the project's public
    URL -- and nothing here is told a remote by a caller, so a submission
    cannot point this at a repository of its choosing. A fetch that fails or
    hangs is not an error in itself; it only means the commit stays unknown,
    which the caller is then told plainly. A fetch that lost a ref to another
    git process -- a start's fetch or a role's own -- is tried again, for
    REFRESH_CONTENTION_SECONDS in all (SYRD-1172).
    """
    refreshed, give_up = False, None
    for commit_git_dir in commit_git_dirs:
        try:
            git_args = commit_repo_git_args(commit_git_dir)
        except ValueError:
            continue
        git_dir = cache_reader(commit_git_dir).git_dir
        if _owner_uid(git_dir) != os.geteuid():
            continue  # another account's repository: never its git, its config or its lock (SYRD-878)
        # Under the Publisher's lock: a refresh never runs between its reading and its moving this cache, and the
        # mark it writes first is seen by every refresh that starts after it (SYRD-754).
        with integration_lock(git_dir, wait=LOCK_WAIT_SECONDS) as held:
            if not held:
                continue
            try:
                refspecs = refresh_refspecs(git_args)
                while True:
                    fetched = subprocess.run(
                        [*git_args, "-c", "remote.origin.uploadpack=git-upload-pack",
                         "-c", "core.sshCommand=/usr/bin/ssh", "-c", "core.gitProxy=",
                         "fetch", "--quiet", "origin", *refspecs],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=COMMIT_REFRESH_TIMEOUT_SECONDS,
                        env={**_git_env(), "LC_ALL": "C"},  # git's words as FETCH_CONTENTION knows them
                    )
                    if fetched.returncode != FETCH_REFS_NOT_UPDATED or not FETCH_CONTENTION.search(fetched.stderr):
                        break
                    give_up = give_up or time.monotonic() + REFRESH_CONTENTION_SECONDS
                    if time.monotonic() + REFRESH_CONTENTION_PAUSE >= give_up:
                        break
                    time.sleep(REFRESH_CONTENTION_PAUSE)
            except subprocess.TimeoutExpired:
                continue
        refreshed = refreshed or fetched.returncode == 0
    return refreshed


def refresh_refspecs(git_args: list[str]) -> list[str]:
    """What the refresh fetches, always named here and never the cache's configured refspec: origin's branches into
    PUBLISHED_REF_NAMESPACE and nowhere else, and with no prune, so the refresh adds and moves tracking refs and
    deletes none. A cache configured `+refs/*:refs/*` (mefp's) would otherwise have its `refs/remotes/origin/*`
    -- where publication writes the refs the board's proofs read -- pruned away by the first refresh (SYRD-872).
    When the Publisher has marked its integration branch, that branch is left out: its tracking ref only the
    Publisher moves (SYRD-754). Bounded like the fetch: a read that hangs skips this repository."""
    marked = subprocess.run([*git_args, "symbolic-ref", "-q", INTEGRATION_REF], capture_output=True, text=True,
                            check=False, env=_git_env(), timeout=COMMIT_REFRESH_TIMEOUT_SECONDS).stdout.strip()
    branch = marked[len(PUBLISHED_REF_NAMESPACE) + 1:] if marked.startswith(PUBLISHED_REF_NAMESPACE + "/") else ""
    every = ["--refmap=", f"+refs/heads/*:{PUBLISHED_REF_NAMESPACE}/*"]
    return [*every, f"^refs/heads/{branch}"] if PUBLISHABLE_REF.fullmatch(branch) else every


def _first_answer(commit_git_dirs: tuple[Path, ...], args: list[str]) -> str | None:
    """Stdout of `args` from the first configured repository that answers, else None."""
    for commit_git_dir in commit_git_dirs:
        try:
            git_args = commit_repo_git_args(commit_git_dir)
        except ValueError:
            continue
        answer = subprocess.run([*git_args, *args], capture_output=True, text=True, check=False, env=_git_env())
        if answer.returncode == 0:
            return answer.stdout
    return None


def commit_parents(commit_git_dirs: tuple[Path, ...], commit: str) -> list[str] | None:
    """The parents of a full commit id in the trusted cache, or None when no repository has it (SYRD-624)."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    listed = _first_answer(commit_git_dirs, ["rev-list", "--parents", "-n", "1", "--end-of-options", commit])
    words = (listed or "").split()
    return [word.lower() for word in words[1:]] if words and words[0].lower() == commit else None


def changed_entries(commit_git_dirs: tuple[Path, ...], old: str, new: str) -> list[tuple[str, str, str, str]] | None:
    """Each change `new` makes against `old`, both full commit ids in the trusted cache, as (old mode, new mode,
    status, path); a rename is its removal and its addition. None when no repository can say (SYRD-624)."""
    if not (re.fullmatch(r"[0-9a-f]{40}", old) and re.fullmatch(r"[0-9a-f]{40}", new)):
        return None
    listed = _first_answer(commit_git_dirs, RAW_DIFF_ARGS + [old, new, "--"])
    return None if listed is None else parse_raw_diff(listed)


#: `git diff` arguments whose output parse_raw_diff reads.
RAW_DIFF_ARGS = ["diff", "--no-ext-diff", "--no-textconv", "--raw", "--no-renames", "--no-abbrev", "-z"]


def parse_raw_diff(listed: str) -> list[tuple[str, str, str, str]]:
    """`git diff RAW_DIFF_ARGS` output as (old mode, new mode, status, path) entries."""
    fields = listed.split("\0")
    entries = []
    for at in range(0, len(fields) - 1, 2):
        if not fields[at]:
            break
        old_mode, new_mode, _old_blob, _new_blob, status = fields[at].lstrip(":").split()
        entries.append((old_mode, new_mode, status, fields[at + 1]))
    return entries
