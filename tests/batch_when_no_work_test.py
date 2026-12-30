#!/usr/bin/env python3
"""SYRD-1244: a test batch is also due when at least one ticket is finished and nothing is left to work on.

Production-built boards, the real HTTP server, the real listener and the real command-line clients, as in
`test_batches_board_test`; the program that runs batches as in `test_batch_runs_board_test`. Nothing waits ten minutes:
`age` moves everything the board has written down that far into the past.

Each part has a board of its own; name parts on the command line to run only those.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import fixture_processes  # noqa: E402
import test_batches_board_test as record  # noqa: E402  (isolates the tmux bus)
import test_batch_runs_board_test as runs  # noqa: E402
from test_batches_board_test import Batches, Board, check, fixture, rig  # noqa: E402
from scripts.ticket_board import batch_runs, schema_compatibility  # noqa: E402
from schema_function_drift import assert_no_drift, owning_migration  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

MIGRATION = next((ROOT / "scripts/ticket_board/migrations").glob("pgu*_syrd1244_batch_when_no_work.sql"))
WORDS = "Nothing left to work on; Done: "


def age(board: Batches, minutes: float) -> None:
    """That many minutes pass, with nothing happening in them."""
    past = f"interval '{minutes * 60} seconds'"
    board.sql("BEGIN; SET LOCAL session_replication_role = replica; "
              f"UPDATE ticket_board.test_batch_state SET idle_since = idle_since - {past}, on_since = on_since - {past}, "
              f"counting_since = counting_since - {past}; "
              f"UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = entered_current_state_at - {past}; "
              f"UPDATE ticket_board.work_pauses SET began_at = began_at - {past}, ended_at = ended_at - {past}; "
              f"UPDATE ticket_board.test_batch_tickets SET done_at = done_at - {past}; COMMIT;")


def put(board: Batches, state: str, assignee: str, **more) -> str:
    board.number += 1
    ticket = f"PGU-{board.number}"
    fixture.seed_postgres_ticket(board.admin, ticket, title=ticket, state=state, assignee=assignee, **more)
    return ticket


def block(board: Batches, ticket: str, *by: str) -> str:
    board.ok(board.act(ticket, "set_blockers", "director", blocked_by=list(by), blocked_reason="waits" if by else ""))
    return ticket


def away(board: Batches, ticket: str) -> None:
    board.ok(board.act(ticket, "force_move", "director", state="cancelled", assignee="unassigned", reason="not needed"))


def idle(board: Batches) -> bool:
    """Whether the listener's passes see that nothing is left to work on."""
    check(board.told() == [], "and nothing is told yet")
    return board.record()["idle_since"] is not None


