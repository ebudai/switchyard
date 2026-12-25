#!/usr/bin/env python3
"""SYRD-1137: the Publisher moves an approved change onto a main that went on without it, or says why it cannot.

On publisher_board_test's real world: a bare forge, the board's trusted cache cloned from it, a production-built board and
the real listener functions. Main moves only by the Publisher publishing somebody else's approved ticket, also in the
middle of a push.

* moved in one go, both commits recorded, every sign-off kept, nobody asked again, and everything the board knew of the
  approved commit is still known of the published one;
* returned, with the reason: a shared file, a conflict, a changed patch-id, two migrations, more than one commit, a parent
  that was never main's tip, a main that moves at every try;
* a main that holds the same change already is recorded with the commit there, and nothing is pushed twice;
* a documentation pair moves whole or not at all;
* a run that stopped after its push finds its moved commit on main, and so does a retry after an escalation;
* the board records only the move its own journal verified;
* a return for the parent alone is in no figure, also not on an upgraded board.
"""

from __future__ import annotations

import json
import os
import re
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
import schema_function_drift  # noqa: E402
from publisher_board_test import Bench, Crash, Runner, attempts, comments, example, failed, git, row, short, temporary_cluster  # noqa: E402
from publisher_documentation_pair_test import Pair, author  # noqa: E402
from scripts.ticket_board import publisher, publisher_move, review_comparison  # noqa: E402
from scripts.ticket_board.documentation_gate import with_documentation_gate  # noqa: E402
from scripts.ticket_board.publisher_stage import with_publisher  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1107_syrd1137_publisher_moves.sql"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def raw_commit(bench: Bench, commit: str) -> bytes:
    return subprocess.run(["git", "--git-dir", str(bench.world.public), "cat-file", "commit", commit], check=True,
                          capture_output=True).stdout


def headers(raw: bytes) -> dict[bytes, bytes]:
    return dict(line.split(b" ", 1) for line in raw.partition(b"\n\n")[0].split(b"\n") if not line.startswith(b" "))


def patch_id(bench: Bench, commit: str) -> str:
    """As git itself says it, apart from the code under test."""
    where = ["git", "--git-dir", str(bench.world.public)]
    patch = subprocess.run([*where, "show", "--no-renames", commit], check=True, capture_output=True).stdout
    return subprocess.run([*where, "patch-id", "--stable"], input=patch, check=True, capture_output=True).stdout.split()[0].decode()


def origin(bench: Bench, t: str) -> dict:
    return json.loads(bench.board.sql(
        "SELECT json_build_object('stage', producer_stage, 'who', producer_assignee, 'commit', producer_commit, 'docs', "
        "documentation_commit, 'base', base_commit, 'action', producer_action)::text FROM ticket_board.ticket_audit_returns "
        f"WHERE ticket_id = '{t}';"))


def parent_returns(bench: Bench, t: str) -> list[str]:
    return json.loads(bench.board.sql(f"SELECT coalesce(json_agg(actor || ' ' || action ORDER BY id), '[]')::text FROM "
                                      f"ticket_board.ticket_parent_returns WHERE ticket_id = '{t}';"))


def published_as(bench: Bench, t: str, candidate: str, onto: str, result: dict) -> str:
    """What every move leaves: the change on `onto`, both commits on record, and nothing asked of anybody again."""
    board, world = bench.board, bench.world
    after = row(board, t)
    main = world.main()
    check(result["outcome"] == "published" and result.get("recorded") and after["state"] in ("director_review", "dat")
          and after["audit"], f"{t} is published, with Audit's sign-off, and on its way: {result} {after}")
    check(main not in (candidate, onto) and git("--git-dir", str(world.public), "rev-parse", f"{main}^") == onto
          and world.cache_main() == main, f"{t}: main is one new commit on {onto[:12]}, and the board's cache has it")
    check(after["commit"] == main, f"{t}'s commit is the published one: {after}")
    check(patch_id(bench, main) == patch_id(bench, candidate), f"{t}: git finds the two the same change")
    attempt = attempts(board, t)[-1]
    moved = attempt["facts"]["moved"]
    check((moved["approved"], moved["published"], moved["onto"], moved["held"]) == (candidate, main, onto, False)
          and moved["patch_id"] == patch_id(bench, main) and attempt["candidate"] == candidate and attempt["state"] == "published"
          and board.sql(f"SELECT published FROM ticket_board.publication_attempts WHERE ticket_id = '{t}' ORDER BY id DESC LIMIT 1;") == main,
          f"{t}: the board has both commits, the patch-id and the main it was moved onto: {attempt}")
    said = comments(board, t)
    check(len(said) == 1 and all(part in said[0] for part in (f"Published {main}", candidate, moved["from"], onto, moved["patch_id"],
                                                              f"parent {onto[:12]}")),
          f"{t}: and one comment says all of it: {said}")
    return main


