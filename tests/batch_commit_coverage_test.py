#!/usr/bin/env python3
"""SYRD-1301: tickets closed after a batch starts whose commit is already in that batch's commit are covered by it,
and no due batch runs on a commit a finished batch has already judged.

Production-built boards, the real HTTP server, the real listener and the real command-line clients, as in
`test_batches_board_test` and `test_batch_runs_board_test`.

Each part has a board of its own; name parts on the command line to run only those.
"""

from __future__ import annotations

import os
import signal
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import batch_when_no_work_test as no_work  # noqa: E402
import fixture_processes  # noqa: E402
import test_batches_board_test as record  # noqa: E402  (isolates the tmux bus)
import test_batch_runs_board_test as runs  # noqa: E402
from test_batches_board_test import Batches, Board, check, rig  # noqa: E402
from schema_function_drift import assert_no_drift, owning_migration  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

MIGRATION = next((ROOT / "scripts/ticket_board/migrations").glob("pgu*_syrd1301_batch_commit_coverage.sql"), None)


def mid_round_same_commit(cluster, root: Path) -> None:
    """Exact SYRD-1301 scenario: one merge commit C carries 14 tickets; batch starts after 7, remaining 7 close on C."""
    board = runs.Runs(cluster, "same_commit", root, every=5)
    try:
        board.passed(board.base_commit)
        held = root / "hold"
        held.touch()
        merge_c = board.change("round merge", fine=f"while [ -e {held} ]; do sleep 0.1; done\n")
        first = [board.close(commit=merge_c) for _ in range(7)]
        board.passes(lambda: board.state(2) == "running")
        check([t["id"] for t in board.batch(2)["tickets"]] == first, ("batch 2 starts covering first 7", board.batch(2)))
        rest = [board.close(commit=merge_c) for _ in range(7)]
        # Immediately (before even a listener pass): exact-commit trigger attaches all 7 to batch 2.
        rec = board.record()
        check(rec["since_started"] == [] and not rec["due"], ("no bogus due state", rec["since_started"], rec["due"]))
        check([t["id"] for t in rec["open"]["tickets"]] == [*first, *rest], ("open batch covers all 14", rec["open"]["tickets"]))
        shown = board.read("batches")
        check("Done since the last batch was started: 0 of 5" in shown and "DUE" not in shown, shown)
        held.unlink()
        told = board.passes(board.over(2))
        check(board.state(2) == "passed", board.batch(2))
        check(len(told) == 1 and "14 tickets" in told[0], ("pass notice counts all 14", told))
        check(board.record()["since_started"] == [] and board.record()["since_passed"] == [], board.record())
        board.quiet(5)
        check(len(board.asked()) == 1, ("no duplicate batch 3 on C", board.asked()))
    finally:
        board.shut()


def mid_round_ancestor_commits(cluster, root: Path) -> None:
    """Tickets closed after batch start with individual commits that are ancestors of the open batch's commit."""
    board = runs.Runs(cluster, "ancestors", root, every=5)
    try:
        board.passed(board.base_commit)
        held = root / "hold"
        held.touch()
        commits = [board.commit(f"ticket-{i}") for i in range(1, 11)]
        merge_m = board.change("round tip", fine=f"while [ -e {held} ]; do sleep 0.1; done\n")
        first = [board.close(commit=c) for c in commits[:5]]
        board.passes(lambda: board.state(2) == "running")
        check(board.batch(2)["commit"] == merge_m and [t["id"] for t in board.batch(2)["tickets"]] == first, board.batch(2))
        rest = [board.close(commit=c) for c in commits[5:]]
        # A ticket on a commit AFTER merge_m must NOT be absorbed into batch 2.
        after = board.commit("later")
        later_ticket = board.close(commit=after)
        board.quiet(3)
        rec = board.record()
        check([t["id"] for t in rec["open"]["tickets"]] == [*first, *rest], ("ancestors absorbed, later left out", rec["open"]["tickets"]))
        check(rec["since_started"] == [later_ticket] and not rec["due"], ("only later counts", rec["since_started"], rec["due"]))
        held.unlink()
        board.passes(board.over(2))
        check(board.state(2) == "passed", board.batch(2))
        check(board.record()["since_started"] == [later_ticket] and board.record()["since_passed"] == [later_ticket], board.record())
        board.quiet(3)
        check(len(board.asked()) == 1, ("only 1 ticket left, no batch 3", board.asked()))
    finally:
        board.shut()


