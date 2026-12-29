#!/usr/bin/env python3
"""Reserve the next board migration number for a ticket (SYRD-1250, SYRD-1288).

    python3 tests/next_migration.py SYRD-N [--no-fetch]
    python3 tests/next_migration.py --take-over

Prints the number as `pguNNNN` on stdout and says on stderr what it used.

The number is the next one above the highest of: every migration on origin's
main (fetched first, unless --no-fetch); every migration file in every worktree
of this clone; and every number another ticket has reserved. A ticket that
asks again gets the number it already has, unless main has passed it: then it
gets a new one and is told so.

Reservations are one JSON file per project, in the project's control.git
(`~/.local/state/switchyard/projects/<TICKET_BOARD_PROJECT>/control.git`), so
clones and worktrees of the project all draw from one list and one lock. When
that place cannot be found, the reservations are kept in this repository's own
common git directory, as they were before SYRD-1288, and the command says so.

A list a clone kept in its own git directory is folded into the project's list
once, the first time a command runs there; `--take-over` does only that. A
number two tickets hold is kept by the one that reserved it first. The other
ticket is marked void: it gets a new number when it asks again.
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
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

REMOTE = "origin"
MAIN_REF = f"refs/remotes/{REMOTE}/main"
MIGRATIONS = "scripts/ticket_board/migrations"
RESERVATIONS = "switchyard-migration-numbers.json"
TAKEN_OVER = RESERVATIONS + ".taken-over"
LOCK = "switchyard-migration-numbers.lock"
#: A hang guard for the fetch, not a limit on the work.
FETCH_LIMIT_SECONDS = 120
TICKET = re.compile(r"SYRD-[1-9][0-9]*")
PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]*")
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
    """The migrations in this clone's worktrees. Another clone's worktrees are covered by its tickets' reservations."""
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


def ledger_for(common: Path, env: Mapping[str, str]) -> tuple[Path, str]:
    """Where the reservations live, and a note saying how that was found (SYRD-1288)."""
    local = common / RESERVATIONS
    kept_here = f"reservations are kept in this repository's common git directory, {common}"
    project = (env.get("TICKET_BOARD_PROJECT") or "").strip()
    if not project:
        return local, f"no Switchyard project is named (TICKET_BOARD_PROJECT is unset): {kept_here}"
    if not PROJECT.fullmatch(project):
        return local, f"TICKET_BOARD_PROJECT is not a project name ({project!r}): {kept_here}"
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    control = home / ".local" / "state" / "switchyard" / "projects" / project / "control.git"
    if not (control / "HEAD").is_file():
        return local, f"project {project} has no control.git at {control}: {kept_here}"
    return control / RESERVATIONS, f"reservations are the project {project}'s, in {control}"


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


def take_over(local: Path, reservations: dict[str, dict], top: int) -> tuple[dict[str, dict], list[str]]:
    """Fold this clone's own list into the project's list (SYRD-1288).

    A ticket the project already holds keeps what the project says. Where two
    tickets hold one number, the one that reserved it first keeps it; the other
    is marked void, so it gets a new number when it asks again, and its number
    still counts, so nothing is handed out twice.
    """
    own = load(local)
    merged = dict(reservations)
    for name, record in own.items():
        merged.setdefault(name, record)
    notes: list[str] = []
    holder: dict[int, str] = {}
    for name, record in sorted(merged.items(), key=lambda item: (item[1].get("reserved_at", ""), item[0])):
        if record.get("void") or record["number"] <= top:
            continue
        if record["number"] in holder:
            merged[name] = {**record, "void": True}
            notes.append(f"{name} had pgu{record['number']} in {local}, but {holder[record['number']]} reserved it "
                         f"first: {name} has no reservation now and gets a new number when it asks")
        else:
            holder[record["number"]] = name
    notes.insert(0, f"took over {local}: {len(own)} reservation(s) folded into the project's list")
    return merged, notes


def reserve(cwd: Path, ticket: str | None, *, fetch: bool,
            env: Mapping[str, str] | None = None) -> tuple[int | None, list[str]]:
    env = os.environ if env is None else env
    common = Path(git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    local = common / RESERVATIONS
    ledger, where = ledger_for(common, env)
    notes = [where]
    with (ledger.parent / LOCK).open("a") as lock:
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
        reservations = load(ledger)
        # Compare the files, not the text: HOME may reach the project's list through a symlink (SYRD-1288 audit).
        taking_over = local.resolve() != ledger.resolve() and local.is_file()
        if taking_over:
            reservations, taken = take_over(local, reservations, top)
            notes.extend(taken)
        else:
            notes.append(f"nothing to take over from {local}")

        if ticket is None:
            if taking_over:
                save(ledger, {name: rec for name, rec in reservations.items() if rec["number"] > top})
                os.replace(local, local.with_name(TAKEN_OVER))
            return None, notes

        in_trees = worktree_numbers(cwd)
        mine = reservations.get(ticket)
        others = {name: record["number"] for name, record in reservations.items() if name != ticket}
        if mine and not mine.get("void") and mine["number"] > top:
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
            if mine and mine.get("void"):
                notes.append(f"{ticket} had pgu{mine['number']}, which another ticket reserved first: reserved "
                             f"pgu{number} instead ({source}); rename the migration file to match")
            elif mine:
                notes.append(f"{ticket} had pgu{mine['number']}, but main has passed it: reserved pgu{number} "
                             f"instead ({source}); rename the migration file to match")
            else:
                notes.append(f"{ticket}: reserved pgu{number} ({source})")
            record = {"number": number, "worktree": str(cwd),
                      "reserved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

        kept = {name: rec for name, rec in reservations.items() if name != ticket and rec["number"] > top}
        kept[ticket] = record
        save(ledger, kept)
        if taking_over:
            os.replace(local, local.with_name(TAKEN_OVER))
    return number, notes


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reserve the next board migration number for a ticket.")
    parser.add_argument("ticket", nargs="?", help="the ticket, for example SYRD-1250")
    parser.add_argument("--no-fetch", action="store_true",
                        help="do not fetch origin's main; use it as it is here")
    parser.add_argument("--take-over", action="store_true",
                        help="only fold this clone's own reservation list into the project's; reserve nothing")
    args = parser.parse_args(argv)
    if args.take_over == bool(args.ticket):
        parser.error("give a ticket, or --take-over, not both and not neither")
    try:
        if args.ticket and not TICKET.fullmatch(args.ticket):
            raise Refusal(f"{args.ticket!r} is not a ticket id, for example SYRD-1250")
        number, notes = reserve(Path.cwd(), args.ticket, fetch=not args.no_fetch)
    except (Refusal, OSError) as exc:
        print(f"next_migration: {exc}", file=sys.stderr)
        return 2
    for note in notes:
        print(f"next_migration: {note}", file=sys.stderr)
    if number is not None:
        print(f"pgu{number}")
    return 0


if __name__ == "__main__":
    sys.exit(cli())