def moved_in_one_go(bench: Bench) -> None:
    board, world = bench.board, bench.world
    built_on = world.main()
    # A commit such as people make: another author than committer, a signature, trailers, and bytes that are not UTF-8.
    plain = world.commit([built_on], {"src/feature.py": "print('new')\n", "bin/tool": "\udce9\n".encode("utf-8", "surrogateescape").decode("latin-1")}, "x")
    tree = git("rev-parse", f"{plain}^{{tree}}", cwd=world.dev)
    message = "PGU: caf\xe9, done\n\nBody.\n\n\nCo-Authored-By: Somebody <s@example.invalid>\n".encode("latin-1")
    text = (f"tree {tree}\nparent {built_on}\nauthor An Author <a@example.invalid> 1700000000 +0530\n"
            "committer A Role <r@example.invalid> 1700000500 -0300\nencoding ISO-8859-1\n"
            "gpgsig -----BEGIN PGP SIGNATURE-----\n \n abcdef\n -----END PGP SIGNATURE-----\n").encode() + b"\n" + message
    candidate = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=world.dev, input=text, check=True,
                               capture_output=True).stdout.decode().strip()
    world.publish("roles/app/feature", candidate)
    t, _ = bench.ticket(commit=candidate)
    before = origin(bench, t)
    onto = bench.integrate({"src/elsewhere.py": "x\n"})
    bench.integrate({"src/elsewhere.py": "y\n"})
    onto = world.main()
    bench.notices()
    main = published_as(bench, t, candidate, onto, bench.publish(t))
    was, now = raw_commit(bench, candidate), raw_commit(bench, main)
    check(now.partition(b"\n\n")[2] == message and headers(now)[b"author"] == headers(was)[b"author"]
          and headers(now)[b"encoding"] == b"ISO-8859-1", f"the author, the message and its trailers, byte for byte: {now!r}")
    check(headers(now)[b"committer"].startswith(b"PGU publisher <publisher@pgu.switchyard.invalid> ") and b"gpgsig" not in headers(now)
          and b"SIGNATURE" not in now, f"the Publisher says it made the commit, and the old signature is not on it: {now!r}")
    check(git("--git-dir", str(world.public), "diff", "--name-only", onto, main).split() == ["bin/tool", "src/feature.py"]
          and git("--git-dir", str(world.public), "show", f"{main}:src/elsewhere.py") == "y", "main has both people's work")
    check(git("--git-dir", str(world.public), "rev-parse", "refs/heads/roles/app/feature") == candidate, "the role's branch is untouched")
    sent = bench.notices()
    check([target for target, _ in sent] == ["pgu-director:0.0"], f"only the Director is told, for Final Sign-Off; Audit is not asked again: {sent}")
    check(origin(bench, t) == {**before, "commit": main} and before["who"] == "app",
          f"the board still knows who produced it: {before} {origin(bench, t)}")
    check(parent_returns(bench, t) == [], "nothing was returned")
    # Sent back from there, it goes to the person who made it.
    check(short(board.act(t, "director_kick_back", "director", reason="one more thing", missed_problems=1)) == "ok"
          and row(board, t)["assignee"] == "app", f"a later return goes to its implementer: {row(board, t)}")


def on_to_the_user(bench: Bench) -> None:
    """The gate before User Review asks for the publication of the ticket's commit, and the steps written for it hold."""
    board = bench.board
    t, candidate = bench.ticket(user_signoff=True)
    steps = {"do_this": "Run it.", "you_should_see": "It works.", "then_choose": "Accept."}
    said = board.act(t, "set_uat_instructions", "director", **steps)
    check(short(said) == "ok", f"the Director writes the steps early: {short(said)}")
    main = published_as(bench, t, candidate, bench.integrate({"src/u.py": "u\n"}), bench.publish(t))
    said = board.act(t, "director_dat_sign_off", "director") if row(board, t)["state"] == "dat" else {}
    now = row(board, t)
    check(now["state"] == "user_review" and now["commit"] == main, f"it reaches the User with the published commit: {short(said)} {now}")


def returned(bench: Bench, t: str, *words: str, parent_only: bool = True, runner: Runner | None = None) -> str:
    main = bench.world.main()
    if runner is None:
        said = pb.returned(bench, t, *words)
        check(bench.world.main() == main, f"{t}: nothing was pushed")
    else:
        result = bench.publish(t, runner)
        said = comments(bench.board, t)[-1]
        check(result["outcome"] == "returned" and all(word in said for word in words), f"{t} returned, saying {words}: {result}")
    check(parent_returns(bench, t) == (["publisher publication_return"] if parent_only else []),
          f"{t}: recorded as a return for the parent alone: {parent_only}, {parent_returns(bench, t)}")
    return said


