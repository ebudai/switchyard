#!/usr/bin/env python3
"""SYRD-1154: a research finding that other tickets wait for is published and recorded, and they are released.

On publisher_board_test's real world (a bare forge, the board's trusted cache of it, the real board with its HTTP server,
the real Publisher over the listener's functions, the real listener's passes), with size review on and off.

* one ticket waiting, several in different stages, one that also waits for another ticket and one that also waits for a
  person: one push, the finding is done, only what is now free is released, and its owner is told once -- all of it as when
  the Director closes a finding without a commit;
* a finding the Publisher moves onto a newer main, and a finding that itself waited for another one;
* the Publisher's other moves with a ticket waiting: published, moved, a documentation pair, no commit, returned, failed,
  and a workflow whose gates take a published ticket straight to done;
* nothing else about a waiting ticket can be written in the Publisher's name, and nothing about any other ticket;
* a finding stuck on an older board, pushed or not, is recorded by a retry after the upgrade.

SYRD1154_CASES=a,b runs only those cases.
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

import publisher_board_test as pb  # noqa: E402
import router_role_board_test as rrt  # noqa: E402
from publisher_board_test import Bench, Runner, comments, example, git, row, short, temporary_cluster  # noqa: E402
from publisher_documentation_pair_test import Pair  # noqa: E402
from research_publication_test import Research, research  # noqa: E402
from schema_function_drift import MIGRATIONS, SCHEMA, owning_migration  # noqa: E402
from scripts.ticket_board import research_stage as rs  # noqa: E402
from scripts.ticket_board.documentation_gate import with_documentation_gate  # noqa: E402
from scripts.ticket_board.publisher_stage import with_publisher  # noqa: E402

MIGRATION = MIGRATIONS / "pgu1122_syrd1154_finding_with_waiters.sql"
SIZE_REVIEW = MIGRATIONS / "pgu1109_syrd1146_finding_size_review.sql"
WINDOW = "only the Publisher takes publication moves"
PERSON = "operator:someone"
#: What a release writes on the ticket it frees.
DERIVED = {"source_json", "row_updated_at"}
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def act(board, t: str, action: str, who: str = "director", **fields) -> None:
    said = short(board.act(t, action, who, **fields))
    check(said == "ok", f"{who}: {action} {t}: {said}")


def whole(board, t: str) -> dict:
    return json.loads(board.sql(f"SELECT to_jsonb(t)::text FROM ticket_board.tickets t WHERE id = '{t}';"))


def open_blockers(board, t: str) -> list[str]:
    return json.loads(board.sql("SELECT coalesce(jsonb_agg(blocker_ticket_id ORDER BY position), '[]')::text FROM "
                                f"ticket_board.ticket_blockers WHERE ticket_id = '{t}' AND NOT resolved;"))


def size_review_on(bench: Bench) -> None:
    bench.board.sql("INSERT INTO ticket_board.size_review_policy (enabled_by, baseline_commit, inventory) "
                    f"VALUES ('director', '{bench.world.base}', '[]');")


class Waiting:
    """Tickets that wait, and what became of them."""

    number = 900

    def __init__(self, lab: Research) -> None:
        self.lab, self.bench, self.board = lab, lab.bench, lab.board
        self.made: list[str] = []

    def ticket(self, *blockers: str, owner: str = "director") -> str:
        """In Analysis with the Director, or in Implementation with `owner`, blocked on `blockers`."""
        Waiting.number += 1
        t = f"PGU-{Waiting.number}"
        pb.fixture.seed_postgres_ticket(self.board.admin, t, title=f"Fixture {t}", state="analysis", assignee="director")
        if blockers:
            act(self.board, t, "set_blockers", blocked_by=list(blockers), blocked_reason="needs the finding")
        if owner != "director":
            act(self.board, t, "route", state="in_progress", assignee=owner)
        self.made.append(t)
        return t

    def finding(self, *, commit: bool = True) -> tuple[str, str]:
        """A finding Audit signed off, and the Director accepted for publication when it has a commit."""
        t = self.lab.seeded()
        found = self.lab.findings_commit(t) if commit else ""
        self.lab.submitted(t, found or None)
        return t, found

    def group(self, finding: str) -> dict[str, str]:
        """Every way of waiting for `finding` at once."""
        other = self.ticket()
        return {
            "director's": self.ticket(finding),
            "app's next": self.ticket(finding, owner="app"),
            "queued behind it": self.ticket(finding, owner="app"),
            "ops's, on another ticket too": self.ticket(finding, other, owner="ops"),
            "on a person too": self.ticket(finding, PERSON),
            "the other ticket": other,
            "waiting for neither": self.ticket(PERSON),
        }

    def told(self) -> list[tuple[str, str]]:
        """What three passes of the listener type, about the tickets that wait."""
        sent = [said for _ in range(3) for said in self.bench.notices()]
        return sorted((pane, text) for pane, text in sent if any(re.search(rf"\b{t}\b", text) for t in self.made))

    def finish(self) -> None:
        for t in self.made:
            if row(self.board, t)["state"] not in ("done", "cancelled"):
                act(self.board, t, "force_move", state="done", assignee="unassigned")
        self.made = []
        for _ in range(3):
            self.bench.notices()


def published(bench: Bench, t: str, *, pushes: int = 1, state: str = "done") -> None:
    runner = Runner()
    result = bench.attempt(t, runner)
    now = row(bench.board, t)
    check(result["outcome"] == "published" and result.get("recorded") and now["state"] == state
          and now["commit"] == bench.world.main(),
          f"{t} is published and recorded, in {state}: {result} {now} {(comments(bench.board, t) or [''])[-1][:300]}")
    check(runner.count("push") == pushes, f"{t}: {pushes} push(es): {runner.count('push')}")


def released(board, before: dict[str, dict], t: str, left: list[str]) -> None:
    """`t` waits for `left` alone now, its copy in source_json says so, and nothing else about it is different."""
    now = whole(board, t)
    changed = {key for key in now if now[key] != before[t][key]}
    check(open_blockers(board, t) == left and now["source_json"]["blocked_by"] == left, f"{t} waits for {left} now: {now['source_json']}")
    check(changed == DERIVED, f"{t}: nothing but that is written on it: {changed}")


def as_any_other_close(lab: Research) -> None:
    """The same tickets behind a finding the Publisher publishes, and behind one the Director closes without a commit."""
    wait, board = Waiting(lab), lab.board
    outcome = []
    for commit in (True, False):
        t, _ = wait.finding(commit=commit)
        names = wait.group(t)
        lab.bench.notices(), wait.told()
        if commit:
            lab.accepted(t)
        before = {w: whole(board, w) for w in names.values()}
        if commit:
            published(lab.bench, t)
        else:
            act(board, t, rs.CLOSE, reason="Nothing to keep.")
            check(row(board, t)["state"] == "done", f"{t} is closed by the Director")
        by_id = {w: name for name, w in names.items()}
        for name, left in {"director's": [], "app's next": [], "queued behind it": [], "on a person too": [PERSON],
                           "ops's, on another ticket too": [names["the other ticket"]]}.items():
            released(board, before, names[name], left)
        for name in ("the other ticket", "waiting for neither"):
            check(whole(board, names[name]) == before[names[name]], f"{name}: untouched")
        told = [(pane, re.sub(r"PGU-\d+", lambda m: by_id.get(m[0], "the finding"), text)) for pane, text in wait.told()]
        for name, pane in (("director's", "pgu-director:0.0"), ("app's next", "pgu-app:0.0")):
            check([p for p, text in told if name in text] == [pane], f"{name}: its owner is told once: {told}")
        check(len(told) == 2, f"and nobody is told of any other: {told}")
        outcome.append(told)
        wait.finish()
    check(outcome[0] == outcome[1], f"the Publisher's close tells what the Director's does: {outcome}")


def one_waiting(lab: Research) -> None:
    """One ticket waits; and the finding is moved onto a main that went on."""
    wait, board = Waiting(lab), lab.board
    for behind in (False, True):
        t, commit = wait.finding()
        lab.accepted(t)
        w = wait.ticket(t, owner="app")
        wait.told()
        if behind:
            lab.bench.integrate({f"src/{t.lower()}.py": "x\n"})
        before = {w: whole(board, w)}
        published(lab.bench, t)
        check((lab.world.main() != commit) == behind, f"{t} was moved: {behind}")
        released(board, before, w, [])
        told = wait.told()
        check([pane for pane, _ in told] == ["pgu-app:0.0"], f"its owner is told once: {told}")
        wait.finish()


def finding_waits_for_a_finding(lab: Research) -> None:
    """One finding in publication waits for another: the first releases it, and it is published in its turn."""
    wait, board = Waiting(lab), lab.board
    first, _ = wait.finding()
    lab.accepted(first)
    second, _ = wait.finding()
    lab.accepted(second)
    act(board, second, "set_blockers", blocked_by=[first], blocked_reason="needs the first")
    check(pb.pending(board) == [first], f"only the first is the Publisher's to take: {pb.pending(board)}")
    before = {second: whole(board, second)}
    published(lab.bench, first)
    released(board, before, second, [])
    check(pb.pending(board) == [second], f"now the second is: {pb.pending(board)}")
    published(lab.bench, second)


def other_moves(lab: Research) -> None:
    """The Publisher's other moves end no ticket, so they release nothing, and a ticket waiting does not stop them."""
    wait, bench, board = Waiting(lab), lab.bench, lab.board

    def still(w: str, before: dict, why: str) -> None:
        check(whole(board, w) == before, f"{why}: the ticket that waits is untouched")

    for moved in (False, True):
        t, _ = bench.ticket()
        w = wait.ticket(t)
        before = whole(board, w)
        if moved:
            bench.integrate({f"src/on_{t.lower()}.py": "x\n"})
        published(bench, t, state="director_review")
        still(w, before, f"published, moved: {moved}")
        act(board, t, "mark_done", commit_hash=row(board, t)["commit"])
        released(board, {w: before}, w, [])
    # Without a commit: nothing to push, and on to Final Sign-Off all the same.
    bench.settle()
    t = wait.ticket(owner="app")
    act(board, t, "submit_to_audit_without_commit", "app", reason="Nothing to commit.")
    act(board, t, "audit_sign_off", "audit")
    w = wait.ticket(t)
    before = whole(board, w)
    runner = Runner()
    result = bench.attempt(t, runner)
    check(result["outcome"] == "published" and row(board, t)["state"] == "director_review" and runner.count("push") == 0,
          f"a ticket without a commit goes on: {result} {row(board, t)}")
    still(w, before, "published without a commit")
    act(board, t, "mark_done")
    released(board, {w: before}, w, [])
    # Returned: an ordinary ticket, and a finding.
    t, _ = bench.ticket(files={"src/both.py": "one\n"})
    w = wait.ticket(t)
    before = whole(board, w)
    bench.integrate({"src/both.py": "two\n"})
    pb.returned(bench, t, "src/both.py")
    still(w, before, "returned")
    t, _ = wait.finding()
    lab.accepted(t)
    w = wait.ticket(t)
    before = whole(board, w)
    bench.integrate({f"docs/research/{t}.md": "somebody else's\n"})
    result = bench.attempt(t)
    check(result["outcome"] == "returned" and row(board, t)["state"] == "research", f"a finding is returned: {result}")
    still(w, before, "a finding returned")
    # Failed, for a reason of its own.
    t, _ = wait.finding()
    lab.accepted(t)
    w = wait.ticket(t)
    before = whole(board, w)
    result = bench.attempt(t, Runner(lambda argv: pb.failed(argv, "fatal: Authentication failed") if "push" in argv else None))
    check(result["outcome"] == "escalated" and row(board, t)["state"] == "publication_failed", f"a failed publication: {result}")
    still(w, before, "failed")
    act(board, t, "publication_retry")
    published(bench, t)
    released(board, {w: before}, w, [])
    wait.finish()


