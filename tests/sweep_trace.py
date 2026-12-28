"""What `tests/sweep.py` keeps and finds beyond one run (SYRD-1119): what each suite of a full sweep opened, for
`--affected` to pick by, and the commit that broke each suite `--since` finds broken.

Part of `tests/sweep.py`.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
import contextlib
import json
from pathlib import Path
import subprocess
import threading

from sweep_queue import write_atomically
from sweep_reads import ReadWatch


class Checkouts:
    """Clean checkouts of one commit, one for each run going at once, so that what each reads can be told apart."""

    def __init__(self, make: Callable[[], contextlib.AbstractContextManager]) -> None:
        self.make = make
        self.made: list[contextlib.AbstractContextManager] = []
        self.free: list[Path] = []
        self.lock = threading.Lock()

    @contextlib.contextmanager
    def one(self) -> Iterator[Path]:
        with self.lock:
            if self.free:
                tree = self.free.pop()
            else:
                made = self.make()
                tree = made.__enter__()
                self.made.append(made)
        try:
            yield tree
        finally:
            with self.lock:
                self.free.append(tree)

    def close(self) -> None:
        while self.made:
            self.made.pop().__exit__(None, None, None)
        self.free.clear()


def check_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Refuse options that do not go together, and turn `--since` into the sweep it stands for."""
    if args.since:
        if args.affected or args.against or args.suites:
            parser.error("--since sweeps everything against its commit: not with --affected, --against or suites")
        args.all, args.record, args.against = True, True, args.since
    if args.affected and (args.all or args.suites or not args.against):
        parser.error("--affected picks the suites: it takes --against COMMIT, and neither --all nor suites")
    if args.list and not args.affected:
        parser.error("--list goes with --affected")
    if args.wide and not args.affected:
        parser.error("--wide goes with --affected")
    if getattr(args, "by_function", False) and not args.affected:
        parser.error("--by-function goes with --affected")
    if args.all and args.suites:
        parser.error("--all cannot be combined with named suites")
    if not args.all and not args.suites and not args.affected:
        parser.error("name at least one suite, or pass --all or --affected")


def load_records(path: Path) -> dict[str, dict]:
    """What each suite was last seen to open: suite -> {commit, files, git}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(suite): entry for suite, entry in data.items() if isinstance(entry, dict) and entry.get("commit")}


class Recorder:
    """Runs suites of `commit`, each in a checkout of its own, and keeps what each passing one opened. A failing run
    is not kept: it may have stopped before it opened what it goes on to open when it passes."""

    def __init__(self, path: Path, commit: str, checkouts: Checkouts,
                 run: Callable[[object, Path, ReadWatch], object], passed: Callable[[object], bool]) -> None:
        self.path, self.commit, self.checkouts, self.run_suite, self.passed = path, commit, checkouts, run, passed
        self.seen: dict[str, dict] = {}

    def run(self, plan_: object) -> object:
        with self.checkouts.one() as tree:
            watch = ReadWatch(tree)
            try:
                result = self.run_suite(plan_, tree, watch)
                reads = watch.reads()
            finally:
                watch.close()
        if reads is not None and self.passed(result):
            self.seen[plan_.suite] = {"commit": self.commit, "files": reads["files"], "git": reads["git"]}
        return result

    def save(self) -> None:
        if self.seen:
            write_atomically(self.path, json.dumps({**load_records(self.path), **self.seen}, sort_keys=True))
            print(f"sweep: recorded what {len(self.seen)} suites opened, for --affected")


def commits_since(root: Path, base: str) -> list[str]:
    """The first-parent commits after `base` up to HEAD, oldest first; exits unless `base` is behind HEAD."""
    behind = subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", base, "HEAD"],
                            stdin=subprocess.DEVNULL, capture_output=True)
    if behind.returncode != 0:
        raise SystemExit(f"sweep: --since {base[:12]} is not behind HEAD")
    done = subprocess.run(["git", "-C", str(root), "rev-list", "--reverse", "--first-parent", f"{base}..HEAD"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True)
    return done.stdout.split()


def first_bad(commits: list[str], bad: Callable[[str], bool]) -> str:
    """The commit that turned a suite bad: it is good before `commits[0]` and bad at `commits[-1]`."""
    good, known = -1, len(commits) - 1
    while known - good > 1:
        middle = (good + known) // 2
        if bad(commits[middle]):
            known = middle
        else:
            good = middle
    return commits[known]


def subject(root: Path, commit: str) -> str:
    done = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%h %s", commit],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return done.stdout.strip() or commit[:12]


def trace(root: Path, commits: list[str], suites: list[str],
          bad_at: Callable[[str, str], bool]) -> dict[str, str]:
    """For each broken suite, the commit of `commits` that broke it, found by running only that suite on the commits
    in between. `bad_at(commit, suite)` runs it there. The commit found is run once more: a suite that does not fail
    there again has no commit to blame."""
    blamed: dict[str, str] = {}
    for suite in suites:
        print(f"sweep: tracing {Path(suite).stem} over {len(commits)} commits", flush=True)
        culprit = first_bad(commits, lambda commit: bad_at(commit, suite))
        if bad_at(culprit, suite):
            blamed[suite] = subject(root, culprit)
        else:
            blamed[suite] = f"no commit for certain: it failed and then passed at {subject(root, culprit)}"
    return blamed


def describe(pick: object, *, seconds: dict[str, float], jobs: int, untimed: float) -> list[str]:
    """What `--affected` says before it runs: each suite with why, how many of all, and the time to expect."""
    lines = [f"sweep: takes {Path(suite).stem}: {why}" for suite, why in pick.taken.items()]
    taken = len(pick.taken)
    times = [seconds.get(suite, untimed) for suite in pick.taken]
    expected = max(max(times, default=0.0), sum(times) / max(1, jobs))
    unknown = sum(suite not in seconds for suite in pick.taken)
    lines.append(f"sweep: {len(pick.changed)} changed files touch {taken} of {pick.total} suites; about "
                 f"{expected / 60:.0f} min at {jobs} jobs" + (f" ({unknown} never timed)" if unknown else ""))
    for path, count in pick.unnamed.items():
        met = pick.met.get(path, 0)
        lines.append(f"sweep: no suite but a guard imports or names {path}: " + (
            f"takes {count} that open it and the fewest other files of its kind" if count else
            f"adds none; {met} that open it already run for another change" if met else
            "no suite that opens it was added, and only a guard or the next batch can test it"))
    if pick.left:
        lines.append(f"sweep: {pick.left} more suites only open these files; the next batch runs them "
                     "(--wide takes them now)")
    if pick.wide and pick.static:
        lines.append(f"sweep: {pick.static} suites had no record of what they open and were judged by everything "
                     "their imports reach; a full sweep with --since or --record makes the pick smaller")
    if pick.wide and taken * 2 > pick.total:
        lines.append("sweep: this change touches most suites. There is no shorter list by function used: which "
                     "functions a suite reaches through the commands it starts cannot be read from names")
    return lines
