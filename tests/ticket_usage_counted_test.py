#!/usr/bin/env python3
"""SYRD-1100: a ticket is charged what its own work used, or nothing is claimed for it.

A real board and a real listener pass over transcripts written here and counted by hand: a long old conversation resumed
for a ticket; a notice that arrives minutes after the pane was relaunched; a conversation the pane has since left; counts
recorded before the fix, on an upgraded board; what the report then averages, leaves out and lists; the calibration
notice to the Director; and what a claude-sdk turn cost, from the pane's hook to the ticket.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402  (isolates the tmux bus)
import schema_function_drift  # noqa: E402
from scripts import claude_sdk_pane  # noqa: E402
from scripts.ticket_board import frontend, notify_listener, schema_compatibility, ticket_complexity  # noqa: E402
from scripts.ticket_board import complexity_usage as usage  # noqa: E402
import psycopg  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_size_measure_test import MODEL, Desk, said, told  # noqa: E402
from ticket_size_test import finish, new_ticket  # noqa: E402

fixture = rrt.fixture
MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1104_syrd1100_usage_counted.sql"
#: One answer of `said` is 2 + 100 + 10 + 5 tokens.
ANSWER = 117
CHECKS = 0


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def now() -> datetime:
    return datetime.now(timezone.utc)


def rows(board, ticket: str, role: str = "main") -> list[dict]:
    return json.loads(board.sql(
        "SELECT coalesce(json_agg(json_build_object('round', round, 'session', session_id, 'total', total_tokens, "
        "'calls', model_calls, 'source', usage_source, 'cost', cost_usd) ORDER BY round), '[]') "
        f"FROM ticket_board.ticket_token_usage WHERE ticket_id = '{ticket}' AND role = '{role}';"))


def report(board) -> dict:
    return json.loads(board.sql("SELECT ticket_board.complexity_report()::text;"))


def status(board, ticket: str) -> dict:
    return json.loads(board.sql(f"SELECT ticket_board.ticket_complexity_status('{ticket}')::text;"))


def rate(board, ticket: str, level: int) -> None:
    board.sql("INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) "
              f"VALUES ('{ticket}', {level}, 'x', 'director') ON CONFLICT (ticket_id) DO UPDATE "
              f"SET complexity = {level}, updated_at = clock_timestamp();")


def pane_at(desk: Desk, role: str, session: str, at: float) -> None:
    """The pane's hook reported this session at `at`."""
    desk.pane(role, session)
    path = next(p for p in desk.state.iterdir() if desk.targets[role].split(":")[0] in p.name)
    state = json.loads(path.read_text())
    state["last_session_start"]["at"] = at
    path.write_text(json.dumps(state))


def registered(desk: Desk, role: str, store: Path) -> None:
    (store / "roles" / role).mkdir(parents=True, exist_ok=True)
    desk.board.sql(
        "INSERT INTO ticket_board.role_runtime_assignments (role, runtime, actual_target, worktree, session_dir, "
        "process_pid, process_start_time, process_uid) VALUES "
        f"('{role}', 'claude', '{desk.targets[role]}', '/work/{role}', '{store}/roles/{role}', 4242, 1, 1000) "
        "ON CONFLICT (role) DO UPDATE SET session_dir = excluded.session_dir;")


def resumed_long_conversation(desk: Desk) -> None:
    """The acceptance case: months of calls in the file, two of them for this ticket."""
    board = desk.board
    ticket = new_ticket(board, "Handed to a resumed conversation", assignee="main")
    old = now() - timedelta(days=90)
    before = [r for n in range(40) for r in said(old + timedelta(minutes=n), f"old{n}")]
    desk.transcript("resumed", told(old), before, told(now()),
                    said(now() + timedelta(seconds=1), "new1"), said(now() + timedelta(seconds=2), "new2"))
    desk.transcript("resumed", said(old, "old-agent"), agent="agent-old.jsonl")
    desk.pane("main", "resumed")
    desk.handed(ticket, "main")
    desk.look()
    check(rows(board, ticket) == [{"round": 1, "session": "resumed", "total": 2 * ANSWER, "calls": 2,
                                   "source": "claude_jsonl", "cost": None}], rows(board, ticket))