def pair_with_a_waiter(cluster, tmp: Path) -> None:
    """A documentation pair, as approved and moved."""
    bench = Bench(cluster, "pair", tmp, with_publisher(with_documentation_gate(example(), librarian={"runtime": "claude"})))
    try:
        pair, wait = Pair(bench), Waiting(Research(bench))
        for moved in (False, True):
            t, candidate = pair.submitted()
            pair.signed_off(t, candidate)
            pair.audited(t)
            w = wait.ticket(t)
            before = whole(bench.board, w)
            if moved:
                bench.integrate({"src/pair_else.py": "x\n"})
            published(bench, t, state="director_review")
            check(whole(bench.board, w) == before, "a pair is published, and the ticket that waits is untouched")
            act(bench.board, t, "mark_done", commit_hash=row(bench.board, t)["commit"])
            released(bench.board, {w: before}, w, [])
    finally:
        bench.close()


def straight_to_done(cluster, tmp: Path) -> None:
    """A workflow whose gates take a published ticket past every later stage: publication_published closes it."""
    document = example()
    for stage in document["stages"]:
        if stage["name"] == "director_review":
            stage.update(gate="needs_user_signoff", skip_to="done")
    bench = Bench(cluster, "straight", tmp, with_publisher(document))
    try:
        wait = Waiting(Research(bench))
        t, _ = bench.ticket()
        w = wait.ticket(t, owner="ops")
        wait.told()
        before = {w: whole(bench.board, w)}
        published(bench, t)
        released(bench.board, before, w, [])
        told = wait.told()
        check([pane for pane, _ in told] == ["pgu-ops:0.0"], f"its owner is told once: {told}")
    finally:
        bench.close()


