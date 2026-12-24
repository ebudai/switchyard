#!/usr/bin/env python3
"""SYRD-1146: with size review on, a research finding is published and recorded, or not pushed at all.

On publisher_board_test's real world (a bare forge, the board's trusted cache of it, the real board with its HTTP server,
the real Publisher over the listener's functions) with research_publication_test's research tickets. The board measures
each finding itself, when it is submitted.

* a finding measured hours ago, one the Publisher moves onto a newer main, and one that is both: published, recorded, done;
* an ordinary ticket: published and moved as before, and measured again when the Director closes it;
* whatever would refuse the record is asked before the push: nothing is pushed, the Director is told why, and once it is
  put right a retry publishes. It is asked again for the commit a second try would push, and of a ticket held meanwhile;
* asking leaves nothing behind, and only the listener may ask;
* a finding that a board without this change pushed and could not record is recorded by a retry once the board is
  upgraded, with no second push -- also when the Director measured the published commit in the meantime.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

import psycopg  # noqa: E402
import publisher_board_test as pb  # noqa: E402
import router_role_board_test as rrt  # noqa: E402
from publisher_board_test import Bench, Runner, attempts, comments, example, git, row, short, temporary_cluster  # noqa: E402
from publisher_move_test import Mover, published_as  # noqa: E402
from research_publication_test import Research, research  # noqa: E402
from schema_function_drift import assert_no_drift  # noqa: E402
from scripts.ticket_board import publisher  # noqa: E402
from scripts.ticket_board.publisher_stage import with_publisher  # noqa: E402

MIGRATION = "scripts/ticket_board/migrations/pgu1109_syrd1146_finding_size_review.sql"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def size_review_on(bench: Bench) -> None:
    bench.board.sql("INSERT INTO ticket_board.size_review_policy (enabled_by, baseline_commit, inventory) "
                    f"VALUES ('director', '{bench.world.base}', '[]');")


def scanned(bench: Bench, t: str) -> str:
    return bench.board.sql(f"SELECT candidate FROM ticket_board.size_scans WHERE ticket_id = '{t}' AND error IS NULL;")


def age_scan(bench: Bench, t: str) -> None:
    bench.board.sql(f"UPDATE ticket_board.size_scans SET scanned_at = scanned_at - interval '3 hours' WHERE ticket_id = '{t}';")


def accepted(lab: Research, *, old: bool = False) -> tuple[str, str]:
    """A finding the board measured, reviewed, and accepted for publication."""
    t = lab.seeded()
    commit = lab.findings_commit(t)
    lab.submitted(t, commit)
    check(scanned(lab.bench, t) == commit, f"the board measured {t}'s finding when it was submitted")
    if old:
        age_scan(lab.bench, t)
    lab.accepted(t)
    return t, commit


def done(lab: Research, t: str, runner: Runner, result: dict, *, pushes: int = 1) -> str:
    """Published, recorded and done on the commit main carries, with that many pushes. Returns the commit."""
    main = lab.world.main()
    now = row(lab.board, t)
    check(result["outcome"] == "published" and result.get("recorded") and now["state"] == "done" and now["commit"] == main,
          f"{t} is recorded, and done on what main carries: {result} {now} {main}")
    check(runner.count("push") == pushes, f"{t}: {pushes} push(es): {runner.count('push')}")
    check(git("--git-dir", str(lab.world.public), "log", "--format=%s", "main").splitlines().count(f"{t}: finding") == 1,
          f"{t}'s finding is on main once")
    return main


def not_pushed(bench: Bench, t: str, *words: str, runner: Runner | None = None) -> None:
    runner = runner or Runner()
    pb.escalated(bench, t, "gate", runner, *words, "Nothing was pushed by this attempt")
    check(runner.count("push") == 0, f"{t}: not pushed at all: {runner.count('push')}")


def retried(lab: Research, t: str, *, pushes: int = 1) -> str:
    check(short(lab.board.act(t, "publication_retry", "director")) == "ok", f"the Director retries {t}")
    runner = Runner()
    return done(lab, t, runner, lab.bench.publish(t, runner), pushes=pushes)


def findings(lab: Research) -> None:
    bench = lab.bench
    t, commit = accepted(lab, old=True)
    runner = Runner()
    check(done(lab, t, runner, bench.publish(t, runner)) == commit, "a finding measured hours ago is published as it is")
    for old in (False, True):
        t, commit = accepted(lab, old=old)
        onto = bench.integrate({f"src/{t.lower()}.py": "x\n"})
        runner = Runner()
        main = done(lab, t, runner, bench.publish(t, runner))
        check(main != commit and git("--git-dir", str(lab.world.public), "rev-parse", f"{main}^") == onto,
              f"a finding main went on without is moved and recorded (measured hours ago: {old})")
        check(scanned(bench, t) == commit, "on the measurement of the approved commit")


def ordinary(lab: Research) -> None:
    """An ordinary ticket's close still asks for a measurement of its own."""
    bench = lab.bench
    t, candidate = bench.ticket()
    age_scan(bench, t)
    main = published_as(bench, t, candidate, bench.integrate({"src/other.py": "o\n"}), bench.publish(t))
    said = bench.board.as_role_sql("director", f"SELECT ticket_board.perform_workflow_action('{t}', 'mark_done', '{{}}')")
    check("has not been measured" in json.dumps(said) and row(bench.board, t)["state"] == "director_review",
          f"closed around the board's measurement, it is refused: {said}")
    check(short(bench.board.act(t, "mark_done", "director", commit_hash=main)) == "ok" and scanned(bench, t) == main,
          "closed through the board, it is measured and done")
    bench.made.remove(t)