def untimed_is_unknown(desk: Desk) -> None:
    ticket = new_ticket(desk.board, "Its transcript says no times", assignee="main")
    record = said(now(), "u1")[0]
    del record["timestamp"]
    desk.transcript("untimed", [record])
    desk.pane("main", "untimed")
    desk.handed(ticket, "main")
    desk.look()
    check(rows(desk.board, ticket) == [], f"with no time there is nothing to window by: {rows(desk.board, ticket)}")
    rate(desk.board, ticket, 2)
    check(status(desk.board, ticket)["usage_summary"]["implementer_tokens_unknown"] is False, "not said while it is open")
    finish(desk.board, ticket)
    check(status(desk.board, ticket)["usage_summary"]["implementer_tokens_unknown"] is True, "and once done it is said")
    nobody = new_ticket(desk.board, "Done with nothing built", assignee="director")
    rate(desk.board, nobody, 2)
    finish(desk.board, nobody)
    check(status(desk.board, nobody)["usage_summary"]["implementer_tokens_unknown"] is False, "nothing was implemented")


def notice_minutes_after_the_relaunch(desk: Desk) -> None:
    """SYRD-1082 and 1087: the conversation opened at the relaunch, the notice arrived later than 30 seconds after it."""
    board = desk.board
    for name, evidence in (("relaunched", "relaunch"), ("cleared", "clear"), ("unexplained", "")):
        ticket = new_ticket(board, f"Late notice, {name}", assignee="main")
        pane_at(desk, "main", name, time.time() - 144)
        desk.transcript(name, said(now() + timedelta(seconds=1), f"{name}1"))
        if evidence == "relaunch":
            board.sql("INSERT INTO ticket_board.ticket_complexity_applications (ticket_id, role, applied, pane_relaunched, "
                      f"switch_started_at) VALUES ('{ticket}', 'main', true, true, clock_timestamp() - interval '150 seconds');")
        elif evidence == "clear":
            board.sql("INSERT INTO ticket_board.ticket_role_session_clears (ticket_id, role, cleared_at) "
                      f"VALUES ('{ticket}', 'main', clock_timestamp() - interval '150 seconds');")
        desk.handed(ticket, "main")
        bound = [s for _i, s, _at in desk.sessions(ticket)]
        check(bound == ([name] if evidence else [""]), f"{name}: {bound}")
        desk.look()
        check([r["total"] for r in rows(board, ticket)] == ([ANSWER] if evidence else []), (name, rows(board, ticket)))


def conversation_the_board_holds(desk: Desk) -> None:
    """Carried on from a sibling, or come back to: the conversation is old, and the board says it is the ticket's."""
    board = desk.board
    sibling, child = (new_ticket(board, title, assignee="main") for title in ("The sibling before", "Carried on from it"))
    desk.past(sibling, "main", "carried", now() - timedelta(hours=2))
    board.sql("INSERT INTO ticket_board.ticket_role_contexts (ticket_id, role, runtime, session_id, state) "
              f"VALUES ('{child}', 'main', 'claude', 'carried', 'bound');")
    pane_at(desk, "main", "carried", time.time() - 7200)
    desk.handed(child, "main")
    check([s for _i, s, _at in desk.sessions(child)] == ["carried"], desk.sessions(child))
    desk.transcript("carried", said(now() - timedelta(hours=2), "sib"), said(now() + timedelta(seconds=1), "mine"))
    desk.look()
    check([r["total"] for r in rows(board, child)] == [ANSWER], rows(board, child))


def history(store: Path, role: str, *events: tuple[str, datetime]) -> None:
    """The pane hook's record of the conversations the role's pane took up."""
    with (store / "roles" / role / f"{role}_0.0.resume.log").open("a", encoding="utf-8") as fh:
        for session, at in events:
            fh.write(json.dumps({"event": "recorded", "session_id": session, "time": at.timestamp()}) + "\n")


