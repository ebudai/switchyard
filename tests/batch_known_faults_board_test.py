#!/usr/bin/env python3
"""SYRD-1265: a test batch may pass with known faults that fail now and then and are not its own.

Production-built boards, the real HTTP server, the real listener with an injected sender, the real `ticket-board-write` and
`ticket-board-read`, and a real repository the board asks what a commit has. The boards are `batch_detective_board_test`'s:
finished tickets are built by the implementer they name.

Each part has a board of its own, copied from one that is built once; name parts on the command line to run only those.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import batch_detective_board_test as judged_rig  # noqa: E402  (isolates the tmux bus)
from batch_detective_board_test import Judged, batches, check, rig, shut  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

REFUSED = "cannot be recorded as passed: the product or a test is at fault: "


def passed_before(board: Judged) -> str:
    """A batch that passed with nothing left over: what the next one is compared with."""
    board.finished("main")
    commit = board.git("rev-parse", "HEAD")
    board.passed(commit)
    return commit


def left(board: Judged, suite: str, *runs: str, blamed: str = "", ticket: str = "", commit: str = "none", fault: str = "product") -> None:
    """The Director records one failure of the open batch and judges it."""
    argv = [arg for run in runs for arg in ("--run", run)] + (["--blamed", blamed] if blamed else [])
    board.ok(board.write("batch-failure", suite, *argv))
    board.ok(board.write("batch-judge", suite, "--fault", fault, "--commit", commit, *(["--ticket", ticket] if ticket else [])))


def passing(board: Judged) -> str:
    """"" when the open batch was recorded as passed, else why it was refused."""
    return board.write("batch-result", "passed").get("refused", "")


def known(cluster, root: Path) -> None:
    """Old faults that fail now and then, with a ticket that is open or fixed after the tested commit: it passes, names
    them, becomes the base, and the next batch knows them."""
    board = Judged(cluster, "known", root, detective=False)
    try:
        before = board.git("rev-parse", "HEAD")
        base = passed_before(board)
        open_one = board.waiting("ops")
        later = board.unused()
        rig.fixture.seed_postgres_ticket(board.admin, later, title=later, state="director_review", assignee="director",
                                         audit_signoff=True)
        board.finished("app")
        tip = board.git("rev-parse", "HEAD")
        number = board.ok(board.write("batch-start", "--commit", tip))["test_batch"]["id"]
        fixed_at = board.commit("the fix, after what is tested")
        board.ok(board.act(later, "mark_done", "director", commit_hash=fixed_at))
        # a: an open ticket. b: fixed by a commit the tested one does not have; blamed on a commit the base already had.
        left(board, "a_test", f"red@{tip}", f"green@{tip[:10]}", ticket=open_one)
        left(board, "b_test", f"red@{tip}", f"green@{tip}", f"red@{base}", blamed=before, commit="same", ticket=later, fault="test")
        left(board, "c_test", f"red@{tip}", fault="surroundings")  # nobody's fault: as ever
        check(board.record()["open"]["known_faults"] == [], "nothing is passed yet")
        got = board.ok(board.write("batch-result", "passed"))["test_batch"]
        check(got["state"] == "passed" and got["known_faults"] == [
            {"suite": "a_test", "fault": "product", "ticket": open_one}, {"suite": "b_test", "fault": "test", "ticket": later}], got)
        named = f"a_test ({open_one}), b_test ({later})"
        shown = board.read("batches")
        for words in (f"batch {number} on {tip[:12]}: passed, with known faults;", f"passed with known faults: {named}",
                      f"offer until it passes: {tip} (passed, with known faults: {named})"):
            check(words in shown, (words, shown))
        check(board.record()["last_passed"]["id"] == number and board.record()["since_passed"] == [later], "it is the base")

        # The next batch: what was passed with is known, not new; what was not is new.
        board.finished("main")
        board.heard()
        next_one = board.batch(("a_test", None, "red", "green"), ("z_test", None))
        told = [text for role, text in board.of_batches() if role == "director"]
        check(len(told) == 1 and f"a_test (known, not new: {open_one}), z_test" in told[0], told)
        check(board.record()["open"]["state"] == "to_judge", "the program passes nothing that is left over")
        first, second = board.record()["open"]["failures"]
        check(first["known_before"] == {"batch": number, "ticket": open_one} and second["known_before"] is None, (first, second))
        shown = board.read("batches")
        check(shown.count("known, not new:") == 1 and f"known, not new: batch {number} passed with it, ticket {open_one}" in shown, shown)
        check(f"Last passed: {tip[:12]}, with known faults" in board.read("director").splitlines()[0], board.read("director"))
        check(board.record()["open"]["base"] == tip and next_one == number + 1, board.record()["open"])

        # A batch that passed in between without seeing it: an open ticket is still known, a finished one no more.
        board.ok(board.write("batch-judge", "a_test", "--fault", "surroundings"))
        board.ok(board.write("batch-judge", "z_test", "--fault", "surroundings"))
        board.ok(board.write("batch-result", "passed"))
        board.finished("main")
        board.heard()
        board.batch(("a_test", None), ("b_test", None))
        told = [text for role, text in board.of_batches() if role == "director"]
        check(len(told) == 1 and f"a_test (known, not new: {open_one}), b_test" in told[0], ("the notice says as `batches` does", told))
        first, second = board.record()["open"]["failures"]
        check(first["known_before"] == {"batch": number, "ticket": open_one} and second["known_before"] is None, (first, second))

        # A batch that failed passed with nothing, though the ticket of what it left is open.
        board.batch(("d_test", None))
        board.ok(board.write("batch-judge", "d_test", "--fault", "product", "--ticket", open_one))
        board.ok(board.write("batch-result", "failed"))
        board.batch(("d_test", None))
        check(board.record()["open"]["failures"][0]["known_before"] is None, board.record()["open"]["failures"])
        check("known, not new" not in board.read("batches").split("Last one that passed:")[0], board.read("batches"))
    finally:
        shut(board)


def refused(cluster, root: Path) -> None:
    """Each way a failure is not a known one, with the reason."""
    board = Judged(cluster, "refused", root, detective=False)
    try:
        old = board.finished("main")  # done and tested before: its commit is in what a later batch tests
        base = passed_before(board)
        open_one = board.waiting("ops")
        by_covered = board.waiting("ops")
        dropped = board.unused()
        rig.fixture.seed_postgres_ticket(board.admin, dropped, title=dropped, state="cancelled", assignee="unassigned")
        unrecorded = board.commit("a commit of no ticket, since the base")
        covered = board.finished("app")
        tip = board.git("rev-parse", "HEAD")
        board.ok(board.write("batch-start", "--commit", tip))
        unknown = board.unused()  # done on a commit the board's copy of the repository does not have
        rig.fixture.seed_postgres_ticket(board.admin, unknown, title=unknown, state="done", assignee="unassigned",
                                         commit_hash="fedcba9876543210fedcba9876543210fedcba98")
        board.sql("BEGIN; SET LOCAL session_replication_role = replica; INSERT INTO ticket_board.ticket_causes "
                  f"(ticket_id, cause_ticket_id, set_by) VALUES ('{by_covered}', '{covered}', 'director'); COMMIT;")
        flaky = (f"red@{tip}", f"green@{tip}")
        cases = {
            "always_test": ((f"red@{tip}", f"red@{tip}"), {"ticket": open_one}, "red every time on the tested commit"),
            "base_too_test": ((f"red@{tip}", f"red@{base}"), {"ticket": open_one}, "red every time on the tested commit"),
            "elsewhere_test": ((f"green@{tip}", f"red@{base}", f"green@{base}"), {"ticket": open_one, "fault": "test"},
                               "no red run of the tested commit"),
            "covered_commit_test": (flaky, {"ticket": open_one, "commit": board.built[covered][:12]}, "it is of what the batch covers"),
            "covered_ticket_test": (flaky, {"ticket": covered}, f"it is of what the batch covers, {covered} is Done"),
            "covered_cause_test": (flaky, {"ticket": by_covered}, "it is of what the batch covers"),
            "since_base_test": (flaky, {"ticket": open_one, "commit": unrecorded},
                                f"it blames {unrecorded[:12]}, which the last version that passed is not known to have"),
            "unknown_commit_test": (flaky, {"ticket": open_one, "commit": "abcdef1234"},
                                    "it blames abcdef1234, which the last version that passed is not known to have"),
            "no_ticket_test": (flaky, {"fault": "test"}, "no ticket"),
            "dropped_test": (flaky, {"ticket": dropped}, f"its ticket {dropped} is cancelled"),
            "fixed_test": (flaky, {"ticket": old}, f"{old} is Done, and the tested commit is not known to lack its commit"),
            "unknown_fix_test": (flaky, {"ticket": unknown}, f"{unknown} is Done, and the tested commit is not known to lack its commit"),
        }
        for suite, (runs, judged, why) in cases.items():
            left(board, suite, *runs, **judged)
            said = passing(board)
            check(f"{REFUSED}{suite}. " in said and f"{suite}: {why}" in said, (suite, why, said))
            board.ok(board.write("batch-judge", suite, "--fault", "surroundings"))  # out of the way of the next
        board.ok(board.write("batch-failure", "unjudged_test", "--run", f"red@{tip}"))
        said = passing(board)
        check("not judged: unjudged_test" in said, said)
        board.ok(board.write("batch-judge", "unjudged_test", "--fault", "surroundings"))

        # All of them at once are all named, and a good one beside them is not.
        board.ok(board.write("batch-judge", "no_ticket_test", "--fault", "test"))
        board.ok(board.write("batch-judge", "always_test", "--fault", "product"))
        left(board, "good_test", *flaky, ticket=open_one)
        said = passing(board)
        check(f"{REFUSED}always_test, no_ticket_test. " in said and "good_test" not in said, said)
        # The flag alone is not two runs.
        board.ok(board.write("batch-judge", "no_ticket_test", "--fault", "surroundings"))
        board.ok(board.write("batch-judge", "always_test", "--fault", "product", "--by-chance"))
        said = passing(board)
        check("always_test: red every time on the tested commit" in said, said)
        check(board.record()["open"]["state"] == "running" and board.record()["last_passed"]["commit"] == base, "nothing passed")
        board.ok(board.write("batch-failure", "always_test", "--run", f"green@{tip}"))
        board.ok(board.write("batch-judge", "always_test", "--fault", "product", "--ticket", open_one))  # judged anew
        check(passing(board) == "", "and a green run of the tested commit makes it a known one")
    finally:
        shut(board)


def without_base(cluster, root: Path) -> None:
    """The first batch has no base to have a blamed commit: only what it covers counts."""
    board = Judged(cluster, "no_base", root, detective=False)
    try:
        open_one = board.waiting("ops")
        older = board.base_commit
        covered = board.finished("main")
        tip = board.git("rev-parse", "HEAD")
        board.ok(board.write("batch-start", "--commit", tip))
        left(board, "a_test", f"red@{tip}", f"green@{tip}", ticket=open_one, commit=board.built[covered])
        check("it is of what the batch covers" in passing(board), "a covered commit")
        board.ok(board.write("batch-judge", "a_test", "--fault", "product", "--commit", older))
        check(passing(board) == "", "one of no covered ticket")
    finally:
        shut(board)


def detective(cluster, root: Path) -> None:
    """The Detective records it too; the Director is told the version to offer with each suite and ticket."""
    board = Judged(cluster, "detective", root)
    try:
        passed_before(board)
        open_one = board.waiting("ops")
        board.finished("app")
        board.heard()
        board.batch(("a_test", None, "red", "green"), ("b_test", None))
        board.heard()
        for suite in ("a_test", "b_test"):
            board.ok(board.judge("batch-judge", suite, "--fault", "product", "--ticket", open_one))
        said = board.judge("batch-result", "passed").get("refused", "")
        check(f"{REFUSED}b_test. " in said and "b_test: red every time" in said, said)
        board.ok(board.judge("batch-result", "failed"))  # one fault that is not a known one

        number = board.batch(("a_test", None, "red", "green"))
        tip = board.git("rev-parse", "HEAD")
        board.heard()
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--ticket", open_one))
        said = board.judge("batch-result", "failed").get("refused", "")
        check("record it as passed" in said, ("nothing holds it back", said))
        board.ok(board.judge("batch-result", "passed"))
        told = [text for role, text in board.of_batches() if role == "director"]
        check(told == [f"TEST BATCH PASSED, WITH KNOWN FAULTS: Offer {tip[:12]}. Batch {number}: a_test ({open_one})"], told)

        board.finished("main")
        board.batch(("a_test", None, "red", "green"))
        heard = [text for role, text in board.of_batches() if role == "detective"]
        check(len(heard) == 2 and f"a_test (known, not new: {open_one})" in heard[1], heard)
    finally:
        shut(board)


HEAD = "TEST BATCH PASSED, WITH KNOWN FAULTS: "
REST = ", see `ticket-board-read batches`"
TEXT = ("--title", "It fails now and then", "--body", "How it shows.")


def of_director(board: Judged) -> list[str]:
    # Without what the listener adds to one it had to hold.
    return [re.sub(r" \(held [^)]*\)$", "", text) for role, text in board.of_batches() if role == "director"]


def numbered(board: Judged, ticket: str) -> str:
    """An open ticket with an id as long as this project's, built by an implementer."""
    rig.fixture.seed_postgres_ticket(board.admin, ticket, title=ticket, state="analysis", assignee="director", commit_exempt=True)
    board.ok(board.act(ticket, "route", "director", state="in_progress", assignee="ops"))
    return ticket


