"""Running git as the account that owns the repository, and a project's own git helpers.

Git refuses to operate in a repository owned by another account. Worse, run
as the wrong account, it leaves files that account then owns. So every git
command Switchyard runs goes through one chokepoint, `run_owner_correct_git`.
It works out which repository a command targets and who owns it (by the
configured `GitOwnerRule`s, else by the path's owner), and runs the command as
that account. A fetch goes through `run_owner_correct_fetch`, which runs it
through the chokepoint and tries again, for a bounded time, when another git
process was updating the same ref (SYRD-1168).

The project helpers build on that chokepoint:
- initialising or requiring a project's repository;
- committing the files `switchyard new` wrote;
- porcelain status;
- a runner bound to a project's owner.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-293). `team_launcher`
imports this module at its top and still exports every name callers read there.
The chokepoint's contract seam stays **on the launcher**. Suites patch
`team_launcher.run_owner_correct_git`, so every caller -- the other git modules
and this module's own helpers -- calls `launcher.run_owner_correct_git` when
it runs, never this module's function directly. The chokepoint's own launcher
dependencies (`current_user_name`, which decides the run-as owner, and
`_proc_failure_reason`) are read from `scripts.team_launcher` when it runs.
So is `_normalized_path`. The launcher defines that name twice, and the later
definition is the one every caller gets, so it stays there and is looked up
through the launcher, exactly as before. This module never imports
`team_launcher` at its top.
"""

from __future__ import annotations

import os
import pwd
import re
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Sequence


def _path_owner_user(path: Path) -> tuple[str, str]:
    try:
        info = path.stat()
    except OSError as exc:
        return "", str(exc)
    try:
        return pwd.getpwuid(info.st_uid).pw_name, ""
    except KeyError:
        return "", f"uid {info.st_uid} has no passwd entry"


@dataclass(frozen=True)
class GitOwnerRule:
    root: Path
    owner_user: str


def _path_is_under(path: Path, root: Path) -> bool:
    from scripts import team_launcher as launcher

    normalized = launcher._normalized_path(path)
    normalized_root = launcher._normalized_path(root)
    return normalized == normalized_root or normalized.is_relative_to(normalized_root)


def _git_target_path_from_args(args: Sequence[str]) -> Path | None:
    if not args or args[0] != "git":
        return None
    for index, arg in enumerate(args):
        if arg == "-C" and index + 1 < len(args):
            return Path(args[index + 1])
        if arg == "--git-dir" and index + 1 < len(args):
            return Path(args[index + 1])
        if arg.startswith("--git-dir="):
            return Path(arg.split("=", 1)[1])
    if len(args) >= 5 and args[1:3] == ["clone", "--bare"]:
        return Path(args[4])
    return None


def _lexical(path: Path | str) -> str:
    """`path` exactly as written when it is a normalised absolute path, else "": what root matches, never resolved."""
    text = str(path)
    if not text.startswith("/") or text != str(PurePosixPath(text)) or "/../" in f"{text}/":
        return ""
    return text


def _lexically_under(text: str, root: str) -> bool:
    return text == root or text.startswith(root.rstrip("/") + "/")


def _walk_git_target(text: str) -> tuple[str, bool]:
    """Why root may not name `text` as a git target, and whether root alone controls it -- walked by descriptor
    from `/` without following a link or looking up a pathname.

    A link at any component that exists is refused. Root controls the target only when every component exists,
    belongs to root and is writable by nobody else, so nobody else can choose what it names.
    """
    held = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        status = os.fstat(held)
        controlled = status.st_uid == 0 and not status.st_mode & 0o022
        walked = ""
        for name in text.split("/")[1:]:
            walked += "/" + name
            try:
                status = os.stat(name, dir_fd=held, follow_symlinks=False)
            except FileNotFoundError:
                return "", False
            if stat.S_ISLNK(status.st_mode):
                return f"{walked} is a link", False
            controlled = controlled and status.st_uid == 0 and not status.st_mode & 0o022
            if not stat.S_ISDIR(status.st_mode):
                return ("", controlled) if walked == text else (f"{walked} is not a directory", False)
            following = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=held)
            os.close(held)
            held = following
        return "", controlled
    except OSError as exc:
        return f"cannot walk to {text}: {exc.strerror or exc}", False
    finally:
        os.close(held)