def returned_with_the_reason(bench: Bench) -> None:
    world = bench.world
    # A file both changed, also when main put it back afterwards, and by either name of a rename.
    parent = world.main()
    t, candidate = bench.ticket(files={"src/app.py": "print('mine')\n", "src/n.py": "n\n"})
    before = git("--git-dir", str(world.public), "show", "main:src/app.py") + "\n"
    bench.integrate({"src/app.py": "print('theirs')\n"})
    tip = bench.integrate({"src/app.py": before})
    returned(bench, t, f"candidate {candidate[:12]} was built on {parent[:12]}, and main is now {tip[:12]}, 2 commit(s) later",
             "Paths both changed: src/app.py.", f"rebuild it on {tip[:12]}")
    t, _ = bench.ticket(files={"README.md": None, "README.rst": "project\n"})
    bench.integrate({"README.md": "project, in more words\n"})
    returned(bench, t, "Paths both changed: README.md.")
    # No file in common, and still a conflict: a file on one side is a directory on the other.
    t, _ = bench.ticket(files={"thing/part.py": "p\n"})
    bench.integrate({"thing": "a file\n"})
    returned(bench, t, "It does not apply there without a conflict: thing")
    # Two migrations, in two directories: no file in common either.
    t, _ = bench.ticket(files={"db/migrations/0007_mine.sql": "SELECT 1;\n"})
    bench.integrate({"db/migrations/0007_theirs.sql": "SELECT 2;\n"})
    returned(bench, t, "Both touch database migrations", "db/migrations/0007_mine.sql here, db/migrations/0007_theirs.sql on main")
    # The other folders the common tools use, one after another: the last one's is on main when the next one comes.
    for n, folder in enumerate(("db/migration", "db/migrate", "alembic/versions", "app/migrations")):
        t, _ = bench.ticket(files={f"{folder}/{n}_mine.sql": "SELECT 1;\n"})
        bench.integrate({f"{folder}/{n}_theirs.sql": "SELECT 2;\n"})
        returned(bench, t, "Both touch database migrations", f"{folder}/{n}_mine.sql here, {folder}/{n}_theirs.sql on main")
    # One side's migration is no reason.
    t, candidate = bench.ticket(files={"db/migrations/0008_mine.sql": "SELECT 1;\n"})
    published_as(bench, t, candidate, bench.integrate({"src/no_migration.py": "x\n"}), bench.publish(t))
    # More than one commit, and a parent that was only ever on a branch: also when that branch was merged later.
    first = world.commit([world.main()], {"src/one.py": "1\n"}, "first of two")
    t, _ = bench.ticket(parents=[first])
    bench.integrate({"src/one_side.py": "x\n"})
    returned(bench, t, f"its parent {first[:12]} was never the tip of main", "lacks 2 commit(s) of it", parent_only=False)
    base = world.main()
    side = world.commit([base], {"src/side.py": "s\n"}, "a side branch")
    top = world.commit([side], {"src/side2.py": "s\n"}, "more on the side branch")
    merge = world.commit([base, top], {"src/side.py": "s\n", "src/side2.py": "s\n"}, "merged")
    raw = publisher_move.scratch(publisher.Git(), world.dev / ".git")
    check([publisher_move.was_main(raw, c, merge) for c in (base, side, top, merge)] == [True, False, False, False],
          "a commit that came in by a merge was never main's tip, though main holds it")


def a_changed_patch(bench: Bench) -> None:
    """Git may put a new file where main moved its directory. That applies cleanly, and is not the approved change."""
    world = bench.world
    bench.integrate({f"old/{n}.py": f"{n}\n" * 9 for n in "abc"})
    t, _ = bench.ticket(files={"old/new.py": "new\n"})
    bench.integrate({**{f"old/{n}.py": None for n in "abc"}, **{f"fresh/{n}.py": f"{n}\n" * 9 for n in "abc"}})
    work = world.state / "work.git"
    git("--git-dir", str(work), "config", "merge.directoryRenames", "true")
    try:
        returned(bench, t, "There it is no longer the same change: the patch-id of", "and would be")
    finally:
        git("--git-dir", str(work), "config", "--unset", "merge.directoryRenames")
    t, _ = bench.ticket(files={"fresh/new.py": "new\n"})
    bench.integrate({**{f"fresh/{n}.py": None for n in "abc"}, **{f"last/{n}.py": f"{n}\n" * 9 for n in "abc"}})
    returned(bench, t, "It does not apply there without a conflict: ")


class Mover:
    """Somebody else's approved work, waiting, that the Publisher publishes in the middle of this ticket's push."""

    def __init__(self, bench: Bench, count: int, *, when: str = "push"):
        self.bench, self.when = bench, when
        self.waiting = []
        settle, bench.settle = bench.settle, lambda: None
        try:
            for n in range(count):
                self.waiting.append(bench.ticket("ops", files={f"src/during{bench.number}.py": f"{n}\n"})[0])
        finally:
            bench.settle = settle
        self.tips: list[str] = []

    def __call__(self, argv):
        here = argv[3] == "push" if self.when == "push" else (argv[3] == "fetch" and "/push-" in argv[2])
        if here and self.waiting:
            t = self.waiting.pop(0)
            result = self.bench.publish(t)
            check(result["outcome"] == "published", f"{t} lands first: {result}")
            self.tips.append(self.bench.world.main())
        return None