def passed_with(board: Judged, *suites: str) -> str:
    """The Detective records the batch as passed; the whole of what the Director is told."""
    board.ok(board.judge("batch-result", "passed"))
    told = of_director(board)
    check(len(told) == 1 and len(told[0]) <= 200 and told[0].startswith(HEAD), told)
    return told[0]


def notice(cluster, root: Path) -> None:
    """One line of 200 characters: each suite with its ticket where they fit, else how many more; what is to be routed."""
    board = Judged(cluster, "notice", root)
    try:
        passed_before(board)
        named = numbered(board, "SYRD-1249")
        board.finished("app")
        board.heard()
        number = board.batch(("claude_real_cli_stop_test", None, "red", "green"), ("release_smoke_test", None, "red", "green"))
        tip = board.git("rev-parse", "HEAD")
        board.heard()
        board.ok(board.judge("batch-judge", "claude_real_cli_stop_test", "--fault", "product", "--ticket", named))
        board.ok(board.judge("batch-judge", "release_smoke_test", "--fault", "test"))
        filed = board.ok(board.judge("batch-ticket", "release_smoke_test", *TEXT))["ticket"]["ticket"]
        check(len(filed) >= 8, ("ids about as long as ours", filed))
        said = passed_with(board)
        check(said == f"{HEAD}Offer {tip[:12]}. Route {filed}. Batch {number}: claude_real_cli_stop_test ({named}), "
                      f"release_smoke_test ({filed})", ("both fit, and only what has no implementer is to be routed", said))

        # Six do not fit: as many as do, each with its ticket whole, and how many more there are.
        board.finished("app")
        names = [f"some_quite_long_suite_name_{n}_board_test" for n in range(6)]
        number = board.batch(*[(name, None, "red", "green") for name in names])
        tip = board.git("rev-parse", "HEAD")
        board.heard()
        for name in names:
            board.ok(board.judge("batch-judge", name, "--fault", "product", "--ticket", named))
        said = passed_with(board)
        shown = [name for name in names if f"{name} ({named})" in said]
        listed = ", ".join(f"{name} ({named})" for name in shown)
        check(shown == names[:len(shown)] and 0 < len(shown) < 6
              and said == f"{HEAD}Offer {tip[:12]}. Batch {number}: {listed} and {6 - len(shown)} more{REST}", (len(said), said))
        check(len(said) + len(f", {names[len(shown)]} ({named})") > 200, ("no more would have fitted", said))

        # A ticket fixed after what is tested, and one parked in the backlog, have no implementer and are not to be routed.
        board.finished("app")
        later, parked = "SYRD-1260", "SYRD-1261"
        rig.fixture.seed_postgres_ticket(board.admin, later, title=later, state="director_review", assignee="director",
                                         audit_signoff=True)
        rig.fixture.seed_postgres_ticket(board.admin, parked, title=parked, state="analysis", assignee="director", commit_exempt=True)
        board.ok(board.act(parked, "defer", "director"))
        number = board.batch(("parked_test", None, "red", "green"), ("release_smoke_test", None, "red", "green"))
        tip = board.git("rev-parse", "HEAD")
        board.heard()
        board.close(later, commit=board.commit("fixed after what was tested"))
        board.sql("BEGIN; SET LOCAL session_replication_role = replica; "
                  f"UPDATE ticket_board.tickets SET assignee = 'unassigned' WHERE id = '{later}'; COMMIT;")
        board.ok(board.judge("batch-judge", "parked_test", "--fault", "test", "--ticket", parked))
        board.ok(board.judge("batch-judge", "release_smoke_test", "--fault", "test", "--ticket", later))
        said = passed_with(board)
        check(said == f"{HEAD}Offer {tip[:12]}. Batch {number}: parked_test ({parked}), release_smoke_test ({later})", said)
    finally:
        shut(board)