def found_in_the_pane_history(desk: Desk, store: Path) -> None:
    """Finished tickets whose conversation the board never named, or named wrongly.

    SYRD-1087: no name at all. SYRD-1082: named for a relaunched conversation that never answered, because the pane was
    resumed into the previous ticket's before the notice arrived -- so that ticket was charged this one's work too.
    """
    board = desk.board
    registered(desk, "main", store)
    unnamed, before, resumed = (new_ticket(board, title, assignee="main")
                                for title in ("Named by nothing", "Worked first", "Resumed into its conversation"))
    handed = now() - timedelta(days=3)
    later = handed + timedelta(days=1)
    desk.past(unnamed, "main", "", handed)
    desk.past(before, "main", "shared-conv", later - timedelta(hours=1))
    desk.past(resumed, "main", "never-answered", later)
    history(store, "main", ("opened", handed - timedelta(seconds=40)), ("never-answered", later - timedelta(seconds=28)),
            ("shared-conv", later + timedelta(seconds=100)))
    desk.transcript("opened", said(handed + timedelta(seconds=5), "o1"))
    desk.transcript("shared-conv", said(later - timedelta(minutes=50), "w1"), said(later - timedelta(minutes=49), "w2"),
                    said(later + timedelta(seconds=130), "r1"))
    for ticket in (unnamed, before, resumed):
        finish(board, ticket)
    desk.listener.__dict__.pop("_complexity_usage_state", None)  # the listener as it starts after the upgrade
    for _ in range(12):
        desk.look()
    check([(r["session"], r["total"]) for r in rows(board, unnamed)] == [("opened", ANSWER)], rows(board, unnamed))
    check([(r["session"], r["total"]) for r in rows(board, resumed)] == [("shared-conv", ANSWER)], rows(board, resumed))
    check([(r["session"], r["total"]) for r in rows(board, before)] == [("shared-conv", 2 * ANSWER)], rows(board, before))
    check([s for _i, s, _at in desk.sessions(resumed)] == ["shared-conv"], "the round now names it")


def resumed_before_the_notice(desk: Desk) -> None:
    """Live: the pane was resumed into another ticket's conversation and the notice went there."""
    board = desk.board
    first, second = (new_ticket(board, title, assignee="main") for title in ("Its own", "Resumed for this"))
    desk.past(first, "main", "kept", now() - timedelta(hours=3))
    desk.transcript("kept", said(now() - timedelta(hours=3) + timedelta(seconds=9), "k1"), said(now() + timedelta(seconds=1), "k2"))
    pane_at(desk, "main", "kept", time.time() - 16)
    state = next(p for p in desk.state.iterdir() if desk.targets["main"].split(":")[0] in p.name)
    doc = json.loads(state.read_text())
    doc["last_session_start"]["source"] = "resume"
    state.write_text(json.dumps(doc))
    desk.handed(second, "main")
    check([s for _i, s, _at in desk.sessions(second)] == ["kept"], desk.sessions(second))
    desk.look()
    check([r["total"] for r in rows(board, second)] == [ANSWER], rows(board, second))


def commit(desk: Desk, ticket: str, sha: str) -> None:
    desk.board.sql("SELECT set_config('ticket_board.caller_role', 'ops', false); "
                   f"UPDATE ticket_board.tickets SET commit_hash = '{sha}' WHERE id = '{ticket}';")


def commit_only(desk: Desk, ticket: str, role: str, at: datetime) -> None:
    """A row as the commit record used to add one: who committed and when, and no conversation."""
    desk.board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, model_family, commit_hash, "
                   f"recorded_at, updated_at) VALUES ('{ticket}', '{role}', 'claude', 'reported-model', 'claude', 'abc1234', "
                   f"'{at.isoformat()}', '{at.isoformat()}');")


def rounds_a_commit_added(desk: Desk, store: Path) -> None:
    """A commit is not a hand-over: it adds no round, ends none, and on its own says nothing of when work began."""
    board = desk.board
    registered(desk, "ops", store)
    desk.listener.ephemeral_roles = {"main", "ops"}  # ops starts fresh for each ticket too, from here on
    ticket = new_ticket(board, "Committed under another model name", assignee="ops")
    # Handed over as claude-opus; the commit record reads the model the pane was configured with, which says nothing.
    board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, model_family, effort, session_id) "
              f"VALUES ('{ticket}', 'ops', 'claude', 'claude-opus-5-6', 'claude', 'high', 'committing');")
    commit(desk, ticket, "1111111")
    check(len(desk.sessions(ticket)) == 1, f"the commit stays on the round: {desk.sessions(ticket)}")

    # A round added that way before the upgrade, between the hand-over and the last answers.
    old = new_ticket(board, "With a round a commit added", assignee="ops")
    desk.past(old, "ops", "steady", now() - timedelta(hours=2))
    commit_only(desk, old, "ops", now() - timedelta(minutes=90))
    desk.transcript("steady", said(now() - timedelta(minutes=100), "before-commit"), said(now() - timedelta(minutes=60), "after-commit"))
    # And one with no other row: the commit's time is when the work ended.
    lone = new_ticket(board, "Only the commit is recorded", assignee="ops")
    history(store, "ops", ("steady", now() - timedelta(hours=2)))
    commit_only(desk, lone, "ops", now() - timedelta(minutes=30))
    for one in (old, lone):
        finish(board, one)
    desk.listener.__dict__.pop("_complexity_usage_state", None)
    for _ in range(12):
        desk.look()
    check([(r["round"], r["total"]) for r in rows(board, old, "ops")] == [(1, 2 * ANSWER)], rows(board, old, "ops"))
    check(rows(board, lone, "ops") == [], f"work before a commit cannot be windowed from it: {rows(board, lone, "ops")}")
    for one, unknown in ((old, False), (lone, True)):
        rate(board, one, 2)
        check(status(board, one)["usage_summary"]["implementer_tokens_unknown"] is unknown, (one, status(board, one)["usage_summary"]))