def nothing_wider(lab: Research) -> None:
    """In the Publisher's name, from its own window: the refresh of a released ticket passes, and nothing else does."""
    wait, bench, board = Waiting(lab), lab.bench, lab.board
    t, _ = wait.finding()
    w, other = wait.ticket(t), wait.ticket()
    unresolved = wait.ticket(other)
    lab.accepted(t)
    published(bench, t)

    def write(on: str, sets: str, publishing: str = t) -> str:
        before = whole(board, on)
        said = pb.refusal(lambda: board.sql(
            f"BEGIN; SET LOCAL ticket_board.workflow_action = 'finding_published'; SET LOCAL ticket_board.workflow_actor = 'publisher'; "
            f"SET LOCAL ticket_board.publisher_ticket = '{publishing}'; UPDATE ticket_board.tickets SET {sets} WHERE id = '{on}'; ROLLBACK;"))
        check(whole(board, on) == before, f"{sets} on {on} left nothing")
        return said

    refresh = "source_json = ticket_board.build_ticket_source_json(id), row_updated_at = now()"
    check(write(w, refresh) == "accepted", f"the refresh of a released ticket: {write(w, refresh)}")
    columns = json.loads(board.sql(
        "SELECT jsonb_object_agg(column_name, data_type)::text FROM information_schema.columns WHERE table_schema = 'ticket_board' "
        "AND table_name = 'tickets' AND is_generated = 'NEVER';"))
    another = {"boolean": "NOT {0}", "text": "{0} || 'x'", "jsonb": "coalesce({0}, '{{}}') || '{{\"x\": 1}}'",
               "timestamp with time zone": "coalesce({0}, now()) + interval '1 day'"}
    for name, kind in columns.items():
        if name == "row_updated_at":
            continue
        value = another[kind].format(name) if kind != "text" else f"coalesce({name}, '') || 'x'"
        said = write(w, f"{name} = {value}")
        check(said != "accepted", f"{name} of a waiting ticket is not the Publisher's to write: {said}")
        if name in ("title", "body", "commit_hash", "blocked_reason", "source_json", "updated_at"):
            check(WINDOW in said, f"{name}: refused by the window itself: {said}")
            if name != "source_json":
                check(WINDOW in write(w, f"{name} = {value}, {refresh}"), f"nor {name} along with the refresh")
    for on, publishing, why in ((other, t, "a ticket that never waited"), (unresolved, t, "one that waits for something else"),
                                (unresolved, other, "one whose blocker is not done"), (w, "", "outside a publication")):
        said = write(on, refresh, publishing)
        check(WINDOW in said, f"not even the refresh of {why}: {said}")
    # In the run itself: a rule of the board that edits the ticket it frees stops the publication before the push.
    t, _ = wait.finding()
    w = wait.ticket(t)
    lab.accepted(t)
    before = whole(board, w)
    board.sql("CREATE FUNCTION ticket_board.test_edit() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN UPDATE ticket_board.tickets "
              "SET title = 'Edited' WHERE id = NEW.ticket_id; RETURN NULL; END; $$; CREATE TRIGGER test_edit AFTER UPDATE ON "
              "ticket_board.ticket_blockers FOR EACH ROW EXECUTE FUNCTION ticket_board.test_edit();")
    runner = Runner()
    pb.escalated(bench, t, "gate", runner, WINDOW, "Nothing was pushed by this attempt")
    check(runner.count("push") == 0 and whole(board, w) == before, "nothing is pushed, and the ticket that waits is untouched")
    board.sql("DROP TRIGGER test_edit ON ticket_board.ticket_blockers; DROP FUNCTION ticket_board.test_edit();")
    act(board, t, "publication_retry")
    published(bench, t)
    released(board, {w: before}, w, [])
    wait.finish()


