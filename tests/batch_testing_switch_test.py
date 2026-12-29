#!/usr/bin/env python3
"""SYRD-1223: batch testing is turned on per project, and the roles are told by the board.

Production-built boards, the real HTTP server, the real `ticket-board-write` and `ticket-board-read`, and the real listener
with an injected sender: a board as `switchyard new` composes its workflow, boards of the release before this one that are
upgraded with this tree's migrations, and one whose workflow document is kept by hand.

Each part has a board of its own; name parts on the command line to run only those.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rig  # noqa: E402  (isolates the tmux bus)
import test_batches_board_test as batches  # noqa: E402
from router_role_board_test import Board, example, fixture, migrate, to  # noqa: E402
from schema_function_drift import assert_no_drift, owning_migration  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from scripts import new_project_workflow  # noqa: E402
from scripts.ticket_board import background_child, batch_rule, guides_left, schema_compatibility, workflow_config  # noqa: E402
from scripts.ticket_board.documentation_gate import with_documentation_gate  # noqa: E402
from scripts.ticket_board.notification_activity_hold import ActivityTrace, ChildHoldTrace  # noqa: E402
from scripts.ticket_board.notification_dispatch import ComposerSnapshot  # noqa: E402
from scripts.ticket_board.pane_state import PaneHookState  # noqa: E402
from scripts.ticket_board.plan_gate import with_plan_gate  # noqa: E402
from scripts.ticket_board.research_stage import with_research_stage  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1145_syrd1223_batch_testing_offered.sql"
OFFER = "RECOMMENDED: test in batches"
TOUCHED = "run only the tests this ticket touches"
RECORDED = "review the recorded test runs"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def release_before(root: Path) -> Path:
    """The tree as it stood before this ticket's migration joined it."""
    def git(*args: str, **how) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, **how)
    adding = git("log", "--format=%H", "--diff-filter=A", "--", str(MIGRATION.relative_to(ROOT)), text=True).stdout.split()
    check(adding, "the migration is committed")
    before = root / "before"
    if not before.exists():
        before.mkdir()
        subprocess.run(["tar", "-x", "-C", str(before)], input=git("archive", f"{adding[-1]}^", "scripts").stdout, check=True)
        check(not (before / MIGRATION.relative_to(ROOT)).exists(), "it does not have the migration")
    return before


class Project(batches.Batches):
    """A board on a document of the part's own choosing."""

    def __init__(self, cluster, name: str, root: Path, document: dict, *, before: Path | None = None):
        given = copy.deepcopy(document)
        example_of_batches, batches.example = batches.example, lambda _router: given
        real = rig.migrate

        def upgrade(admin: str, source: Path = ROOT) -> None:
            if before and source == ROOT:  # a project in use when it is upgraded: it has a ticket
                fixture.seed_postgres_ticket(admin, "PGU-1", title="old", state="done", assignee="unassigned", commit_hash="a" * 40)
            real(admin, source)

        try:
            with mock.patch.object(rig, "migrate", upgrade):
                super().__init__(cluster, name, root, every=None, before=before)
        finally:
            batches.example = example_of_batches

    def passes(self, count: int = 4) -> list[tuple[str, str]]:
        """What the listener types in a few passes, each pane's turn over between them."""
        before = len(self.sent)
        for _ in range(count):
            self.busy.clear()
            self.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                     "WHERE dead_lettered_at IS NULL AND claimed_at IS NULL;")
            self.listener.listen_once(max_notifications=self.listener.delivered_count + 100)
        self.busy.clear()
        return self.sent[before:]

    def offers(self) -> list[str]:
        sent = self.passes()
        check(all(target == batches.DIRECTOR for target, text in sent if OFFER in text), "only the Director is offered it")
        return [text for _target, text in sent if OFFER in text]

    def handed(self, implementer: str = "main", reviewer: str = "audit", **flags) -> tuple[str, str]:
        """The hand-offs of one new ticket, to its implementer and then to Audit."""
        made = self.ok(self.write("create-ticket", "--title", "Parser", "--body", "b", *[w for k, v in flags.items() for w in (f"--{k.replace('_', '-')}", v)]))
        ticket = made["id"]
        self.passes()
        self.ok(self.write("route", ticket, "--state", "in_progress", "--assignee", implementer))
        first = [m for m in to(self.passes(), implementer) if m.startswith(f"{ticket} -- ")]
        self.ok(self.write("submit-to-audit-without-commit", ticket, "--reason", "measured", role=implementer))
        second = [m for m in to(self.passes(), reviewer) if m.startswith(f"{ticket} -- ")]
        check(len(first) == 1 and len(second) == 1, ("one hand-off each", first, second))
        self.ok(self.write("audit-sign-off", ticket, "--text", "reviewed", "--problems", "0", "--review-effort", "normal", role=reviewer))
        self.ok(self.write("cancel", ticket, "--reason", "done with it"))
        self.passes()
        return first[0], second[0]

    def document(self) -> dict:
        return self.app.workflow_document()["document"]


PLAIN = ("PGU-{n} -- Parser entered Implementation", "PGU-{n} -- Parser entered Audit")


def plain(said: tuple[str, str]) -> bool:
    """Whether both hand-offs are what they are without batch testing."""
    return all(text.split(" -- ", 1)[1] == want.split(" -- ", 1)[1] for text, want in zip(said, PLAIN))


def composed(root: Path) -> tuple[dict, list[str]]:
    """The workflow `switchyard new` gives a project, by its own composer. Named otherwise there: `pgu`, the fixture's
    project, is not one `new` can make."""
    printed: list[str] = []
    from scripts.ticket_board.project_provision import build_plan

    plan = build_plan(project="acme", project_name="PGU", workflow=None, owner_user="someone", project_repository=root,
                      implementer_roles=["main"], include_designer=False, include_audit=True, audit_roles=["audit"])
    done, _benches = new_project_workflow.compose(
        plan, role_clis=[("director", "claude"), ("main", "claude"), ("audit", "codex")], repository=root, print_func=printed.append)
    return json.loads(json.dumps(done.workflow).replace("acme", "pgu")), printed


def new_project(cluster, root: Path) -> None:
    document, printed = composed(root)
    check(document["batch_testing"] == {"every": 5}, ("a new project declares batch testing, every 5 tickets", document.get("batch_testing")))
    check(sum("batch-testing off" in line for line in printed) == 1, ("and `new` says so, with the way out", printed))
    own = SimpleNamespace(workflow={"batch_testing": {"every": 9}})
    check(new_project_workflow.tested_in_batches(own) is own, "a workflow given to it that says how stays as it is")
    board = Project(cluster, "new_one", root, document)
    try:
        check(board.record()["every"] == 5 and board.record()["on_since"], board.record())
        first, second = board.handed()
        check(TOUCHED in first and RECORDED not in first, ("the implementer is told how to test", first))
        check(RECORDED in second and TOUCHED not in second, ("and Audit how to check that", second))
        title = "x" * 60
        check(all(len(f"PGU-1234 -- {title} entered {stage}. {batch_rule.sentence(part)}") <= 200 for stage, part in
                  (("Implementation", batch_rule.IMPLEMENTATION), ("Audit", batch_rule.REVIEW))), "typed whole in a pane, title and all")
        check("sweep.py" not in first + second and "`" not in first + second, ("no command is named that the project does not declare", first, second))
        check(board.offers() == [], "a project that has it is not offered it")
        board.ok(board.write("batch-testing", "off"))
        check(board.offers() == [], "nor when it turns it off, which was its choice")
    finally:
        Board.close(board)