def main_moves_during_the_push(bench: Bench) -> None:
    check(publisher.MOVE_TRIES == 3, "three tries")
    for when in ("push", "fetch"):
        # Built on the very tip, and moved only because of what landed meanwhile.
        t, candidate = bench.ticket()
        mover = Mover(bench, publisher.MOVE_TRIES - 1, when=when)
        runner = Runner(mover)
        result = bench.publish(t, runner)
        check(result["outcome"] == "published", f"{t}: a main that moves {publisher.MOVE_TRIES - 1} times is followed: {result}")
        published_as(bench, t, candidate, mover.tips[-1], result)
        check(runner.count("push") == (publisher.MOVE_TRIES if when == "push" else 1) and mover.waiting == []
              and comments(bench.board, t)[0].count("before the push landed; tried again on the new tip") == publisher.MOVE_TRIES - 1,
              f"{t}: tried again on each new tip: {runner.count('push')} {comments(bench.board, t)}")
    t, candidate = bench.ticket()
    mover = Mover(bench, publisher.MOVE_TRIES + 1)
    runner = Runner(mover)
    returned(bench, t, f"public main moved {publisher.MOVE_TRIES} times while {candidate[:12]} was being published",
             "Nothing was pushed by this attempt", runner=runner)
    check(runner.count("push") == publisher.MOVE_TRIES and bench.world.main() == mover.tips[-1] and len(mover.waiting) == 1,
          f"{t}: a limited number of times, and what landed stands: {mover.tips}")


def main_holds_it_already(bench: Bench) -> None:
    board, world = bench.board, bench.world
    parent = world.main()
    files = {"src/same.py": "same\n"}
    t, candidate = bench.ticket(files=files)
    first = bench.integrate({"src/before.py": "b\n"})
    there = bench.integrate(files)
    after = bench.integrate({"src/after.py": "a\n"})
    runner = Runner()
    result = bench.publish(t, runner)
    now, said, attempt = row(board, t), comments(board, t), attempts(board, t)[-1]
    check(result["outcome"] == "published" and runner.count("push") == 0 and world.main() == after,
          f"nothing is pushed a second time: {result}")
    check(now["commit"] == there and now["audit"] and now["state"] == "director_review" and attempt["facts"]["moved"]["held"]
          and (attempt["facts"]["moved"]["approved"], attempt["facts"]["moved"]["published"]) == (candidate, there),
          f"the ticket's commit is the one that carries it: {now} {attempt}")
    check(len(said) == 1 and said[0].startswith(f"On main of {world.public} already, as {there}.")
          and "nothing was pushed" in said[0] and "already holds the same change" in said[0] and candidate in said[0], f"and it says so: {said}")
    # The whole of it, but in no one commit: nothing to publish, and nothing to name.
    t, _ = bench.ticket(files={"src/half1.py": "1\n", "src/half2.py": "2\n"})
    bench.integrate({"src/half1.py": "1\n"})
    bench.integrate({"src/half2.py": "2\n"})
    said = returned(bench, t, "main already holds everything it changes, though no commit there is this same change", parent_only=False)
    check("(already)" in said, said)
    # Landed and taken out again: main does not hold it now, whatever its history says.
    t, _ = bench.ticket(files={"src/gone.py": "g\n"})
    bench.integrate({"src/gone.py": "g\n"})
    bench.integrate({"src/gone.py": None})
    returned(bench, t, "Paths both changed: src/gone.py.")
    check(first != parent, "the fixture moved main")


def stopped_after_the_push(bench: Bench) -> None:
    board, world = bench.board, bench.world

    def stop(argv, _result):
        if "push" in argv:
            raise Crash("push")

    for lands_after in (False, True):
        t, candidate = bench.ticket(files={f"src/mine{lands_after}.py": "mine\n"})
        onto = bench.integrate({f"src/crash{lands_after}.py": "x\n"})
        try:
            bench.publish(t, Runner(after=stop))
            check(False, "the crash stops the run")
        except Crash:
            pass
        moved = world.main()
        check(moved != onto and row(board, t)["commit"] == candidate and comments(board, t) == [], f"{t}: pushed, and not recorded")
        # What landed since builds on it, so main is not "the same change on another main" any more.
        later = bench.integrate({f"src/mine{lands_after}.py": "mine, and more\n"}) if lands_after else moved
        again = Runner()
        result = bench.publish(t, again)
        said = comments(board, t)
        check(result["outcome"] == "published" and again.count("push") == 0 and world.main() == later
              and row(board, t)["commit"] == moved and row(board, t)["audit"], f"{t}: the run after it finds it there: {result} {row(board, t)}")
        check(len(said) == 1 and candidate in said[0] and moved in said[0] and "already on public main" in said[0], said)
    # Stopped before the push: moved anew, onto what main is by then.
    t, candidate = bench.ticket()
    bench.integrate({"src/crash3.py": "x\n"})

    def before(argv):
        if "push" in argv:
            raise Crash("push")

    try:
        bench.publish(t, Runner(before))
        check(False, "the crash stops the run")
    except Crash:
        pass
    onto = bench.integrate({"src/crash4.py": "x\n"})
    published_as(bench, t, candidate, onto, bench.publish(t))