REFUSE = """CREATE OR REPLACE FUNCTION ticket_board.test_refuse() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN IF {when} THEN RAISE EXCEPTION 'a rule of tomorrow says no to %', NEW.id; END IF; RETURN NEW; END; $$;
DROP TRIGGER IF EXISTS test_refuse ON ticket_board.tickets;
CREATE TRIGGER test_refuse AFTER UPDATE ON ticket_board.tickets FOR EACH ROW EXECUTE FUNCTION ticket_board.test_refuse();"""


def refused_before_the_push(lab: Research) -> None:
    bench, board = lab.bench, lab.board
    # Any rule at all, on a finding and on an ordinary ticket.
    t, _ = accepted(lab)
    board.sql(REFUSE.format(when="OLD.state = 'publication' AND NEW.state IN ('done', 'director_review')"))
    not_pushed(bench, t, f"the board would refuse to record it: a rule of tomorrow says no to {t}")
    code, candidate = bench.ticket()
    not_pushed(bench, code, f"a rule of tomorrow says no to {code}")
    board.sql("DROP TRIGGER test_refuse ON ticket_board.tickets;")
    retried(lab, t)
    # The ordinary candidate was built on the tip before that finding.
    check(short(board.act(code, "publication_retry", "director")) == "ok", "retried")
    result = bench.publish(code)
    check(result["outcome"] == "published" and row(board, code)["state"] == "director_review", f"and published: {result}")
    # Not for the commit as approved, but for what it becomes when main moves while it is pushed.
    t, commit = accepted(lab)
    mover = Mover(bench, 1)
    board.sql(REFUSE.format(when="OLD.state = 'publication' AND NEW.state = OLD.state AND NEW.commit_hash <> OLD.commit_hash"))
    runner = Runner(mover)
    result = bench.publish(t, runner)
    said = comments(board, t)[-1]
    check(result["outcome"] == "escalated" and f"a rule of tomorrow says no to {t}" in said and "Nothing was pushed" in said,
          f"asked again of the moved commit: {result}")
    check(runner.count("push") == 1 and lab.world.main() == mover.tips[-1], "the one push lost its race, and there was no other")
    board.sql("DROP TRIGGER test_refuse ON ticket_board.tickets;")
    check(retried(lab, t) != commit, "and it is moved and recorded once the rule is gone")


