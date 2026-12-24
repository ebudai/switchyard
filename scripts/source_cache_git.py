"""git in a source cache an operator named, `--commit-git-dir` or `SWITCHYARD_BARE_REPO` (SYRD-1143)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Callable


def cache_git(
    cache: Path, args: list[str], *, runner: Callable[..., subprocess.CompletedProcess[Any]], **kwargs: Any
) -> subprocess.CompletedProcess[Any]:
    """git in a source cache somebody named, as an account the cache may choose programs for (SYRD-1143).

    git runs what a repository's own configuration names, and `--git-dir` skips git's check of who owns it. So root
    reads only a cache that root alone controls, and any other as the account that owns it, with `-C`, where git does
    make that check. Anybody else reads it in their own account.
    """
    from scripts import team_launcher as launcher

    named = ["git", f"--git-dir={cache}", *args]
    if os.geteuid() != 0:
        return runner(named, **kwargs)
    owner, problem = launcher._path_owner_user(cache)
    if owner == launcher.current_user_name():
        from scripts.onboarding_provenance import cache_problem

        problem = cache_problem(cache)
        if not problem:
            return runner(named, **kwargs)
        owner = ""
    if not owner:
        return subprocess.CompletedProcess(named, 125, stdout="", stderr=f"root does not read {cache}: {problem}")
    return runner(["sudo", "-n", "-u", owner, "git", "-C", str(cache), *args], **{"cwd": "/", **kwargs})