def tree_before(migration: Path, into: Path) -> Path:
    """The scripts as they were just before `migration` was added."""
    name = str(migration.relative_to(ROOT))
    adding = subprocess.run(["git", "-C", str(ROOT), "log", "--format=%H", "--diff-filter=A", "--", name], check=True,
                            capture_output=True, text=True).stdout.split()
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", f"{adding[-1]}^" if adding else "HEAD", "scripts"], check=True,
                             capture_output=True)
    into.mkdir()
    subprocess.run(["tar", "-x", "-C", str(into)], input=archive.stdout, check=True)
    check(not (into / name).exists(), f"the older release does not have {migration.name}")
    return into


def stuck(cluster, tmp: Path, name: str, migration: Path, *, pushed: bool, size: bool) -> None:
    """Refused on a board without `migration`; after the upgrade a retry records it, and pushes only what is not on main."""
    before, upgrade = tree_before(migration, tmp / f"before-{name}"), rrt.migrate
    with mock.patch.object(rrt, "migrate", lambda admin, source=ROOT: upgrade(admin, source) if source != ROOT else None):
        bench = Bench(cluster, name, tmp, with_publisher(research(example())), before=before)
    try:
        lab, board = Research(bench), bench.board
        if size:
            size_review_on(bench)
        wait = Waiting(lab)
        t, commit = wait.finding()
        w = wait.ticket(t, owner="app")
        lab.accepted(t)
        waiting = {w: whole(board, w)}
        for attempt in ("the first attempt", "a retry"):
            result = bench.attempt(t)
            said = comments(board, t)[-1]
            check(result["outcome"] == "escalated" and WINDOW in said and row(board, t)["state"] == "publication_failed"
                  and (bench.world.main() == commit) == pushed, f"{attempt} there is refused, on main: {pushed}: {result} {said}")
            if attempt != "a retry":
                act(board, t, "publication_retry")
        upgrade(board.admin)
        wait.told()
        check(whole(board, w)["source_json"] == waiting[w]["source_json"] and open_blockers(board, w) == [t], f"{w} still waits")
        act(board, t, "publication_retry")
        published(bench, t, pushes=0 if pushed else 1)
        check(bench.world.main() == commit, "main carries the finding, once")
        released(board, waiting, w, [])
        told = wait.told()
        check([pane for pane, _ in told] == ["pgu-app:0.0"], f"its owner is told once: {told}")
    finally:
        bench.close()