def size_review_still_decides(lab: Research) -> None:
    """Unmeasured, unmeasurable or with an open size finding, a finding is not pushed."""
    bench, board = lab.bench, lab.board
    t, commit = accepted(lab)
    board.sql(f"DELETE FROM ticket_board.size_scans WHERE ticket_id = '{t}';")  # as when size review was turned on since
    not_pushed(bench, t, f"size review has no measurement of {commit[:12]} (ticket-board-write measure-size {t} --commit {commit} "
                         "measures it)")
    check(short(board.act(t, "measure_size", "director", commit=commit)) == "ok", "the Director has it measured")
    retried(lab, t)
    t, commit = accepted(lab)
    board.sql(f"UPDATE ticket_board.size_scans SET error = 'unreadable' WHERE ticket_id = '{t}';")
    not_pushed(bench, t, f"size review could not measure {commit[:12]}: unreadable; the Publisher does not waive a gate")
    board.sql(f"UPDATE ticket_board.size_scans SET error = NULL WHERE ticket_id = '{t}'; "
              "INSERT INTO ticket_board.size_findings (ticket_id, path, reason, state, candidate) "
              f"VALUES ('{t}', 'docs/big.md', 'growth', 'open', '{commit}');")
    check(short(board.act(t, "publication_retry", "director")) == "ok", "retried")
    not_pushed(bench, t, "unresolved size findings", "docs/big.md (growth)")
    board.sql(f"UPDATE ticket_board.size_findings SET state = 'resolved' WHERE ticket_id = '{t}';")
    retried(lab, t)
    # Opened after the attempt began: too late for its first look, and still before the push.
    t, commit = accepted(lab)

    def grow(argv):
        if "merge-base" in argv:
            board.sql("INSERT INTO ticket_board.size_findings (ticket_id, path, reason, state, candidate) "
                      f"VALUES ('{t}', 'docs/big.md', 'growth', 'open', '{commit}') ON CONFLICT DO NOTHING;")
        return None

    not_pushed(bench, t, "the board would refuse to record it: unresolved size findings", runner=Runner(grow))
    board.sql(f"UPDATE ticket_board.size_findings SET state = 'resolved' WHERE ticket_id = '{t}';")
    retried(lab, t)


def held_meanwhile(lab: Research) -> None:
    """Held after the attempt began: nothing is pushed and nothing recorded, and it goes on when it is let go."""
    bench, board = lab.bench, lab.board
    t, _ = accepted(lab)

    def hold(argv):
        if "merge-base" in argv:
            board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET manually_controlled = true WHERE id = '{t}';")
        return None

    runner = Runner(hold)
    tip = lab.world.main()
    result = bench.attempt(t, runner)
    check("is not ready for the Publisher" in result["outcome"] and runner.count("push") == 0 and lab.world.main() == tip
          and row(board, t)["state"] == "publication" and comments(board, t) == [], f"nothing happened to it: {result}")
    board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET manually_controlled = false WHERE id = '{t}';")
    runner = Runner()
    done(lab, t, runner, bench.publish(t, runner))


SNAPSHOT = ("SELECT md5(string_agg(x, '|' ORDER BY x)) FROM (SELECT 't' || to_jsonb(t)::text AS x FROM ticket_board.tickets t "
            "UNION ALL SELECT 'a' || to_jsonb(a)::text FROM ticket_board.publication_attempts a "
            "UNION ALL SELECT 'c' || to_jsonb(c)::text FROM ticket_board.ticket_comments c "
            "UNION ALL SELECT 'q' || to_jsonb(q)::text FROM ticket_board.ticket_notification_queue q "
            "UNION ALL SELECT 'n' || to_jsonb(n)::text FROM ticket_board.notification_trace n "
            "UNION ALL SELECT 's' || to_jsonb(s)::text FROM ticket_board.ticket_notification_state s "
            "UNION ALL SELECT 'b' || to_jsonb(b)::text FROM ticket_board.ticket_research_briefs b) y;")


def asking_leaves_nothing(lab: Research) -> None:
    board = lab.board
    t, commit = accepted(lab)
    with psycopg.connect(board.listener_url, autocommit=True) as conn:
        attempt = conn.execute("SELECT (ticket_board.publisher_begin(%s)->>'attempt')::bigint", (t,)).fetchone()[0]
        ask = lambda facts: publisher.Journal(conn).rehearse(attempt, facts)  # noqa: E731
        before = board.sql(SNAPSHOT)
        check(ask({"candidate_full": commit}) == "", "the board would record it")
        check("is not" in ask({"candidate_full": "f" * 40}), "and would not record another commit")
        check(board.sql(SNAPSHOT) == before, "asking changed nothing: no move, comment, notice, trace or journal step")
        # Somebody else has the ticket's row: no answer, rather than a refusal.
        with psycopg.connect(board.admin) as other:
            other.execute("SELECT FROM ticket_board.tickets WHERE id = %s FOR UPDATE", (t,))
            conn.execute("SET lock_timeout = '300ms'")
            try:
                said = f"answered {ask({'candidate_full': commit})!r}"
            except psycopg.errors.LockNotAvailable:
                said = "raised"
            check(said == "raised", f"a lock it could not have is no refusal: {said}")
            other.rollback()
    for role in ("director", "audit"):
        said = json.dumps(board.as_role_sql(role, f"SELECT ticket_board.publisher_rehearse({attempt}, '{{}}')"))
        check("permission denied for function publisher_rehearse" in said, f"only the listener asks: {said}")
    runner = Runner()
    done(lab, t, runner, lab.bench.publish(t, runner))