def _rule_admits(rule: GitOwnerRule, text: str, root: str) -> bool:
    """Whether `rule` names the account for `text` when root asks: its root normalised and absolute, containing
    `text` as written, and -- for any account but root -- inside that account's trusted roots (`within_owner_root`,
    SYRD-609). A configuration names its rules' roots; one outside the account's roots matches nothing."""
    from scripts import owner_writes

    rule_root = _lexical(rule.root)
    if not rule.owner_user or not rule_root or not _lexically_under(text, rule_root):
        return False
    if rule.owner_user == root:
        return True
    try:
        return owner_writes.within_owner_root(rule.owner_user, Path(rule_root))
    except (KeyError, ValueError, OSError):
        return False


def _root_git_owner(target: Path, owner_rules: Sequence[GitOwnerRule]) -> tuple[str, str]:
    """Who runs git at `target` when root asks (SYRD-630): the account a rule names for it, matched on the path
    as written -- never resolved, never by who owns what it leads to -- or root, only in a tree root alone
    controls. A link at the target or above it, a path that is not normalised and absolute, a rule rooted outside
    its account's trusted roots, and an unmatched target root does not control are refused, never followed or
    handed to an account by path."""
    from scripts import team_launcher as launcher

    text = _lexical(target)
    if not text:
        return "", f"refusing git target {target}: root names one only by a normalised absolute path"
    root = launcher.current_user_name()
    owner = next((rule.owner_user for rule in owner_rules if _rule_admits(rule, text, root)), "")
    problem, controlled = _walk_git_target(text)
    if problem:
        return "", f"refusing git target {target}: {problem}"
    if owner and owner != root:
        return owner, ""
    if controlled:
        return root, ""
    why = "it is not root's alone" if owner else "no owner rule names it, and it is not root's alone"
    return "", f"refusing git target {target}: {why}, and root runs git only in a tree nobody else controls"


def _git_owner_for_target(target: Path, owner_rules: Sequence[GitOwnerRule]) -> tuple[str, str]:
    if os.geteuid() == 0:
        return _root_git_owner(target, owner_rules)
    # A configured target must not be redirected after validation.  In
    # particular, do not follow a role-owned worktree symlink into another
    # tenant and then choose that destination's owner (SYRD-66).
    if target.is_symlink():
        return "", f"refusing symlink git target {target}"
    for rule in owner_rules:
        if rule.owner_user and _path_is_under(target, rule.root):
            return rule.owner_user, ""
    if target.exists():
        return _path_owner_user(target)
    return "", f"{target} does not exist and no owner rule matched"


def _git_owner_failure(args: Sequence[str], detail: str) -> subprocess.CompletedProcess[Any]:
    return subprocess.CompletedProcess(list(args), 125, stderr=f"owner-correct git skipped: {detail}")