def told_once(cluster, root: Path) -> None:
    board = Batches(cluster, "once", root)
    try:
        board.passed(board.base_commit)
        check(idle(board), "an empty board has nothing to work on")
        age(board, 600)
        check(board.told() == [] and not board.record()["due"], "nothing finished since the last batch: none, however long")
        one, two = board.close(), board.close()
        check(board.told() == [], "not at once")
        age(board, 9.5)
        check(board.told() == [] and not board.record()["due"], "nor before ten minutes")
        age(board, 1)
        told = board.told()
        check(len(told) == 1 and f"{WORDS}{one}, {two}." in told[0], ("one notice: why, and the two tickets", told))
        check(f"compared with {board.base_commit[:12]}" in told[0] and len(told[0]) <= 200, ("the base, and all of it typed", told))
        check(board.record()["due_reason"] == "no_work", board.record()["due_reason"])
        line = board.read("director").splitlines()[0]
        check("due (2 tickets Done since the last was started, nothing left to work on)" in line, line)
        check("2 of 5 -- a batch is DUE: nothing left to work on" in board.read("batches"), board.read("batches"))
        age(board, 600)
        check(board.told() == [], "none again later")
        three = board.close()
        age(board, 11)
        check(board.told() == [], "nor for one more ticket: once per batch")
        started = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))["test_batch"]
        check(started["reason"] == "no_work" and [t["id"] for t in started["tickets"]] == [one, two, three]
              and started["base"] == board.base_commit, ("the record says why", started))
        check("(nothing left to work on)" in board.read("batches"), board.read("batches"))
        # A batch that runs is not told to be replaced; nor one that is still to be judged.
        four = board.close()
        age(board, 11)
        check(board.told() == [] and not board.record()["due"], "not beside a batch that runs")
        board.ok(board.write("batch-failure", "a_test"))
        board.ok(board.write("batch-result", "to-judge"))
        age(board, 11)
        check(board.told() == [], "nor beside one to be judged")
        board.ok(board.write("batch-judge", "a_test", "--fault", "surroundings"))
        board.ok(board.write("batch-result", "passed"))
        told = board.told()
        check(len(told) == 1 and f"{WORDS}{four}." in told[0], ("after it, for what was finished meanwhile", told))
        given = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD"), "--reason", "no-work"))["test_batch"]
        check(given["reason"] == "no_work", ("the reason can be given too", given))
        board.ok(board.write("batch-result", "passed"))
        started = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))["test_batch"]
        check(started["reason"] == "by_hand", ("what the Director was told is over with that batch", started))
        # Enough tickets: due by their number, whatever is left.
        put(board, "audit", "audit")
        for _ in range(5):
            board.close()
        told = board.told()
        check(len(told) == 1 and " 5 Done: " in told[0] and board.record()["due_reason"] == "due", ("the number comes first", told))
    finally:
        Board.close(board)


def each_stage(cluster, root: Path) -> None:
    board = Batches(cluster, "stages", root)
    try:
        board.passed(board.base_commit)
        board.close(), board.close()
        check(idle(board), "finished tickets are no work")
        # Each of these by itself is something somebody could work on.
        for state, assignee in (("analysis", "director"), ("analysis", "unassigned"), ("in_progress", "main"), ("inspection", "inspector"),
                                ("audit", "audit"), ("dat", "director"), ("user_feedback", "director"), ("director_review", "director")):
            ticket = put(board, state, assignee)
            check(not idle(board), ("left to work on", state, assignee))
            age(board, 60)
            check(board.told() == [] and not board.record()["due"], ("so no batch is due", state, assignee))
            away(board, ticket)
            check(idle(board), ("and none after it", state))
    finally:
        Board.close(board)


def what_is_left(cluster, root: Path) -> None:
    # A backlog may be declared as a stage of kind draft, as the example's is, or system.
    stages = [{**stage, "kind": "system"} if stage["name"] == "backlog" else stage for stage in record.example(False)["stages"]]
    board = Batches(cluster, "left", root, user_waits=["audit"], stages=stages)
    try:
        board.passed(board.base_commit)
        one, two = board.close(), board.close()
        active = put(board, "in_progress", "app")
        waiting = put(board, "in_progress", "app")
        check(not idle(board), "two in one queue")
        block(board, active, "operator:eric")
        check(not idle(board), "the second one waits in the queue, unblocked")
        block(board, waiting, active)
        check(idle(board), "one waits for a person, the other for it")
        board.ok(board.act(active, "release_external_blocker", "director", ref="operator:eric", reason="done"))
        check(not idle(board), "the first is free: work")
        board.ok(board.act(active, "request_dependency", "app", role="director", reason="which one?"))
        check(not idle(board), "one that waits for another role is work, that role's")
        block(board, active, "other:XY-1")
        check(idle(board), "work on another board")
        asked = put(board, "audit", "audit")
        check(not idle(board), "Audit's")
        board.ok(board.act(asked, "await_user", "director", reason="Only the User can approve it.", request="Approve it."))
        check(idle(board), "in its stage, but waiting for the User")
        # None of these, all at once, is.
        backlog = put(board, "backlog", "unassigned", parked=True)
        put(board, "backlog", "unassigned")
        put(board, "draft", "director")
        put(board, "in_progress", "ops", parked=True)
        put(board, "user_review", "user", audit_signoff=True, needs_user_signoff=True)
        block(board, put(board, "audit", "audit"), backlog)
        held = put(board, "in_progress", "main")
        board.ok(board.act(held, "set_manually_controlled", "director", manually_controlled=True))
        check(idle(board), "backlog, a draft, the User's review, one blocked by the backlog, one the Director holds")
        board.ok(board.act(held, "set_manually_controlled", "director", manually_controlled=False))
        check(not idle(board), "the hold ends: work")
        board.ok(board.act(held, "set_manually_controlled", "director", manually_controlled=True))
        check(idle(board), "held again")
        age(board, 11)
        told = board.told()
        check(len(told) == 1 and f"{WORDS}{one}, {two}." in told[0], ("one notice with all of those there", told))
    finally:
        Board.close(board)


