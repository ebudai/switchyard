#!/usr/bin/env python3
"""SYRD-1172: the listener's commit refresh is tried again when another git process took the ref it was writing.

The refresh and a start's fetch (SYRD-1168), or a role's own, write `refs/remotes/origin/main` of one repository. Git
lets one of them move it and fails the other with exit 1. A refresh failed so counted the fetch as failed, and the
submission waiting for it was refused as an unknown commit.

Every case is a real origin, a real cache and the real `git fetch` of `commit_cache.refresh_commit_repos`. The one
addition is a `git` first on the refresh's PATH that counts the fetches, does what a case says before one of them, and
can give a fetch a `reference-transaction` hook (the refresh itself runs none), in which another process moves the ref.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "tests"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from commit_refresh_test import App, Repos, answer_asks, git  # noqa: E402
from scripts import owner_git  # noqa: E402
from scripts.ticket_board import commit_cache, commit_refresh  # noqa: E402

CHECKS = 0
MAIN = "refs/remotes/origin/main"
EVERY = "+refs/heads/*:refs/remotes/origin/*"


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Git:
    """The `git` the refresh finds: it counts and records the fetches, runs `before[N]` ahead of the Nth, and gives
    every fetch the hooks in `self.hooks`."""

    def __init__(self, tmp: Path):
        self.bin, self.hooks, self.log, self.plan = tmp / "bin", tmp / "hooks", tmp / "fetches", tmp / "plan"
        for directory in (self.bin, self.hooks, self.plan):
            directory.mkdir()
        shim = self.bin / "git"
        shim.write_text(
            f"#!{sys.executable} -B\n"
            "import os, subprocess, sys\n"
            "argv = sys.argv[1:]\n"
            "if 'fetch' in argv:\n"
            f"    with open({str(self.log)!r}, 'a') as log:\n"
            "        where = [a.partition('=')[2] for a in argv if a.startswith('--git-dir=')]\n"
            "        log.write(os.environ.get('LC_ALL', '-') + ' ' + where[0] + '\\n')\n"
            f"    step = os.path.join({str(self.plan)!r}, str(len(open({str(self.log)!r}).readlines())))\n"
            "    if os.path.exists(step):\n"
            "        subprocess.run(['/bin/sh', step], check=True)\n"
            f"    argv = [{'core.hooksPath=' + str(self.hooks)!r} if a == 'core.hooksPath=/dev/null' else a "
            "for a in argv]\n"
            "os.execv('/usr/bin/git', ['git', *argv])\n", encoding="utf-8")
        shim.chmod(0o755)

    def before(self, fetch: int, shell: str) -> None:
        (self.plan / str(fetch)).write_text(shell + "\n", encoding="utf-8")

    def fetches(self) -> list[str]:
        """The LC_ALL each fetch of the refresh ran with, one entry per fetch."""
        return [line.split()[0] for line in self.lines()]

    def fetched_in(self) -> list[str]:
        """The repository each fetch of the refresh ran in."""
        return [line.split(maxsplit=1)[1] for line in self.lines()]

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@contextlib.contextmanager
def setup():
    """A cache that has fetched origin's main, a commit origin has and it has not, and the counting git."""
    with tempfile.TemporaryDirectory(prefix="syrd1172.") as raw:
        tmp = Path(raw)
        repos = Repos(tmp)
        git("--git-dir", str(repos.cache), "update-ref", MAIN, git("--git-dir", str(repos.cache), "rev-parse", "main"))
        counting = Git(tmp)
        plain = commit_cache._git_env
        with mock.patch.object(commit_cache, "_git_env",
                               lambda: {**plain(), "PATH": f"{counting.bin}:/usr/bin:/bin"}):
            yield tmp, repos, counting


def at(cache: Path, ref: str) -> str:
    return git("--git-dir", str(cache), "rev-parse", ref)