def closed_after_finished_batch(cluster, root: Path) -> None:
    """Tickets closed after a passed or failed batch whose commit is already in that batch's commit."""
    board = runs.Runs(cluster, "after_finish", root, every=5)
    try:
        a1 = board.commit("ancestor-1")
        c1 = board.commit("tip-1")
        board.passed(c1)
        # Closed after batch 1 passed: exact match C1 and ancestor A1.
        t_exact = board.close(commit=c1)
        check(board.record()["since_started"] == [] and board.record()["since_passed"] == [], "exact match on passed batch")
        t_anc = board.close(commit=a1)
        board.quiet(2)
        check(board.record()["since_started"] == [] and board.record()["since_passed"] == [], ("ancestor on passed batch", board.record()))
        check([t["id"] for t in board.batch(1)["tickets"]] == [t_exact, t_anc], board.batch(1)["tickets"])
        no_work.age(board, 15)
        board.quiet(3)
        check(board.asked() == [] and not board.record()["due"], "no no_work batch on already-passed commit")

        # Now a failed batch (not cut_short) on C2.
        a2 = board.commit("ancestor-2")
        c2 = board.change("broken-2", value="bad\n", fine='[ "$(cat value)" = "ok" ]\n')
        board.ok(board.write("batch-start", "--commit", c2))
        board.ok(board.write("batch-failure", "fine", "--run", f"red@{c2}", "--blamed", c2))
        board.ok(board.write("batch-judge", "fine", "--fault", "product", "--commit", "same"))
        board.ok(board.write("batch-result", "failed", "--note", "broken"))
        f_exact = board.close(commit=c2)
        f_anc = board.close(commit=a2)
        board.quiet(2)
        rec = board.record()
        check(rec["since_started"] == [] and not rec["due"], ("failed batch absorbs from since_started", rec["since_started"]))
        check(rec["since_passed"] == [f_exact, f_anc], ("but keeps in since_passed for next batch", rec["since_passed"]))
        no_work.age(board, 15)
        board.quiet(3)
        check(board.asked() == [], "no duplicate batch on already-failed commit")

        # While batch 3 runs on C3 (descendant of C2), a ticket closed with C2 (exact match to failed batch 2)
        # is immediately out of since_started, and on the next listener pass is also attached to open batch 3.
        held = root / "hold"
        held.touch()
        c3 = board.change("fix-3", value="ok\n", fine=f'while [ -e {held} ]; do sleep 0.1; done; [ "$(cat value)" = "ok" ]\n')
        board.ok(board.write("batch-run", "--commit", c3))
        board.passes(lambda: board.state(3) == "running")
        late_on_c2 = board.close(commit=c2)
        check(board.record()["since_started"] == [], "immediately out of since_started via failed batch 2")
        board.quiet(2)
        check(late_on_c2 in [t["id"] for t in board.batch(3)["tickets"]], ("listener also attaches to open batch 3", board.batch(3)["tickets"]))
        held.unlink()
        board.passes(board.over(3))
        check(board.state(3) == "passed", board.batch(3))
        check(board.record()["since_passed"] == [], ("leaves since_passed once batch 3 passes", board.record()["since_passed"]))
    finally:
        board.shut()