def comes_and_goes(cluster, root: Path) -> None:
    board = Batches(cluster, "comes", root)
    try:
        board.passed(board.base_commit)
        done = [board.close()]
        check(idle(board), "nothing left")
        age(board, 8)
        ticket = put(board, "in_progress", "main")
        check(not idle(board), "a ticket arrives and is taken up")
        age(board, 8)
        check(board.told() == [], "none while it is worked on")
        block(board, ticket, "operator:eric")
        check(idle(board), "the work runs out again")
        age(board, 8)
        check(board.told() == [], "and the ten minutes begin then")
        # One that arrives when they are over, before the listener's next pass.
        age(board, 3)
        late = put(board, "audit", "audit")
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            check(conn.execute("SELECT ticket_board.note_test_batch_due()").fetchone()[0] is None, "asked again as it is told")
        check(not idle(board), "and seen")
        # One that came and was finished while no listener looked.
        away(board, late)
        check(idle(board), "idle again")
        age(board, 60)
        done.append(board.close())
        check(board.told() == [], "ten minutes since the last ticket was finished, too")
        age(board, 11)
        told = board.told()
        check(len(told) == 1 and f"{WORDS}{', '.join(done)}." in told[0], told)
    finally:
        Board.close(board)


def paused_and_off(cluster, root: Path) -> None:
    board = Batches(cluster, "pause", root)
    try:
        board.passed(board.base_commit)
        one = board.close()
        check(idle(board), "nothing left")
        age(board, 6)
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        age(board, 60)
        check(board.told() == [] and not board.record()["due"], "time while work is paused does not count")
        board.ok(board.write("resume-work", "--reason", "x"))
        check(board.told() == [], "so nothing at once after the resume")
        age(board, 5)
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        check(board.told() == [] and board.record()["due"] and board.record()["due_told_at"] is None, "due, and not told while work is paused")
        board.ok(board.write("resume-work", "--reason", "x"))
        told = board.told()
        check(len(told) == 1 and one in told[0] and board.told() == [], ("once after the resume", told))
        # Batch testing turned off and on again: what went before counts for nothing.
        served = board.app.workflow_document()
        off = {key: value for key, value in served["document"].items() if key != "batch_testing"}
        board.app.apply_workflow(off, expected_revision=served["revision"], dry_run=False, caller_role="director")
        check(not idle(board) and not board.record()["due"], "turned off nothing is kept")
        board.app.apply_workflow({**off, "batch_testing": {"every": 5}}, expected_revision=board.app.workflow_document()["revision"],
                                 dry_run=False, caller_role="director")
        check(idle(board), "turned on again it looks anew")
        age(board, 60)
        check(board.told() == [], "nothing was finished since")
        two = board.close()
        age(board, 11)
        told = board.told()
        check(len(told) == 1 and f"{WORDS}{two}" in told[0] and one not in told[0], told)
    finally:
        Board.close(board)