def retried_after_the_push(bench: Bench) -> None:
    """Pushed, and then escalated: the Director's retry is a new attempt, and what it pushed before still counts."""
    board, world = bench.board, bench.world
    for name, later in (("alone", None), ("unrelated", "src/other_retry.py"), ("same", "src/retry_same.py")):
        t, candidate = bench.ticket(files={f"src/retry_{name}.py": "mine\n"})
        bench.integrate({f"src/before_{name}.py": "x\n"})
        runner = Runner()
        # The push lands; bringing the trusted cache up to it does not work.
        runner.answer = lambda argv: failed(argv, "fatal: disk trouble") if runner.count("push") and "--refmap=" in argv else None
        result = bench.publish(t, runner)
        moved = world.main()
        check(result["outcome"] == "escalated" and git("--git-dir", str(world.public), "show", f"{moved}:src/retry_{name}.py") == "mine"
              and moved[:12] in comments(board, t)[-1] and row(board, t)["commit"] == candidate, f"{t}: on main, and escalated: {result}")
        settle, bench.settle = bench.settle, lambda: None  # the ticket stays where it is while another one lands
        try:
            tip = bench.integrate({later: "mine, and more\n"}) if later else moved
        finally:
            bench.settle = settle
        bench.made.append(t)
        check(short(board.act(t, "publication_retry", "director")) == "ok", "the Director retries")
        again = Runner()
        result = bench.publish(t, again)
        now, said = row(board, t), comments(board, t)[-1]
        check(result["outcome"] == "published" and again.count("push") == 0 and world.main() == tip,
              f"{t}, {name}: nothing is sent back, or pushed again: {result}")
        check(now["commit"] == moved and now["audit"] and candidate in said and moved in said and "had already published it as" in said
              and parent_returns(bench, t) == [], f"{t}: recorded as what is on main: {now} {said}")


def new_work_is_new(bench: Bench) -> None:
    """Published as a moved commit, and sent back by the Director: what is built next is not what was published before."""
    board, world = bench.board, bench.world
    t, _ = bench.ticket(files={"src/round.py": "1\n"})
    bench.integrate({"src/round_else.py": "x\n"})
    check(bench.publish(t)["outcome"] == "published", f"{t}: moved and published")
    first = world.main()
    check(short(board.act(t, "director_kick_back", "director", reason="more", missed_problems=1)) == "ok", "sent back")
    commit = world.commit([first], {"src/round.py": "2\n"}, f"{t}: more")
    world.publish(f"roles/app/{t.lower()}", commit)
    check(short(board.act(t, "submit_to_audit", "app", commit_hash=commit)) == "ok"
          and short(board.act(t, "audit_sign_off", "audit")) == "ok", "built on it and approved")
    settle, bench.settle = bench.settle, lambda: None
    try:
        onto = bench.integrate({"src/round_else.py": "y\n"})
    finally:
        bench.settle = settle
    result = bench.publish(t)
    now = row(board, t)["commit"]
    check(result["outcome"] == "published" and now == world.main() and now not in (first, onto)
          and git("--git-dir", str(world.public), "show", "main:src/round.py") == "2", f"{t}: the new work is published: {result}")


def git_fails(bench: Bench) -> None:
    """A git that breaks while the change is moved says nothing about the change: the Director's, in git's words."""
    t, _ = bench.ticket()
    bench.integrate({"src/git_fails.py": "x\n"})
    broken = Runner(lambda argv: subprocess.CompletedProcess(argv, 128, b"", b"fatal: unable to write tree") if "merge-tree" in argv else None)
    pb.escalated(bench, t, "helper", broken, "applying the change failed: fatal: unable to write tree", "Nothing was pushed")
    check(short(bench.board.act(t, "publication_retry", "director")) == "ok" and bench.publish(t)["outcome"] == "published", "and a retry works")


def the_ticket_left_meanwhile(bench: Bench) -> None:
    board, world = bench.board, bench.world
    t, candidate = bench.ticket()
    bench.integrate({"src/left.py": "x\n"})

    def defer_then_push(argv):
        if "push" in argv:
            check(short(board.act(t, "defer", "director")) == "ok", "the Director defers the ticket mid-push")

    result = bench.attempt(t, Runner(defer_then_push))
    said = comments(board, t)
    check(result.get("recorded") is False and row(board, t)["commit"] == candidate and len(said) == 1
          and world.main() in said[0] and candidate in said[0], f"what landed is on the record, with both commits: {result} {said}")