def never_due_on_judged_commit(cluster, root: Path) -> None:
    """No due batch runs on a commit a finished batch has already judged, while explicit batch-run still works;
    `batches` and `director` say why none starts until main moves (SYRD-1326)."""
    board = runs.Runs(cluster, "judged", root, every=2)
    try:
        c1 = board.commit("c1")
        board.passed(c1)
        # Nothing pending / not due: as today.
        check(board.record()["judged_hold"] is None and "waits for main to move" not in board.read("batches"),
              "nothing pending: no hold line")
        # Two tickets with commits from another repository (unknown to main's git repo: neither absorbed nor ahead).
        unknown_a, unknown_b = "a" * 40, "b" * 40
        board.app._validate_commit_hash = lambda h: h
        t1 = board.close(commit=unknown_a)
        check(not board.record()["due"] and board.record()["judged_hold"] is None
              and "waits for main to move" not in board.read("batches"), "not due: no hold line")
        t2 = board.close(commit=unknown_b)
        rec = board.record()
        check(rec["due"] and rec["since_started"] == [t1, t2], "due on unknown commits")
        check(rec["judged_hold"] == {"commit": c1, "batch": 1, "state": "passed",
                                     "reason": f"main is at {c1[:12]}, already judged by batch 1 (passed)"},
              ("JSON reports judged hold", rec["judged_hold"]))
        shown = board.read("batches")
        check(f"main is at {c1[:12]}, already judged by batch 1 (passed)" in shown
              and "starts when main moves" in shown and "batch-run starts one now" in shown
              and "one that is due starts by itself" not in shown, ("batches names hold reason", shown))
        check(f"waiting for main to move past {c1[:12]} (batch 1 passed)" in board.read("director"),
              ("director line names hold reason", board.read("director")))
        # Paused: as today (no hold line).
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "check pause"))
        check(board.record()["judged_hold"] is None and "waits for main to move" not in board.read("batches")
              and "one that is due starts by itself" in board.read("batches"), "paused: no hold line")
        board.ok(board.write("resume-work", "--reason", "done pause"))
        check(board.record()["judged_hold"] is not None and "batch 1 (passed)" in board.read("batches"),
              "resumed: hold line returns")
        board.quiet(5)
        check(board.asked() == [], ("program refuses to start a due batch on already-judged C1", board.asked()))
        # Direct SQL guard: start_test_batch_run refuses C1 when asked_at IS NULL.
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            res = conn.execute("SELECT ticket_board.start_test_batch_run(%s, %s)", (c1, [t1, t2])).fetchone()[0]
            check(res is None, ("SQL start_test_batch_run refuses due run on judged commit", res))
        # Explicit batch-run on C1 IS allowed.
        board.ok(board.write("batch-run", "--commit", c1))
        check(board.record()["judged_hold"] is None, "asked batch-run clears hold line")
        board.passes(board.over(2))
        check(board.batch(2)["commit"] == c1 and board.state(2) == "passed" and len(board.asked()) == 1, board.batch(2))

        # Now two more unknown-repo tickets; once main advances to C2, the hold line goes and the due batch starts on C2.
        t3, t4 = board.close(commit="c" * 40), board.close(commit="d" * 40)
        check(board.record()["judged_hold"]["batch"] == 2 and "batch 2 (passed)" in board.read("batches"),
              ("hold names latest judging batch 2", board.record()["judged_hold"], board.read("batches")))
        board.quiet(3)
        check(len(board.asked()) == 1, "still refuses C1")
        c2 = board.commit("c2")
        check(board.record()["judged_hold"] is None and "waits for main to move" not in board.read("batches"),
              "main moved: hold line gone")
        board.passes(board.over(3))
        check(board.batch(3)["commit"] == c2 and board.batch(3)["reason"] == "due" and board.state(3) == "passed", board.batch(3))
        check([t["id"] for t in board.batch(3)["tickets"]] == [t3, t4], board.batch(3)["tickets"])

        # Stopped by hand with `batch-result failed`: commit counts as judged and `batches` says so.
        c3 = board.commit("c3")
        board.ok(board.write("batch-start", "--commit", c3))
        board.ok(board.write("batch-result", "failed", "--note", "stopped by hand"))
        t5, t6 = board.close(commit="e" * 40), board.close(commit="f" * 40)
        rec = board.record()
        check(rec["due"] and rec["since_started"] == [t5, t6], "due after manual failed batch")
        check(rec["judged_hold"] == {"commit": c3, "batch": 4, "state": "failed",
                                     "reason": f"main is at {c3[:12]}, already judged by batch 4 (failed)"},
              ("JSON reports failed hold", rec["judged_hold"]))
        shown = board.read("batches")
        check(f"main is at {c3[:12]}, already judged by batch 4 (failed)" in shown
              and "starts when main moves" in shown and "batch-run starts one now" in shown, shown)
        board.quiet(3)
        check(len(board.asked()) == 2, "no due batch starts on manually failed C3")

        # Open batch (running, then to_judge) on C3 with due tickets pending: as today (no hold line).
        board.ok(board.write("batch-start", "--commit", c3))
        t7, t8 = board.close(commit="1" * 40), board.close(commit="2" * 40)
        rec = board.record()
        check(rec["open"]["state"] == "running" and rec["due"] and rec["since_started"] == [t7, t8], rec)
        check(rec["judged_hold"] is None and "waits for main to move" not in board.read("batches")
              and "waiting for main to move" not in board.read("director"),
              ("open running: no hold line", rec["judged_hold"], board.read("batches"), board.read("director")))
        board.ok(board.write("batch-failure", "fine", "--run", f"red@{c3}"))
        board.ok(board.write("batch-result", "to-judge"))
        rec = board.record()
        check(rec["open"]["state"] == "to_judge" and rec["due"] and rec["judged_hold"] is None
              and "waits for main to move" not in board.read("batches")
              and "waiting for main to move" not in board.read("director"),
              ("open to_judge: no hold line", rec["judged_hold"], board.read("batches"), board.read("director")))
        board.ok(board.write("batch-judge", "fine", "--fault", "product", "--commit", "none"))
        board.ok(board.write("batch-result", "failed", "--note", "done judging"))
        check(board.record()["judged_hold"]["batch"] == 5, ("held again on batch 5", board.record()["judged_hold"]))

        # `cannot`: listener may not run batches -> as today (no hold line).
        board.environ["TICKET_BOARD_PROCESS_AUTHORITY"] = "0"
        board.passes(lambda: board.record()["cannot"] is not None)
        rec = board.record()
        check(rec["due"] and rec["cannot"] and rec["judged_hold"] is None
              and "waits for main to move" not in board.read("batches")
              and "waiting for main to move" not in board.read("director"),
              ("cannot: no hold line", rec["cannot"], rec["judged_hold"], board.read("director")))
        board.environ["TICKET_BOARD_PROCESS_AUTHORITY"] = "1"
        board.passes(lambda: board.record()["cannot"] is None)
        check(board.record()["judged_hold"]["batch"] == 5, "held returns once cannot clears")

        # `runs` false (no test command declared): as today (no hold line).
        board.declare({"every": 2})
        rec = board.record()
        check(not rec["runs"] and not rec["cannot"] and rec["due"] and rec["judged_hold"] is None
              and "waits for main to move" not in board.read("batches")
              and "waiting for main to move" not in board.read("director"),
              ("no test command: no hold line", rec["runs"], rec["judged_hold"], board.read("director")))

        # `last_passed` fallback when the judging batch fell off the 30-batch window.
        from scripts.ticket_board import batch_testing_ops

        fb = batch_testing_ops._judged_hold(
            board.app,
            {"batches": [], "last_passed": {"id": 99, "commit": c3, "state": "passed", "cut_short": False}},
        )
        check(fb == {"commit": c3, "batch": 99, "state": "passed",
                     "reason": f"main is at {c3[:12]}, already judged by batch 99 (passed)"},
              ("last_passed fallback reports hold", fb))
    finally:
        board.shut()


