#!/usr/bin/env python3
"""Reserve the next board migration number for a ticket (SYRD-1250).

    python3 tests/next_migration.py SYRD-N [--no-fetch]

Prints the number as `pguNNNN` on stdout and says on stderr what it used.

The number is the next one above the highest of: every migration on origin's
main (fetched first, unless --no-fetch); every migration file in every worktree
of this repository; and every number another ticket has reserved. A ticket that
asks again gets the number it already has, unless main has passed it: then it
gets a new one and is told so.

Reservations are one JSON file in the repository's common git directory, which
every worktree shares, so nothing is written into a tree. Reading and writing it
happens under one lock, so two calls at the same moment get different numbers.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REMOTE = "origin"
MAIN_REF = f"refs/remotes/{REMOTE}/main"
MIGRATIONS = "scripts/ticket_board/migrations"
RESERVATIONS = "switchyard-migration-numbers.json"
LOCK = "switchyard-migration-numbers.lock"
#: A hang guard for the fetch, not a limit on the work.
FETCH_LIMIT_SECONDS = 120
TICKET = re.compile(r"SYRD-[1-9][0-9]*")
#: `pgu1000_x.sql` and the older `1000_x.sql`. Leading zeros are read as the same number: that is the
#: safe side, because a higher number is only ever skipped, never reused.
NUMBERED = re.compile(r"(?:pgu)?([0-9]+)_")


class Refusal(Exception):
    """The command cannot answer. Nothing is reserved."""


def git(cwd: Path, *args: str) -> str:
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if run.returncode != 0:
        raise Refusal(f"git {args[0]} failed: {run.stderr.strip() or run.returncode}")
    return run.stdout


def numbers(names, where: str) -> dict[int, str]:
    """Migration number -> a description of where it is, for every *.sql name."""
    found: dict[int, str] = {}
    for name in names:
        match = NUMBERED.match(name)
        if match and name.endswith(".sql"):
            found.setdefault(int(match.group(1)), f"{name} in {where}")
    return found


def main_numbers(cwd: Path) -> dict[int, str]:
    # --full-tree: the path is from the top of the repository, whatever directory the command was run from.
    listing = git(cwd, "ls-tree", "--full-tree", "--name-only", MAIN_REF, f"{MIGRATIONS}/")
    return numbers((Path(line).name for line in listing.splitlines()), f"{REMOTE}/main")


def worktree_numbers(cwd: Path) -> dict[int, str]:
    found: dict[int, str] = {}
    for line in git(cwd, "worktree", "list", "--porcelain").splitlines():
        if not line.startswith("worktree "):
            continue
        worktree = Path(line[len("worktree "):])
        tree = worktree / MIGRATIONS
        if tree.is_dir():
            for number, place in numbers(os.listdir(tree), str(worktree)).items():
                found.setdefault(number, place)
    return found


def fetch_main(cwd: Path) -> str | None:
    """Fetch origin's main. None when it did; otherwise the reason it did not."""
    try:
        run = subprocess.run(
            ["git", "fetch", "--quiet", "--no-write-fetch-head", REMOTE, f"+refs/heads/main:{MAIN_REF}"],
            cwd=cwd, capture_output=True, text=True, timeout=FETCH_LIMIT_SECONDS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired:
        return f"the fetch did not finish in {FETCH_LIMIT_SECONDS} s"
    if run.returncode == 0:
        return None
    lines = run.stderr.strip().splitlines()
    return lines[-1] if lines else f"git exited {run.returncode}"


def main_sha(cwd: Path) -> str:
    run = subprocess.run(["git", "rev-parse", "--verify", "--quiet", MAIN_REF], cwd=cwd,
                         capture_output=True, text=True)
    if run.returncode != 0:
        raise Refusal(f"there is no {REMOTE}/main here to number against; run this from a worktree of the repository")
    return run.stdout.strip()


def load(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    try:
        reservations = json.loads(path.read_text())["reservations"]
        for record in reservations.values():
            if not isinstance(record["number"], int):
                raise TypeError("a number is not an integer")
        return reservations
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Refusal(f"{path} is not a reservation file ({exc}); fix or remove it by hand. Nothing was reserved") from None


def save(path: Path, reservations: dict[str, dict]) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.")
    with os.fdopen(fd, "w") as out:
        json.dump({"reservations": reservations}, out, indent=2, sort_keys=True)
        out.write("\n")
    os.replace(tmp, path)


def reserve(cwd: Path, ticket: str, *, fetch: bool) -> tuple[int, list[str]]:
    common = Path(git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    notes: list[str] = []
    with (common / LOCK).open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if fetch:
            problem = fetch_main(cwd)
            if problem is None:
                notes.append(f"fetched {REMOTE}'s main")
            else:
                notes.append(f"could not fetch {REMOTE} ({problem}); used {REMOTE}'s main as it is here")
        else:
            notes.append(f"not fetched (--no-fetch); used {REMOTE}'s main as it is here")
        sha = main_sha(cwd)
        notes[-1] += f": {sha[:8]}"

        on_main = main_numbers(cwd)
        top = max(on_main, default=0)
        in_trees = worktree_numbers(cwd)
        reservations = load(common / RESERVATIONS)
        mine = reservations.get(ticket)
        others = {name: record["number"] for name, record in reservations.items() if name != ticket}

        if mine and mine["number"] > top:
            number = mine["number"]
            record = mine
            notes.append(f"{ticket} keeps pgu{number}; main's highest is pgu{top}")
        else:
            floor = max([top, *in_trees, *others.values()])
            number = floor + 1
            if floor == top:
                source = f"main's highest is pgu{top}"
            elif floor in in_trees:
                source = f"{in_trees[floor]}"
            else:
                source = f"another ticket's reservation is pgu{floor}"
            if mine:
                notes.append(f"{ticket} had pgu{mine['number']}, but main has passed it: reserved pgu{number} "
                             f"instead ({source}); rename the migration file to match")
            else:
                notes.append(f"{ticket}: reserved pgu{number} ({source})")
            record = {"number": number, "worktree": str(cwd),
                      "reserved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

        kept = {name: rec for name, rec in reservations.items() if name != ticket and rec["number"] > top}
        kept[ticket] = record
        save(common / RESERVATIONS, kept)
    return number, notes


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reserve the next board migration number for a ticket.")
    parser.add_argument("ticket", help="the ticket, for example SYRD-1250")
    parser.add_argument("--no-fetch", action="store_true",
                        help="do not fetch origin's main; use it as it is here")
    args = parser.parse_args(argv)
    try:
        if not TICKET.fullmatch(args.ticket):
            raise Refusal(f"{args.ticket!r} is not a ticket id, for example SYRD-1250")
        number, notes = reserve(Path.cwd(), args.ticket, fetch=not args.no_fetch)
    except (Refusal, OSError) as exc:
        print(f"next_migration: {exc}", file=sys.stderr)
        return 2
    for note in notes:
        print(f"next_migration: {note}", file=sys.stderr)
    print(f"pgu{number}")
    return 0


if __name__ == "__main__":
    sys.exit(cli())