def carried_on_without_a_new_start(desk: Desk, store: Path) -> None:
    """A ticket sent back and continued in a conversation the pane has held for hours, and two rounds of one ticket."""
    board = desk.board
    registered(desk, "ops", store)
    twice = new_ticket(board, "Two rounds, no conversation named", assignee="ops")
    first, second = now() - timedelta(hours=30), now() - timedelta(hours=28)
    desk.past(twice, "ops", "", first)
    desk.past(twice, "ops", "", second)
    desk.past(new_ticket(board, "Handed over after it", assignee="ops"), "ops", "elsewhere", second + timedelta(hours=1))
    history(store, "ops", ("held", first - timedelta(hours=1)))
    desk.transcript("held", said(first + timedelta(minutes=5), "h1"), said(second + timedelta(minutes=5), "h2"),
                    said(second + timedelta(minutes=6), "h3"))
    finish(board, twice)
    desk.listener.__dict__.pop("_complexity_usage_state", None)
    for _ in range(12):
        desk.look()
    check([(r["round"], r["total"]) for r in rows(board, twice, "ops")] == [(1, ANSWER), (2, 2 * ANSWER)],
          f"each round its own part, none counted twice: {rows(board, twice, "ops")}")
    # Still open and not answered when first looked at: it is found once it answers.
    slow = new_ticket(board, "Answers later", assignee="ops")
    started = now() - timedelta(minutes=20)
    desk.past(slow, "ops", "", started)
    history(store, "ops", ("slow", started - timedelta(seconds=40)))
    desk.transcript("slow", told(started))
    desk.look()
    desk.look()
    check(rows(board, slow, "ops") == [], rows(board, slow, "ops"))
    desk.transcript("slow", said(now() - timedelta(minutes=1), "s1"))
    desk.look()
    check([r["total"] for r in rows(board, slow, "ops")] == [ANSWER], rows(board, slow, "ops"))


def neighbours_in_the_history(desk: Desk, store: Path) -> None:
    """The conversations either side of a hand-over are not the ticket's."""
    board = desk.board
    # The previous ticket's conversation still answers as the hand-over is written down; a fresh one opens just after.
    previous, fresh = (new_ticket(board, title, assignee="ops") for title in ("The previous one", "Given a fresh conversation"))
    handed = now() - timedelta(hours=20)
    desk.past(previous, "ops", "prior-conv", handed - timedelta(hours=2))
    desk.past(fresh, "ops", "", handed)
    history(store, "ops", ("prior-conv", handed - timedelta(hours=2)), ("fresh-conv", handed + timedelta(seconds=20)))
    desk.transcript("prior-conv", said(handed - timedelta(hours=1), "a1"), said(handed + timedelta(seconds=1), "a2"))
    desk.transcript("fresh-conv", said(handed + timedelta(seconds=30), "b1"), said(handed + timedelta(seconds=40), "b2"))
    # A conversation opened for the next ticket, answering once before that ticket's row is written.
    nothing, following = (new_ticket(board, title, assignee="ops") for title in ("No conversation of its own", "The next one"))
    later = now() - timedelta(hours=12)
    desk.past(nothing, "ops", "", later)
    desk.past(following, "ops", "next-conv", later + timedelta(minutes=10))
    history(store, "ops", ("next-conv", later + timedelta(minutes=9)))
    desk.transcript("next-conv", said(later + timedelta(minutes=9, seconds=30), "n1"), said(later + timedelta(minutes=11), "n2"))
    for one in (previous, fresh, nothing, following):
        finish(board, one)
    desk.listener.__dict__.pop("_complexity_usage_state", None)
    for _ in range(12):
        desk.look()
    check([(r["session"], r["total"]) for r in rows(board, fresh, "ops")] == [("fresh-conv", 2 * ANSWER)], rows(board, fresh, "ops"))
    check(rows(board, nothing, "ops") == [], f"the next ticket's conversation is not this one's: {rows(board, nothing, 'ops')}")