def run_owner_correct_git(
    args: list[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    owner_rules: Sequence[GitOwnerRule] = (),
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    from scripts import team_launcher as launcher

    target = _git_target_path_from_args(args)
    if target is None:
        return _git_owner_failure(args, "git command does not declare a target path")
    owner_user, error = _git_owner_for_target(target, owner_rules)
    if not owner_user:
        return _git_owner_failure(args, error or f"cannot determine owner for {target}")
    if owner_user == launcher.current_user_name():
        return runner(args, **kwargs)
    return runner(["sudo", "-u", owner_user, *args], **kwargs)


#: Git's exit status for a fetch that reached the remote and found the branch, and could not write a ref.
FETCH_REFS_NOT_UPDATED = 1
#: How long a fetch is tried again while another git process updates the refs it writes, and the pause between tries.
FETCH_CONTENTION_SECONDS = 10.0
FETCH_CONTENTION_PAUSE = 0.25
#: Git's own words (in the C locale) for a ref another process moved, made, deleted or holds locked while the fetch
#: ran. Nothing else a fetch refuses for matches: not the remote, not a missing branch, not a ref whose name is in
#: the way of this one (`'refs/remotes/origin/main/x' exists; cannot create`).
FETCH_CONTENTION = re.compile(
    r"^(?:error|fatal): (?:cannot (?:lock|update) ref '.*': "
    r"(?:is at [0-9a-f]+ but expected [0-9a-f]+|reference already exists|reference is missing but expected [0-9a-f]+)"
    r"|(?:cannot lock ref '.*': )?Unable to create '.*\.lock': File exists).*$", re.MULTILINE)

#: Git's words, beside the same exit status, for a ref that cannot be written because another's name is in the way.
FETCH_REF_IN_THE_WAY = re.compile(r"^error: (?:some local refs could not be updated|cannot lock ref '.*': '.*' exists; "
                                  r"cannot create '.*')", re.MULTILINE)


def run_owner_correct_fetch(
    args: list[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    owner_rules: Sequence[GitOwnerRule] = (),
) -> subprocess.CompletedProcess[Any]:
    """A `git fetch` through the chokepoint, tried again while another git process updates the refs it writes.

    Every start runs two fetches of the project's repository about a second apart: its own, and the one the listener
    it has just started makes first (`commit_refresh.serve`). A role may run one in its worktree too. Git lets one
    of them move `refs/remotes/origin/main` and fails the other, and that failed the whole start (SYRD-1168). No
    lock is shared with them: a start may run as root, which takes no lock in the tenant's repository, and a role's
    own `git fetch` would not take it either.

    The first fetch runs, and is returned, exactly as the chokepoint runs any command, unless git exits with
    FETCH_REFS_NOT_UPDATED: a remote that cannot be read or a missing branch is another status. Only then is it run
    again with git's words captured, to tell this from a ref that can never be written. A retry that fails for
    another reason says so on the terminal and is the answer: the first fetch's words were about the race. After
    FETCH_CONTENTION_SECONDS the answer's stderr is git's own error lines, whole, which name the ref and any lock file.
    """
    from scripts import team_launcher as launcher

    first = launcher.run_owner_correct_git(args, runner=runner, owner_rules=owner_rules)
    if first.returncode != FETCH_REFS_NOT_UPDATED:
        return first
    said = ""

    def heard(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        # The C locale, so git's words are the ones above. `sudo` keeps LC_* for the owner's git.
        nonlocal said
        proc = runner(argv, env={**os.environ, "LC_ALL": "C"}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                      text=True, errors="replace", **kwargs)
        said = str(getattr(proc, "stderr", "") or "")
        return proc

    deadline, waiting = time.monotonic() + FETCH_CONTENTION_SECONDS, False
    while True:
        said = ""
        again = launcher.run_owner_correct_git(args, runner=heard, owner_rules=owner_rules)
        if again.returncode == 0:
            print("switchyard: another git process was updating the same ref; the fetch worked when tried again",
                  file=sys.stderr, flush=True)
            return again
        contended = [found.group(0) for found in FETCH_CONTENTION.finditer(said)]
        if not contended:
            if not waiting and FETCH_REF_IN_THE_WAY.search(said):
                return first  # nobody else's doing, and the first fetch has said it on the terminal
            # Another failure than the one on the terminal: said there and refused like any fetch that fails so.
            print(said, end="" if said.endswith("\n") else "\n", file=sys.stderr, flush=True)
            again.stderr = None
            return again
        if time.monotonic() + FETCH_CONTENTION_PAUSE >= deadline:
            lock = " If no git process is running there, remove that .lock file." if ".lock'" in " ".join(contended) else ""
            again.stderr = "\n".join([*contended, f"Tried again for {FETCH_CONTENTION_SECONDS:g} seconds.{lock}"])
            return again
        if not waiting:
            waiting = True
            print("switchyard: another git process is updating the same ref; trying the fetch again for up to "
                  f"{FETCH_CONTENTION_SECONDS:g} seconds", file=sys.stderr, flush=True)
        time.sleep(FETCH_CONTENTION_PAUSE)


def _git_status_porcelain(repo: Path, *, runner: Callable[..., subprocess.CompletedProcess[Any]]) -> str:
    from scripts import team_launcher as launcher

    try:
        result = launcher.run_owner_correct_git(
            ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
            runner=runner,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        raise SystemExit(f"team-launcher: cannot inspect deploy checkout {repo}: {exc}") from exc
    if result.returncode != 0:
        stderr = str(getattr(result, "stderr", "") or "").strip()
        detail = f": {stderr}" if stderr else ""
        raise SystemExit(f"team-launcher: cannot inspect deploy checkout {repo}{detail}")
    return str(getattr(result, "stdout", "") or "").rstrip("\n")


def _run_owner_git(
    owner_user: str,
    project_dir: Path,
    *git_args: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> subprocess.CompletedProcess[Any]:
    from scripts import team_launcher as launcher

    return launcher.run_owner_correct_git(
        ["git", "-C", str(project_dir), *git_args],
        runner=runner,
        owner_rules=[GitOwnerRule(project_dir, owner_user)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _ensure_project_git_repository(
    *,
    owner_user: str,
    project_dir: Path,
    branch: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> bool:
    from scripts import team_launcher as launcher

    if not (project_dir / ".git").exists():
        init = _run_owner_git(owner_user, project_dir, "init", "-b", branch, runner=runner)
        if init.returncode != 0:
            raise SystemExit(
                f"switchyard: failed to initialize git repository in {project_dir}: "
                f"{launcher._proc_failure_reason(init, f'exit {init.returncode}')}"
            )
        remote = _run_owner_git(owner_user, project_dir, "remote", "get-url", "origin", runner=runner)
        if remote.returncode != 0:
            add_remote = _run_owner_git(owner_user, project_dir, "remote", "add", "origin", str(project_dir), runner=runner)
            if add_remote.returncode != 0:
                raise SystemExit(
                    f"switchyard: failed to add local origin remote for {project_dir}: "
                    f"{launcher._proc_failure_reason(add_remote, f'exit {add_remote.returncode}')}"
                )
        created_repository = True
    else:
        check = _run_owner_git(
            owner_user,
            project_dir,
            "rev-parse",
            "--is-inside-work-tree",
            runner=runner,
        )
        if check.returncode != 0:
            raise SystemExit(
                f"switchyard: project path {project_dir} has unusable git metadata: "
                f"{launcher._proc_failure_reason(check, f'exit {check.returncode}')}"
            )
        created_repository = False

    head = _run_owner_git(owner_user, project_dir, "rev-parse", "--verify", "HEAD", runner=runner)
    if head.returncode == 0:
        return created_repository
    if not created_repository:
        raise SystemExit(
            f"switchyard: project path {project_dir} is already a git repository but has no initial commit; "
            "create one yourself, or remove its .git directory and let switchyard initialize it"
        )

    add = _run_owner_git(owner_user, project_dir, "add", ".", runner=runner)
    if add.returncode != 0:
        raise SystemExit(
            f"switchyard: failed to stage initial project files in {project_dir}: "
            f"{launcher._proc_failure_reason(add, f'exit {add.returncode}')}"
        )
    commit = _run_owner_git(
        owner_user,
        project_dir,
        "-c",
        "user.name=Switchyard",
        "-c",
        "user.email=switchyard@localhost",
        "commit",
        "--allow-empty",
        "-m",
        "Initial Switchyard project",
        runner=runner,
    )
    if commit.returncode != 0:
        raise SystemExit(
            f"switchyard: failed to create initial git commit in {project_dir}: "
            f"{launcher._proc_failure_reason(commit, f'exit {commit.returncode}')}"
        )
    return True


def _require_existing_project_git_repository(
    *,
    owner_user: str,
    project_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> None:
    check = _run_owner_git(
        owner_user,
        project_dir,
        "rev-parse",
        "--is-inside-work-tree",
        runner=runner,
    )
    if check.returncode != 0:
        raise SystemExit(
            f"switchyard: --no-git-init was set, but project path {project_dir} is not a git repository; "
            "initialize it yourself before running switchyard new"
        )
    head = _run_owner_git(owner_user, project_dir, "rev-parse", "--verify", "HEAD", runner=runner)
    if head.returncode != 0:
        raise SystemExit(
            f"switchyard: --no-git-init was set, but project path {project_dir} has no initial commit; "
            "create one yourself before running switchyard new"
        )


def _commit_project_git_changes(
    *,
    owner_user: str,
    project_dir: Path,
    message: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> None:
    from scripts import team_launcher as launcher

    status = _run_owner_git(owner_user, project_dir, "status", "--porcelain", runner=runner)
    if status.returncode != 0:
        raise SystemExit(
            f"switchyard: failed to inspect git status in {project_dir}: "
            f"{launcher._proc_failure_reason(status, f'exit {status.returncode}')}"
        )
    if not str(getattr(status, "stdout", "") or "").strip():
        return
    add = _run_owner_git(owner_user, project_dir, "add", ".", runner=runner)
    if add.returncode != 0:
        raise SystemExit(
            f"switchyard: failed to stage project files in {project_dir}: "
            f"{launcher._proc_failure_reason(add, f'exit {add.returncode}')}"
        )
    commit = _run_owner_git(
        owner_user,
        project_dir,
        "-c",
        "user.name=Switchyard",
        "-c",
        "user.email=switchyard@localhost",
        "commit",
        "-m",
        message,
        runner=runner,
    )
    if commit.returncode != 0:
        raise SystemExit(
            f"switchyard: failed to commit project files in {project_dir}: "
            f"{launcher._proc_failure_reason(commit, f'exit {commit.returncode}')}"
        )


def _owner_project_git_runner(
    *,
    owner_user: str,
    project_dir: Path,
    owned_roots: Sequence[Path] = (),
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> Callable[..., subprocess.CompletedProcess[Any]]:
    from scripts import team_launcher as launcher

    as_root = os.geteuid() == 0
    if as_root:
        # Root matches the roots and each path as written (SYRD-630): `resolve()` would decide by where a link leads.
        lexical = [_lexical(path) for path in (project_dir, *owned_roots)]
        normalized_roots = [Path(text) for text in lexical if text]
    else:
        normalized_roots = [launcher._normalized_path(project_dir), *(launcher._normalized_path(path) for path in owned_roots)]
    owner_rules = [GitOwnerRule(root, owner_user) for root in normalized_roots]

    def is_owned_path(path: Path) -> bool:
        if as_root:
            text = _lexical(path)
            return bool(text) and any(_lexically_under(text, str(root)) for root in normalized_roots)
        return any(_path_is_under(path, root) for root in normalized_roots)

    def wrapped(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if len(args) >= 3 and args[:2] == ["mkdir", "-p"] and is_owned_path(Path(args[2])):
            return runner(["sudo", "-u", owner_user, *args], **kwargs)
        if as_root and len(args) >= 3 and args[:2] == ["mkdir", "-p"]:
            return subprocess.CompletedProcess(list(args), 125, stderr=f"refusing to make {args[2]} as root: it is in none of {owner_user}'s project roots")
        if len(args) >= 3 and args[:2] == ["test", "-x"] and is_owned_path(Path(args[2])):
            return runner(["sudo", "-u", owner_user, *args], **kwargs)
        if args[:1] == ["git"]:
            return launcher.run_owner_correct_git(args, runner=runner, owner_rules=owner_rules, **kwargs)
        return runner(args, **kwargs)

    return wrapped
