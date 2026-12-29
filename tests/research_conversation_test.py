#!/usr/bin/env python3
"""SYRD-1260: the Researcher keeps its conversation between tickets, unless the Director says the topic is new.

The research stage declares its Researcher ephemeral, so every new research ticket began with a `/clear` and the role
forgot what it had just found out. A ticket's first hand-off in Research to the stage's owner is now made in the
conversation the pane is in; a brief that says the topic is new brings the one clear back.

On open_ticket_hold_test's rig: production-built boards, the real HTTP server, and one long-lived real listener with the
real pane gate and hook states; only tmux's answers and the typing are stood in for. The panes report their sessions
through the real hook's writer (pull_released_after_another_ticket_test).

* two tickets in a row, a new topic, and the ticket after it;
* a finding returned: straight away, after a ticket in the same conversation, after a new topic;
* what the same role gets in another stage, and what other ephemeral roles get, a question about a research ticket
  included, is as before;
* a brief written anew for a new topic, one said too late, and `force-fresh-context`;
* a fallback and back, with nothing open and with a ticket open; a new pane between two tickets, and the first returned;
* the hand-off names the earlier findings, for a conversation lost on the way;
* an implementer that owns the stage, also where the ticket needs another model;
* under a pull policy: the shared conversation is each ticket's, and is restored; a pane that names none;
* a board built before the change, with its ephemeral Researcher, upgraded between two tickets; until then this tree's
  service writes its briefs too.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import fixture_processes  # noqa: E402
import open_ticket_hold_test as rigs  # noqa: E402
from open_ticket_hold_test import Rig, check, document, fixture, rig_board, temporary_cluster  # noqa: E402
from pull_released_after_another_ticket_test import attach_sessions, pull_workflow  # noqa: E402
from returned_ticket_clear_test import got, relaunches, settle, tree_at  # noqa: E402
from scripts.ticket_board import research_stage as rs  # noqa: E402

#: Main's commit this ticket is cut from.
BEFORE = "485ec9d670cb3471e2784d0af0dfa9dad99056ac"
#: The upgrade, for the case that has one.
UPGRADE = None

A, B, C, D = "PGU-700", "PGU-701", "PGU-702", "PGU-703"
WHO = "researcher"
LAUNCH = f"{WHO}-launch"


def with_researcher(cfg: dict) -> dict:
    return rs.with_research_stage(cfg, researcher={"runtime": "claude"})


def implementer_researches() -> dict:
    return rs.with_research_stage(document(ephemeral=("audit", "app")), role="app")


def brief(rig: Rig, ticket: str, **more) -> str:
    """What the board answers: `ok` and the brief, or its refusal."""
    answer = rig.act(ticket, "set_research_brief", "director", question="Which encoding?", timebox="2h",
                     usable_answer="Its name.", **more)
    return "ok" if "ok" in answer else answer["refused"]


def start(rig: Rig, ticket: str, **more) -> None:
    rig.seed(ticket, "analysis", "director")
    answer = brief(rig, ticket, **more)
    check(answer == "ok", f"{ticket}'s brief: {answer}")
    rig.do(ticket, rs.START, "director")


def finding(rig: Rig, ticket: str, who: str = WHO) -> None:
    """The finding is submitted and signed off: the ticket is the Director's again."""
    rig.do(ticket, rs.SUBMIT_NO_CODE, who, reason="UTF-8; three samples decoded.")
    settle(rig)
    rig.do(ticket, rs.SIGN_OFF, "audit")
    settle(rig)


def researched(rig: Rig, ticket: str, expected: list[str], what: str, who: str = WHO, **more) -> None:
    mark = len(rig.typed)
    start(rig, ticket, **more)
    settle(rig)
    check(got(rig, mark, who, ticket) == expected, f"{what}: {rig.typed[mark:]} {rig.waiting(ticket, who)}")
    finding(rig, ticket, who)


def returned(rig: Rig, ticket: str, expected: list[str], what: str) -> None:
    mark = len(rig.typed)
    rig.do(ticket, rs.RETURN, "director", reason="Name the samples.")
    settle(rig)
    check(got(rig, mark, WHO, ticket) == expected, f"{what}: {rig.typed[mark:]} {rig.waiting(ticket, WHO)}")
    finding(rig, ticket)