def handed_over(desk: Desk, ticket: str) -> None:
    """A hand-over's own row, with the model it was handed as, and no conversation yet."""
    desk.board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, model_family, effort, session_id) "
                   f"VALUES ('{ticket}', 'main', 'claude', '{MODEL}', 'claude', 'high', '');")


def named_while_the_pane_runs(desk: Desk) -> None:
    """A round still without a conversation takes the pane's: one that has answered, or one it was resumed into."""
    board = desk.board
    ticket = new_ticket(board, "Named on a later pass", assignee="main")
    handed_over(desk, ticket)
    pane_at(desk, "main", "ghost", time.time())
    desk.look()
    check([s for _i, s, _at in desk.sessions(ticket)] == [""], f"a conversation with no transcript is not named: {desk.sessions(ticket)}")
    desk.transcript("ghost", told(now()))
    desk.look()
    check([s for _i, s, _at in desk.sessions(ticket)] == ["ghost"], desk.sessions(ticket))
    again = new_ticket(board, "Resumed into the last one", assignee="main")
    handed_over(desk, again)
    pane_at(desk, "main", "ghost", time.time())
    state = next(p for p in desk.state.iterdir() if desk.targets["main"].split(":")[0] in p.name)
    doc = json.loads(state.read_text())
    doc["last_session_start"]["source"] = "resume"
    state.write_text(json.dumps(doc))
    desk.look()
    check([s for _i, s, _at in desk.sessions(again)] == ["ghost"], desk.sessions(again))


def second_conversations(desk: Desk, store: Path) -> None:
    """A round that went on in another conversation: nothing says how much of that one was this ticket's."""
    board = desk.board
    restarted, after = (new_ticket(board, title, assignee="main") for title in ("Restarted mid-round", "The one after"))
    handed = now() - timedelta(hours=6)
    desk.past(restarted, "main", "before-restart", handed)
    history(store, "main", ("before-restart", handed - timedelta(seconds=20)))
    desk.transcript("before-restart", said(handed + timedelta(minutes=1), "x1"))
    desk.listener.__dict__.pop("_complexity_usage_state", None)
    desk.look()
    check([(r["total"], r["source"]) for r in rows(board, restarted)] == [(ANSWER, "claude_jsonl")], rows(board, restarted))
    # The pane is restarted and carries the ticket on in a new conversation, which later works on other things too.
    history(store, "main", ("after-restart", handed + timedelta(minutes=30)))
    desk.transcript("after-restart", said(handed + timedelta(minutes=31), "y1"), said(handed + timedelta(minutes=90), "y2"))
    desk.past(after, "main", "after-restart", handed + timedelta(hours=1))
    for one in (restarted, after):
        finish(board, one)
    desk.look()
    check([(r["total"], r["calls"], r["source"]) for r in rows(board, restarted)] == [(None, None, "partial")],
          f"what was counted before is taken back: {rows(board, restarted)}")
    rate(board, restarted, 2)
    check(status(board, restarted)["usage_summary"]["implementer_tokens_unknown"] is True, status(board, restarted))
    # It stays so, also for a listener that starts when the pane's history of it is gone.
    (store / "roles/main/main_0.0.resume.log").write_text("", encoding="utf-8")
    desk.listener.__dict__.pop("_complexity_usage_state", None)
    for _ in range(12):
        desk.look()
    check([(r["total"], r["source"]) for r in rows(board, restarted)] == [(None, "partial")], rows(board, restarted))
    check([r["source"] for r in rows(board, after)] == ["claude_jsonl"], rows(board, after))