def squash_merge_commits(cluster, root: Path) -> None:
    """Squash-merged branch commits (neither ancestors of nor built on main) still trigger due batches and are covered."""
    board = runs.Runs(cluster, "squash", root, every=5)
    try:
        c1 = board.commit("c1")
        board.passed(c1)
        board.git("checkout", "-q", "-b", "feature", c1)
        branch_commits = [board.commit(f"feat-{i}") for i in range(6)]
        board.git("checkout", "-q", "main")
        board.git("merge", "-q", "--squash", "feature")
        board.git("commit", "--allow-empty", "-q", "-m", "squash feature")
        c2 = board.git("rev-parse", "HEAD")
        tickets = [board.close(commit=c) for c in branch_commits]
        board.passes(board.over(2))
        rec = board.record()
        check(rec["ahead"] == [], ("squash commits are not treated as ahead", rec["ahead"]))
        check(board.batch(2)["commit"] == c2 and board.batch(2)["reason"] == "due" and board.state(2) == "passed", board.batch(2))
        check([t["id"] for t in board.batch(2)["tickets"]] == tickets, ("due batch covers all 6 squash tickets", board.batch(2)["tickets"]))

        # Manual batch-start on a squash-merged main tip also covers the branch-commit ticket without leaving it out.
        board.git("checkout", "-q", "-b", "feature2", c2)
        b7 = board.commit("feat-7")
        board.git("checkout", "-q", "main")
        board.git("merge", "-q", "--squash", "feature2")
        board.git("commit", "--allow-empty", "-q", "-m", "squash feature2")
        c3 = board.git("rev-parse", "HEAD")
        t7 = board.close(commit=b7)
        started = board.ok(board.write("batch-start", "--commit", c3))
        check(started["left_out"] == [], ("batch-start does not leave out squash commit", started))
        check([t["id"] for t in started["test_batch"]["tickets"]] == [t7], ("batch-start covers squash ticket", started))
    finally:
        board.shut()