def older_project(cluster, root: Path) -> None:
    board = Project(cluster, "older_one", root, example(False), before=release_before(root))
    try:
        before = board.document()
        ticket = board.ok(board.write("create-ticket", "--title", "first", "--body", "b"))["id"]
        told = board.offers()
        check(len(told) == 1 and len(told[0]) <= 200, ("after the upgrade one notice, whole in the Director's pane", len((told or [""])[0]), told))
        check("ticket-board-write batch-testing on" in told[0] and "Main is tested whole" in told[0], told)
        board.ok(board.write("cancel", ticket, "--reason", "x"))
        check(plain(board.handed()), ("no hand-off changes until the command is run", board.sent[-6:]))
        migrate(board.admin)
        check(board.offers() == [] and board.document() == before, "the next upgrade gives no second one and changes nothing")

        shown = board.ok(board.write("batch-testing", "on", "--dry-run"))
        check(shown["applied"] is False and shown["before"] == "off" and shown["after"] == {"every": 5}, shown)
        check(TOUCHED in shown["told"]["implementer"] and RECORDED in shown["told"]["audit"], ("it says what each role is told", shown["told"]))
        check(board.document() == before and board.app.workflow_document()["revision"] == shown["revision"], "a dry run writes nothing")
        listener = board.listener
        done = board.ok(board.write("batch-testing", "on"))
        check(done["applied"] and done["told"] == shown["told"], done)
        check(board.document() == {**before, "batch_testing": {"every": 5}}, "nothing else in the document changes")
        first, second = board.handed()
        check(first.endswith(". " + done["told"]["implementer"]) and second.endswith(". " + done["told"]["audit"]),
              ("the hand-offs say what the command showed", first, second))
        check(board.listener is listener, "with the same listener, so nobody was restarted")

        batch = board.passed(board.base_commit)
        off = board.ok(board.write("batch-testing", "off"))
        check(off["applied"] and board.document() == before and off["after"] == "off", off)
        check(plain(board.handed()), "turned off, the hand-offs are as before")
        check(board.record()["last_passed"]["id"] == batch and board.record()["every"] is None, "and the record is kept")
        migrate(board.admin)
        check(board.offers() == [], "who turned it off is not offered it again")
        check("batch-testing on" in board.read("batches"), "but the record says how to turn it on")
    finally:
        Board.close(board)


def by_hand() -> dict:
    """A workflow document somebody keeps by hand: other names, a gate less, settings of its own."""
    text = json.dumps(example(False)).replace('"app"', '"builder"').replace("pgu-app:", "pgu-builder:")
    text = text.replace('"audit"]', '"checker"]').replace('"name": "audit", "kind": "reviewer"', '"name": "checker", "kind": "reviewer"')
    document = json.loads(text)
    for role in document["roles"]:
        if role["name"] == "audit":
            role.update(name="checker", target="pgu-checker:0.0")
    for stage in document["stages"]:
        if stage["name"] == "in_progress":
            stage["label"] = "Building"
    document["board_stall"] = {"threshold_seconds": 5400}
    return document


def kept_by_hand(cluster, root: Path) -> None:
    board = Project(cluster, "by_hand", root, by_hand(), before=release_before(root))
    try:
        before = board.document()
        board.ok(board.write("create-ticket", "--title", "first", "--body", "b"))
        check(len(board.offers()) == 1 and board.offers() == [], "one notice")
        first, second = board.handed("builder", "checker")
        check(TOUCHED not in first and RECORDED not in second, ("no hand-off changes", first, second))
        migrate(board.admin)
        check(board.offers() == [] and board.document() == before, "nor a second notice")
        board.ok(board.write("batch-testing", "on", "--every", "3"))
        check(board.document() == {**before, "batch_testing": {"every": 3}}, "the rest of the document is kept as it was")
        first, second = board.handed("builder", "checker")
        check(TOUCHED in first and RECORDED in second, ("roles with names of their own are told by what they do", first, second))
    finally:
        Board.close(board)


def commands(cluster, root: Path) -> None:
    """The project's own test commands, a ticket of tier full, and who is told nothing."""
    board = Project(cluster, "commands", root, example(False))
    try:
        board.ok(board.write("create-ticket", "--title", "first", "--body", "b"))
        check(board.offers() == [], "a project made by this release is offered nothing, whatever its workflow says")
        said = board.ok(board.write("batch-testing", "on", "--every", "7", "--pick", "make pick", "--run", "make test",
                                    "--check", "vm=make vm"))
        want = {"every": 7, "pick": "make pick", "run": "make test", "checks": [{"name": "vm", "run": "make vm"}]}
        check(board.document()["batch_testing"] == want, board.document()["batch_testing"])
        first, second = board.handed()
        check("picked with `make pick`" in first and "make test" not in first + second and "sweep" not in first + second,
              ("the implementer gets the project's own picker", first, second))
        first, second = board.handed(test_tier="full", test_tier_reason="reader")
        check(first.endswith("Implementation. Test tier: full (reader). Run every test for this ticket: `make test`."),
              ("a ticket of tier full says that instead", first))
        check("Test tier: full (reader). Check that a run of every test is recorded" in second and "batches" not in first + second,
              ("to Audit too", second))
        check(first.endswith(said["told"]["implementer, test tier full"]) and second.endswith(said["told"]["audit, test tier full"]), said["told"])
        first, _second = board.handed(test_tier="partial")
        check("Test tier: partial. Testing is in batches" in first, ("any other tier goes with the rule", first))

        ticket = board.ok(board.write("create-ticket", "--title", "Looks", "--body", "b"))["id"]
        board.ok(board.act(ticket, "set_workflow_flags", "director", needs_inspection=True))
        board.ok(board.write("route", ticket, "--state", "in_progress", "--assignee", "app"))
        board.passes()
        board.ok(board.write("add-comment", ticket, "--text", "Keep the API."))
        check(not any("batches" in m for m in to(board.passes(), "app") if ticket in m), "a notice that hands nothing over says no rule")
        board.ok(board.act(ticket, "submit_to_inspection", "app", commit_hash=board.commit()))
        seen = [m for m in to(board.passes(), "inspector") if ticket in m]
        check(len(seen) == 1 and "batches" not in seen[0], ("an inspector, who tests nothing, is told nothing of it", seen))
        director = [m for t, m in board.sent if t == batches.DIRECTOR]
        check(not any(TOUCHED in m or RECORDED in m for m in director), "nor is the Director")

        board.ok(board.write("batch-testing", "on", "--every", "4"))
        check(board.document()["batch_testing"] == {**want, "every": 4}, "another number keeps the commands")
        board.ok(board.write("batch-testing", "on", "--pick", "", "--check", ""))
        check(board.document()["batch_testing"] == {"every": 4, "run": "make test"}, "an empty value takes a command out")
        same = board.ok(board.write("batch-testing", "on"))
        check(same.get("unchanged") and not same["applied"], ("nothing to change writes nothing", same))
        off = board.ok(board.write("batch-testing", "off", "--dry-run"))
        check(off.get("back_on_with") == "ticket-board-write batch-testing on --every 4 --run 'make test'" and not off["applied"], off)
        check(board.document()["batch_testing"] == {"every": 4, "run": "make test"}, "a dry run of off writes nothing either")
    finally:
        Board.close(board)