def only_what_the_journal_verified(bench: Bench) -> None:
    board, world = bench.board, bench.world
    t, candidate = bench.ticket()
    other = world.main()
    good = {"approved": candidate, "published": other, "from": other, "onto": other, "held": True, "patch_id": "p",
            "commits": [{"approved": candidate, "published": other, "patch_id": "p"}]}
    with psycopg.connect(board.listener_url, autocommit=True) as conn:
        journal = publisher.Journal(conn)
        attempt = int(journal.begin(t)["attempt"])
        journal.step(attempt, "verified", "", {"candidate_full": candidate, "moved": good}, [])
        for wrong in ({**good, "published": "f" * 40}, {**good, "approved": "f" * 40}, {**good, "commits": []},
                      {**good, "published": candidate}, {**good, "published": "main"}, {**good, "patch_id": "another"}):
            said = pb.refusal(lambda: journal.finish(attempt, "published", "x", {"candidate_full": candidate, "moved": wrong}, []))
            check("the journal did not verify" in said and row(board, t)["commit"] == candidate, f"{wrong} is refused: {said}")
        check(pb.refusal(lambda: conn.execute("SELECT ticket_board.adopt_moved_candidate(%s, %s::jsonb)", (t, json.dumps(good))))
              .startswith("permission denied"), "and there is no other way to it")
        check(journal.finish(attempt, "published", "x", {"candidate_full": candidate, "moved": good}, [])["recorded"]
              and row(board, t)["commit"] == other, "what it verified is recorded")


def a_pair_moves_whole(pair: Pair) -> None:
    bench, board, world = pair.bench, pair.board, pair.world
    t, candidate = pair.submitted()
    first = pair.signed_off(t, candidate)
    pair.returned_for_documentation(t)
    docs = pair.signed_off(t, first, text="Corrected.\n")
    pair.audited(t)
    onto = bench.integrate({"src/pair_else.py": "x\n"})
    before = origin(bench, t)
    result = bench.publish(t)
    line = git("--git-dir", str(world.public), "rev-list", "--reverse", f"{onto}..main").split()
    check(result["outcome"] == "published" and len(line) == 3 and row(board, t)["commit"] == line[-1] == world.main(),
          f"all three commits are on the new main, in one push: {result}")
    check([author(world, c) for c in line] == [author(world, c) for c in (candidate, first, docs)]
          and [patch_id(bench, c) for c in line] == [patch_id(bench, c) for c in (candidate, first, docs)],
          "each the same change, by the same author, in the same order")
    said = comments(board, t)
    check(all(c in said[0] for c in (candidate, first, docs, *line)) and "documentation pair" in said[0], f"and all are named: {said}")
    check(pair.layers(t) == line[1:] and origin(bench, t) == {**before, "commit": line[0], "base": line[0], "docs": line[-1]},
          f"the recorded layer and origin are of the moved commits: {pair.layers(t)} {origin(bench, t)}")
    # One of the two cannot move: neither does.
    t, candidate = pair.submitted()
    pair.signed_off(t, candidate)
    pair.audited(t)
    tip = bench.integrate({f"docs/{t.lower()}.md": "somebody else's\n"})
    pb.returned(bench, t, f"Paths both changed: docs/{t.lower()}.md.")
    check(world.main() == tip and parent_returns(bench, t) == ["publisher publication_return"], "the pair went back whole")