def by_the_program(cluster, root: Path) -> None:
    """Where a program runs the batches it starts by itself, and what comes in meanwhile does not stop it."""
    board = runs.Runs(cluster, "program", root)
    try:
        board.passed(board.base_commit)
        held = root / "hold"
        held.touch()
        tip = board.change("slow", fine=f"while [ -e {held} ]; do sleep 0.1; done\n")
        one, two = board.close(), board.close(commit=tip)
        board.quiet()
        age(board, 9)
        board.quiet()
        check(board.asked() == [], "nothing before ten minutes")
        age(board, 2)
        told = board.passes(lambda: board.state(2) == "running")
        batch = board.batch(2)
        check(batch["reason"] == "no_work" and batch["by_program"] and [t["id"] for t in batch["tickets"]] == [one, two]
              and batch["base"] == board.batch(1)["commit"], ("started by itself", batch))
        three = put(board, "audit", "audit")
        board.quiet()
        check(board.state(2) == "running" and len(board.asked()) == 1, "a ticket that comes in does not stop it")
        held.unlink()
        told += board.passes(board.over(2))
        check(board.state(2) == "passed" and len(told) == 1 and told[0].startswith("TEST BATCH PASSED"), ("the result is all that is told", told))
        away(board, three)
        board.quiet()
        age(board, 600)
        board.quiet()
        check(len(board.asked()) == 1 and board.told() == [], "nothing finished since: none")
        # Where it cannot start one, the Director is told as on a project without a program.
        four = board.close()
        board.environ["XDG_RUNTIME_DIR"] = str(root)
        check(board.told() == [], "not at once")
        age(board, 11)
        told = board.told()
        check(len(told) == 1 and f"{WORDS}{four}." in told[0] and len(board.asked()) == 1, told)
    finally:
        board.shut()


def left_out(cluster, root: Path) -> None:
    """The program: a finished ticket that a batch of main leaves out makes no batch due, over any number of passes."""
    board = runs.Runs(cluster, "left_out", root)
    try:
        board.passed(board.base_commit)
        tip = board.commit("main")
        board.git("checkout", "-q", "-b", "side")
        side = board.commit("not merged")
        board.git("checkout", "-q", "main")
        one = board.close(commit=side)
        board.quiet()
        age(board, 11)
        board.quiet(8)
        check(board.asked() == [] and board.told() == [] and not board.record()["due"], ("no batch would cover it", board.read("batches")))
        check(board.fetched, "main is fetched again meanwhile")
        shown = board.read("batches")
        check(f"not in main as the board's copy of the repository has it: {one}." in shown and "started: 0 of 5" in shown
              and "last one that passed: nothing" in shown, shown)
        # With one that main has, a batch of that one, and then none again.
        two = board.close(commit=tip)
        age(board, 11)
        board.passes(board.over(2))
        check([t["id"] for t in board.batch(2)["tickets"]] == [two] and board.state(2) == "passed", board.batch(2))
        for _ in range(3):
            age(board, 11)
            board.quiet()
        check(len(board.asked()) == 1, "one batch, not one after another")
        # By the number it is the same: five that main does not have.
        board.git("checkout", "-q", "side")
        more = [board.close() for _ in range(4)]
        board.git("checkout", "-q", "main")
        put(board, "audit", "audit")
        board.quiet(6)
        check(len(board.asked()) == 1 and board.record()["ahead"] == [one, *more], ("five left out are not five", board.record()["ahead"]))
        board.git("merge", "-q", "--no-edit", "side")
        board.passes(board.over(3))
        check([t["id"] for t in board.batch(3)["tickets"]] == [one, *more] and board.batch(3)["reason"] == "due", ("main has them: due", board.batch(3)))
        board.quiet()
        check(len(board.asked()) == 2 and board.record()["ahead"] == [], "and that is all")
    finally:
        board.shut()