def replaced_and_cut_short(cluster, root: Path) -> None:
    """Replaced batches do not absorb late-closed tickets, and cut-short failed batches do not block a due run."""
    board = runs.Runs(cluster, "edge_sql", root, every=2)
    try:
        board.passed(board.base_commit)
        c1 = board.commit("c1")
        c2 = board.commit("c2")
        board.ok(board.write("batch-start", "--commit", c2))
        board.ok(board.write("batch-start", "--commit", c1))
        check(board.state(2) == "replaced" and board.state(3) == "running", board.record())
        t_on_c2 = board.close(commit=c2)
        rec = board.record()
        check(rec["since_started"] == [t_on_c2], ("replaced batch must not absorb ticket closed on its commit", rec["since_started"]))
        check(board.batch(2)["tickets"] == [], ("replaced batch stays empty", board.batch(2)["tickets"]))
        board.ok(board.write("batch-result", "passed"))
        # Main is at c2, which only appeared in replaced batch 2: not judged, so no hold line when due.
        board.app._validate_commit_hash = lambda h: h
        board.close(commit="9" * 40)
        rec = board.record()
        check(rec["due"] and rec["judged_hold"] is None
              and "waits for main to move" not in board.read("batches")
              and "waiting for main to move" not in board.read("director"),
              ("replaced batch does not hold", rec["judged_hold"], board.read("batches"), board.read("director")))

        # Cut short twice on c_cut, then recorded as failed (cut_short = true): a due run on c_cut is still allowed.
        held, started_mark = root / "hold", root / "started"
        held.touch()
        c_cut = board.change("cut-target", fine=f"touch {started_mark}; while [ -e {held} ]; do sleep 0.1; done\n")
        board.ok(board.write("batch-run", "--commit", c_cut))
        board.passes(lambda: board.state(4) == "running" and started_mark.exists())
        started_mark.unlink()
        os.killpg(board.pid(4), signal.SIGKILL)
        board.passes(lambda: board.state(5) == "running" and started_mark.exists())
        check(board.state(4) == "failed" and board.batch(4)["cut_short"], board.batch(4))
        os.killpg(board.pid(5), signal.SIGKILL)
        board.passes(board.over(5))
        check(board.state(5) == "to_judge" and board.batch(5)["cut_short"], board.batch(5))
        board.ok(board.write("batch-judge", "the whole run", "--fault", "surroundings", "--commit", "none"))
        board.ok(board.write("batch-result", "failed", "--note", "cut short twice"))
        check(board.state(5) == "failed" and board.batch(5)["cut_short"], board.batch(5))

        held.unlink()
        board.app._validate_commit_hash = lambda h: h
        t_u1, t_u2 = board.close(commit="e" * 40), board.close(commit="f" * 40)
        rec = board.record()
        check(rec["due"] and rec["judged_hold"] is None
              and "waits for main to move" not in board.read("batches")
              and "waiting for main to move" not in board.read("director"),
              ("cut-short failed batch does not hold", rec["judged_hold"], board.read("batches"), board.read("director")))
        board.passes(board.over(6))
        check(board.batch(6)["commit"] == c_cut and board.batch(6)["reason"] == "due" and board.state(6) == "passed", board.batch(6))
        check({t["id"] for t in board.batch(6)["tickets"]} >= {t_u1, t_u2}, board.batch(6)["tickets"])
    finally:
        board.shut()


def hand_run_and_reopen(cluster, root: Path) -> None:
    """Director runs batches by hand: late-closed tickets are absorbed and give no bogus due notice; reopen works."""
    board = Batches(cluster, "hand", root, every=3)
    try:
        board.passed(board.base_commit)
        a1 = board.commit("a1")
        c1 = board.commit("c1")
        first = board.close(commit=c1)
        board.ok(board.write("batch-start", "--commit", c1))
        # Close 3 more tickets while batch 2 is open: two on exact C1, one on ancestor A1.
        t2 = board.close(commit=c1)
        t3 = board.close(commit=c1)
        t4 = board.close(commit=a1)
        check(board.told() == [], "no bogus TEST BATCH DUE notice for tickets already in batch 2")
        rec = board.record()
        check(rec["since_started"] == [] and not rec["due"], rec)
        check([t["id"] for t in rec["open"]["tickets"]] == [first, t2, t3, t4], rec["open"]["tickets"])
        # Reopen t2 and close it with a NEW commit C2: it counts again!
        board.reopen(t2)
        c2 = board.commit("c2")
        board.close(t2, commit=c2)
        check(board.record()["since_started"] == [t2], "reopened and closed with a new commit counts again")
    finally:
        Board.close(board)