def in_a_row(rig: Rig) -> None:
    mark = len(rig.typed)
    researched(rig, A, [A], "the first research ticket")
    researched(rig, B, [B], "the second goes on in the conversation of the first")
    check(got(rig, mark, "audit", A)[:2] == ["/clear", A] and got(rig, mark, "audit", B).count("/clear") == 2,
          f"Audit reviews each finding on a cleared conversation, as before: {rig.typed[mark:]}")
    researched(rig, C, ["/clear", C], "a new topic", new_topic=True)
    researched(rig, D, [D], "the one after it goes on in the new topic's conversation")


def findings_returned(rig: Rig) -> None:
    researched(rig, A, [A], "a research ticket")
    returned(rig, A, [A], "returned straight away")
    researched(rig, B, [B], "another")
    returned(rig, A, [A], f"{A} returned after {B}: the pane is still in the conversation it was done in")
    researched(rig, C, ["/clear", C], "a new topic", new_topic=True)
    returned(rig, A, ["/clear", A], f"{A} returned after {C}: its conversation was cleared")
    returned(rig, A, [A], "and once more, straight away")
    returned(rig, B, ["/clear", B], f"{B} went with the same clear")


def other_stages(rig: Rig) -> None:
    """A question about somebody else's ticket is the same role's work in another stage."""
    researched(rig, A, [A], "a research ticket")
    rig.seed(B, "in_progress", "app")
    settle(rig)
    mark = len(rig.typed)
    rig.do(B, "request_dependency", "app", role=WHO, reason="Did you see this encoding?")
    settle(rig)
    check(got(rig, mark, WHO, B) == ["/clear", B], f"a question outside Research clears as before: {rig.typed[mark:]}")
    rig.do(B, "add_comment", WHO, text="Yes.")
    settle(rig)
    returned(rig, A, ["/clear", A], f"{A} returned after that clear")
    researched(rig, C, [C], "the next research ticket")


def asked_from_research(rig: Rig) -> None:
    """The Researcher's question to another role is that role's own hand-off, though the ticket is in Research."""
    rig.seed(D, "in_progress", "app")
    settle(rig)
    rig.do(D, "force_move", "director", state="done", assignee="unassigned")
    settle(rig)
    start(rig, A)
    settle(rig)
    mark = len(rig.typed)
    rig.do(A, "request_dependency", WHO, role="app", reason="Which samples did you use?")
    settle(rig)
    check(got(rig, mark, "app", A)[:1] == ["/clear"], f"app is cleared for {A}: {rig.typed[mark:]}")


def pull_asked_from_research(rig: Rig) -> None:
    asked_from_research(rig)


def earlier_findings(rig: Rig) -> None:
    """A restart, a switch or a compaction may have lost them: the hand-off says where they are."""
    def line(ticket: str, **more) -> str:
        mark = len(rig.typed)
        start(rig, ticket, **more)
        settle(rig)
        return next(m for r, m in rig.typed[mark:] if r == WHO and m.startswith(f"{ticket} -- "))

    check("Earlier findings" not in line(A), "there are none before the first")
    finding(rig, A)
    # A findings commit's own path is research_stage_test's; here only what the board recorded of it.
    rig.sql("UPDATE ticket_board.ticket_research_briefs SET finding = finding || "
            f"'{{\"action\": \"submit_finding\", \"commit_hash\": \"{'c' * 40}\"}}' WHERE ticket_id = '{A}';")
    said = line(B)
    check(f"Earlier findings, if you no longer have them: docs/research/{A}.md (commit {'c' * 12})." in said, f"a file: {said}")
    finding(rig, B)
    said = line(C)
    check(f"no longer have them: {B} (in its comments), docs/research/{A}.md (commit {'c' * 12})." in said,
          f"one with no commit too, the latest first: {said}")
    finding(rig, C)
    said = line(D, new_topic=True)
    check("Research question" in said and "Earlier findings" not in said, f"a new topic has nothing to do with them: {said}")
    finding(rig, D)
    for number in range(704, 708):
        said = line(f"PGU-{number}")
        finding(rig, f"PGU-{number}")
    check(said.count("(") == 5 and "PGU-706 (in its comments)" in said and "PGU-702 " in said and B not in said,
          f"the five latest: {said}")


