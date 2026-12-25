#!/usr/bin/env python3
"""SYRD-1168: a start whose fetch meets another git process on the same ref tries again, and says why if it gives up.

A start puts the listener up and then fetches the project's repository. The listener's refresh worker fetches the
same repository first thing (`commit_refresh.serve`), so every start runs the two about a second apart. When both
moved `refs/remotes/origin/main` at once, git failed one of them and no role started.

- **The race itself.** The listener's own refresh (`commit_cache.refresh_commit_repos`) moves the ref while the
  start's fetch is between reading and writing it: the start succeeds, on the new commit.
- **A lock held for a moment** by another process: the start waits and succeeds.
- **A lock that never goes away:** refused within the bound, with git's error line whole and the lock file named.
- **Anything else a fetch refuses for** -- a wrong remote, a missing branch, a ref in the way -- fails at once, in
  the words it always had, and the first fetch of every start runs as it always did.
- **Every start path:** the control repository, a shared checkout, a role reload and the launcher's own checkout.
- **A move between host and VM** that reports a failed start shows the reason in whole lines.

Real git repositories in a temporary directory, through the real owner-correct git chokepoint.
"""

from __future__ import annotations

import live_boundary  # noqa: E402

live_boundary.isolate()

import contextlib
import importlib.machinery
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "tests"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from team_launcher_test_helpers import FakeRunner, RecordingProcessLauncher, _make_origin_backed_repo, _run_git  # noqa: E402
from scripts import launcher_checkout, owner_git, project_worktrees, team_launcher  # noqa: E402

CHECKS = 0
MAIN = "refs/remotes/origin/main"


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Runner(FakeRunner):
    """Git and mkdir for real, with exactly the arguments the launcher gives, as its default runner; the rest faked."""

    def __call__(self, args, **kwargs):
        if args[:1] not in (["git"], ["mkdir"]):
            return super().__call__(args, **kwargs)
        self.calls.append(args)
        check(self.fetches() <= 20, "a fetch is not tried for ever")
        return subprocess.run(args, **kwargs)

    def fetches(self) -> int:
        return sum(1 for args in self.calls if args[:1] == ["git"] and "fetch" in args)


class Project:
    """A project whose control repository is ready, with a commit in its checkout that the store has not fetched."""

    def __init__(self, tmp: Path, *, control: bool = True) -> None:
        self.tmp = tmp
        self.origin, self.checkout = _make_origin_backed_repo(tmp)
        store = tmp / ".local" / "state" / "switchyard" / "projects" / "p1168" / "control.git"
        layout = tmp / "layout.json"
        layout.write_text(json.dumps({"Orientation": "Horizontal", "Widgets": [
            {"Command": "", "SessionRestoreId": 0, "WorkingDirectory": ""}]}), encoding="utf-8")
        self.path = tmp / "p1168.json"
        self.path.write_text(json.dumps({
            "desktop_access": {"mode": "headless"}, "project": "p1168", "layout": str(layout),
            "repository": str(self.checkout), "worktree_base": str(tmp / "worktrees"),
            **({"control_repository": str(store)} if control else {}),
            "roles": [{"role": "ops", "slot": 0, "target": "p1168-ops:0.0", "cli": ["codex"],
                       **({} if control else {"workdir": str(self.checkout)})}],
        }), encoding="utf-8")
        self.config = team_launcher.load_project_config("p1168", self.path)
        self.repo = store if control else self.checkout
        if control:
            first = team_launcher.ensure_control_repository(self.config, runner=Runner())
            check(first.ok, f"the store is made: {first.failed_roles}")
        self.git_dir = store if control else self.checkout / ".git"
        self.old = self.at(MAIN)
        self.new = self.commit()

    def commit(self) -> str:
        """One more commit on main, in what this repository fetches from."""
        source = self.checkout if self.repo != self.checkout else self.tmp / "other"
        if source != self.checkout and not source.exists():
            _run_git(["git", "clone", "-q", str(self.origin), str(source)])
            _run_git(["git", "config", "user.email", "t@example.invalid"], cwd=source)
            _run_git(["git", "config", "user.name", "t"], cwd=source)
        _run_git(["git", "commit", "-q", "--allow-empty", "-m", "newer"], cwd=source)
        if source != self.checkout:
            _run_git(["git", "push", "-q", "origin", "HEAD:main"], cwd=source)
        return _run_git(["git", "rev-parse", "HEAD"], cwd=source).stdout.strip()

    def at(self, ref: str) -> str:
        return _run_git(["git", "-C", str(self.repo), "rev-parse", ref]).stdout.strip()

    @property
    def lock(self) -> Path:
        return self.git_dir / f"{MAIN}.lock"

    def start(self, runner: Runner) -> int:
        return team_launcher.launch_project(
            self.config, config_path=self.path, mode="start", script_path=ROOT / "scripts" / "team-launcher",
            runner=runner, layout_output=self.tmp / "launch.json", pane_state_dir=self.tmp / "pane-state",
            layout_environ={"XDG_CURRENT_DESKTOP": "KDE"}, konsole_process_launcher=RecordingProcessLauncher())