def main_behind(cluster, root: Path) -> None:
    """The program: main as the board's copy has it is old, because a fetch failed."""
    board = runs.Runs(cluster, "behind", root)
    try:
        board.passed(board.base_commit)
        board.git("update-ref", "refs/remotes/origin/main", "HEAD")
        one = board.close()
        board.quiet()
        age(board, 11)
        board.quiet(8)
        check(board.asked() == [], "no batch of the old commit")
        board.fetch = lambda: board.git("update-ref", "refs/remotes/origin/main", "main")
        board.passes(board.over(2))
        batch = board.batch(2)
        check([t["id"] for t in batch["tickets"]] == [one] and batch["commit"] == board.git("rev-parse", "main")
              and batch["reason"] == "no_work", ("the fetch works again: one, with the ticket", batch))
        age(board, 11)
        board.quiet(6)
        check(len(board.asked()) == 1, "and no other")
    finally:
        board.shut()


def left_out_by_hand(cluster, root: Path) -> None:
    """The Director runs the batches: the same ticket brings no notice, however many batches pass."""
    board = Batches(cluster, "hand", root)
    asked: list = []
    try:
        with mock.patch.object(batch_runs.commit_refresh, "ask", asked.append):
            board.passed(board.base_commit)
            tip = board.commit("main")
            board.git("checkout", "-q", "-b", "side")
            side = board.commit("not merged")
            board.git("checkout", "-q", "main")
            one = board.close(commit=side)
            check(board.told() == [], "not at once")
            age(board, 11)
            check(board.told() == [] and "Test batch" not in board.read("director"), "a batch would leave it out")
            two = board.close(commit=tip)
            age(board, 11)
            told = board.told()
            check(len(told) == 1 and f"{WORDS}{two}." in told[0], ("told of the one a batch covers, and of no other", told))
            check("due (1 ticket Done" in board.read("director").splitlines()[0], board.read("director").splitlines()[0])
            for _ in range(3):
                answer = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "main")))
                check(answer["left_out"] == [one], answer)
                board.ok(board.write("batch-result", "passed"))
                age(board, 11)
                check(board.told() == [], "and not again after it")
            check(len(asked) == 1, ("fetched again once in five minutes", len(asked)))
            board.git("merge", "-q", "--no-edit", "side")
            told = board.told()
            check(len(told) == 1 and f"{WORDS}{one}." in told[0], ("main has it: told", told))
            answer = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "main")))
            check([t["id"] for t in answer["test_batch"]["tickets"]] == [one] and answer["left_out"] == [], answer)
            board.ok(board.write("batch-result", "passed"))
            age(board, 11)
            check(board.told() == [], "and it is over")
            # Closed again with a commit main has, it counts, whatever was noted of the other one.
            board.git("checkout", "-q", "-b", "other")
            three = board.close()
            board.git("checkout", "-q", "main")
            age(board, 11)
            check(board.told() == [] and board.record()["ahead"] == [three], board.record()["ahead"])
            board.reopen(three)
            board.close(three, commit=board.commit("again"))
            check(board.record()["ahead"] == [], "what was noted is of the commit, not of the ticket")
            age(board, 11)
            told = board.told()
            check(len(told) == 1 and f"{WORDS}{three}." in told[0], told)
    finally:
        Board.close(board)


def told_before(cluster, root: Path) -> None:
    """The Director was told by the release before, and starts the batch after the upgrade."""
    with mock.patch.object(rig, "migrate", lambda *_a, **_k: None):
        board = Batches(cluster, "told_before", root, before=older(root))
    try:
        board.passed(board.base_commit)
        for _ in range(5):
            board.close()
        check(len(board.told()) == 1, "told, by the old functions and this listener")
        number = schema_compatibility.migration_number
        later = sorted((path for path in MIGRATION.parent.glob("pgu*.sql") if number(path.name) >= number(MIGRATION.name)), key=lambda path: number(path.name))
        for part in (*later, ROOT / "scripts/ticket_board/rbac.sql"):
            fixture.psql(board.admin, part.read_text())
        check(board.told() == [], "not told again")
        started = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))["test_batch"]
        check(started["reason"] == "due", started)
    finally:
        Board.close(board)