def not_code(cluster, root: Path) -> None:
    """The stages and tickets other composers add: research, a plan and the Librarian's review have no tests to run."""
    claude = {"runtime": "claude", "template_role": "main"}
    document = with_plan_gate(with_research_stage(with_documentation_gate(example(False), librarian=claude), researcher=claude), planner=claude)
    board = Project(cluster, "not_code", root, {**document, "batch_testing": {"every": 5, "run": "make test"}})

    def said(ticket: str, role: str) -> str:
        got = [m for m in to(board.passes(6), role) if f"{ticket} -- " in m]  # the Librarian's begins with its cleared session
        check(len(got) == 1, (f"{ticket} is handed to {role} once", got, board.where(ticket)))
        return got[0]

    def silent(ticket: str, role: str) -> None:
        text = said(ticket, role)
        check(not any(w in text for w in ("in batches", "every test", "make test")), (f"{role} is told no test rule", text))

    reviewed = ("--text", "reviewed", "--problems", "0", "--review-effort", "normal")
    try:
        for tier in ((), ("--test-tier", "full", "--test-tier-reason", "reader")):
            def create(title: str, *more: str) -> str:
                return board.ok(board.write("create-ticket", "--title", title, "--body", "b", *more, *tier))["id"]

            asked = create("Can we stream", "--state", "analysis")
            board.ok(board.write("research-brief", asked, "--question", "Does it stream?", "--timebox", "4h", "--usable-answer", "yes or no"))
            board.ok(board.write("start-research", asked))
            silent(asked, "researcher")
            board.ok(board.write("submit-finding-without-commit", asked, "--reason", "It streams.", role="researcher"))
            silent(asked, "audit")

            plan = create("The plan")
            board.passes()
            board.ok(board.write("plan-ticket", plan))
            board.ok(board.write("route", plan, "--state", "in_progress", "--assignee", "planner"))
            silent(plan, "planner")
            board.ok(board.write("submit-to-audit-without-commit", plan, "--reason", "written", role="planner"))
            silent(plan, "audit")

            code = create("Parser", "--unplanned-reason", "a repair")
            board.passes()
            board.ok(board.write("route", code, "--state", "in_progress", "--assignee", "main"))
            check(("Run every test" if tier else TOUCHED) in said(code, "main"), "an ordinary ticket of the same board has the rule")
            board.ok(board.write("require-documentation", code))
            board.ok(board.act(code, "submit_to_audit", "main", commit_hash=board.commit()))
            check(board.where(code)[0] == "documentation", board.where(code))
            silent(code, "librarian")
            board.ok(board.write("documentation-no-change", code, "--reason", "nothing to say", role="librarian"))
            board.ok(board.write("research-sign-off", asked, role="audit"))
            for ticket in (plan, code):
                board.ok(board.write("audit-sign-off", ticket, *reviewed, role="audit"))
            for ticket in (asked, plan, code):
                board.ok(board.write("cancel", ticket, "--reason", "x"))
            board.passes()
    finally:
        Board.close(board)


def refusals(cluster, root: Path) -> None:
    board = Project(cluster, "refusals", root, example(False))
    try:
        before = board.app.workflow_document()
        for role in ("main", "audit"):
            check("refused" in board.write("batch-testing", "on", role=role), f"{role} cannot turn it on")
        for argv, words in ((("on", "--every", "0"), "from 1 to 99"), (("on", "--rerun", "make one"), "go with run"),
                            (("on", "--pick", "x" * 1001), "one shell line"), (("off", "--every", "3"), "takes no other option"),
                            (("on", "--check", "vm"), "NAME=COMMAND")):
            answer = board.write("batch-testing", *argv)
            check(words in answer.get("refused", "") and "Traceback" not in answer["refused"], (argv, answer))
        check(board.app.workflow_document() == before, "a refusal changes nothing")
        board.app.workflow_document, kept = (lambda: {"document": None, "revision": 0}), board.app.workflow_document
        answer = board.write("batch-testing", "on")
        board.app.workflow_document = kept
        check("switchyard adopt-workflow" in answer.get("refused", ""), ("without a declared workflow it names the step", answer))
        answer = board.as_role_sql("director", "SELECT ticket_board.ticket_test_rule('PGU-1', 'main')")
        check("permission denied" in answer.get("refused", ""), ("only the listener reads the rule", answer))
    finally:
        Board.close(board)


def waits(cluster, root: Path) -> None:
    """The offer while work is paused, and one overtaken by the command."""
    board = Project(cluster, "waits", root, example(False), before=release_before(root))
    try:
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        board.ok(board.write("create-ticket", "--title", "first", "--body", "b"))
        check(board.offers() == [], "nothing is offered while work is paused")
        board.ok(board.write("resume-work", "--reason", "x"))
        board.listener.activity_gate = lambda _target: True
        board.listener.listen_once(max_notifications=board.listener.delivered_count + 100)
        waiting = "SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE payload->>'kind' = 'test_batch_offer';"
        check(board.sql(waiting) == "1", "after the resume it is, and waits for the Director's pane")
        board.listener.activity_gate = lambda target: target in board.busy
        board.ok(board.write("batch-testing", "on"))
        check(board.offers() == [] and board.sql(waiting) == "0", "one that the command overtook is dropped")
    finally:
        Board.close(board)


def chosen_first(cluster, root: Path) -> None:
    """An older project whose Director decides before the offer comes."""
    board = Project(cluster, "chosen", root, example(False), before=release_before(root))
    try:
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        board.ok(board.write("create-ticket", "--title", "first", "--body", "b"))
        board.ok(board.write("batch-testing", "on"))
        board.ok(board.write("batch-testing", "off"))
        board.ok(board.write("resume-work", "--reason", "x"))
        check(board.offers() == [], "who has chosen is not offered it")
    finally:
        Board.close(board)


def guides(cluster, root: Path) -> None:
    """The listener's half: the Director is told of the guides an upgrade left, once for each text."""
    board = Project(cluster, "guides", root, {**example(False), "batch_testing": {"every": 5}})
    home, kept = root / "guides-home", os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    where = guides_left.list_path(home, "pgu")
    where.parent.mkdir(parents=True)
    report = Path("/home/someone/Projects/their-project/.switchyard/provision/guides-left.md")

    def upgrade(*names: str, text: str, unknown: tuple[str, ...] = ()) -> None:
        left = [guides_left.change(name, copy="mine", before=None if name in unknown else "old\n", now=f"old\n{text}\n", why="w")
                for name in names]
        where.write_text(guides_left.files(left, report=report, docs=root, release="c" * 40, header=str)[1])

    def told() -> list[str]:
        sent = board.passes()
        check(all(t == batches.DIRECTOR for t, m in sent if "GUIDES" in m), "only the Director is told")
        return [m for _t, m in sent if "GUIDES" in m]

    try:
        upgrade("switchyard-board-guide.md", text="one")
        check(told() == [], "a board without a ticket has nothing to carry it")
        board.ok(board.write("pause-work", "--mode", "drain", "--reason", "x"))
        board.ok(board.write("create-ticket", "--title", "first", "--body", "b"))
        check(told() == [], "nor is it said while work is paused")
        board.ok(board.write("resume-work", "--reason", "x"))
        got = told()
        check(len(got) == 1 and str(report) in got[0] and "switchyard-board-guide.md" in got[0] and len(got[0]) <= 200,
              ("then it names the guide and where what is new is", got))
        check(told() == [], "once")
        upgrade("switchyard-board-guide.md", text="one")
        board.listener._guides_left_seen = None  # a listener started again by the upgrade
        check(told() == [], "a second upgrade to the same text says nothing")
        asked = "SELECT ticket_board.note_guides_left('" + json.dumps(json.loads(where.read_text())["guides"]) + "', 'x')"
        with rig.psycopg.connect(board.listener_url, autocommit=True) as conn:
            check(conn.execute(asked).fetchone()[0] in ("known", b"known"), "the board knows it has said it")
        upgrade("switchyard-board-guide.md", text="two")
        check(len(told()) == 1, "other text in the release does")
        upgrade("switchyard-board-guide.md", "switchyard-director-guide.md", text="two")
        check(len(told()) == 1, "and so does another guide")
        both = ("switchyard-board-guide.md", "switchyard-director-guide.md")
        upgrade(*both, text="three", unknown=both)
        got = told()
        check(len(got) == 1 and "edited here" not in got[0] and "maybe unedited: delete a copy nobody changed" in got[0]
              and both[0] in got[0] and len(got[0]) <= 200, ("where it cannot be told, no guide is called edited", got))
        upgrade(*both, text="four", unknown=both[:1])
        got = told()
        check(len(got) == 1 and "1 may be unedited; edited here: switchyard-director-guide.md." in got[0] and both[0] not in got[0]
              and len(got[0]) <= 200, ("with both kinds only the edited one is called that", got))
        upgrade(text="")
        check(told() == [], "none left, nothing said")
        where.write_text("{")
        check(told() == [], "a list that cannot be read does not stop the listener")
    finally:
        os.environ.update(HOME=kept) if kept is not None else os.environ.pop("HOME")
        Board.close(board)