def no_figure_counts_it(bench: Bench) -> None:
    board, world = bench.board, bench.world

    def facts() -> dict:
        return json.loads(board.sql("SET ROLE ticket_board_service; SELECT set_config('ticket_board.caller_role', 'director', false); "
                                    "SELECT ticket_board.review_trial_facts()::text;").splitlines()[-1])

    def kickbacks(t: str) -> str:
        return board.sql(f"SELECT coalesce((SELECT audit_kickbacks FROM ticket_board.ticket_complexity_reworks WHERE ticket_id = '{t}'), 0);")

    def session(t: str) -> None:
        for role in ("app", "audit"):
            board.sql(f"SELECT ticket_board.note_ticket_role_session('{t}', '{role}', 'claude', 'claude-opus-5-5', '', NULL, NULL, 'high', "
                      "NULL, true);", board.listener_url)

    def again(t: str, files: dict) -> str:
        commit = world.commit([world.main()], files, f"{t}: again")
        world.publish(f"roles/app/{t.lower()}", commit)
        check(short(board.act(t, "submit_to_audit", "app", commit_hash=commit)) == "ok", f"{t} submitted again")
        return commit

    # Audit passed it; the Publisher could not move it; Audit passed it again.
    t1, _ = bench.ticket(files={"src/fig.py": "1\n"})
    session(t1)
    bench.integrate({"src/fig.py": "theirs\n"})
    returned(bench, t1, "Paths both changed: src/fig.py.")
    again(t1, {"src/fig.py": "1, theirs\n"})
    check(short(board.act(t1, "audit_sign_off", "audit")) == "ok" and bench.publish(t1)["outcome"] == "published", f"{t1} published")
    check(kickbacks(t1) == "0", "the Publisher's return is no kick-back in the complexity outcomes")
    # Audit itself sent it back for the parent alone, and then for a real problem.
    t2, _ = bench.ticket(files={"src/fig2.py": "1\n"})
    session(t2)
    check(bench.publish(t2)["outcome"] == "published"
          and short(board.act(t2, "director_kick_back", "director", reason="again", missed_problems=0)) == "ok", "one from the Director")
    check(kickbacks(t2) == "1", kickbacks(t2))
    again(t2, {"src/fig2.py": "2\n"})
    check(short(board.act(t2, "audit_kick_back", "audit", reason="main moved", problems=0, review_effort="less")) == "ok", "sent back")
    check(kickbacks(t2) == "2" and parent_returns(bench, t2) == [], "not told apart before the work is back on another base")
    settle, bench.settle = bench.settle, lambda: None
    try:
        bench.made.remove(t2)
        bench.integrate({"src/fig3.py": "x\n"})
        again(t2, {"src/fig2.py": "2\n"})
        check(short(board.act(t2, "audit_kick_back", "audit", reason="a bug", problems=1, review_effort="normal")) == "ok", "a real one")
        check(kickbacks(t2) == "2" and parent_returns(bench, t2) == ["audit audit_kick_back"],
              f"the one for the parent alone is recorded as that and taken off the count: {kickbacks(t2)} {parent_returns(bench, t2)}")
        again(t2, {"src/fig2.py": "3\n"})
        check(short(board.act(t2, "audit_sign_off", "audit")) == "ok" and bench.publish(t2)["outcome"] == "published", f"{t2} published")
        check(kickbacks(t2) == "2" and len(parent_returns(bench, t2)) == 1, "and only once")
        closed = board.act(t2, "mark_done", "director", commit_hash=row(board, t2)["commit"])
        check(short(closed) == "ok" and row(board, t1)["state"] == "done", f"both are closed: {short(closed)} {row(board, t1)}")
        # Approved and returned by the Director, then approved and returned by the Publisher: only the second is for main.
        t3, _ = bench.ticket(files={"src/fig4.py": "1\n"})
        session(t3)
        check(bench.publish(t3)["outcome"] == "published"
              and short(board.act(t3, "director_kick_back", "director", reason="again", missed_problems=0)) == "ok", "one from the Director")
        again(t3, {"src/fig4.py": "2\n"})
        check(short(board.act(t3, "audit_sign_off", "audit")) == "ok", "approved again")
        bench.made.remove(t3)
        bench.integrate({"src/fig4.py": "theirs\n"})
        check(bench.publish(t3)["outcome"] == "returned" and parent_returns(bench, t3) == ["publisher publication_return"], "one from the Publisher")
        again(t3, {"src/fig4.py": "2, theirs\n"})
        check(short(board.act(t3, "audit_sign_off", "audit")) == "ok" and bench.publish(t3)["outcome"] == "published"
              and short(board.act(t3, "mark_done", "director", commit_hash=world.main())) == "ok", f"{t3} closed")
    finally:
        bench.settle = settle
        bench.made = []
    trials = facts()
    figures = {t["id"]: review_comparison.figures(t, trials["since"]) for t in trials["tickets"] if t["id"] in (t1, t2, t3)}
    check([r["parent_return"] for t in trials["tickets"] if t["id"] == t3 for r in t["reviews"] if r["problems"] is not None]
          == [False, True, False], "a return belongs to the verdict just before it, and to no earlier one")
    check((figures[t3]["rounds"], figures[t3]["rebases"]) == (2, 1), figures[t3])
    # t2: approved, a real kick-back, approved.
    check((figures[t1]["rounds"], figures[t1]["rebases"], figures[t2]["rounds"], figures[t2]["rebases"]) == (1, 1, 3, 1), figures)