def began_in_the_conversation_the_pane_held(desk: Desk, store: Path) -> None:
    """Handed over into an open conversation that is no ticket's, then restarted: the round is named for the second."""
    board = desk.board
    ticket = new_ticket(board, "Began before the restart", assignee="main")
    handed = now() - timedelta(hours=3)
    history(store, "main", ("already-open", handed - timedelta(seconds=20)), ("restarted", handed + timedelta(minutes=30)))
    desk.past(ticket, "main", "restarted", handed)
    desk.transcript("already-open", said(handed + timedelta(minutes=1), "z1"))
    desk.transcript("restarted", said(handed + timedelta(minutes=31), "z2"))
    finish(board, ticket)
    desk.listener.__dict__.pop("_complexity_usage_state", None)
    for _ in range(12):
        desk.look()
    check([(r["total"], r["source"]) for r in rows(board, ticket)] == [(None, "partial")], rows(board, ticket))


def one_conversation_for_two_tickets(desk: Desk) -> None:
    """The second is handed over within ten minutes of the conversation's start: still only from its hand-over on."""
    board = desk.board
    first, second = (new_ticket(board, title, assignee="main") for title in ("Its first ticket", "Handed into it soon after"))
    began = now() - timedelta(minutes=9)
    desk.past(first, "main", "pair", began + timedelta(seconds=30))
    desk.past(second, "main", "pair", began + timedelta(minutes=4))
    desk.transcript("pair", said(began + timedelta(minutes=1), "p1"), said(began + timedelta(minutes=5), "p2"))
    desk.look()
    check([[r["total"] for r in rows(board, one)] for one in (first, second)] == [[ANSWER], [ANSWER]],
          [rows(board, first), rows(board, second)])


def counts_recorded_before(desk: Desk) -> None:
    """After the upgrade, an old count is unknown until its transcript is read again, and stays so without one."""
    board = desk.board
    kept, gone = (new_ticket(board, title, assignee="main") for title in ("Whole life counted", "Transcript gone"))
    handed = now() - timedelta(days=2)
    desk.past(kept, "main", "lifelong", handed)
    desk.past(gone, "main", "vanished", handed)
    desk.transcript("lifelong", said(handed - timedelta(days=80), "l1"), said(handed - timedelta(days=80), "l2"),
                    said(handed + timedelta(seconds=9), "l3"))
    for ticket, session in ((kept, "lifelong"), (gone, "vanished")):
        board.sql("INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, stage, runtime, session_id, total_tokens, "
                  f"usage_source) VALUES ('{ticket}', 'main', 1, 'done', 'claude', '{session}', 9236069517, 'claude_jsonl');")
        finish(board, ticket)
    fixture.psql(board.admin, MIGRATION.read_text())
    for ticket in (kept, gone):
        check([(r["total"], r["source"]) for r in rows(board, ticket)] == [(None, "unknown")], rows(board, ticket))
    desk.listener.__dict__.pop("_complexity_usage_state", None)
    for _ in range(12):
        desk.look()
    check([r["total"] for r in rows(board, kept)] == [ANSWER], rows(board, kept))
    check([r["total"] for r in rows(board, gone)] == [None], rows(board, gone))
    fixture.psql(board.admin, MIGRATION.read_text())
    check([r["total"] for r in rows(board, kept)] == [ANSWER], "running it again keeps a count made since")