def said_anew(rig: Rig) -> None:
    mark = len(rig.typed)
    start(rig, A)
    settle(rig)
    check(got(rig, mark, WHO, A) == [A], f"handed over: {rig.typed[mark:]}")
    count = f"SELECT count(*) FROM ticket_board.ticket_comments WHERE ticket_id = '{A}';"
    comments = rig.sql(count)
    answer = brief(rig, A, new_topic=True)
    check("is already with researcher" in answer and "--new-topic" in answer and rig.sql(count) == comments,
          f"a new topic is refused in the middle of the work: {answer}")
    check(brief(rig, A) == "ok", "a brief without one is not")
    rig.do(A, rs.HAND_BACK, WHO, reason="Which archive?")
    settle(rig)
    check(brief(rig, A, new_topic=True) == "ok", "back in triage it may be said")
    last = rig.sql(f"SELECT text FROM ticket_board.ticket_comments WHERE ticket_id = '{A}' ORDER BY id DESC LIMIT 1;")
    check("New topic: the research starts on a cleared conversation." in last, f"and the brief shows it: {last}")
    mark = len(rig.typed)
    rig.do(A, rs.START, "director")
    settle(rig)
    check(got(rig, mark, WHO, A) == ["/clear", A], f"the same ticket, asked something else entirely: {rig.typed[mark:]}")
    finding(rig, A)
    returned(rig, A, [A], "its finding returned: one clear, not one a round")
    rig.seed(B, "analysis", "director")
    check(brief(rig, B, new_topic=True) == brief(rig, B) == "ok", "a brief written again without it")
    last = rig.sql(f"SELECT text FROM ticket_board.ticket_comments WHERE ticket_id = '{B}' ORDER BY id DESC LIMIT 1;")
    check("New topic" not in last, f"no longer says it: {last}")
    mark = len(rig.typed)
    rig.do(B, rs.START, "director")
    settle(rig)
    check(got(rig, mark, WHO, B) == [B], f"and keeps the conversation: {rig.typed[mark:]}")
    finding(rig, B)
    rig.seed(C, "analysis", "director")
    check(brief(rig, C) == "ok", "a brief")
    rig.do(C, "force_fresh_context", "director", reason="Start this one clean.")
    mark = len(rig.typed)
    rig.do(C, rs.START, "director")
    settle(rig)
    check(got(rig, mark, WHO, C) == ["/clear", C], f"force-fresh-context is kept to: {rig.typed[mark:]}")
    check("true or false" in brief(rig, C, new_topic="yes"), "new_topic is a yes or a no")


def to_fallback(rig: Rig) -> None:
    """The quota switch as the board records it once the new pane is up; the rig's panes stay Claude's."""
    rig.sql(f"SELECT ticket_board.record_role_fallback_switch('{WHO}', 1, 'agy', 'gemini-4-neon-low', 'agy', "
            "'gemini-4-neon-low', 'claude', 'claude-opus-5-6', 'high', NULL, clock_timestamp() - interval '1 minute', "
            "'provider_quota_hold', 1, 'ticket_complexity');", rig.listener_url)


def back(rig: Rig) -> None:
    rig.sql(f"SELECT ticket_board.end_role_fallback('{WHO}', 'primary_hold_cleared', true, true);", rig.listener_url)


def fallback(rig: Rig) -> None:
    researched(rig, A, [A], "a research ticket")
    to_fallback(rig)
    settle(rig)
    researched(rig, B, [B], "the next one, on the fallback")
    back(rig)
    settle(rig)
    researched(rig, C, [C], "and the next, back on its own provider")
    researched(rig, D, ["/clear", D], "a new topic there", new_topic=True)


