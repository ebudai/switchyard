#!/usr/bin/env python3
"""SYRD-1250: tests/next_migration.py gives each ticket a migration number that no other ticket, worktree or main has.

Each case runs the real command in a stand-in repository: a bare origin whose
main has two migrations, a clone, and a second worktree of that clone. The
reservation file must be found through the common git directory, which both
worktrees share. origin is a local path, so no case needs the network.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMAND = ROOT / "tests/next_migration.py"
MIGRATIONS = "scripts/ticket_board/migrations"
CHECKS = 0
ENV: dict[str, str] = {}


def check(condition: bool, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def git(cwd: Path, *args: str) -> str:
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=ENV)
    assert run.returncode == 0, f"git {' '.join(args)}: {run.stderr}"
    return run.stdout.strip()


def command(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(COMMAND), *args], cwd=cwd,
                          capture_output=True, text=True, env=ENV)


def reserve(cwd: Path, ticket: str, *extra: str) -> tuple[str, str]:
    """The number printed on stdout, and stderr."""
    run = command(cwd, ticket, *extra)
    assert run.returncode == 0, f"{ticket} from {cwd}: {run.stderr}"
    return run.stdout.strip(), run.stderr


def write_migration(tree: Path, name: str) -> None:
    (tree / MIGRATIONS / name).write_text("SELECT 1;\n")


class Stand:
    """A bare origin whose main has pgu1000 and pgu1001, a clone, and a second worktree of the clone."""

    def __init__(self, scratch: Path) -> None:
        scratch.mkdir(parents=True)
        self.origin = scratch / "origin.git"
        seed = scratch / "seed"
        git(scratch, "init", "--bare", "--initial-branch=main", str(self.origin))
        git(scratch, "init", "--initial-branch=main", str(seed))
        (seed / MIGRATIONS).mkdir(parents=True)
        write_migration(seed, "pgu1000_first.sql")
        write_migration(seed, "pgu1001_second.sql")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "main")
        git(seed, "push", "-q", str(self.origin), "HEAD:main")
        self.work = scratch / "work"
        git(scratch, "clone", "-q", str(self.origin), str(self.work))
        self.work_b = scratch / "work-b"
        git(self.work, "worktree", "add", "-q", "--detach", str(self.work_b), "origin/main")

    def push_to_main(self, name: str) -> None:
        """Another ticket lands a migration on origin's main."""
        write_migration(self.work, name)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", f"main takes {name}")
        git(self.work, "push", "-q", "origin", "HEAD:main")