def before_tree(into: Path) -> Path:
    """The tree without this migration: the release a stuck finding comes from."""
    adding = subprocess.run(["git", "-C", str(ROOT), "log", "--format=%H", "--diff-filter=A", "--", MIGRATION], check=True,
                            capture_output=True, text=True).stdout.split()
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", f"{adding[-1]}^" if adding else "HEAD", "scripts"], check=True,
                             capture_output=True)
    into.mkdir()
    subprocess.run(["tar", "-x", "-C", str(into)], input=archive.stdout, check=True)
    check(not (into / MIGRATION).exists(), "the older release does not have this migration")
    return into


def stuck_before_the_upgrade(cluster, tmp: Path, document: dict) -> None:
    before, upgrade = before_tree(tmp / "before"), rrt.migrate
    with mock.patch.object(rrt, "migrate", lambda admin, source=ROOT: upgrade(admin, source) if source != ROOT else None):
        bench = Bench(cluster, "stuck", tmp, document, before=before)
    try:
        lab = Research(bench)
        size_review_on(bench)
        old, old_commit = accepted(lab, old=True)
        runner = Runner()
        result = bench.publish(old, runner)
        check(result["outcome"] == "escalated" and "the measurement of" in result["text"] and runner.count("push") == 1
              and lab.world.main() == old_commit, f"pushed, and never recorded: {result}")
        moved, moved_commit = accepted(lab)
        bench.integrate({"src/on.py": "o\n"})
        result = bench.publish(moved)
        published = lab.world.main()
        check(result["outcome"] == "escalated" and "has not been measured" in result["text"] and published != moved_commit,
              f"nor is a moved one: {result}")
        check(short(bench.board.act(moved, "publication_retry", "director")) == "ok"
              and bench.publish(moved)["outcome"] == "escalated", "and a retry there ends the same way")
        upgrade(bench.board.admin)
        # Somebody else's work lands on top before the Director comes back to them.
        tip = bench.integrate({"src/later.py": "l\n"})
        for t, commit in ((old, old_commit), (moved, published)):
            check(short(bench.board.act(t, "publication_retry", "director")) == "ok", "retried")
            if t == moved:  # the refusal said the published commit was not measured, so the Director had measured it
                check(short(bench.board.act(t, "measure_size", "director", commit=published)) == "ok", "measured")
                not_pushed(bench, t, f"measure-size {moved} --commit {moved_commit}")
                check(short(bench.board.act(t, "measure_size", "director", commit=moved_commit)) == "ok", "and the approved one")
                check(short(bench.board.act(t, "publication_retry", "director")) == "ok", "retried")
            runner = Runner()
            result = bench.publish(t, runner)
            now = row(bench.board, t)
            check(result["outcome"] == "published" and now["state"] == "done" and now["commit"] == commit
                  and runner.count("push") == 0 and lab.world.main() == tip, f"recorded on the commit that is on main, with no push: {result} {now}")
            check(attempts(bench.board, t)[-1]["state"] == "published", "and the journal says published")
    finally:
        bench.close()


def main() -> int:
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    assert_no_drift("enforce_size_review", "publisher_rehearse")
    document = with_publisher(research(example()))
    with temporary_cluster(prefix="syrd1146-", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="syrd1146.") as tmp:
        bench = Bench(cluster, "findings", Path(tmp), document)
        try:
            bench.notices()
            lab = Research(bench)
            size_review_on(bench)
            for case in (findings, ordinary, refused_before_the_push, size_review_still_decides, held_meanwhile, asking_leaves_nothing):
                case(lab)
        finally:
            bench.close()
        stuck_before_the_upgrade(cluster, Path(tmp), document)
    print(f"finding_size_review_test: {CHECKS} checks ok (and {pb.CHECKS} of the shared fixtures')")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