def older(root: Path) -> Path:
    kept, record.MIGRATION = record.MIGRATION, MIGRATION
    try:
        return record.release_before(root)
    finally:
        record.MIGRATION = kept


def upgraded(cluster, root: Path) -> None:
    """The same on a board of the release before, whose functions are the migration's."""
    before = older(root)
    alone = rig.build_board(cluster, "alone", before=before)
    fixture.psql(alone, MIGRATION.read_text())  # by itself: rbac.sql, which an upgrade runs after it, would hide a grant left open
    check(fixture.psql(alone, "SELECT string_agg(proname, ' ') FROM pg_proc WHERE pronamespace = 'ticket_board'::regnamespace AND proname ~ 'test_batch' "
                              "AND has_function_privilege('public', oid, 'EXECUTE');").strip() == "", "none of its functions is everybody's")
    check(fixture.psql(alone, "SELECT has_function_privilege('ticket_board_listener', 'ticket_board.note_test_batch_ahead(jsonb)', 'EXECUTE');").strip() == "t",
          "and the listener has its new one")
    board = Batches(cluster, "older", root, before=before)
    try:
        board.passed(board.base_commit)
        one, two = board.close(), board.close()
        ticket = put(board, "audit", "audit")
        check(not idle(board), "one still in Audit")
        age(board, 60)
        check(board.told() == [], "none")
        away(board, ticket)
        put(board, "backlog", "unassigned", parked=True)
        check(idle(board), "nothing left")
        age(board, 11)
        told = board.told()
        check(len(told) == 1 and f"{WORDS}{one}, {two}." in told[0] and board.told() == [], told)
        started = board.ok(board.write("batch-start", "--commit", board.git("rev-parse", "HEAD")))["test_batch"]
        check(started["reason"] == "no_work", started)
        for role in ("director", "audit"):
            for call in ("test_batch_work_left()", "test_batch_due_reason()", "test_batch_counted()", "test_batch_run_state()", "note_test_batch_ahead('{}')"):
                check("permission denied" in board.as_role_sql(role, f"SELECT ticket_board.{call}").get("refused", ""), (role, call))
    finally:
        Board.close(board)
    for name in ("test_batch_work_left", "test_batch_due_reason", "test_batch_counted", "note_test_batch_ahead", "start_test_batch", "note_test_batch_due", "next_test_batch_run",
                 "test_batch_run_state", "test_batch_status"):
        assert_no_drift(name)
        # SYRD-1248 and SYRD-1301 replaced one of them in place since (batch_commit_coverage_test).
        owner = "pgu1176_syrd1301_batch_commit_coverage.sql" if name == "test_batch_run_state" else MIGRATION.name
        check(owning_migration(name).name == owner, name)
    said = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'test_batches_reason_check';"
    fresh = rig.build_board(cluster, "fresh")
    check(board.sql(said) == fixture.psql(fresh, said).strip() != "", "and the same reasons")


PARTS = {part.__name__: part for part in (told_once, each_stage, what_is_left, comes_and_goes, paused_and_off, by_the_program,
                                            left_out, main_behind, left_out_by_hand, told_before, upgraded)}


def main() -> int:
    for name in [name for name in os.environ if name.startswith(rig.PANE_ENV_PREFIXES)]:
        del os.environ[name]
    with temporary_cluster(prefix="s1244", shutdown="immediate") as cluster:
        for name in sys.argv[1:] or list(PARTS):
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="syrd1244.") as tmp, fixture_processes.owned(tmp):
                os.environ["TICKET_BOARD_PANE_STATE_DIR"] = tmp
                PARTS[name](cluster, Path(tmp))
            print(f"ok {name} ({time.monotonic() - started:.0f}s)", flush=True)
    print(f"batch_when_no_work_test: {record.CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