def lock_of(cache: Path) -> Path:
    path = cache / f"{MAIN}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def another_fetch_moves_the_ref(tmp: Path, repos: Repos, counting: Git) -> Path:
    """Another process's own fetch of the cache, run inside the transaction that is about to move main, once."""
    ran = tmp / "other-fetch"
    hook = counting.hooks / "reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        f'[ "$1" = preparing ] && grep -q {MAIN} && mkdir {shlex.quote(str(ran))} 2>/dev/null || exit 0\n'
        "env -i PATH=/usr/bin:/bin GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 /usr/bin/git "
        f"--git-dir={shlex.quote(str(repos.cache))} fetch -q origin {shlex.quote(EVERY)} "
        f"> {shlex.quote(str(ran))}/said 2>&1\n"
        f"echo $? > {shlex.quote(str(ran))}/status\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    return ran


def test_a_submission_survives_another_fetch_moving_the_same_ref() -> None:
    from scripts.ticket_board.app import TicketBoardApp

    with setup() as (tmp, repos, counting):
        app = TicketBoardApp(frame_dir=tmp / "f", asset_dir=tmp / "a", commit_git_dir=str(repos.cache),
                             database_url="")
        old = at(repos.cache, MAIN)
        check(not repos.knows(repos.b) and old != repos.b, "the cache does not know the pushed commit yet")
        ran = another_fetch_moves_the_ref(tmp, repos, counting)
        asked = answer_asks(app)
        try:
            found, refused = app._validate_commit_hash(repos.b), ""
        except ValueError as exc:
            found, refused = "", str(exc)
        status = (ran / "status").read_text().strip() if (ran / "status").exists() else "never ran"
        check(status == "0", f"another process's fetch moved the ref while the refresh fetched: {status}")
        check(found == repos.b, f"the submission's commit is found: {refused}")
        check(commit_refresh.served((repos.cache,))[0] == {asked[0]: True},
              f"and the listener answered that its refresh succeeded: {commit_refresh.served((repos.cache,))[0]}")
        check(counting.fetches() == ["C", "C"] and at(repos.cache, MAIN) == repos.b,
              f"after one more fetch, each in the C locale: {counting.fetches()}")


def test_a_lock_another_process_lets_go_is_waited_for() -> None:
    # A long bound here, so that a loaded host still reaches the third fetch.
    with setup() as (_tmp, repos, counting), mock.patch.object(commit_cache, "REFRESH_CONTENTION_SECONDS", 30.0):
        lock_of(repos.cache).touch()
        counting.before(3, f"rm {shlex.quote(str(lock_of(repos.cache)))}")
        real, slept = time.sleep, []
        with mock.patch.object(commit_cache.time, "sleep", lambda seconds: slept.append(seconds) or real(seconds)):
            ok = commit_cache.refresh_commit_repos((repos.cache,))
        check(ok and at(repos.cache, MAIN) == repos.b and len(counting.fetches()) == 3,
              f"the refresh succeeds on the first fetch after the lock is gone: {ok} {counting.fetches()}")
        # `subprocess` sleeps too, in shorter steps.
        check(slept.count(commit_cache.REFRESH_CONTENTION_PAUSE) == 2, f"with a pause before each try: {slept}")


def test_a_lock_that_never_goes_is_a_failed_refresh_within_the_bound() -> None:
    check(commit_cache.REFRESH_CONTENTION_SECONDS == 1.0 and commit_cache.REFRESH_CONTENTION_PAUSE == 0.1,
          "a second, in steps of a tenth")
    check(max(commit_refresh.GATHER_SECONDS, commit_refresh.FETCH_INTERVAL_SECONDS)
          + commit_cache.REFRESH_CONTENTION_SECONDS < commit_refresh.MIN_WAIT_SECONDS,
          "an ask that waited its turn still has the retries inside the service's shortest wait")
    with setup() as (_tmp, repos, counting):
        lock_of(repos.cache).touch()
        app = App((repos.cache,))
        asked = answer_asks(app)
        started = time.monotonic()
        answer = commit_refresh.ask(app, repos.b)
        took = time.monotonic() - started
        check(answer is False and commit_refresh.served((repos.cache,))[0] == {asked[0]: False},
              f"the listener answers that the refresh failed: {answer}")
        check(commit_cache.REFRESH_CONTENTION_SECONDS - 2 * commit_cache.REFRESH_CONTENTION_PAUSE <= took
              < commit_refresh.wait_bound(None), f"after the bounded tries, inside the service's wait: {took:.2f} s")
        check(2 <= len(counting.fetches()) <= 11, f"tried again, a bounded number of times: {len(counting.fetches())}")
        check(at(repos.cache, MAIN) != repos.b, "and main has not moved")