def upgraded(cluster, root: Path) -> None:
    """A board of the release before, with its verdicts so far, upgraded: the same functions as a new one, and its figures."""
    with mock.patch.object(rrt, "MIGRATION", MIGRATION):
        before = rrt.before_tree(root / "before")
    admin = rrt.build_board(cluster, "moved_up", before=before)
    psql = lambda text: rrt.fixture.psql(admin, text).strip()  # noqa: E731
    old, new = "a" * 40, "b" * 40
    # (ticket, kick-backs counted, whether each went to an implementer, its verdicts: action, problems, base)
    kick, sign = "audit_kick_back", "audit_sign_off"
    told = {"PGU-1": (1, True, [(kick, 0, old), (sign, 0, new)]),  # for the parent alone
            "PGU-2": (2, True, [(kick, 2, old), (kick, 0, old), (sign, 0, new)]),  # one for the work, then one for the parent
            "PGU-3": (1, True, [(kick, 0, old), (sign, 0, old)]),  # nothing named, and on the same base: a round
            "PGU-4": (1, True, [(kick, 1, old), (sign, 0, new)]),
            "PGU-5": (1, True, [(kick, 0, old)]),  # not back yet
            "PGU-6": (1, False, [(kick, 0, old), (sign, 0, new)])}  # went to a queue, so what was counted is another one
    for t, (count, counted, verdicts) in told.items():
        rrt.fixture.seed_postgres_ticket(admin, t, title=t, state="audit", assignee="audit")
        psql(f"INSERT INTO ticket_board.ticket_complexity_reworks (ticket_id, audit_kickbacks) VALUES ('{t}', {count});")
        psql(f"DELETE FROM ticket_board.ticket_stage_periods WHERE ticket_id = '{t}';")
        for n, (action, problems, base) in enumerate(verdicts):
            at = f"timestamptz '2026-12-20 00:00+00' + interval '{n} hours'"
            psql(f"INSERT INTO ticket_board.ticket_review_answers (ticket_id, action, actor, problems, effort, base_commit, recorded_at) "
                 f"VALUES ('{t}', '{action}', 'audit', {problems}, 'normal', '{base}', {at});")
            psql("INSERT INTO ticket_board.ticket_stage_periods (ticket_id, stage, kind, role, entered_at, left_at, left_to) VALUES "
                 f"('{t}', 'audit', 'review', 'audit', {at}, {at} - interval '1 second', '{'in_progress' if counted else 'backlog'}');")
    counts = "SELECT string_agg(audit_kickbacks::text, ' ' ORDER BY ticket_id) FROM ticket_board.ticket_complexity_reworks;"
    check(psql(counts) == "1 2 1 1 1 1", psql(counts))
    rrt.migrate(admin)
    check(psql(counts) == "0 1 1 1 1 1", f"only the kick-backs for the parent alone come off: {psql(counts)}")
    check(psql("SELECT string_agg(ticket_id, ' ' ORDER BY ticket_id) FROM ticket_board.ticket_parent_returns;") == "PGU-1 PGU-2 PGU-6",
          "and each is recorded")
    for again in schema_function_drift.migrations_from(MIGRATION):  # a later one replaced a function of it
        psql(again.read_text())
    check(psql(counts) == "0 1 1 1 1 1", "running it again changes nothing")
    names = re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", MIGRATION.read_text())
    fresh = rrt.build_board(cluster, "moved_new")
    asked = ("SELECT json_build_object('functions', (SELECT json_agg(pg_get_functiondef(p.oid) || coalesce(p.proacl::text, '') ORDER BY p.proname) "
             f"FROM pg_proc p WHERE p.pronamespace = 'ticket_board'::regnamespace AND p.proname = ANY ('{{{','.join(names)}}}')), "
             "'triggers', (SELECT json_agg(pg_get_triggerdef(g.oid) ORDER BY g.tgname) FROM pg_trigger g WHERE g.tgrelid = 'ticket_board.tickets'::regclass "
             "AND NOT g.tgisinternal), 'grants', (SELECT json_agg(c.relname || coalesce(c.relacl::text, '') ORDER BY c.relname) FROM pg_class c "
             "WHERE c.relnamespace = 'ticket_board'::regnamespace AND c.relname LIKE '%parent_returns%'))::text;")
    rbac = (ROOT / "scripts/ticket_board/rbac.sql").read_text()
    psql(rbac)
    rrt.fixture.psql(fresh, rbac)
    one, other = json.loads(psql(asked)), json.loads(rrt.fixture.psql(fresh, asked).strip())
    check(len(names) == len(set(names)) == len(one["functions"]) and one == other, "an upgraded board runs what a new one does")
    check(all(who not in grants for grants in one["grants"] for who in ("audit=", "app=", "ticket_board_service=", "ticket_board_listener=")),
          f"and no role reads the record of returns: {one['grants']}")


def scenario() -> None:
    chosen = [name for name in os.environ.get("SYRD1137_CASES", "").split(",") if name]
    with tempfile.TemporaryDirectory(prefix="syrd1137-") as tmp, temporary_cluster(prefix="syrd1137-pg-") as cluster:
        bench = Bench(cluster, "move", Path(tmp))
        try:
            for case in (moved_in_one_go, on_to_the_user, returned_with_the_reason, a_changed_patch, main_moves_during_the_push,
                         main_holds_it_already, stopped_after_the_push, retried_after_the_push, new_work_is_new, git_fails,
                         the_ticket_left_meanwhile, only_what_the_journal_verified, no_figure_counts_it):
                if not chosen or case.__name__ in chosen:
                    case(bench)
        finally:
            bench.close()
        if not chosen or "a_pair_moves_whole" in chosen:
            pair = Bench(cluster, "pair", Path(tmp), with_publisher(with_documentation_gate(example(), librarian={"runtime": "claude"})))
            try:
                a_pair_moves_whole(Pair(pair))
            finally:
                pair.close()
        if not chosen or "upgraded" in chosen:
            upgraded(cluster, Path(tmp))


def main() -> int:
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    scenario()
    print(f"publisher_move_test: {CHECKS} checks ok (and {pb.CHECKS} of the shared fixture's)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