def fallback_with_one_open(rig: Rig) -> None:
    """A switch puts the open ticket on a new pane: what was in the old conversation is left behind with it."""
    researched(rig, A, [A], "a research ticket")
    start(rig, B)
    settle(rig)
    mark = len(rig.typed)
    to_fallback(rig)
    settle(rig)
    check(got(rig, mark, WHO, B) == [B], f"{B} goes on, with no clear: {rig.typed[mark:]}")
    finding(rig, B)
    returned(rig, A, ["/clear", A], f"{A} was in the conversation from before the switch")
    researched(rig, C, [C], "the next research ticket")


def implementer(rig: Rig) -> None:
    """A role of another name that owns the stage. Its implementation tickets are cleared for as before."""
    def built(ticket: str) -> None:
        mark = len(rig.typed)
        rig.seed(ticket, "in_progress", "app")
        settle(rig)
        check(got(rig, mark, "app", ticket) == ["/clear", ticket], f"{ticket} to implement: {rig.typed[mark:]}")
        rig.do(ticket, "force_move", "director", state="done", assignee="unassigned")
        settle(rig)

    built(A)
    researched(rig, B, [B], "a research ticket", who="app")
    researched(rig, C, [C], "another", who="app")
    built(D)
    rig.seed("PGU-705", "analysis", "director")
    check(brief(rig, "PGU-705") == "ok", "a brief")
    rig.do("PGU-705", "set_workflow_flags", "director", needs_research=False)
    mark = len(rig.typed)
    rig.do("PGU-705", "route", "director", state="in_progress", assignee="app")
    settle(rig)
    check(got(rig, mark, "app", "PGU-705") == ["/clear", "PGU-705"],
          f"a ticket with a brief that is implemented after all: {rig.typed[mark:]}")
    rig.do("PGU-705", "force_move", "director", state="done", assignee="unassigned")
    settle(rig)
    switches = relaunches(rig)
    rig.seed("PGU-704", "analysis", "director")
    rig.do("PGU-704", "set_complexity", "director", complexity=1, reason="Small.")
    check(brief(rig, "PGU-704") == "ok", "a brief")
    mark = len(rig.typed)
    rig.do("PGU-704", rs.START, "director")
    settle(rig)
    check([s["role"] for s in switches] == ["app"] and got(rig, mark, "app", "PGU-704") == ["PGU-704"],
          f"one that needs another model gets it, in the new pane that takes: {switches} {rig.typed[mark:]}")


def launched(rig: Rig) -> None:
    """The researcher's pane says which conversation it was started in, as its registered process."""
    attach_sessions(rig)
    settle(rig)  # the gate reads the registered processes in a pass
    rig.emit_session_start(WHO, LAUNCH, "startup")


def sessions(rig: Rig) -> None:
    """The conversation is written on each ticket's round, so that what one used is not counted for the other."""
    launched(rig)
    researched(rig, A, [A], "a research ticket")
    researched(rig, B, [B], "another")
    rows = rig.sql("SELECT string_agg(ticket_id || ' ' || session_id, ', ' ORDER BY id) FROM ticket_board.ticket_role_sessions "
                   f"WHERE role = '{WHO}';")
    check(rows == f"{A} {LAUNCH}, {B} {LAUNCH}", f"both rounds name the conversation they share: {rows}")
    trace = rig.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE event = 'research_conversation_kept';")
    check(trace == "2", f"each is in the trace, once: {trace}")


def bound(rig: Rig, ticket: str) -> str:
    return rig.sql("SELECT state || ' ' || coalesce(session_id, '') FROM ticket_board.ticket_role_contexts "
                   f"WHERE ticket_id = '{ticket}' AND role = '{WHO}';")


def told(rig: Rig, mark: int, what: str) -> list[str]:
    return [m for r, m in rig.typed[mark:] if r == "director" and what in m]