def test_the_bound_is_one_for_the_whole_refresh() -> None:
    with setup() as (tmp, repos, counting):
        second = tmp / "second.git"
        git("clone", "-q", "--bare", str(repos.origin), str(second))
        git("--git-dir", str(second), "update-ref", MAIN, at(repos.cache, MAIN))
        lock_of(repos.cache).touch()
        lock_of(second).touch()
        ok = commit_cache.refresh_commit_repos((repos.cache, second))
        ran = counting.fetched_in()
        check(not ok and ran.count(str(repos.cache)) >= 2 and ran.count(str(second)) == 1,
              f"the first used the whole bound, so the second is fetched once: {ran}")


def test_a_remote_that_cannot_be_reached_is_one_fetch() -> None:
    with setup() as (tmp, repos, counting):
        git("--git-dir", str(repos.cache), "config", "remote.origin.url", str(tmp / "nowhere.git"))
        ok = commit_cache.refresh_commit_repos((repos.cache,))
        check(not ok and len(counting.fetches()) == 1, f"refused at once: {ok} {counting.fetches()}")


def test_a_ref_that_can_never_be_written_is_one_fetch() -> None:
    with setup() as (_tmp, repos, counting):
        # git's other exit 1: a ref under the one to be written is in its way, whoever else is running.
        git("--git-dir", str(repos.cache), "update-ref", "-d", MAIN)
        git("--git-dir", str(repos.cache), "update-ref", f"{MAIN}/x", git("--git-dir", str(repos.cache),
                                                                          "rev-parse", "main"))
        ok = commit_cache.refresh_commit_repos((repos.cache,))
        check(not ok and len(counting.fetches()) == 1, f"refused at once: {ok} {counting.fetches()}")


def test_another_failure_on_a_retry_ends_the_tries() -> None:
    with setup() as (tmp, repos, counting):
        lock_of(repos.cache).touch()
        counting.before(2, f"rm {shlex.quote(str(lock_of(repos.cache)))} && "
                           f"mv {shlex.quote(str(repos.origin))} {shlex.quote(str(tmp / 'gone.git'))}")
        ok = commit_cache.refresh_commit_repos((repos.cache,))
        check(not ok and len(counting.fetches()) == 2,
              f"the retry that cannot reach the remote is the last: {ok} {counting.fetches()}")


def test_one_recognition_of_gits_words_for_both_layouts() -> None:
    from scripts.ticket_board import fetch_contention

    check(owner_git.FETCH_CONTENTION is commit_cache.FETCH_CONTENTION is fetch_contention.FETCH_CONTENTION
          and owner_git.FETCH_REFS_NOT_UPDATED == commit_cache.FETCH_REFS_NOT_UPDATED == 1,
          "a start's fetch and the refresh recognise the race by one definition")
    # The live listener's path holds scripts/ and nothing of the repository root (SYRD-853).
    probe = (f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
             "from ticket_board import notify_listener, commit_cache, fetch_contention; "
             "print(commit_cache.FETCH_CONTENTION is fetch_contention.FETCH_CONTENTION, "
             "any(n == 'scripts' or n.startswith('scripts.') for n in sys.modules))")
    with tempfile.TemporaryDirectory(prefix="syrd1172-cwd.") as cwd:
        ran = subprocess.run([sys.executable, "-I", "-B", "-c", probe], cwd=cwd, capture_output=True, text=True,
                             env={"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")}, check=False)
    check(ran.stdout.strip() == "True False",
          f"and the listener imports it from scripts/ alone: {ran.stdout}{ran.stderr[-800:]}")


def main() -> int:
    for name, test in list(globals().items()):
        if name.startswith("test_") and callable(test):
            test()
    print(f"commit_refresh_contention_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