def the_report(cluster) -> None:
    board = rrt.Board(cluster, "averaged", rrt.example(False))
    try:

        def ticket(title: str, level: int = 1) -> str:
            made = new_ticket(board, title, assignee="main")
            rate(board, made, level)
            return made

        def counted(made: str, role: str, total: int | None) -> None:
            board.sql("INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, stage, runtime, total_tokens, model_calls, "
                      f"usage_source) VALUES ('{made}', '{role}', 1, 'in_progress', 'claude', {total or 'NULL'}, 1, "
                      f"'{'claude_jsonl' if total else 'allowance'}');")

        known, agy, unseen = ticket("Counted"), ticket("Built by agy"), ticket("Implementer never counted")
        for made in (known, agy, unseen):
            counted(made, "audit", 10)
        counted(known, "main", 990)
        counted(agy, "main", None)
        board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime) "
                  f"VALUES ('{unseen}', 'main', 'claude');")
        for made in (known, agy, unseen):
            finish(board, made)
        tried = ticket("Router test, cancelled unworked")
        counted(tried, "router", 5)
        worked = ticket("Cancelled after work")
        counted(worked, "main", 3)
        for made in (tried, worked):
            check("ok" in board.act(made, "force_move", "director", state="cancelled", assignee="unassigned"), made)

        level = report(board)["by_level"]["1"]
        check(level["tickets"] == 4, f"the unworked cancelled ticket is not counted: {level['tickets']}")
        check(tried not in [r["ticket_id"] for r in report(board)["recent_pattern"]["recent"]], "nor among the ratings")
        tokens = level["tokens"]
        check(tokens["tickets_with_tokens"] == 2 and tokens["avg_total_tokens_per_ticket"] == (1000 + 3) / 2,
              f"only tickets whose implementer is counted: {tokens}")
        check(tokens["unknown_ticket_ids"] == sorted([agy, unseen]), tokens)
        text = ticket_complexity.format_complexity_report(report(board))
        check("token average covers 2 ticket(s)" in text and f"unknown for {', '.join(sorted([agy, unseen]))}" in text, text)
        check(status(board, known)["usage_summary"]["implementer_tokens_unknown"] is False, "counted")

    finally:
        board.close()

def the_notice(cluster) -> None:
    board = rrt.Board(cluster, "streak", rrt.example(False))
    try:

        def told_so() -> list[str]:
            return json.loads(board.sql(
                "SELECT coalesce(json_agg(message ORDER BY id), '[]') FROM ticket_board.ticket_notification_queue "
                "WHERE target_role = 'director' AND payload->>'kind' = 'complexity_streak';"))

        made = [new_ticket(board, f"Rated {n}", assignee="main") for n in range(12)]
        for ticket in made[:3]:
            rate(board, ticket, 2)
        check(told_so() == [], "three alike are no run yet")
        rate(board, made[3], 2)
        check(len(told_so()) == 1 and "last 4 rated tickets are all complexity 2" in told_so()[0]
              and all(t in told_so()[0] for t in made[:4]), told_so())
        for ticket in made[4:6]:
            rate(board, ticket, 2)
        check(len(told_so()) == 1, "once for the run")
        rate(board, made[6], 3)
        for ticket in made[7:10]:
            rate(board, ticket, 2)
        check(len(told_so()) == 1, "a new run is not yet four")
        rate(board, made[10], 2)
        check(len(told_so()) == 2, told_so())
        # It is still the Director's to read when delivered, whatever the ticket it names does meanwhile.
        listener = notify_listener.TicketBoardNotifyListener(conninfo=board.listener_url)
        queued = board.sql("SELECT ticket_id || '|' || payload::text FROM ticket_board.ticket_notification_queue "
                           "WHERE payload->>'kind' = 'complexity_streak' ORDER BY id LIMIT 1;").split("|", 1)
        with psycopg.connect(board.listener_url, autocommit=True) as conn:
            check(listener.eligibility._notification_is_current(conn, queued[0], "director", queued[1]), "still to be delivered")
        check(report(board)["recent_pattern"]["anchoring_warning"] != "", "the command line still says it")
        page = frontend.HTML
        check("complexityAnchoringBanner" not in page and "calibration check" not in page and "anchoring_warning" not in page,
              "no box on the board page")
        check("passed review first time" in page and "tokens per ticket" in page, "the figures are in words")

    finally:
        board.close()