@contextlib.contextmanager
def project(**kwargs):
    with tempfile.TemporaryDirectory(prefix="syrd1168.") as raw:
        with mock.patch.object(team_launcher, "_control_repository_owner_home", lambda _config: Path(raw)):
            yield Project(Path(raw), **kwargs)


def heard(step):
    """What `step` returned, and everything it and the programs it ran wrote to standard error, in order."""
    sys.stderr.flush()
    kept = os.dup(2)
    with tempfile.TemporaryFile() as out:
        os.dup2(out.fileno(), 2)
        try:
            with contextlib.redirect_stderr(open(2, "w", closefd=False, encoding="utf-8")) as err:
                try:
                    result = step()
                finally:
                    err.flush()
        finally:
            os.dup2(kept, 2)
            os.close(kept)
        out.seek(0)
        return result, out.read().decode("utf-8", "replace")


def move_ref_during_the_next_fetch(p: Project, then: str = ":") -> Path:
    """The listener's own refresh, in a process of its own, inside the next transaction that will move main; and the
    shell command `then` after it."""
    ran = p.tmp / "listener-refreshed"
    refresh = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); from pathlib import Path; "
               "from scripts.ticket_board import commit_cache; "
               f"print(commit_cache.refresh_commit_repos((Path({str(p.repo)!r}),)))")
    hook = p.git_dir / "hooks" / "reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n"
                    f'[ "$1" = preparing ] && grep -q {MAIN} && mkdir {shlex.quote(str(ran))} 2>/dev/null || exit 0\n'
                    f"env -i PATH=/usr/bin:/bin {shlex.quote(sys.executable)} -B -c {shlex.quote(refresh)} "
                    f"> {shlex.quote(str(ran))}/said 2>&1\n{then}\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    return ran


def test_a_start_survives_the_listeners_refresh_moving_the_same_ref() -> None:
    with project() as p:
        ran = move_ref_during_the_next_fetch(p)
        runner = Runner()
        code, err = heard(lambda: p.start(runner))
        said = (ran / "said").read_text() if ran.exists() else "the refresh never ran"
        check(said.strip() == "True", f"the listener's refresh moved the ref while the start fetched: {said}")
        check(code == 0, f"the start succeeds: {code} {err}")
        check(p.at(MAIN) == p.new != p.old and runner.fetches() == 2,
              f"on the new commit, after one more fetch: {p.at(MAIN)} {runner.fetches()}")
        check(_run_git(["git", "-C", p.config.roles[0].workdir, "rev-parse", "HEAD"]).stdout.strip() == p.new,
              "and the role's worktree is at it")
        check(err.count("the fetch worked when tried again") == 1 and "failed to prepare" not in err,
              f"and after git's own complaint it says the fetch then worked: {err}")