def one_definition() -> None:
    """What an upgraded board runs is what schema.sql installs last."""
    name = "CREATE OR REPLACE FUNCTION ticket_board.enforce_publisher_window("
    last = lambda text: text[text.rindex(name):text.index("$$;", text.rindex(name))]  # noqa: E731
    owner = owning_migration("enforce_publisher_window")
    check(last(owner.read_text()) == last(SCHEMA.read_text()), f"schema.sql carries {owner.name}'s enforce_publisher_window")


def main() -> int:
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    chosen = [name for name in os.environ.get("SYRD1154_CASES", "").split(",") if name]
    wanted = lambda case: not chosen or case in chosen  # noqa: E731
    one_definition()
    with temporary_cluster(prefix="syrd1154-", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="syrd1154.") as tmp:
        for size in (True, False):
            cases = [case for case in (as_any_other_close, one_waiting, finding_waits_for_a_finding, other_moves, nothing_wider)
                     if wanted(case.__name__)]
            if not cases:
                continue
            bench = Bench(cluster, f"size_{'on' if size else 'off'}", Path(tmp), with_publisher(research(example())))
            try:
                bench.notices()
                lab = Research(bench)
                if size:
                    size_review_on(bench)
                for case in cases:
                    case(lab)
            finally:
                bench.close()
        if wanted("pair_with_a_waiter"):
            pair_with_a_waiter(cluster, Path(tmp))
        if wanted("straight_to_done"):
            straight_to_done(cluster, Path(tmp))
        if wanted("stuck"):
            stuck(cluster, Path(tmp), "pushed", SIZE_REVIEW, pushed=True, size=False)
            stuck(cluster, Path(tmp), "refused", MIGRATION, pushed=False, size=True)
    print(f"finding_with_waiters_test: {CHECKS} checks ok (and {pb.CHECKS} of the shared fixtures')")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