def undo(cluster, root: Path) -> None:
    """A recommendation to undo a commit reaches the Director from a batch that passed, before the suites."""
    board = Judged(cluster, "undo", root)
    try:
        one, two = board.finished("main"), board.finished("app")
        board.passed(board.git("rev-parse", "HEAD"))
        board.finished("main")
        board.heard()
        number = board.batch(("a_test", board.built[one], "red", "green"))
        tip = board.git("rev-parse", "HEAD")
        board.heard()
        board.ok(board.judge("batch-judge", "a_test", "--fault", "product", "--commit", "same"))
        filed = board.ok(board.judge("batch-ticket", "a_test", *TEXT, "--undo", "it loses data"))["ticket"]["ticket"]
        said = passed_with(board)
        check(said == f"{HEAD}decide whether to undo {board.built[one][:12]} of {one} (recommended). Offer {tip[:12]}. "
                      f"Batch {number}: a_test ({filed})", said)

        def told_again(number: int) -> str:
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            queued = board.sql(f"SELECT ticket_board.tell_test_batch_result({number});")
            return board.sql(f"SELECT message FROM ticket_board.ticket_notification_queue WHERE id = {queued};")

        # The cause corrected (SYRD-1254): still the commit it was recommended for, called the earlier one.
        board.ok(board.write("set-caused-by", filed, "--by", two))
        said = told_again(number)
        check(said.startswith(f"{HEAD}decide whether to undo {board.built[one][:12]} (the earlier commit; cause now "
                              f"{board.built[two][:12]}) (recommended). Offer {tip[:12]}. "), said)
        board.ok(board.write("set-caused-by", filed, "--by", one))

        # The most it has to say: two commits to undo, three repairs to route, long names. All that is asked stays whole.
        board.finished("main")
        names = [f"some_quite_long_suite_name_{n}_board_test" for n in range(5)]
        number = board.batch(*[(name, board.built[commit] if commit else None, "red", "green")
                               for name, commit in zip(names, (one, two, None, None, None))])
        tip = board.git("rev-parse", "HEAD")
        board.heard()
        for name, commit in zip(names, (one, two, None, None, None)):
            board.ok(board.judge("batch-judge", name, "--fault", "product", *(["--commit", "same"] if commit else [])))
            board.ok(board.judge("batch-ticket", name, *TEXT, *(["--undo", "it loses data"] if commit else [])))
        said = passed_with(board)
        check(said == f"{HEAD}decide whether to undo 2 commits (recommended). Offer {tip[:12]}. Route 3 repairs. "
                      f"Batch {number}: 5 suites{REST}", (len(said), said))
        # Several are counted, not named: that a cause changed since is said with the count.
        of_one = next(r["ticket"] for r in board.record()["batches"][0]["repairs"] if r["cause"] == one)
        board.ok(board.write("set-caused-by", of_one, "--clear"))
        said = told_again(number)
        check(said.startswith(f"{HEAD}decide whether to undo 2 commits, a cause changed since (recommended). Offer {tip[:12]}. "
                              f"Route 3 repairs. Batch {number}: "), (len(said), said))
    finally:
        shut(board)


PARTS = {part.__name__: part for part in (known, refused, without_base, detective, notice, undo)}


def main() -> int:
    for name in [name for name in os.environ if name.startswith(rig.PANE_ENV_PREFIXES)]:
        del os.environ[name]
    chosen = [PARTS[name] for name in sys.argv[1:]] or list(PARTS.values())
    with temporary_cluster(prefix="s1265", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="syrd1265.") as tmp:
        os.environ["TICKET_BOARD_PANE_STATE_DIR"] = tmp
        rig.build_board(cluster, judged_rig.TEMPLATE)
        rig.build_board = judged_rig.copied_board
        for part in chosen:
            began = time.monotonic()
            part(cluster, Path(tmp))
            print(f"ok {part.__name__} ({time.monotonic() - began:.0f}s)", flush=True)
    print(f"batch_known_faults_board_test: {batches.CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