def upgraded(cluster, root: Path) -> None:
    """Upgrading a board mid-round (with late-closed tickets already in since_started) absorbs them on first pass."""
    with mock.patch.object(record, "MIGRATION", MIGRATION):
        before = record.release_before(root / "tree") if (root / "tree").mkdir() is None else None
    alone = rig.build_board(cluster, "alone", before=before)
    rig.fixture.psql(alone, MIGRATION.read_text())
    open_to_all = rig.fixture.psql(alone, "SELECT string_agg(p.proname, ',') FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                                   "WHERE n.nspname = 'ticket_board' AND p.proname IN ('note_ticket_covered_by_test_batch', 'note_test_batch_covered', "
                                   "'test_batch_run_state', 'start_test_batch_run') AND has_function_privilege('public', p.oid, 'EXECUTE');").strip()
    check(open_to_all == "", ("migration alone leaves no function open to PUBLIC", open_to_all))
    check(rig.fixture.psql(alone, "SELECT has_function_privilege('ticket_board_listener', 'ticket_board.note_test_batch_covered(jsonb)', 'EXECUTE');").strip() == "t",
          "listener has note_test_batch_covered")
    fresh = rig.build_board(cluster, "fresh")
    rig.migrate(alone)
    for question in runs.FACTS:
        check(rig.fixture.psql(alone, question) == rig.fixture.psql(fresh, question), ("upgraded board matches fresh", question))

    # Live rlg upgrade scenario: open batch on C, 6 tickets already closed on C sitting in since_started before upgrade.
    with mock.patch.object(rig, "migrate", lambda *_a, **_k: None):
        board = Batches(cluster, "live_upgrade", root, every=5, before=before)
    try:
        board.passed(board.base_commit)
        c1 = board.commit("merge-c")
        first = [board.close(commit=c1) for _ in range(5)]
        board.ok(board.write("batch-start", "--commit", c1))
        rest = [board.close(commit=c1) for _ in range(6)]
        check(board.record()["since_started"] == rest and board.record()["due"], "before upgrade: bogus due state")
        rig.fixture.psql(board.admin, MIGRATION.read_text())
        rig.fixture.psql(board.admin, (ROOT / "scripts/ticket_board/rbac.sql").read_text())
        check(board.told() == [], "first listener pass after upgrade absorbs them and sends no bogus due notice")
        rec = board.record()
        check(rec["since_started"] == [] and not rec["due"], ("absorbed after upgrade", rec["since_started"], rec["due"]))
        check([t["id"] for t in rec["open"]["tickets"]] == [*first, *rest], rec["open"]["tickets"])
        for role in ("director", "audit"):
            check("permission denied" in board.as_role_sql(role, "SELECT ticket_board.note_test_batch_covered('{}')").get("refused", ""), role)
    finally:
        Board.close(board)

    for name in ("note_ticket_covered_by_test_batch", "note_test_batch_covered", "test_batch_run_state", "start_test_batch_run"):
        assert_no_drift(name)
        check(owning_migration(name).name == MIGRATION.name, name)


PARTS = {part.__name__: part for part in (
    mid_round_same_commit, mid_round_ancestor_commits, closed_after_finished_batch,
    never_due_on_judged_commit, squash_merge_commits, replaced_and_cut_short,
    hand_run_and_reopen, upgraded,
)}


def main() -> int:
    for name in [name for name in os.environ if name.startswith(rig.PANE_ENV_PREFIXES)]:
        del os.environ[name]
    with temporary_cluster(prefix="s1301", shutdown="immediate") as cluster:
        for name in sys.argv[1:] or list(PARTS):
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="syrd1301.") as tmp, fixture_processes.owned(tmp):
                os.environ["TICKET_BOARD_PANE_STATE_DIR"] = tmp
                PARTS[name](cluster, Path(tmp))
            print(f"ok {name} ({time.monotonic() - started:.0f}s)", flush=True)
    print(f"batch_commit_coverage_test: {record.CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