def upgraded_as_fresh(cluster, root: Path) -> None:
    before = release_before(root)
    admin = rig.build_board(cluster, "was_older", before=before)
    fixture.psql(admin, MIGRATION.read_text())  # by itself: rbac.sql, run after it, would hide a grant left open
    names = "test_batch|batch_testing|ticket_test_rule|guides_left"
    left_open = fixture.psql(admin, "SELECT string_agg(oid::regprocedure::text, ' ') FROM pg_proc WHERE pronamespace = 'ticket_board'::regnamespace "
                                    f"AND proname ~ '{names}' AND has_function_privilege('public', oid, 'EXECUTE');").strip()
    check(left_open == "", ("the migration leaves none of its functions to everybody", left_open))
    migrate(admin)
    migrate(admin)
    seen = [fixture.psql(url, "SELECT string_agg(what, ' ' ORDER BY what) FROM (SELECT p.oid::regprocedure::text || '=' || md5(pg_get_functiondef(p.oid)) "
                              "|| coalesce((SELECT string_agg(a::text, ',' ORDER BY a::text) FROM unnest(p.proacl) a), 'default') AS what FROM pg_proc p "
                              f"WHERE p.pronamespace = 'ticket_board'::regnamespace AND p.proname ~ '{names}' "
                              "UNION ALL SELECT c.relname || '=' || coalesce((SELECT string_agg(a::text, ',' ORDER BY a::text) FROM unnest(c.relacl) a), 'default') "
                              "|| (SELECT string_agg(attname, ',' ORDER BY attnum) FROM pg_attribute WHERE attrelid = c.oid AND attnum > 0) FROM pg_class c "
                              f"WHERE c.relnamespace = 'ticket_board'::regnamespace AND c.relkind = 'r' AND c.relname ~ '{names}') x;")
            for url in (admin, rig.build_board(cluster, "was_fresh"))]
    check(seen[0] == seen[1] and "guides_left_told" in seen[0], ("upgraded is as fresh", seen))
    for name in ("note_batch_testing_declared", "offer_batch_testing", "note_test_batch_due", "test_batch_notice_is_current",
                 "test_batch_rule_message", "test_batch_rule_targets", "test_batch_rule_delivered_text",
                 "ticket_test_rule", "note_guides_left"):
        assert_no_drift(name)
        later = {
            "note_batch_testing_declared": "syrd1281_batch_rule_notice",
            "test_batch_notice_is_current": "syrd1281_batch_rule_notice",
            "test_batch_rule_message": "syrd1281_batch_rule_notice",
            "test_batch_rule_targets": "syrd1281_batch_rule_notice",
            "test_batch_rule_delivered_text": "syrd1281_batch_rule_notice",
            "note_test_batch_due": "syrd1244_batch_when_no_work",
        }
        check(owning_migration(name).name.endswith(f"_{later[name]}.sql") if name in later else owning_migration(name).name == MIGRATION.name, name)
    offered = "SELECT offered_at IS NOT NULL FROM ticket_board.test_batch_state;"
    clear = "UPDATE ticket_board.test_batch_state SET offered_at = NULL, on_since = NULL;"
    fixture.psql(admin, clear + MIGRATION.read_text())
    check(fixture.psql(admin, offered).strip() == "t", "a board that is being made has nothing to be offered")
    fixture.psql(admin, clear + "INSERT INTO ticket_board.workflow_configuration (singleton, revision, document) VALUES (true, 1, '{}');" + MIGRATION.read_text())
    check(fixture.psql(admin, offered).strip() == "f", "one with a workflow and no ticket yet is an older project")
    fixture.psql(admin, "DELETE FROM ticket_board.workflow_configuration;")
    fixture.seed_postgres_ticket(admin, "PGU-1", title="old", state="done", assignee="unassigned", commit_hash="a" * 40)
    fixture.psql(admin, clear + MIGRATION.read_text())
    check(fixture.psql(admin, offered).strip() == "f", "and so is one with a ticket and no declared workflow")
    fixture.psql(admin, "UPDATE ticket_board.test_batch_state SET offered_at = NULL, on_since = now();")
    fixture.psql(admin, MIGRATION.read_text())
    check(fixture.psql(admin, "SELECT offered_at IS NOT NULL FROM ticket_board.test_batch_state;").strip() == "t",
          "a project that has it on when it is upgraded was not waiting for an offer")
    workflow_config.validate({**example(False), "batch_testing": {"pick": "make pick"}})
    rule = schema_compatibility.DECLARED[MIGRATION.name]
    check(rule.compatible and "'pick'" in rule.holds_while, "a rollback to a release that refuses `pick` is refused while it is declared")
    check(fixture.psql(admin, f"SELECT {rule.holds_while};").strip() == "t", "and goes ahead without it")