def pull(rig: Rig) -> None:
    launched(rig)
    mark = len(rig.typed)
    rig.heads[WHO] = "1" * 40
    researched(rig, A, [A], "a research ticket")
    rig.heads[WHO] = "2" * 40
    rig.turn_ends(WHO)
    researched(rig, B, [B], "another")
    check(bound(rig, A) == bound(rig, B) == f"bound {LAUNCH}", f"both have the pane's conversation: {bound(rig, A)}, {bound(rig, B)}")
    returned(rig, A, [A], f"{A} returned after {B}: nothing to restore")
    researched(rig, C, ["/clear", C], "a new topic", new_topic=True)
    check(bound(rig, C).startswith(f"bound {WHO}-s"), f"has a conversation of its own: {bound(rig, C)}")
    left = json.loads(rig.sql(f"SELECT ticket_board.ticket_context_status('{A}', '{WHO}')::text;", rig.listener_url))
    check(left["superseded"] is True and left["left_checkout"]["head"] == "2" * 40,
          f"{A} was left at the checkout {B} was taken up at, not at the one the conversation began at: {left['left_checkout']}")
    before = len(rig.typed)
    rig.do(A, rs.RETURN, "director", reason="Name the samples.")
    for _ in range(3):
        settle(rig)
    check(got(rig, before, WHO, A)[0] == f"/resume {LAUNCH}" and "/clear" not in got(rig, before, WHO, A)
          and any(m.startswith(f"{A} -- ") for r, m in rig.typed[before:] if r == WHO),
          f"{A} returned after {C}: its conversation is restored: {rig.typed[before:]}")
    finding(rig, A)
    researched(rig, D, [D], "the next goes on in the restored one")
    check(bound(rig, D) == f"bound {LAUNCH}", f"and is bound to it: {bound(rig, D)}")
    check(not told(rig, mark, "conversation"), f"the Director is told of no failure: {told(rig, mark, 'conversation')}")


def new_pane_between(rig: Rig, switched: bool, expected: list[str]) -> None:
    """A new pane between two research tickets, then the first one's finding returned after the second."""
    launched(rig)
    researched(rig, A, [A], "a research ticket")
    if switched:
        to_fallback(rig)
    rig.emit_session_start(WHO, "another-pane", "startup")
    settle(rig)
    researched(rig, B, [B], "the next, in the new pane")
    mark = len(rig.typed)
    rig.do(A, rs.RETURN, "director", reason="Name the samples.")
    for _ in range(3):
        settle(rig)
    check(got(rig, mark, WHO, A)[:len(expected)] == expected and "/clear" not in got(rig, mark, WHO, A)
          and any(m.startswith(f"{A} -- ") for r, m in rig.typed[mark:] if r == WHO), f"{A} returned: {rig.typed[mark:]}")


def restart_between(rig: Rig) -> None:
    new_pane_between(rig, False, [A])


def switch_between(rig: Rig) -> None:
    new_pane_between(rig, True, [A])


def pull_restart_between(rig: Rig) -> None:
    new_pane_between(rig, False, [f"/resume {LAUNCH}"])


def pull_switch_between(rig: Rig) -> None:
    new_pane_between(rig, True, [f"/resume {LAUNCH}"])


def pull_unnamed(rig: Rig) -> None:
    """A pane that never says which conversation it is in: delivered all the same, and the Director told, once."""
    attach_sessions(rig)
    mark = len(rig.typed)
    researched(rig, A, [A], "a research ticket")
    time.sleep(1.6)
    settle(rig)
    said = told(rig, mark, "was not confirmed")
    check(bound(rig, A) == "unconfirmed" and len(said) == 1 and "after its clear" not in said[0]
          and "no SessionStart from the pane" in said[0], f"unconfirmed, with no clear to blame: {said}")
    researched(rig, B, [B], "the next is delivered too")