def test_a_start_waits_for_a_lock_another_process_lets_go() -> None:
    with project() as p:
        holder = subprocess.Popen(
            [sys.executable, "-c", "import os, sys, time\npath = sys.argv[1]\n"
             "os.close(os.open(path, os.O_CREAT | os.O_EXCL))\nprint('held', flush=True)\nsys.stdin.readline()\n"
             "time.sleep(1.0)\nos.unlink(path)", str(p.lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            check(holder.stdout.readline().strip() == "held", "another process holds the ref's lock")
            holder.stdin.write("\n")
            holder.stdin.flush()
            runner = Runner()
            code, err = heard(lambda: p.start(runner))
        finally:
            holder.kill()
            holder.communicate()
        check(code == 0 and p.at(MAIN) == p.new and runner.fetches() > 2,
              f"the start waits it out: {code} {p.at(MAIN)} {runner.fetches()} {err}")
        check(err.count("another git process is updating the same ref; trying the fetch again for up to 10 seconds") == 1,
              f"and says once that it is waiting: {err}")


def test_a_lock_that_never_goes_away_is_refused_within_the_bound() -> None:
    check(owner_git.FETCH_CONTENTION_SECONDS == 10.0, "the bound is ten seconds")
    with project() as p, mock.patch.object(owner_git, "FETCH_CONTENTION_SECONDS", 1.0):
        p.lock.touch()
        runner, began = Runner(), time.monotonic()
        code, err = heard(lambda: p.start(runner))
        took = time.monotonic() - began
        check(code == 1 and 3 <= runner.fetches() <= 6 and took >= 0.7,
              f"refused after trying for the bound, not once and not for ever: {code} {runner.fetches()} {took}")
        refusal = [line for line in err.splitlines() if "failed to prepare control repository for p1168" in line]
        named = f"error: cannot lock ref '{MAIN}': Unable to create '"
        check(len(refusal) == 1 and named in refusal[0] and f"{MAIN}.lock': File exists." in refusal[0]
              and "Tried again for 1 seconds." in refusal[0] and "remove that .lock file" in refusal[0],
              f"git's error line whole, the lock file named, and what to do: {err}")
        check(p.lock.exists() and p.at(MAIN) == p.old, "the lock is never removed and the ref never moved for it")


def test_the_bound_is_kept_by_the_clock_when_the_ref_keeps_moving() -> None:
    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    tried = []

    def runner(args, **kwargs):
        tried.append(now[0])
        check(len(tried) <= 20, "a fetch is not tried for ever")
        now[0] += 2.0  # a fetch over a slow network
        return subprocess.CompletedProcess(args, 1, "", f"error: cannot lock ref '{MAIN}': is at {'a' * 40} but "
                                                          f"expected {'b' * 40}\nFrom /srv/x\n")
    with tempfile.TemporaryDirectory(prefix="syrd1168.") as raw, mock.patch.object(owner_git, "time", clock):
        done, _err = heard(lambda: team_launcher.run_owner_correct_fetch(
            ["git", "-C", raw, "fetch", "origin", "main"], runner=runner))
    check(tried[-1] - (tried[0] + 2.0) <= 10.0 and len(tried) == 6,
          f"no fetch starts more than ten seconds after the first failure: {tried}")
    check(done.returncode == 1 and done.stderr.splitlines() == [
        f"error: cannot lock ref '{MAIN}': is at {'a' * 40} but expected {'b' * 40}", "Tried again for 10 seconds."],
        f"git's line whole, and no lock file to remove: {done.stderr!r}")


def test_other_failures_are_refused_at_once_in_the_words_they_had() -> None:
    def wrong_remote(p: Project) -> str:
        p.checkout.rename(p.tmp / "moved")
        return "does not appear to be a git repository"

    def missing_branch(p: Project) -> str:
        _run_git(["git", "-C", str(p.checkout), "branch", "-m", "main", "trunk"])
        return "couldn't find remote ref main"

    def in_the_way(p: Project) -> str:
        _run_git(["git", "-C", str(p.repo), "update-ref", "-d", MAIN])
        _run_git(["git", "-C", str(p.repo), "update-ref", f"{MAIN}/below", p.old])
        return "some local refs could not be updated"

    # Git answers a ref it could not write with 1, whatever the cause, so that one is asked once more to tell.
    for broken, code, fetches in ((wrong_remote, 128, 1), (missing_branch, 128, 1), (in_the_way, 1, 2)):
        with project() as p:
            words = broken(p)
            runner = Runner()
            result, err = heard(lambda: team_launcher.ensure_control_repository(p.config, runner=runner))
            check(result.failed_roles == {"ops": f"fetch failed with exit {code}"} and runner.fetches() == fetches,
                  f"{broken.__name__}: no waiting, and the same refusal: {result.failed_roles} {runner.fetches()}")
            check(err.count(words) == 1 and "switchyard:" not in err, f"{broken.__name__}: git's own message: {err}")


def test_a_fetch_that_meets_nobody_runs_as_it_always_did() -> None:
    asked = []

    class Asked(Runner):
        def __call__(self, args, **kwargs):
            if "fetch" in args:
                asked.append(kwargs)
            return super().__call__(args, **kwargs)
    with project() as p:
        result, err = heard(lambda: team_launcher.ensure_control_repository(p.config, runner=Asked()))
        check(result.ok and asked == [{}] and p.at(MAIN) == p.new, f"one fetch, asked for nothing more: {asked}")
        check(err.startswith("From ") and "main       -> origin/main" in err and "switchyard:" not in err,
              f"its report straight from git: {err!r}")


def test_a_retry_that_fails_for_another_reason_says_that_reason() -> None:
    """The first fetch loses the race; by the first retry the remote is gone, or its branch is."""
    for gone, words, code in ((lambda p: f"mv {shlex.quote(str(p.checkout))} {shlex.quote(str(p.tmp / 'moved'))}",
                               "does not appear to be a git repository", 128),
                              (lambda p: f"env -i PATH=/usr/bin:/bin git -C {shlex.quote(str(p.checkout))} "
                                         "symbolic-ref HEAD refs/heads/other; "
                                         f"env -i PATH=/usr/bin:/bin git -C {shlex.quote(str(p.checkout))} "
                                         "update-ref -d refs/heads/main", "couldn't find remote ref main", 128)):
        with project() as p:
            ran = move_ref_during_the_next_fetch(p, then=gone(p))
            runner = Runner()
            start, err = heard(lambda: p.start(runner))
            check(ran.exists() and start == 1 and runner.fetches() == 2 and "but expected" in err,
                  f"the race is lost, and the one retry fails: {start} {runner.fetches()} {err}")
            refused = f"failed to prepare control repository for p1168: fetch failed with exit {code}"
            check(err.count(words) == 1 and refused in err and err.index(words) < err.index(refused),
                  f"git's words for the retry's own failure, then the refusal: {err}")


def test_the_retry_runs_as_the_account_the_first_fetch_ran_as() -> None:
    ran = []

    def runner(args, **kwargs):
        ran.append(list(args))
        return subprocess.CompletedProcess(args, 0 if len(ran) == 3 else 1, None,
                                           f"error: cannot lock ref '{MAIN}': reference already exists\n")
    with tempfile.TemporaryDirectory(prefix="syrd1168.") as raw:
        fetch = ["git", "-C", raw, "fetch", "origin", "main"]
        heard(lambda: team_launcher.run_owner_correct_fetch(
            fetch, runner=runner, owner_rules=[owner_git.GitOwnerRule(Path(raw), "p1168-agent")]))
    check(ran == [["sudo", "-u", "p1168-agent", *fetch]] * 3, f"the owner's git each time, the same command: {ran}")


def test_each_way_git_says_another_process_was_there() -> None:
    a, b = "a" * 40, "b" * 40
    for said, waits in ((f"error: cannot lock ref '{MAIN}': is at {a} but expected {b}", True),
                        (f"error: cannot lock ref '{MAIN}': reference already exists", True),
                        (f"error: cannot lock ref '{MAIN}': reference is missing but expected {b}", True),
                        (f"error: cannot update ref '{MAIN}': is at {a} but expected {b}", True),
                        (f"error: cannot lock ref '{MAIN}': Unable to create '/r/{MAIN}.lock': File exists.", True),
                        ("fatal: Unable to create '/r/packed-refs.lock': File exists.", True),
                        (f"error: cannot lock ref '{MAIN}': Unable to create '/r/{MAIN}.lock': Permission denied", False),
                        (f"error: cannot lock ref '{MAIN}': unable to resolve reference '{MAIN}': reference broken", False)):
        ran = []

        def runner(args, **kwargs):
            ran.append(args)
            return subprocess.CompletedProcess(args, 0 if len(ran) == 3 else 1, None, said + "\n")
        with tempfile.TemporaryDirectory(prefix="syrd1168.") as raw:
            done, err = heard(lambda: team_launcher.run_owner_correct_fetch(
                ["git", "-C", raw, "fetch", "origin", "main"], runner=runner))
        check((done.returncode, len(ran)) == ((0, 3) if waits else (1, 2)) and (waits or said in err),
              f"{'tried again' if waits else 'refused, and said'}: {said}: {done.returncode} {len(ran)} {err}")


def test_a_new_failure_while_waiting_ends_the_wait() -> None:
    answers = [(1, None), (1, f"error: cannot lock ref '{MAIN}': reference already exists\n"),
               (128, "fatal: Could not read from remote repository.\n")]

    def runner(args, **kwargs):
        check(answers, "nothing is tried after a failure that is not another git process")
        code, said = answers.pop(0)
        return subprocess.CompletedProcess(args, code, None, said)
    with tempfile.TemporaryDirectory(prefix="syrd1168.") as raw:
        done, err = heard(lambda: team_launcher.run_owner_correct_fetch(
            ["git", "-C", raw, "fetch", "origin", "main"], runner=runner))
    check(answers == [] and done.returncode == 128 and done.stderr is None
          and err.count("fatal: Could not read from remote repository.") == 1,
          f"the later failure is the answer, and is said: {done} {err}")


def test_every_other_start_path_waits_too() -> None:
    def shared(p: Project, runner: Runner) -> object:
        return project_worktrees.ensure_project_worktrees(p.config, refresh=False, runner=runner).ok

    def reload(p: Project, runner: Runner) -> object:
        return project_worktrees.fetch_project_worktree_ref(p.config, runner=runner) == 0

    def launcher_checkouts(p: Project, runner: Runner) -> object:
        return launcher_checkout.deploy_launcher_checkout(p.config, launcher_repo=p.checkout, runner=runner) == 0

    for path, control in ((shared, False), (reload, False), (reload, True), (launcher_checkouts, False)):
        with project(control=control) as p:
            ran = move_ref_during_the_next_fetch(p)
            runner = Runner()
            ok, err = heard(lambda: path(p, runner))
            check(ran.exists() and ok and p.at(MAIN) == p.new and runner.fetches() == 2,
                  f"{path.__name__}, control repository {control}: {ok} {runner.fetches()} {err}")


def test_gits_words_are_asked_for_in_one_language() -> None:
    """On a host in another language git's message would not be recognised, so the retry asks in the C locale."""
    asked = []

    def runner(args, **kwargs):
        asked.append(kwargs.get("env"))
        return subprocess.CompletedProcess(args, 0 if len(asked) == 2 else 1, None, "")
    with tempfile.TemporaryDirectory(prefix="syrd1168.") as raw, \
            mock.patch.dict("os.environ", {"LC_ALL": "de_DE.UTF-8", "SYRD1168": "kept"}):
        heard(lambda: team_launcher.run_owner_correct_fetch(["git", "-C", raw, "fetch", "origin", "main"], runner=runner))
    env = asked[-1] or {}
    check(len(asked) == 2 and asked[0] is None and env.get("LC_ALL") == "C" and env.get("SYRD1168") == "kept",
          "the C locale, and the rest of the environment as it was")


def test_a_move_shows_a_failed_starts_reason_in_whole_lines() -> None:
    path = ROOT / "scripts" / "switchyard-project-vm-migrate"
    loader = importlib.machinery.SourceFileLoader("syrd1168_migrate", str(path))
    migrate = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    sys.modules[loader.name] = migrate
    loader.exec_module(migrate)
    # What the start in the VM printed in the batch check of c177b5e4.
    lines = [f"error: cannot lock ref '{MAIN}': is at 9e579b1885d0264fda07afc9272623e5b0542099 but expected "
             "0b38ab95d9e2e04b6db06503bd55af6f8b657acd", "From /srv/vmt", " * branch            main       -> FETCH_HEAD",
             " ! 0b38ab9..9e579b1  main       -> origin/main  (unable to update local ref)",
             "team-launcher: failed to prepare control repository for vmt: fetch failed with exit 1"]
    side = SimpleNamespace(name="VM", run=lambda script, **_k: SimpleNamespace(
        returncode=1, stdout="\n".join(lines).encode(), stderr=b""))
    try:
        migrate.start(side, "vmt")
    except migrate.MigrationRefusal as why:
        check(migrate.described(why) == "vmt did not start on the VM: " + "\n".join(lines),
              f"all of it, no line cut: {migrate.described(why)}")
    else:
        check(False, "a start that failed is refused")
    long = migrate.described(migrate.MigrationRefusal("\n".join(f"line {n} " + "x" * 90 for n in range(60))))
    check(len(long) < 1700 and long.startswith("...\n") and long.endswith("x" * 90) and "line 59 " in long,
          f"a longer one keeps its last lines, whole: {len(long)} {long[:60]!r}")
    check(migrate.described(OSError("y" * 900)) == "y" * 300 and migrate.described(KeyboardInterrupt()) ==
          "KeyboardInterrupt" and migrate.described(ValueError("odd")) == "ValueError: odd", "any other failure as before")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"start_fetch_contention_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