def active_roles_notified(cluster, root: Path) -> None:
    """SYRD-1281: turning batch testing on or off (or changing its commands) tells roles already at work once, right away."""
    board = Project(cluster, "active_roles", root, example(False))
    try:
        # Set up roles already holding work:
        # - main: active normal ticket in Implementation, plus a second ticket queued behind it
        # - app: active ticket with test_tier=full in Implementation
        # - audit: normal ticket in Audit
        # - inspector: ticket in Inspection (not a test-running/reviewing stage -> told nothing)
        t_main = board.ok(board.write("create-ticket", "--title", "Main work", "--body", "b"))["id"]
        t_main_q = board.ok(board.write("create-ticket", "--title", "Main queued", "--body", "b"))["id"]
        t_app = board.ok(board.write("create-ticket", "--title", "App full", "--body", "b",
                                     "--test-tier", "full", "--test-tier-reason", "changes suite"))["id"]
        t_audit = board.ok(board.write("create-ticket", "--title", "Audit work", "--body", "b"))["id"]
        t_insp = board.ok(board.write("create-ticket", "--title", "Inspect work", "--body", "b"))["id"]
        board.ok(board.act(t_insp, "set_workflow_flags", "director", needs_inspection=True))
        board.passes()

        board.ok(board.write("route", t_audit, "--state", "in_progress", "--assignee", "ops"))
        board.passes()
        board.ok(board.act(t_audit, "submit_to_audit", "ops", commit_hash=board.commit()))
        board.passes()

        board.ok(board.write("route", t_main, "--state", "in_progress", "--assignee", "main"))
        board.ok(board.write("route", t_main_q, "--state", "in_progress", "--assignee", "main"))
        board.ok(board.write("route", t_app, "--state", "in_progress", "--assignee", "app"))
        board.passes()

        # Dry run enqueues nothing.
        board.ok(board.write("batch-testing", "on", "--pick", "make pick", "--run", "make test", "--dry-run"))
        check(board.passes() == [], "dry-run enqueues no rule notices")

        # Turn batch testing ON: main, app, and audit each get told once, right away; inspector and director do not.
        board.ok(board.write("batch-testing", "on", "--pick", "make pick", "--run", "make test"))
        sent = board.passes()
        main_msgs = to(sent, "main")
        app_msgs = to(sent, "app")
        audit_msgs = to(sent, "audit")
        insp_msgs = to(sent, "inspector")
        dir_msgs = [m for t, m in sent if t == batches.DIRECTOR]
        check(len(main_msgs) == 1 and t_main in main_msgs[0] and t_main_q not in main_msgs[0]
              and "Batch testing is now on" in main_msgs[0] and "picked with `make pick`" in main_msgs[0]
              and len(main_msgs[0]) <= 200, ("main told once for active ticket", main_msgs))
        check(len(app_msgs) == 1 and t_app in app_msgs[0] and "test tier full" in app_msgs[0]
              and "run every test for this ticket: `make test`" in app_msgs[0]
              and len(app_msgs[0]) <= 200, ("app told once with full tier rule", app_msgs))
        check(len(audit_msgs) == 1 and t_audit in audit_msgs[0] and "Batch testing is now on" in audit_msgs[0]
              and RECORDED in audit_msgs[0] and len(audit_msgs[0]) <= 200, ("audit told once", audit_msgs))
        check(insp_msgs == [], ("inspector is not told", insp_msgs))
        check(dir_msgs == [], ("director is not told", dir_msgs))

        # Changing only --every enqueues nothing (no role's rule changed).
        board.ok(board.write("batch-testing", "on", "--every", "3"))
        check(board.passes() == [], "changing only --every tells nobody")

        # Changing --pick tells main (non-full implementer), not app (full) and not audit (reviewer).
        board.ok(board.write("batch-testing", "on", "--pick", "make pick2"))
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and "Batch testing updated" in to(sent, "main")[0]
              and "picked with `make pick2`" in to(sent, "main")[0], ("main gets updated picker", sent))
        check(to(sent, "app") == [] and to(sent, "audit") == [], ("app (full) and audit unchanged", sent))

        # Turning OFF tells main, app, and audit once, right away.
        board.ok(board.write("batch-testing", "off"))
        sent = board.passes()
        for role, tid in (("main", t_main), ("app", t_app), ("audit", t_audit)):
            msgs = to(sent, role)
            check(len(msgs) == 1 and tid in msgs[0] and "Batch testing is now off" in msgs[0]
                  and len(msgs[0]) <= 200, (f"{role} told off once", msgs))
        check(to(sent, "inspector") == [], "inspector still not told on off")

        # If batch-testing on is overtaken by batch-testing off before delivery, the stale 'on' notice is dropped.
        board.ok(board.write("batch-testing", "on"))
        board.ok(board.write("batch-testing", "off"))
        sent = board.passes()
        for role in ("main", "app", "audit"):
            msgs = to(sent, role)
            check(len(msgs) == 1 and "Batch testing is now off" in msgs[0], (f"only off delivered to {role}", msgs))

        # SYRD-1281: on -> off -> on with the SAME commands before delivery delivers "on" once, not twice.
        board.ok(board.write("batch-testing", "on"))
        board.ok(board.write("batch-testing", "off"))
        board.ok(board.write("batch-testing", "on"))
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and "Batch testing is now on" in to(sent, "main")[0],
              ("on/off/on with identical commands delivers once", to(sent, "main")))

        # SYRD-1281: unrelated --every after on does not drop the queued rule notice.
        board.ok(board.write("batch-testing", "off"))
        board.passes()
        board.ok(board.write("batch-testing", "on", "--pick", "make a"))
        board.ok(board.write("batch-testing", "on", "--every", "4"))
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and "picked with `make a`" in to(sent, "main")[0],
              ("on + unrelated --every delivers once with make a", to(sent, "main")))

        # SYRD-1281: updating --pick twice before delivery delivers only the latest picker,
        # and test_batch_notice_is_current rejects a payload carrying an older picker.
        board.ok(board.write("batch-testing", "on", "--pick", "make p1"))
        board.ok(board.write("batch-testing", "on", "--pick", "make p2"))
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and "picked with `make p2`" in to(sent, "main")[0],
              ("only latest picker delivered", to(sent, "main")))
        stale_pick_payload = json.dumps({"reason": "test_batch_rule", "id": t_main, "target_role": "main",
                                         "part": "implementation", "on": True, "full": False, "pick": "make p1"})
        check(board.sql(f"SELECT ticket_board.test_batch_notice_is_current($${stale_pick_payload}$$::jsonb);").strip() == "f",
              "test_batch_notice_is_current rejects stale picker")

        # SYRD-1281: changing test_tier to full before delivery drops the queued non-full rule notice.
        board.ok(board.write("batch-testing", "off"))
        board.passes()
        board.ok(board.write("batch-testing", "on"))
        board.ok(board.act(t_main, "set_workflow_flags", "director", test_tier="full", test_tier_reason="now full"))
        check(to(board.passes(), "main") == [], "stale non-full rule notice dropped when tier becomes full")
        board.ok(board.act(t_main, "set_workflow_flags", "director", test_tier=None))

        # SYRD-1281: batch-testing off respects test_tier=partial (does not ask for a full suite),
        # and changing tier to partial before delivery drops a queued non-partial 'off' notice.
        board.ok(board.act(t_main, "set_workflow_flags", "director", test_tier="partial", test_tier_reason="docs only"))
        board.ok(board.act(t_audit, "set_workflow_flags", "director", test_tier="partial", test_tier_reason="docs only"))
        board.ok(board.write("batch-testing", "off"))
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and "partial test tier" in to(sent, "main")[0]
              and "full test suite" not in to(sent, "main")[0], ("partial main off wording", to(sent, "main")))
        check(len(to(sent, "audit")) == 1 and "partial test tier" in to(sent, "audit")[0]
              and "full test run" not in to(sent, "audit")[0], ("partial audit off wording", to(sent, "audit")))
        board.ok(board.act(t_main, "set_workflow_flags", "director", test_tier=None))
        board.ok(board.write("batch-testing", "on"))
        board.passes()
        board.ok(board.write("batch-testing", "off"))
        board.ok(board.act(t_main, "set_workflow_flags", "director", test_tier="partial", test_tier_reason="now partial"))
        check(to(board.passes(), "main") == [], "stale non-partial off notice dropped when tier becomes partial")
        board.ok(board.act(t_main, "set_workflow_flags", "director", test_tier=None))

        # SYRD-1281: owner of an already-handed-over blocked or manually-controlled ticket still hears the rule.
        board.ok(board.write("cancel", t_main_q, "--reason", "done"))
        board.passes()
        board.ok(board.write("set-blockers", t_main, "--blocked-by", "operator:Eric", "--blocked-reason", "wait"))
        board.passes()
        board.ok(board.write("batch-testing", "on"))
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and t_main in to(sent, "main")[0] and "Batch testing is now on" in to(sent, "main")[0],
              ("blocked owner still receives rule notice", to(sent, "main")))
        board.ok(board.write("release-external-blocker", t_main, "--ref", "operator:eric", "--reason", "done"))
        board.passes()
        board.ok(board.act(t_main, "set_manually_controlled", "director", manually_controlled=True))
        board.passes()
        board.ok(board.write("batch-testing", "off"))
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and t_main in to(sent, "main")[0] and "Batch testing is now off" in to(sent, "main")[0],
              ("manually-controlled owner still receives rule notice", to(sent, "main")))
        board.ok(board.act(t_main, "set_manually_controlled", "director", manually_controlled=False))
        board.passes()

        # If a role finishes its ticket before the rule notice is delivered, the notice is dropped as stale.
        board.ok(board.write("batch-testing", "on"))
        board.ok(board.write("cancel", t_main, "--reason", "done"))
        sent = board.passes()
        check(not any(t_main in m and "Batch testing" in m for m in to(sent, "main")),
              ("stale rule notice dropped after ticket finished", to(sent, "main")))

        # SYRD-1281: a ticket routed but not yet handed over does not get a separate rule notice;
        # its own hand-off carries the rule once.
        board.ok(board.write("batch-testing", "off"))
        board.passes()
        t_fresh = board.ok(board.write("create-ticket", "--title", "Fresh", "--body", "b"))["id"]
        board.passes()
        board.ok(board.write("route", t_fresh, "--state", "in_progress", "--assignee", "main"))
        board.ok(board.write("batch-testing", "on"))
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and t_fresh in to(sent, "main")[0] and "entered Implementation" in to(sent, "main")[0]
              and "Testing is in batches:" in to(sent, "main")[0],
              ("un-handed ticket gets only hand-off with rule", to(sent, "main")))
        board.ok(board.write("cancel", t_fresh, "--reason", "done"))
        board.passes()

        # Inspector (non-test-reviewing gate) is not told when batch testing toggles.
        board.ok(board.write("route", t_insp, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        board.ok(board.act(t_insp, "submit_to_inspection", "main", commit_hash=board.commit()))
        board.passes()
        board.ok(board.write("batch-testing", "off"))
        check(to(board.passes(), "inspector") == [], "inspector is not told on batch-testing off")
        board.ok(board.write("batch-testing", "on"))
        check(to(board.passes(), "inspector") == [], "inspector is not told on batch-testing on")
    finally:
        Board.close(board)


def rule_notice_past_background_command(cluster, root: Path) -> None:
    """SYRD-1281: a batch-testing rule notice is typed past a running background command when idle with empty composer."""
    board = Project(cluster, "rule_bypass", root, example(False))
    try:
        t_main = board.ok(board.write("create-ticket", "--title", "Long sweep", "--body", "b"))["id"]
        board.passes()
        board.ok(board.write("route", t_main, "--state", "in_progress", "--assignee", "main"))
        board.passes()

        target = "pgu-main:0.0"
        holder = background_child.Holder(session=4242, pgid=4242, pid=4242, started_at=100.0,
                                         command="python3 tests/sweep.py", cwd="/tmp/wt", finished_turn=True)

        class FakeStateStore:
            def __init__(self) -> None:
                self.state: PaneHookState | None = PaneHookState(
                    target=target, state="idle", updated_at=1000.0, source="claude.Stop", turn_ended_at=1000.0,
                )

            def read(self, _target: str) -> PaneHookState | None:
                return self.state

        class FakeGate:
            def __init__(self) -> None:
                self.state_store = FakeStateStore()
                self.role_targets: dict[str, str] = {}
                self.role_identities: dict[str, object] = {}
                self.trace: ActivityTrace = ActivityTrace(False, "idle")

            def is_busy(self, _target: str) -> bool:
                return self.trace.busy

            def pre_send_busy(self, _target: str) -> bool:
                return self.trace.busy

            def last_trace(self, _target: str) -> ActivityTrace:
                return self.trace

            def child_holders(self, _target: str) -> tuple[background_child.Holder, ...]:
                return getattr(self.trace, "holders", ())

        gate = FakeGate()
        board.listener.activity_gate = gate.is_busy
        composer = ComposerSnapshot(available=True, active=False)
        board.listener.dispatch._composer_snapshot = lambda _target: composer

        # 1. Delivered past prior_turn_child_work ("a command an earlier turn started is still running").
        gate.trace = ChildHoldTrace(True, "prior_turn_child_work", "d1", (holder,))
        board.ok(board.write("batch-testing", "on"))
        sent = board.passes(2)
        check(len(to(sent, "main")) == 1 and "Batch testing is now on" in to(sent, "main")[0],
              ("rule notice delivered past prior_turn_child_work", sent))
        bypass_trace = board.sql(
            "SELECT count(*) FROM ticket_board.notification_trace "
            f"WHERE ticket_id = '{t_main}' AND kind = 'test_batch_rule' "
            f"AND event = 'gate_bypass' AND busy_reason = '{batch_rule.BYPASS_REASON}';"
        ).strip()
        check(bypass_trace == "1", ("gate_bypass trace recorded", bypass_trace))

        # 2. Delivered past pane_child_work ("a command it started is still running").
        gate.trace = ChildHoldTrace(True, "pane_child_work", "d2", (holder,))
        board.ok(board.write("batch-testing", "off"))
        sent = board.passes(2)
        check(len(to(sent, "main")) == 1 and "Batch testing is now off" in to(sent, "main")[0],
              ("rule notice delivered past pane_child_work", sent))

        # 3. Delivered past orphaned_prior_turn_waiter.
        gate.trace = ChildHoldTrace(True, "orphaned_prior_turn_waiter", "d3", (holder,))
        board.ok(board.write("batch-testing", "on"))
        sent = board.passes(2)
        check(len(to(sent, "main")) == 1 and "Batch testing is now on" in to(sent, "main")[0],
              ("rule notice delivered past orphaned_prior_turn_waiter", sent))

        # 4. Ordinary comment notice is STILL held behind prior_turn_child_work.
        gate.trace = ChildHoldTrace(True, "prior_turn_child_work", "d4", (holder,))
        board.ok(board.write("add-comment", t_main, "--text", "Ordinary comment."))
        sent = board.passes(2)
        check(to(sent, "main") == [], ("ordinary comment stays held behind child work", sent))

        # 5. Rule notice is HELD when a turn is under way (hook_busy).
        gate.state_store.state = PaneHookState(target=target, state="busy", updated_at=1001.0, source="claude.UserPromptSubmit")
        gate.trace = ActivityTrace(True, "hook_busy", "d5")
        board.ok(board.write("batch-testing", "off"))
        sent = board.passes(2)
        check(to(sent, "main") == [], ("rule notice held during active turn", sent))

        # 6. Rule notice is HELD when composer is non-empty (even with trusted idle + child hold).
        gate.state_store.state = PaneHookState(target=target, state="idle", updated_at=1002.0, source="claude.Stop", turn_ended_at=1002.0)
        gate.trace = ChildHoldTrace(True, "prior_turn_child_work", "d6", (holder,))
        composer = ComposerSnapshot(available=True, active=True, content_length=16)
        sent = board.passes(2)
        check(to(sent, "main") == [], ("rule notice held when composer is non-empty", sent))

        # 7. Rule notice is HELD when hook state is not a trusted idle source.
        composer = ComposerSnapshot(available=True, active=False)
        gate.state_store.state = PaneHookState(target=target, state="idle", updated_at=1003.0, source="team_launcher.seed")
        sent = board.passes(2)
        check(to(sent, "main") == [], ("rule notice held with untrusted idle source", sent))

        # 8. Once trusted idle and composer empty, the held 'off' rule notice delivers past child work.
        gate.state_store.state = PaneHookState(target=target, state="idle", updated_at=1004.0, source="claude.Stop", turn_ended_at=1004.0)
        sent = board.passes(2)
        check(len(to(sent, "main")) == 1 and "Batch testing is now off" in to(sent, "main")[0],
              ("rule notice delivers once turn ends and composer is empty", sent))

        # 9. If somebody begins typing between activity_gate and pre_send_recheck, delivery is held at recheck.
        look = [0]
        def _typed_at_recheck(_target: str) -> ComposerSnapshot:
            look[0] += 1
            return ComposerSnapshot(available=True, active=(look[0] % 2 == 0), content_length=9 if look[0] % 2 == 0 else 0)
        board.listener.dispatch._composer_snapshot = _typed_at_recheck
        board.ok(board.write("batch-testing", "on"))
        check(to(board.passes(1), "main") == [], "rule notice held when composer becomes non-empty at pre_send_recheck")
        board.listener.dispatch._composer_snapshot = lambda _target: ComposerSnapshot(available=True, active=False)
        sent = board.passes(2)
        check(len(to(sent, "main")) == 1 and "Batch testing is now on" in to(sent, "main")[0],
              ("rule notice delivers once composer is empty at both looks", sent))

        # 10. A rule notice never overtakes a hand-off held behind a previous ticket's background command.
        gate.trace = ActivityTrace(False, "idle", "d9")
        board.ok(board.write("cancel", t_main, "--reason", "done"))
        board.passes()
        t_next = board.ok(board.write("create-ticket", "--title", "Next ticket", "--body", "b"))["id"]
        board.passes()
        gate.trace = ChildHoldTrace(True, "prior_turn_child_work", "d10", (holder,))
        board.ok(board.write("route", t_next, "--state", "in_progress", "--assignee", "main"))
        check(to(board.passes(2), "main") == [], "new ticket hand-off held behind old command")
        board.ok(board.write("batch-testing", "off"))
        check(to(board.passes(2), "main") == [], "rule notice does not overtake un-handed ticket's held hand-off")
        gate.trace = ActivityTrace(False, "idle", "d11")
        sent = board.passes(2)
        check(len(to(sent, "main")) == 1 and t_next in to(sent, "main")[0] and "entered Implementation" in to(sent, "main")[0],
              ("hand-off delivers once command ends", sent))

        # 11. Left and sent back while a command runs: the old rule notice queued before leaving is dropped,
        # never typed before the new held hand-off.
        gate.state_store.state = PaneHookState(target=target, state="busy", updated_at=1005.0, source="claude.UserPromptSubmit")
        gate.trace = ActivityTrace(True, "hook_busy", "d12")
        board.ok(board.write("batch-testing", "on"))
        check(to(board.passes(2), "main") == [], "rule notice held during turn")
        board.ok(board.act(t_next, "submit_to_audit", "main", commit_hash=board.commit()))
        board.ok(board.act(t_next, "audit_kick_back", "audit", reason="needs work", problems=1,
                           review_effort="normal", needed_complexity=1))
        gate.state_store.state = PaneHookState(target=target, state="idle", updated_at=1006.0, source="claude.Stop", turn_ended_at=1006.0)
        gate.trace = ChildHoldTrace(True, "prior_turn_child_work", "d13", (holder,))
        check(to(board.passes(2), "main") == [], "old rule notice dropped after ticket left and returned un-handed")
        gate.trace = ActivityTrace(False, "idle", "d14")
        sent = board.passes(2)
        check(len(to(sent, "main")) == 1 and t_next in to(sent, "main")[0] and "is active again" in to(sent, "main")[0]
              and "Testing is in batches:" in to(sent, "main")[0],
              ("returned ticket hand-off delivers with rule once command ends", sent))
        board.ok(board.write("cancel", t_next, "--reason", "done"))
        board.passes()

        # 12. Two handed-over reviews on a non-ephemeral reviewer:
        # - when both are free, most recently handed over is named;
        # - when the newer one is blocked, the free one is preferred;
        # - if the named review leaves before delivery, the notice re-renders for the remaining review.
        board.ok(board.write("batch-testing", "off"))
        board.passes()
        t_r1 = board.ok(board.write("create-ticket", "--title", "Rev 1", "--body", "b"))["id"]
        t_r2 = board.ok(board.write("create-ticket", "--title", "Rev 2", "--body", "b"))["id"]
        board.passes()
        board.ok(board.write("route", t_r1, "--state", "in_progress", "--assignee", "main"))
        board.ok(board.write("route", t_r2, "--state", "in_progress", "--assignee", "app"))
        board.passes()
        board.ok(board.act(t_r1, "submit_to_audit", "main", commit_hash=board.commit()))
        board.passes()
        board.ok(board.act(t_r2, "submit_to_audit", "app", commit_hash=board.commit()))
        board.passes()  # t_r2 handed over after t_r1
        board.ok(board.write("batch-testing", "on"))
        sent = board.passes()
        check(len(to(sent, "audit")) == 1 and t_r2 in to(sent, "audit")[0],
              ("most recently handed-over review named when both free", to(sent, "audit")))
        board.ok(board.write("set-blockers", t_r2, "--blocked-by", "operator:Eric", "--blocked-reason", "wait"))
        board.passes()
        board.ok(board.write("batch-testing", "off"))
        sent = board.passes()
        check(len(to(sent, "audit")) == 1 and t_r1 in to(sent, "audit")[0],
              ("free review preferred over blocked newer review", to(sent, "audit")))
        board.ok(board.write("release-external-blocker", t_r2, "--ref", "operator:eric", "--reason", "done"))
        board.passes()
        board.ok(board.write("batch-testing", "on"))
        board.ok(board.act(t_r2, "defer", "director", reason="later"))
        sent = board.passes()
        check(len(to(sent, "audit")) == 1 and t_r1 in to(sent, "audit")[0] and t_r2 not in to(sent, "audit")[0]
              and "Batch testing is now on" in to(sent, "audit")[0],
              ("rule notice falls back to remaining handed-over review when named review leaves", to(sent, "audit")))
        board.ok(board.act(t_r1, "defer", "director", reason="later"))
        board.passes()

        # 13. Non-ephemeral implementer holding a blocked handed-over ticket A and an active ticket B:
        # - if B is submitted before delivery, the rule notice falls back to A;
        # - fallback uses A's own test tier (full on `on`, partial on `off`), live picker after `pick` changed
        #   while B was full (`full_named_pick_changed`), `was_on` wording (`Batch testing updated`) on a picker update,
        #   and never names an un-handed queued ticket (`fb_unhanded_beside`).
        board.ok(board.write("batch-testing", "off"))
        board.passes()
        t_a = board.ok(board.write("create-ticket", "--title", "Blocked A", "--body", "b"))["id"]
        t_b = board.ok(board.write("create-ticket", "--title", "Active B", "--body", "b"))["id"]
        board.passes()
        board.ok(board.write("route", t_a, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        board.ok(board.write("set-blockers", t_a, "--blocked-by", "operator:Eric", "--blocked-reason", "wait"))
        board.passes()
        board.ok(board.write("route", t_b, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        gate.state_store.state = PaneHookState(target=target, state="busy", updated_at=1007.0, source="claude.UserPromptSubmit")
        gate.trace = ActivityTrace(True, "hook_busy", "d15")
        board.ok(board.write("batch-testing", "on"))
        check(to(board.passes(2), "main") == [], "rule notice held while main busy on B")
        board.ok(board.act(t_b, "submit_to_audit", "main", commit_hash=board.commit()))
        gate.trace = ActivityTrace(False, "idle", "d16")
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and t_a in to(sent, "main")[0] and "Batch testing is now on" in to(sent, "main")[0],
              ("rule notice falls back to blocked handed-over A when B leaves", to(sent, "main")))
        board.ok(board.act(t_b, "defer", "director", reason="later"))
        board.passes()

        # 13a. full_named_pick_changed: B is full, pick changes from p1 to p2 while main is busy, then B is submitted ->
        # fallback to A (normal) is NOT dropped and delivers live `make p2`.
        board.ok(board.write("batch-testing", "off"))
        board.passes()
        t_b2 = board.ok(board.write("create-ticket", "--title", "Full B2", "--body", "b",
                                    "--test-tier", "full", "--test-tier-reason", "suite"))["id"]
        board.passes()
        board.ok(board.write("route", t_b2, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        gate.state_store.state = PaneHookState(target=target, state="busy", updated_at=1008.0, source="claude.UserPromptSubmit")
        gate.trace = ActivityTrace(True, "hook_busy", "d17")
        board.ok(board.write("batch-testing", "on", "--pick", "make p1", "--run", "make t"))
        board.ok(board.write("batch-testing", "on", "--pick", "make p2"))
        check(to(board.passes(2), "main") == [], "rule notice held while main busy on B2")
        board.ok(board.act(t_b2, "submit_to_audit", "main", commit_hash=board.commit()))
        gate.trace = ActivityTrace(False, "idle", "d18")
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and t_a in to(sent, "main")[0]
              and "Batch testing is now on" in to(sent, "main")[0] and "picked with `make p2`" in to(sent, "main")[0],
              ("fallback delivers live picker after pick changed while named ticket was full", to(sent, "main")))
        board.ok(board.act(t_b2, "defer", "director", reason="later"))
        board.passes()

        # 13b. fb_pick: picker update while batch testing is already on (`was_on=true`) falls back with "updated".
        t_b3 = board.ok(board.write("create-ticket", "--title", "Norm B3", "--body", "b"))["id"]
        board.passes()
        board.ok(board.write("route", t_b3, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        gate.state_store.state = PaneHookState(target=target, state="busy", updated_at=1009.0, source="claude.UserPromptSubmit")
        gate.trace = ActivityTrace(True, "hook_busy", "d19")
        board.ok(board.write("batch-testing", "on", "--pick", "make p3"))
        check(to(board.passes(2), "main") == [], "updated notice held while main busy on B3")
        board.ok(board.act(t_b3, "submit_to_audit", "main", commit_hash=board.commit()))
        gate.trace = ActivityTrace(False, "idle", "d20")
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and t_a in to(sent, "main")[0]
              and "Batch testing updated" in to(sent, "main")[0] and "picked with `make p3`" in to(sent, "main")[0],
              ("fallback preserves updated wording when was_on is true", to(sent, "main")))
        board.ok(board.act(t_b3, "defer", "director", reason="later"))
        board.passes()

        # 13c. fb_full: A has test_tier=full, B is normal; `on` falls back to A with full-tier wording.
        board.ok(board.write("batch-testing", "off"))
        board.passes()
        board.ok(board.act(t_a, "set_workflow_flags", "director", test_tier="full", test_tier_reason="full A"))
        t_b4 = board.ok(board.write("create-ticket", "--title", "Norm B4", "--body", "b"))["id"]
        board.passes()
        board.ok(board.write("route", t_b4, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        gate.state_store.state = PaneHookState(target=target, state="busy", updated_at=1010.0, source="claude.UserPromptSubmit")
        gate.trace = ActivityTrace(True, "hook_busy", "d21")
        board.ok(board.write("batch-testing", "on", "--pick", "make p1", "--run", "make t"))
        check(to(board.passes(2), "main") == [], "on notice held while main busy on B4")
        board.ok(board.act(t_b4, "submit_to_audit", "main", commit_hash=board.commit()))
        gate.trace = ActivityTrace(False, "idle", "d22")
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and t_a in to(sent, "main")[0]
              and "test tier full" in to(sent, "main")[0] and "run every test for this ticket: `make t`" in to(sent, "main")[0],
              ("fallback uses remaining ticket's full test tier on `on`", to(sent, "main")))
        board.ok(board.act(t_b4, "defer", "director", reason="later"))
        board.passes()

        # 13d. fb_partial_off: A has test_tier=partial, B is normal; `off` falls back to A with partial-tier wording.
        board.ok(board.act(t_a, "set_workflow_flags", "director", test_tier="partial", test_tier_reason="partial A"))
        t_b5 = board.ok(board.write("create-ticket", "--title", "Norm B5", "--body", "b"))["id"]
        board.passes()
        board.ok(board.write("route", t_b5, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        gate.state_store.state = PaneHookState(target=target, state="busy", updated_at=1011.0, source="claude.UserPromptSubmit")
        gate.trace = ActivityTrace(True, "hook_busy", "d23")
        board.ok(board.write("batch-testing", "off"))
        check(to(board.passes(2), "main") == [], "off notice held while main busy on B5")
        board.ok(board.act(t_b5, "submit_to_audit", "main", commit_hash=board.commit()))
        gate.trace = ActivityTrace(False, "idle", "d24")
        sent = board.passes()
        check(len(to(sent, "main")) == 1 and t_a in to(sent, "main")[0]
              and "test tier partial" in to(sent, "main")[0] and "full test suite" not in to(sent, "main")[0],
              ("fallback uses remaining ticket's partial test tier on `off`", to(sent, "main")))
        board.ok(board.act(t_b5, "defer", "director", reason="later"))
        board.passes()

        # 13e. fb_unhanded_beside: after A is cancelled, main holds active B6 with un-handed C queued behind it;
        # when B6 is cancelled and a background command holds C's hand-off, the rule notice is dropped (must not name C).
        board.ok(board.write("release-external-blocker", t_a, "--ref", "operator:eric", "--reason", "done"))
        board.passes()
        board.ok(board.write("cancel", t_a, "--reason", "done"))
        board.passes()
        t_b6 = board.ok(board.write("create-ticket", "--title", "Active B6", "--body", "b"))["id"]
        t_c = board.ok(board.write("create-ticket", "--title", "Queued C", "--body", "b"))["id"]
        board.passes()
        board.ok(board.write("route", t_b6, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        board.ok(board.write("route", t_c, "--state", "in_progress", "--assignee", "main"))
        board.passes()
        gate.state_store.state = PaneHookState(target=target, state="busy", updated_at=1012.0, source="claude.UserPromptSubmit")
        gate.trace = ActivityTrace(True, "hook_busy", "d25")
        board.ok(board.write("batch-testing", "on"))
        check(to(board.passes(2), "main") == [], "on notice held while main busy on B6")
        board.ok(board.write("cancel", t_b6, "--reason", "done"))
        gate.state_store.state = PaneHookState(target=target, state="idle", updated_at=1013.0, source="claude.Stop", turn_ended_at=1013.0)
        gate.trace = ChildHoldTrace(True, "prior_turn_child_work", "d26", (holder,))
        check(to(board.passes(2), "main") == [],
              "fallback does not name un-handed queued C before C's held hand-off")
        gate.trace = ActivityTrace(False, "idle", "d27")
        sent = board.passes(2)
        c_msgs = [m for m in to(sent, "main") if t_c in m]
        check(len(c_msgs) == 1 and "entered Implementation" in c_msgs[0] and "Testing is in batches:" in c_msgs[0]
              and not any("Batch testing" in m for m in to(sent, "main")),
              ("queued C hand-off delivers with rule once command ends", sent))
    finally:
        Board.close(board)

    # 14. Ephemeral reviewer holding a handed-over review with a lower-numbered review waiting behind it
    # is told about the handed-over review, and withdrawing the waiting one does not drop the notice.
    eph_doc = example(False)
    for role in eph_doc["roles"]:
        if role["name"] == "audit":
            role["ephemeral"] = True
    eph_board = Project(cluster, "eph_audit_rule", root, eph_doc)
    try:
        t_early = eph_board.ok(eph_board.write("create-ticket", "--title", "Early", "--body", "b"))["id"]
        t_late = eph_board.ok(eph_board.write("create-ticket", "--title", "Late", "--body", "b"))["id"]
        eph_board.passes()
        eph_board.ok(eph_board.write("route", t_early, "--state", "in_progress", "--assignee", "main"))
        eph_board.ok(eph_board.write("route", t_late, "--state", "in_progress", "--assignee", "app"))
        eph_board.passes()
        eph_board.ok(eph_board.act(t_late, "submit_to_audit", "app", commit_hash=eph_board.commit()))
        eph_board.passes()  # t_late handed over to ephemeral audit
        eph_board.ok(eph_board.act(t_early, "submit_to_audit", "main", commit_hash=eph_board.commit()))
        eph_board.passes(2)  # t_early held behind open t_late
        eph_board.ok(eph_board.write("batch-testing", "on"))
        eph_board.ok(eph_board.act(t_early, "defer", "director", reason="later"))
        sent = eph_board.passes()
        audit_msgs = to(sent, "audit")
        check(len(audit_msgs) == 1 and t_late in audit_msgs[0] and t_early not in audit_msgs[0]
              and "Batch testing is now on" in audit_msgs[0],
              ("ephemeral audit told about handed-over t_late even after t_early leaves", audit_msgs))
    finally:
        Board.close(eph_board)


def words() -> None:
    check(batch_rule.sentence("other") == "", "no rule for anyone else")
    class Broken:
        def execute(self, *_a):
            raise RuntimeError("no such function")
    try:
        said = batch_rule.handoff(Broken(), "X-1", "main", "transition", "X-1 entered")
    except RuntimeError as exc:
        said = exc
    check(said == "X-1 entered", ("a notice is never held back by its rule", said))
    check(batch_rule.handoff(Broken(), "X-1", "main", "comment", "X-1 said") == "X-1 said", "and only a hand-off asks")


PARTS = {part.__name__: part for part in (new_project, older_project, kept_by_hand, commands, not_code, refusals, waits, chosen_first, guides, upgraded_as_fresh, active_roles_notified, rule_notice_past_background_command)}


def main() -> int:
    for name in [name for name in os.environ if name.startswith(rig.PANE_ENV_PREFIXES)]:
        del os.environ[name]
    words()
    chosen = [PARTS[name] for name in sys.argv[1:]] or list(PARTS.values())
    with temporary_cluster(prefix="s1223", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="syrd1223.") as tmp:
        os.environ["TICKET_BOARD_PANE_STATE_DIR"] = tmp
        for part in chosen:
            part(cluster, Path(tmp))
            print(f"ok {part.__name__}", flush=True)
    print(f"batch_testing_switch_test: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