def test_two_tickets_get_different_numbers(scratch: Path) -> None:
    stand = Stand(scratch / "two")
    first, _ = reserve(stand.work, "SYRD-1")
    second, _ = reserve(stand.work_b, "SYRD-2")
    check((first, second) == ("pgu1002", "pgu1003"), f"the next two above main's pgu1001: {first}, {second}")
    common = Path(git(stand.work, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    check((common / "switchyard-migration-numbers.json").is_file(),
          "the reservations are in the common git directory, which every worktree shares")
    check(git(stand.work, "status", "--porcelain") == "" and git(stand.work_b, "status", "--porcelain") == "",
          "and nothing is written into a worktree")


def test_the_same_ticket_asking_again_keeps_its_number(scratch: Path) -> None:
    stand = Stand(scratch / "again")
    first, _ = reserve(stand.work, "SYRD-1")
    again, err = reserve(stand.work_b, "SYRD-1")
    check(again == first == "pgu1002", f"the same number from another worktree: {first}, {again}")
    check("SYRD-1 keeps pgu1002" in err, f"and it says so: {err!r}")
    other, _ = reserve(stand.work, "SYRD-2")
    check(other == "pgu1003", f"another ticket takes the next one: {other}")
    check(reserve(stand.work, "SYRD-1")[0] == "pgu1002", "and the first ticket still has its own")


def test_a_number_taken_only_in_a_worktree_is_skipped(scratch: Path) -> None:
    stand = Stand(scratch / "wip")
    write_migration(stand.work_b, "pgu1004_wip.sql")  # in one worktree only: not committed, not on main
    number, err = reserve(stand.work, "SYRD-1")
    check(number == "pgu1005", f"above the worktree's pgu1004: {number} {err!r}")
    check("pgu1004_wip.sql" in err, f"and it names the file it skipped: {err!r}")
    later, _ = reserve(stand.work_b, "SYRD-2")
    check(later == "pgu1006", f"the reservation is seen from the other worktree too: {later}")
    check(git(stand.work, "status", "--porcelain") == "", "the work tree has nothing new")
    check(git(stand.work_b, "status", "--porcelain") == "?? scripts/ticket_board/migrations/pgu1004_wip.sql",
          "the worktree holds only its own file")


def test_a_number_main_has_passed_is_not_kept(scratch: Path) -> None:
    stand = Stand(scratch / "passed")
    first, _ = reserve(stand.work, "SYRD-1")
    check(first == "pgu1002", f"SYRD-1 reserves pgu1002: {first}")
    stand.push_to_main("pgu1002_other.sql")  # another ticket lands pgu1002 on main first
    moved, err = reserve(stand.work_b, "SYRD-1")
    check(moved == "pgu1003", f"SYRD-1 gets a new number once main has passed pgu1002: {moved}")
    check("but main has passed it" in err and "pgu1002" in err, f"and says so: {err!r}")
    fourth, _ = reserve(stand.work, "SYRD-2")
    check(fourth == "pgu1004", f"the next ticket goes above SYRD-1's new number: {fourth}")
    check(reserve(stand.work_b, "SYRD-1")[0] == "pgu1003", "a number main has not passed is kept")


def test_calls_at_the_same_moment_get_different_numbers(scratch: Path) -> None:
    stand = Stand(scratch / "race")
    # In one process, so a barrier releases eight calls into the reservation file together: separate
    # processes start too far apart for a missing lock to show. fetch=False keeps the fetch out of the race.
    sys.path.insert(0, str(COMMAND.parent))
    import next_migration

    answers: list[int | str] = []
    rounds = 8  # each round starts from the reservations the last one left; a missing lock shows within a few
    for rnd in range(rounds):
        barrier = threading.Barrier(8)
        round_answers: list[int | str] = [""] * 8

        def call(index: int, barrier=barrier, round_answers=round_answers, rnd=rnd) -> None:
            cwd = stand.work if index % 2 else stand.work_b
            barrier.wait()
            try:
                round_answers[index] = next_migration.reserve(cwd, f"SYRD-{30 + 8 * rnd + index}", fetch=False)[0]
            except Exception as exc:  # reported below, not lost in a thread
                round_answers[index] = repr(exc)

        threads = [threading.Thread(target=call, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        answers.extend(round_answers)
    check(all(isinstance(answer, int) for answer in answers), f"every concurrent call answered: {answers}")
    check(sorted(answers) == list(range(1002, 1002 + 8 * rounds)),
          f"{8 * rounds} calls in {rounds} rounds of eight at once get different numbers: {sorted(answers, key=str)}")

    running = []
    for index in range(8):
        cwd = stand.work if index % 2 else stand.work_b
        running.append(subprocess.Popen([sys.executable, "-I", str(COMMAND), f"SYRD-{100 + index}"], cwd=cwd,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=ENV))
    numbers = []
    for proc in running:
        out, err = proc.communicate()
        check(proc.returncode == 0, f"a concurrent call failed: {err}")
        numbers.append(int(out.strip().removeprefix("pgu")))
    check(sorted(numbers) == list(range(1002 + 8 * rounds, 1002 + 8 * rounds + 8)),
          f"eight processes started together get eight different numbers, above the rest: {sorted(numbers)}")


def test_without_a_fetch_the_command_says_what_it_used(scratch: Path) -> None:
    stand = Stand(scratch / "offline")
    git(stand.work, "remote", "set-url", "origin", str(scratch / "offline" / "gone.git"))
    number, err = reserve(stand.work, "SYRD-1")
    check(number == "pgu1002", f"with origin unreachable it still answers: {number}")
    check("could not fetch origin" in err and "used origin's main as it is here" in err,
          f"and says it used what is here: {err!r}")
    git(stand.work, "remote", "set-url", "origin", str(stand.origin))
    number, err = reserve(stand.work, "SYRD-2", "--no-fetch")
    check(number == "pgu1003" and "not fetched (--no-fetch)" in err,
          f"--no-fetch answers from what is here and says so: {number} {err!r}")


def test_run_from_a_subdirectory_numbers_above_main(scratch: Path) -> None:
    stand = Stand(scratch / "subdir")
    # pgu1002 lands on origin's main from a clone that no worktree has, so only the fetched main knows it.
    elsewhere = scratch / "subdir" / "elsewhere"
    git(scratch / "subdir", "clone", "-q", str(stand.origin), str(elsewhere))
    write_migration(elsewhere, "pgu1002_landed.sql")
    git(elsewhere, "add", "-A")
    git(elsewhere, "commit", "-q", "-m", "main takes pgu1002")
    git(elsewhere, "push", "-q", "origin", "HEAD:main")
    number, _ = reserve(stand.work / "scripts" / "ticket_board", "SYRD-1")
    check(number == "pgu1003", f"from a subdirectory the main numbers are still read from the top of the tree: {number}")
    check(reserve(stand.work_b / "scripts", "SYRD-2")[0] == "pgu1004", "and from another worktree's subdirectory too")


def test_a_bad_ticket_is_refused(scratch: Path) -> None:
    stand = Stand(scratch / "bad")
    run = command(stand.work, "1250")
    check(run.returncode == 2 and run.stdout == "" and "is not a ticket id" in run.stderr,
          f"a bare number is refused, with nothing on stdout: {run.returncode} {run.stderr!r}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1250.") as root:
        home = Path(root) / "home"
        home.mkdir()
        ENV.update({
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Migration Test",
            "GIT_AUTHOR_EMAIL": "migration-test@example.invalid",
            "GIT_COMMITTER_NAME": "Migration Test",
            "GIT_COMMITTER_EMAIL": "migration-test@example.invalid",
        })
        scratch = Path(root) / "cases"
        test_two_tickets_get_different_numbers(scratch)
        test_the_same_ticket_asking_again_keeps_its_number(scratch)
        test_a_number_taken_only_in_a_worktree_is_skipped(scratch)
        test_a_number_main_has_passed_is_not_kept(scratch)
        test_calls_at_the_same_moment_get_different_numbers(scratch)
        test_without_a_fetch_the_command_says_what_it_used(scratch)
        test_run_from_a_subdirectory_numbers_above_main(scratch)
        test_a_bad_ticket_is_refused(scratch)
    print(f"next_migration_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