def turn_cost(desk: Desk, store: Path) -> None:
    """From the SDK result message the pane reads to the ticket, across two panes' totals.

    `claude_sdk_real_package_test` covers which turns reach this: interrupted, failed, background and discarded ones.
    """
    board = desk.board
    registered(desk, "main", store)
    ticket = new_ticket(board, "Billed by the token", assignee="main")
    desk.listener.role_runtimes["main"] = "claude-sdk"
    desk.pane("main", "billed")
    desk.handed(ticket, "main")
    desk.transcript("billed", said(now() + timedelta(seconds=1), "b1"))

    def pane() -> claude_sdk_pane.ClaudeAgentSdkBackend:
        # A new one each time, as after a restart of the pane: nothing is carried in memory.
        return claude_sdk_pane.ClaudeAgentSdkBackend(
            model=MODEL, effort="high", cwd=str(store), yolo=True, resume="", session_id="billed",
            environ={"TICKET_BOARD_PANE_SESSION_DIR": str(store / "roles/main")}, hooks=None, api_key="test-key")

    def result(backend: claude_sdk_pane.ClaudeAgentSdkBackend, total: float | None) -> None:
        backend._turn_result([], SimpleNamespace(total_cost_usd=total, session_id="billed", usage=None, is_error=False))

    # A result nobody is waiting for any more: the prompt was cancelled before the interrupted turn reported.
    class ResultMessage:
        total_cost_usd, session_id, terminal_reason, is_error = 0.25, "billed", "aborted_streaming", True

    class Stream:
        async def receive_messages(self):  # noqa: ANN202
            yield ResultMessage()

    asyncio.run(pane()._read_loop(Stream()))
    first = pane()
    for total in (1.25, None, 0.0, 1.25):  # no figure, or nothing new, costs nothing
        result(first, total)
    desk.look()
    check([(r["total"], r["cost"]) for r in rows(board, ticket)] == [(ANSWER, 1.5)], rows(board, ticket))
    result(pane(), 0.5)
    desk.look()
    check([r["cost"] for r in rows(board, ticket)] == [2.0], rows(board, ticket))
    seen = status(board, ticket)
    check(seen["usage_summary"]["cost_usd"] == 2.0, seen["usage_summary"])
    lines = ticket_complexity.format_ticket_complexity(seen)
    check("Cost: $2.00" in lines, lines)
    desk.listener.role_runtimes["main"] = "claude"


def upgraded(cluster, root: Path) -> None:
    with mock.patch.object(rrt, "MIGRATION", MIGRATION):
        before = rrt.before_tree(root / "before")
    old = rrt.build_board(cluster, "older", before=before)
    rrt.migrate(old)
    for again in schema_function_drift.migrations_from(MIGRATION):  # by hand, with what replaced its functions since
        fixture.psql(old, again.read_text())
    fresh = rrt.build_board(cluster, "fresh")
    for what, query in {
        "functions": "SELECT p.oid::regprocedure::text || ' ' || md5(pg_get_functiondef(p.oid)) || ' ' || coalesce(array_to_string(ARRAY("
                     "SELECT a::text FROM unnest(proacl) a ORDER BY 1), ','), '') FROM pg_proc p WHERE pronamespace = 'ticket_board'::regnamespace AND prokind = 'f' ORDER BY 1;",
        "columns": "SELECT table_name || '.' || column_name || ' ' || data_type || coalesce(column_default, '') || is_nullable "
                   "FROM information_schema.columns WHERE table_schema = 'ticket_board' ORDER BY 1;",
        "triggers": "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1;",
    }.items():
        one, other = set(fixture.psql(fresh, query).splitlines()), set(fixture.psql(old, query).splitlines())
        check(one and one == other, (what, sorted(one ^ other)[:6]))
    check(schema_compatibility.DECLARED[MIGRATION.name].compatible is True, "an older release runs on it")
    # The two report functions have an older copy further up schema.sql; the comparison above covers them.
    schema_function_drift.assert_no_drift("record_ticket_commit_provenance", "rebind_ticket_role_session", "record_ticket_usage_partial", "ticket_had_implementation", "ticket_cancelled_unworked",
                                          "ticket_implementer_tokens_known", "record_ticket_token_cost",
                                          "note_complexity_streak")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1100-") as raw, temporary_cluster(prefix="syrd1100-", shutdown="immediate") as cluster:
        folder = Path(raw)
        desk = Desk(cluster, "counted", folder / "home")
        try:
            resumed_long_conversation(desk)
            untimed_is_unknown(desk)
            notice_minutes_after_the_relaunch(desk)
            conversation_the_board_holds(desk)
            resumed_before_the_notice(desk)
            found_in_the_pane_history(desk, folder / "store")
            rounds_a_commit_added(desk, folder / "store")
            carried_on_without_a_new_start(desk, folder / "store")
            neighbours_in_the_history(desk, folder / "store")
            named_while_the_pane_runs(desk)
            counts_recorded_before(desk)
            second_conversations(desk, folder / "store")
            began_in_the_conversation_the_pane_held(desk, folder / "store")
            one_conversation_for_two_tickets(desk)
            turn_cost(desk, folder / "store")
        finally:
            desk.board.close()
        the_report(cluster)
        the_notice(cluster)
        upgraded(cluster, folder)
    print(f"ticket_usage_counted_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