def upgraded_board(rig: Rig) -> None:
    """Built by the code before this change, its Researcher ephemeral; its document is not touched."""
    stored = "SELECT revision || md5(document::text) FROM ticket_board.workflow_configuration WHERE singleton;"
    before = rig.sql(stored)
    flag = rig.sql(f"SELECT definition->>'ephemeral' FROM ticket_board.workflow_roles WHERE name = '{WHO}';")
    check(flag == "true", f"the Researcher is ephemeral: {flag}")
    # The service of that time writes the brief with four arguments.
    old_brief = f"SELECT ticket_board.set_research_brief('{{}}', 'Which encoding?', 7200, 'Its name.') ->> 'question';"
    direct = "SET ticket_board.caller_role = 'director'; "

    def handed(ticket: str, expected: list[str], what: str) -> None:
        rig.seed(ticket, "analysis", "director")
        answer = rig.sql(direct + old_brief.format(ticket), rig.service)
        check("Which encoding?" in answer, f"the old call writes a brief: {answer}")
        mark = len(rig.typed)
        rig.do(ticket, rs.START, "director")
        settle(rig)
        check(got(rig, mark, WHO, ticket) == expected, f"{what}: {rig.typed[mark:]}")
        finding(rig, ticket)

    rig.seed(C, "analysis", "director")
    check(brief(rig, C) == "ok" and "does not exist" in brief(rig, C, new_topic=True),
          "this tree's service writes a brief on the old board, but no new topic")
    handed(A, ["/clear", A], "on the old board, which has nothing to ask, a ticket is cleared for")
    UPGRADE(rig)
    handed(B, [B], "after the upgrade the next one keeps the conversation")
    returned(rig, A, [A], f"which is the one {A} was cleared for")
    check(rig.sql(stored) == before, "and nobody changed the workflow document")


CASES = {case.__name__: (case, workflow) for case, workflow in (
    (in_a_row, lambda: with_researcher(document())), (findings_returned, lambda: with_researcher(document())),
    (other_stages, lambda: with_researcher(document())), (said_anew, lambda: with_researcher(document())),
    (fallback, lambda: with_researcher(document())), (fallback_with_one_open, lambda: with_researcher(document())),
    (implementer, implementer_researches), (sessions, lambda: with_researcher(document())),
    (pull, lambda: with_researcher(pull_workflow(auditors=1))), (pull_unnamed, lambda: with_researcher(pull_workflow(auditors=1))),
    (restart_between, lambda: with_researcher(document())), (switch_between, lambda: with_researcher(document())),
    (pull_restart_between, lambda: with_researcher(pull_workflow(auditors=1))),
    (pull_switch_between, lambda: with_researcher(pull_workflow(auditors=1))),
    (asked_from_research, lambda: with_researcher(document(ephemeral=("audit", "app")))),
    (pull_asked_from_research, lambda: with_researcher(pull_workflow(auditors=1))),
    (earlier_findings, lambda: with_researcher(document())), (upgraded_board, lambda: with_researcher(document())))}


def same_on_both() -> None:
    """A fresh board and an upgraded one run the same functions: each, by its text."""
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()
    migration = (ROOT / "scripts/ticket_board/migrations/pgu1163_syrd1260_research_keeps_conversation.sql").read_text()
    functions = re.findall(r"^CREATE OR REPLACE FUNCTION .*?^\$\$;", migration, re.S | re.M)
    assert len(functions) == 7 and all(schema.count(one) == 1 for one in functions), len(functions)


def main(names: list[str]) -> int:
    """Each case in a process of its own, on its own copy of a board as production builds it."""
    same_on_both()
    names = names or list(CASES)
    with temporary_cluster(prefix="s1260", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1260.") as tmp:
        rig_board.build_board(cluster, "built")
        if "upgraded_board" in names:
            rig_board.build_board(cluster, "before", before=tree_at(BEFORE, Path(tmp)))
        for name in names:
            fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T",
                         "before" if name == "upgraded_board" else "built", name])
        at = ["--case", str(cluster.socket_dir), str(cluster.port), str(cluster.root)]
        with ThreadPoolExecutor(8) as pool:
            runs = list(pool.map(lambda name: subprocess.run([sys.executable, "-B", __file__, *at, name], text=True,
                                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT), names))
    for name, run in zip(names, runs):
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0 else f"FAILED {name}\n{run.stdout}")
    failed = [name for name, run in zip(names, runs) if run.returncode]
    assert not failed, f"failed: {failed}"
    print(f"research_conversation_test: {len(names)} cases passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        # The board is already built: this case's database is a copy of it.
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
        UPGRADE = lambda rig: rig_board.migrate(rig.admin)  # noqa: E731
        rigs.CASES = {sys.argv[5]: CASES[sys.argv[5]]}
        raise SystemExit(rigs.run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(fixture_processes.owned_main(lambda: main(sys.argv[1:])))  # SYRD-1270: nothing it starts outlives it
