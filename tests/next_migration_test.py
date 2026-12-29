#!/usr/bin/env python3
"""SYRD-1250: tests/next_migration.py gives each ticket a migration number that no other ticket, worktree or main has.

Each case runs the real command in a stand-in repository: a bare origin whose
main has two migrations, a clone, and a second worktree of that clone. The
reservation file must be found through the common git directory, which both
worktrees share. origin is a local path, so no case needs the network.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMAND = ROOT / "tests/next_migration.py"
MIGRATIONS = "scripts/ticket_board/migrations"
LIST = "switchyard-migration-numbers.json"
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


def command(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(COMMAND), *args], cwd=cwd,
                          capture_output=True, text=True, env=ENV if env is None else env)


def reserve(cwd: Path, ticket: str, *extra: str, env: dict[str, str] | None = None) -> tuple[str, str]:
    """The number printed on stdout, and stderr."""
    run = command(cwd, ticket, *extra, env=env)
    assert run.returncode == 0, f"{ticket} from {cwd}: {run.stderr}"
    return run.stdout.strip(), run.stderr


def project_env(scratch: Path, project: str = "syrd") -> tuple[dict[str, str], Path]:
    """A home with the project's control.git in it, as a Switchyard host has: the environment that names the project,
    and where its reservation list goes."""
    home = scratch / "home"
    control = home / ".local" / "state" / "switchyard" / "projects" / project / "control.git"
    git(scratch, "init", "-q", "--bare", str(control))
    return {**ENV, "HOME": str(home), "TICKET_BOARD_PROJECT": project}, control


def record(number: int, when: str, worktree: str = "/nowhere") -> dict:
    return {"number": number, "reserved_at": when, "worktree": worktree}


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

    def second_clone(self) -> tuple[Path, Path]:
        """A second clone of the same origin, with a worktree of its own: another repository of the project (SYRD-1288)."""
        scratch = self.origin.parent
        clone = scratch / "clone-c"
        git(scratch, "clone", "-q", str(self.origin), str(clone))
        tree = scratch / "clone-c-tree"
        git(clone, "worktree", "add", "-q", "--detach", str(tree), "origin/main")
        return clone, tree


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
                # env=ENV: the default is the caller's own environment, which on a Switchyard host names the live project.
                round_answers[index] = next_migration.reserve(
                    cwd, f"SYRD-{30 + 8 * rnd + index}", fetch=False, env=ENV)[0]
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


def test_clones_of_the_project_share_one_list(scratch: Path) -> None:
    stand = Stand(scratch / "shared")
    env, control = project_env(scratch / "shared")
    _, tree_c = stand.second_clone()
    first, err = reserve(stand.work, "SYRD-1", env=env)
    second, _ = reserve(tree_c, "SYRD-2", env=env)
    check((first, second) == ("pgu1002", "pgu1003"), f"two clones of one project take the next two: {first}, {second}")
    check((control / LIST).is_file(), "the list is in the project's control.git")
    check(f"the project syrd's, in {control}" in err, f"and the command says where it is: {err!r}")
    common = Path(git(stand.work, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    check(not (common / LIST).exists(), "and nothing is kept in the clone's own git directory")


def test_two_clones_asking_at_the_same_moment_get_two_numbers(scratch: Path) -> None:
    stand = Stand(scratch / "race-two")
    env, _ = project_env(scratch / "race-two")
    clone_c, tree_c = stand.second_clone()
    cwds = [stand.work, stand.work_b, clone_c, tree_c]
    sys.path.insert(0, str(COMMAND.parent))
    import next_migration

    answers: list[int | str] = []
    rounds = 8
    for rnd in range(rounds):
        barrier = threading.Barrier(len(cwds))
        round_answers: list[int | str] = [""] * len(cwds)

        def call(index: int, barrier=barrier, round_answers=round_answers, rnd=rnd) -> None:
            barrier.wait()
            try:
                round_answers[index] = next_migration.reserve(
                    cwds[index], f"SYRD-{30 + len(cwds) * rnd + index}", fetch=False, env=env)[0]
            except Exception as exc:  # reported below, not lost in a thread
                round_answers[index] = repr(exc)

        threads = [threading.Thread(target=call, args=(index,)) for index in range(len(cwds))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        answers.extend(round_answers)
    total = len(cwds) * rounds
    check(all(isinstance(answer, int) for answer in answers), f"every concurrent call answered: {answers}")
    check(sorted(answers) == list(range(1002, 1002 + total)),
          f"{total} calls from two clones at once get different numbers: {sorted(answers, key=str)}")

    running = [subprocess.Popen([sys.executable, "-I", str(COMMAND), f"SYRD-{100 + index}"], cwd=cwd,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
               for index, cwd in enumerate(cwds)]
    numbers = []
    for proc in running:
        out, err = proc.communicate()
        check(proc.returncode == 0, f"a concurrent call failed: {err}")
        numbers.append(int(out.strip().removeprefix("pgu")))
    check(sorted(numbers) == list(range(1002 + total, 1002 + total + len(cwds))),
          f"processes from both clones started together get different numbers, above the rest: {sorted(numbers)}")


def test_a_ticket_asking_again_from_the_other_clone_keeps_its_number(scratch: Path) -> None:
    stand = Stand(scratch / "again-shared")
    env, _ = project_env(scratch / "again-shared")
    _, tree_c = stand.second_clone()
    first, _ = reserve(stand.work, "SYRD-1", env=env)
    again, err = reserve(tree_c, "SYRD-1", env=env)
    check(again == first == "pgu1002", f"the same number from the other clone: {first}, {again}")
    check("SYRD-1 keeps pgu1002" in err, f"and it says so: {err!r}")
    other, _ = reserve(tree_c, "SYRD-2", env=env)
    check(other == "pgu1003", f"another ticket takes the next one: {other}")


def test_each_clones_own_list_is_folded_in_once(scratch: Path) -> None:
    stand = Stand(scratch / "fold")
    env, control = project_env(scratch / "fold")
    clone_c, tree_c = stand.second_clone()
    own_work = Path(git(stand.work, "rev-parse", "--path-format=absolute", "--git-common-dir")) / LIST
    own_c = Path(git(clone_c, "rev-parse", "--path-format=absolute", "--git-common-dir")) / LIST
    # Both clones of the project hold 1002 from before SYRD-1288: the one that reserved it first keeps it.
    own_work.write_text(json.dumps({"reservations": {
        "SYRD-1282": record(1002, "2026-12-29T15:43:48+00:00"),
        "SYRD-5": record(1005, "2026-12-29T10:00:00+00:00"),
    }}))
    own_c.write_text(json.dumps({"reservations": {
        "SYRD-1279": record(1002, "2026-12-29T17:19:17+00:00"),
        "SYRD-7": record(1003, "2026-12-29T18:00:00+00:00"),
    }}))

    number, err = reserve(stand.work, "SYRD-9", env=env)
    check(number == "pgu1006", f"the first ticket after the takeover gets above every folded number: {number}")
    check("took over" in err, f"the takeover is said: {err!r}")
    check(not own_work.exists() and own_work.with_name(LIST + ".taken-over").is_file(),
          "the clone's own list is taken over once and kept aside")
    check(own_c.is_file(), "the other clone's list waits until a command runs in that clone")

    number, err = reserve(tree_c, "SYRD-1279", env=env)
    check(number == "pgu1007", f"the ticket that held 1002 second gets a new number: {number}")
    check("SYRD-1279 had pgu1002 in" in err and "SYRD-1282 reserved it first" in err,
          f"and the takeover names who reserved the number first: {err!r}")
    check(not own_c.exists(), "the other clone's list is taken over on that clone's first command")
    check(reserve(stand.work, "SYRD-1282", env=env)[0] == "pgu1002", "the first holder keeps its number")
    check(reserve(stand.work, "SYRD-7", env=env)[0] == "pgu1003", "a ticket whose number was free keeps it")

    shared = json.loads((control / LIST).read_text())["reservations"]
    live = [rec["number"] for rec in shared.values() if not rec.get("void")]
    check(len(live) == len(set(live)), f"no number is held by two tickets: {shared}")

    own_c.write_text(json.dumps({"reservations": {"SYRD-8": record(1020, "2026-12-29T19:00:00+00:00")}}))
    run = command(clone_c, "--take-over", env=env)
    check(run.returncode == 0 and run.stdout == "", f"--take-over reserves nothing: {run.returncode} {run.stdout!r}")
    check("took over" in run.stderr, f"and says what it took over: {run.stderr!r}")
    shared = json.loads((control / LIST).read_text())["reservations"]
    check(shared.get("SYRD-8", {}).get("number") == 1020, f"the folded ticket is in the project's list: {shared}")
    again = command(clone_c, "--take-over", env=env)
    check("nothing to take over" in again.stderr, f"a second take-over has nothing to do: {again.stderr!r}")


def test_without_a_project_the_list_stays_in_the_clone(scratch: Path) -> None:
    stand = Stand(scratch / "fallback")
    number, err = reserve(stand.work, "SYRD-1")
    common = Path(git(stand.work, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    check(number == "pgu1002" and "no Switchyard project is named" in err and (common / LIST).is_file(),
          f"outside a project it still gives a number, kept in the clone: {number} {err!r}")
    no_control = {**ENV, "TICKET_BOARD_PROJECT": "syrd", "HOME": str(scratch / "fallback" / "empty-home")}
    number, err = reserve(stand.work, "SYRD-2", env=no_control)
    check(number == "pgu1003" and "has no control.git at" in err,
          f"a project with no control.git here keeps the list in the clone, and says so: {number} {err!r}")
    bad_name = {**ENV, "TICKET_BOARD_PROJECT": "../syrd"}
    number, err = reserve(stand.work, "SYRD-3", env=bad_name)
    check(number == "pgu1004" and "is not a project name" in err, f"a name that is not a project is not used: {number} {err!r}")


def control_worktree(scratch: Path, home_link: bool) -> tuple[Path, dict[str, str], Path]:
    """A project's control.git, as a bare clone of origin, and a worktree of it: where most of the team works.

    With home_link, HOME reaches the project's directory through a symlink, so the path text built from HOME
    differs from the path git reports for the same file (SYRD-1288 audit)."""
    stand = Stand(scratch / "ctl")
    home = scratch / "ctl" / "home"
    control = home / ".local" / "state" / "switchyard" / "projects" / "syrd" / "control.git"
    control.parent.mkdir(parents=True)
    git(scratch / "ctl", "clone", "-q", "--bare", str(stand.origin), str(control))
    git(control, "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
    tree = scratch / "ctl" / "control-tree"
    git(control, "worktree", "add", "-q", "--detach", str(tree), "refs/remotes/origin/main")
    env_home = home
    if home_link:
        env_home = scratch / "ctl" / "home-link"
        os.symlink(home, env_home)
    return tree, {**ENV, "HOME": str(env_home), "TICKET_BOARD_PROJECT": "syrd"}, control


def check_control_worktree(tree: Path, env: dict[str, str], control: Path, label: str) -> None:
    first, _ = reserve(tree, "SYRD-1", env=env)
    second, err = reserve(tree, "SYRD-2", env=env)
    check((first, second) == ("pgu1002", "pgu1003"), f"{label}: two tickets get two numbers: {first}, {second}")
    check("took over" not in err, f"{label}: nothing is taken over from the project's own list: {err!r}")
    again, err = reserve(tree, "SYRD-1", env=env)
    check(again == "pgu1002" and "SYRD-1 keeps pgu1002" in err,
          f"{label}: the first ticket keeps its number when it asks again: {again} {err!r}")
    check((control / LIST).is_file(), f"{label}: the list is still there")
    held = json.loads((control / LIST).read_text())["reservations"]
    check({name: rec["number"] for name, rec in held.items()} == {"SYRD-1": 1002, "SYRD-2": 1003},
          f"{label}: the list holds both tickets: {held}")


def test_a_control_worktree_keeps_one_list(scratch: Path) -> None:
    tree, env, control = control_worktree(scratch / "plain", home_link=False)
    check_control_worktree(tree, env, control, "in a worktree of control.git")
    other = scratch / "plain" / "ctl" / "clone-b"
    git(scratch / "plain" / "ctl", "clone", "-q", str(scratch / "plain" / "ctl" / "origin.git"), str(other))
    number, _ = reserve(other, "SYRD-3", env=env)
    check(number == "pgu1004", f"another clone of the project takes the next one: {number}")


def test_a_control_worktree_with_home_through_a_symlink_keeps_one_list(scratch: Path) -> None:
    tree, env, control = control_worktree(scratch / "linked", home_link=True)
    check_control_worktree(tree, env, control, "in a worktree of control.git, HOME through a symlink")


def test_the_ticket_and_take_over_arguments_are_checked(scratch: Path) -> None:
    stand = Stand(scratch / "args")
    run = command(stand.work)
    check(run.returncode == 2 and run.stdout == "", f"no ticket and no --take-over is refused: {run.returncode}")
    run = command(stand.work, "SYRD-1", "--take-over")
    check(run.returncode == 2 and run.stdout == "", f"a ticket with --take-over is refused: {run.returncode}")


def main() -> int:
    # A test never reaches the live project's list, whatever the caller's environment names (SYRD-1288).
    os.environ.pop("TICKET_BOARD_PROJECT", None)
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
        test_clones_of_the_project_share_one_list(scratch)
        test_two_clones_asking_at_the_same_moment_get_two_numbers(scratch)
        test_a_ticket_asking_again_from_the_other_clone_keeps_its_number(scratch)
        test_each_clones_own_list_is_folded_in_once(scratch)
        test_without_a_project_the_list_stays_in_the_clone(scratch)
        test_a_control_worktree_keeps_one_list(scratch)
        test_a_control_worktree_with_home_through_a_symlink_keeps_one_list(scratch)
        test_the_ticket_and_take_over_arguments_are_checked(scratch)
    print(f"next_migration_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
