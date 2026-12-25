#!/usr/bin/env python3
"""SYRD-1090: the model calls the board records for a ticket are the ones in its transcripts.

Each transcript here is written out and its calls are counted by hand beside it: a ticket worked, sent back by Audit and
resumed in the same conversation; its subagents; a session that did other work first; a Codex session; the rounds of a
ticket finished before the board counted calls; and the launcher's part, keeping the record that names the session.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402  (isolates the tmux bus)
import psycopg  # noqa: E402
from scripts import session_paths  # noqa: E402
from scripts.ticket_board import complexity_usage as usage  # noqa: E402
from scripts.session_records import pane_state_file_name  # noqa: E402
from scripts.ticket_board.pane_state import PaneHookStateStore  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_size_test import MIGRATION, finish, new_ticket  # noqa: E402

fixture = rrt.fixture
CHECKS = 0
MODEL = "claude-opus-5-6"


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def said(at: datetime, message: str, *, model: str = MODEL, copies: int = 1) -> list[dict]:
    """One answer of the model, which Claude Code writes once for every part of it (`copies`)."""
    return [{"type": "assistant", "timestamp": at.isoformat(), "effort": "high",
             "message": {"id": message, "model": model, "role": "assistant",
                         "usage": {"input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10,
                                   "output_tokens": 5 * (part + 1)}}} for part in range(copies)]


def told(at: datetime, text: str = "tool output") -> list[dict]:
    return [{"type": "user", "timestamp": at.isoformat(), "message": {"role": "user", "content": text}}]


class Desk:
    """A board with an ephemeral `main` and a persistent `app` and `audit`, their panes' state, and a home with transcripts."""

    def __init__(self, cluster, name: str, home: Path, *, before: Path | None = None) -> None:
        document = rrt.example(False)
        for role in document["roles"]:
            if role["name"] == "main":
                role.update(runtime="claude", ephemeral=True)
        self.board, self.home = rrt.Board(cluster, name, document, before=None), home
        self.state = home / f"{name}-state"
        self.state.mkdir(parents=True)
        self.targets = {r["name"]: r["target"] for r in document["roles"] if r.get("target")}
        gate = SimpleNamespace(state_store=PaneHookStateStore(self.state), role_targets=self.targets, role_identities={})

        class Gate:
            state_store, role_targets, role_identities = gate.state_store, gate.role_targets, gate.role_identities

            def is_working(self, _target):
                return False

        self.listener = SimpleNamespace(activity_gate=Gate().is_working, ephemeral_roles={"main"}, logger=logging.getLogger("size"),
                                        role_runtimes={"main": "claude", "app": "claude", "audit": "claude", "ops": "codex"})
        self.clock = 0.0

    def pane(self, role: str, session: str) -> None:
        """The pane's hook reports the session its CLI started."""
        target = self.targets[role]
        (self.state / pane_state_file_name(target)).write_text(json.dumps({
            "target": target, "state": "idle", "source": "test", "updated_at": datetime.now().timestamp(),
            "last_session_start": {"session_id": session, "at": datetime.now().timestamp(), "source": "startup"}}))

    def handed(self, ticket: str, role: str) -> None:
        with psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            usage.on_delivered(self.listener, conn, ticket_id=ticket, target_role=role, kind="transition",
                               running_lookup=lambda *_a, **_k: (MODEL, "high"))

    def transcript(self, session: str, *records: list[dict], agent: str = "") -> Path:
        project = self.home / ".claude" / "projects" / "-work"
        path = project / session / "subagents" / agent if agent else project / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for part in records for r in part))
        return path

    def look(self) -> int:
        """One pass of the listener over the transcripts."""
        self.clock += 60
        with psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            return usage.run_usage(self.listener, conn, now=self.clock, home=self.home, running_lookup=lambda *_a, **_k: (MODEL, "high"))

    def calls(self, ticket: str) -> dict[tuple[str, int], int | None]:
        rows = self.board.sql(f"SELECT role || '|' || round || '|' || coalesce(model_calls::text, '') FROM ticket_board.ticket_token_usage "
                              f"WHERE ticket_id = '{ticket}' ORDER BY id;").splitlines()
        return {(r.split("|")[0], int(r.split("|")[1])): int(r.split("|")[2]) if r.split("|")[2] else None for r in rows}

    def sessions(self, ticket: str) -> list[tuple[int, str, datetime]]:
        rows = self.board.sql(f"SELECT id || '|' || session_id || '|' || to_char(recorded_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') "
                              f"FROM ticket_board.ticket_role_sessions WHERE ticket_id = '{ticket}' ORDER BY id;").splitlines()
        return [(int(i), s, datetime.fromisoformat(at).replace(tzinfo=timezone.utc)) for i, s, at in (r.split("|") for r in rows)]

    def past(self, ticket: str, role: str, session: str, at: datetime, *, runtime: str = "claude", updated: datetime | None = None) -> None:
        self.board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, session_id, recorded_at, updated_at) "
                       f"VALUES ('{ticket}', '{role}', '{runtime}', '', '{session}', '{at.isoformat()}', '{(updated or at).isoformat()}');")


def resumed_in_the_same_conversation(desk: Desk) -> str:
    board = desk.board
    ticket = new_ticket(board, "Sent back once", assignee="main")
    desk.pane("main", "conv")
    desk.handed(ticket, "main")
    desk.handed(ticket, "main")  # the same hand-over, announced again: still its first round
    check([s for _i, s, _at in desk.sessions(ticket)] == ["conv"], desk.sessions(ticket))
    check("ok" in board.act(ticket, "force_move", "director", state="audit", assignee="audit"), "submitted")
    check("ok" in board.act(ticket, "force_move", "director", state="in_progress", assignee="main"), "sent back")
    desk.handed(ticket, "main")
    desk.handed(ticket, "main")
    rounds = desk.sessions(ticket)
    check([s for _i, s, _at in rounds] == ["conv", "conv"], f"back in the same conversation it is another round: {rounds}")
    # The two hand-overs are moments apart here; in the transcript they are an hour apart.
    first, second = rounds[0][2] - timedelta(hours=1), rounds[1][2]
    board.sql(f"UPDATE ticket_board.ticket_role_sessions SET recorded_at = '{first.isoformat()}', handed_at = '{first.isoformat()}' WHERE id = {rounds[0][0]};")
    minute = lambda at, n: at + timedelta(minutes=n)  # noqa: E731
    desk.transcript(
        "conv",
        told(first, "the hand-off"),
        said(minute(first, 1), "a1", copies=3),                      # 1: thinking, text and a tool call, one answer
        told(minute(first, 2)),
        said(minute(first, 3), "a2"),                                # 2
        said(minute(first, 4), "x", model="<synthetic>"),            # not a call: Claude Code's own note
        told(minute(first, 5)),
        said(minute(first, 6), "a3", copies=2),                      # 3
        said(minute(second, 1), "b1"),                               # second round: 1
        told(minute(second, 2), 'a file that says "usage": 12'),
        said(minute(second, 3), "b2", copies=4),                     # second round: 2
    )
    desk.transcript("conv", said(minute(first, 3), "s1"), said(minute(first, 4), "s2", model="claude-haiku-5-5"), agent="agent-1.jsonl")   # 4, 5
    desk.transcript("conv", said(minute(first, 4), "s3", copies=2), agent="nested/agent-2.jsonl")                                            # 6
    desk.transcript("conv", said(minute(second, 2), "s4"), agent="agent-3.jsonl")                                                          # second round: 3
    desk.look()
    check(desk.calls(ticket) == {("main", 1): 6, ("main", 2): 3}, f"counted by hand: 6 calls, then 3: {desk.calls(ticket)}")
    # The tokens are of the same calls: a call's last copy holds its whole answer.
    row = board.sql(f"SELECT input_tokens || '|' || cached_input_tokens || '|' || output_tokens || '|' || model FROM ticket_board.ticket_token_usage "
                    f"WHERE ticket_id = '{ticket}' AND round = 1;")
    check(row == f"12|600|{15 + 5 + 10 + 5 + 5 + 10}|{MODEL}", row)
    size = board.ticket(ticket)["size"]
    check(size["calls_so_far"] == 9 and size["rounds"] == [{"role": "main", "round": 1, "runtime": "claude", "model_calls": 6},
                                                           {"role": "main", "round": 2, "runtime": "claude", "model_calls": 3}], size)
    # A subagent that answers again changes the count although the session's own file did not.
    desk.transcript("conv", said(minute(second, 2), "s4"), said(minute(second, 4), "s5"), agent="agent-3.jsonl")
    desk.look()
    check(desk.calls(ticket) == {("main", 1): 6, ("main", 2): 4}, desk.calls(ticket))
    # Resumed after a restart, in a new session: its own round, and the first two stay.
    check("ok" in board.act(ticket, "force_move", "director", state="audit", assignee="audit"), "submitted")
    check("ok" in board.act(ticket, "force_move", "director", state="in_progress", assignee="main"), "sent back again")
    desk.pane("main", "conv-2")
    desk.handed(ticket, "main")
    now = desk.sessions(ticket)[-1][2]
    desk.transcript("conv-2", said(minute(now, 1), "c1"), said(minute(now, 2), "c2"))
    desk.look()
    check(desk.calls(ticket) == {("main", 1): 6, ("main", 2): 4, ("main", 3): 2}, desk.calls(ticket))
    finish(board, ticket)
    size = board.ticket(ticket)["size"]
    check((size["measured_calls"], size["measured_size"]) == (12, "small"), size)
    return ticket


def a_day_later(desk: Desk, ticket: str) -> None:
    """The first round falls out of what a pass reads; the later ones keep their own numbers."""
    first = desk.sessions(ticket)[0]
    desk.board.sql(f"UPDATE ticket_board.ticket_role_sessions SET updated_at = clock_timestamp() - interval '25 hours' WHERE id = {first[0]};")
    path = desk.home / ".claude/projects/-work/conv-2.jsonl"
    path.write_text(path.read_text() + "".join(json.dumps(r) + "\n" for r in said(desk.sessions(ticket)[-1][2] + timedelta(minutes=3), "c3")))
    desk.look()
    check(desk.calls(ticket) == {("main", 1): 6, ("main", 2): 4, ("main", 3): 3}, desk.calls(ticket))
    check(desk.board.ticket(ticket)["size"]["measured_calls"] == 13, "the last calls, written after it was done, count too")


def other_work_in_the_session(desk: Desk) -> None:
    board, now = desk.board, datetime.now(timezone.utc)
    minute = lambda n: now + timedelta(minutes=n)  # noqa: E731
    # A pane that had been running for hours, in a role that starts fresh for each ticket.
    long, short = new_ticket(board, "On an old session", assignee="main"), new_ticket(board, "On a new session", assignee="main")
    desk.past(long, "main", "old-session", now)
    desk.transcript("old-session", *(said(minute(-120 + n), f"o{n}") for n in range(5)), said(minute(1), "p1"), said(minute(2), "p2"))
    # One that started for the ticket, a minute before the hand-over was written down: all of it is the ticket's.
    desk.past(short, "main", "new-session", now)
    desk.transcript("new-session", said(minute(-1), "q0"), said(minute(1), "q1"))
    # A persistent role: one session over two tickets, the second not yet bound to it by name.
    one, two = new_ticket(board, "First of app's", assignee="app"), new_ticket(board, "Second of app's", assignee="ops")
    desk.past(one, "app", "app-session", now)
    desk.past(two, "app", "", minute(10))
    desk.transcript("app-session", said(minute(-30), "before"), said(minute(1), "r1"), said(minute(2), "r2"), said(minute(11), "next"))
    # A round that ended before the model answered took no call, which is known: it does not leave the ticket unmeasured.
    quick = new_ticket(board, "Taken back at once", assignee="app")
    desk.past(quick, "app", "app-quick", now)
    desk.past(quick, "app", "app-quick", minute(5))
    desk.transcript("app-quick", told(minute(1)), said(minute(6), "t1"))
    unread = new_ticket(board, "Not answered yet", assignee="app")
    desk.past(unread, "app", "app-unread", minute(12))
    desk.transcript("app-unread", told(minute(13)))
    desk.look()
    check(desk.calls(long) == {("main", 1): 2}, f"not the five of its earlier work: {desk.calls(long)}")
    check(desk.calls(short) == {("main", 1): 2}, desk.calls(short))
    check(desk.calls(one) == {("app", 1): 2}, f"up to the next ticket, whose session has no name yet: {desk.calls(one)}")
    check(desk.calls(quick) == {("app", 1): 0, ("app", 2): 1}, desk.calls(quick))
    check(desk.calls(unread) == {}, "a round still open with no answer is not measured yet")


def codex_and_agy(desk: Desk) -> None:
    board, now = desk.board, datetime.now(timezone.utc)
    folder = desk.home / ".codex/sessions/2026/12/24"
    folder.mkdir(parents=True)

    def count(minute: int, total: int) -> dict:
        return {"type": "event_msg", "timestamp": (now + timedelta(minutes=minute)).isoformat(),
                "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": total, "total_tokens": total}}}}

    # Before the ticket: 1 call. Then 3: the total moved to 300, 450 and 900; it is also written again unchanged.
    records = [count(-60, 100), count(1, 100), count(2, 300), count(2, 300), {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
               count(3, 450), count(4, 900), count(5, 900)]
    (folder / "rollout-2026-12-24T10-00-00-cx.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    ticket = new_ticket(board, "On Codex", assignee="ops")
    desk.past(ticket, "ops", "cx", now, runtime="codex")
    desk.look()
    check(desk.calls(ticket) == {("ops", 1): 3}, desk.calls(ticket))
    # agy leaves nothing to count, so the ticket has no measured size, rather than a wrong one.
    desk.past(ticket, "ops", "", now + timedelta(minutes=10), runtime="agy")
    desk.look()
    check(desk.calls(ticket) == {("ops", 1): 3, ("ops", 2): None}, desk.calls(ticket))
    check("calls_so_far" not in board.ticket(ticket)["size"], "not told as if it were all")
    finish(board, ticket)
    check("measured_size" not in board.ticket(ticket)["size"], board.ticket(ticket)["size"])


def finished_before_calls_were_counted(desk: Desk) -> None:
    board, long_ago = desk.board, datetime.now(timezone.utc) - timedelta(days=5)
    tickets = {}
    for number, name in enumerate(("oldest", "gone", "newest")):
        at = long_ago + timedelta(hours=number)
        tickets[name] = ticket = new_ticket(board, f"Finished {name}", assignee="main")
        finish(board, ticket)
        for round_no in (1, 2) if name == "newest" else (1,):
            desk.past(ticket, "main", f"old-{name}", at + timedelta(minutes=30 * round_no))
            board.sql("INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, stage, runtime, session_id, total_tokens) "
                      f"VALUES ('{ticket}', 'main', {round_no}, 'audit', 'claude', 'old-{name}', 9);")
        if name != "gone":
            desk.transcript(f"old-{name}", *(said(at + timedelta(minutes=30 + 10 * n), f"{name}{n}") for n in range(5)))
    desk.listener.__dict__.pop("_complexity_usage_state", None)  # the listener starts, on the new release
    lookups: list[str] = []
    real = usage.find_session_transcript
    with mock.patch.object(usage, "find_session_transcript", side_effect=lambda rt, sid, **k: (lookups.append(sid), real(rt, sid, **k))[1]):
        filled = []
        for _pass in range(5):
            desk.look()
            filled.append((sum(v is not None for v in desk.calls(tickets["newest"]).values()), desk.calls(tickets["oldest"])[("main", 1)]))
        # The newest first, one round a pass, and then the oldest.
        check(filled == [(1, None), (2, None), (2, 5), (2, 5), (2, 5)], filled)
        # Once to say when its ticket was given (SYRD-1161), and then no more often than before: not at every pass.
        check(lookups.count("old-gone") <= 3 and "old-gone" in lookups, f"a transcript that is gone is not looked for again and again: {lookups.count('old-gone')}")
    check(desk.calls(tickets["newest"]) == {("main", 1): 3, ("main", 2): 2}, desk.calls(tickets["newest"]))
    check(desk.calls(tickets["gone"]) == {("main", 1): None}, "left empty")
    check(board.ticket(tickets["newest"])["size"]["measured_calls"] == 5, "and the ticket is measured")
    check("measured_size" not in (board.ticket(tickets["gone"])["size"] or {}), "not measured")
    check(board.sql(f"SELECT stage || '|' || total_tokens FROM ticket_board.ticket_token_usage WHERE ticket_id = '{tickets['gone']}';") == "audit|9", "kept")
    check(board.sql(f"SELECT DISTINCT stage FROM ticket_board.ticket_token_usage WHERE ticket_id = '{tickets['newest']}';") == "audit",
          "a past round keeps the stage it was recorded in")


def an_older_board(cluster, folder: Path) -> None:
    """This listener on a board not yet migrated: tokens as before, no calls, nothing refused."""
    with mock.patch.object(rrt, "MIGRATION", MIGRATION):
        before = rrt.before_tree(folder / "before")
    admin = rrt.build_board(cluster, "older", before=before)
    fixture.seed_postgres_ticket(admin, "PGU-1", title="under way", state="in_progress", assignee="main")
    now = datetime.now(timezone.utc)
    fixture.psql(admin, "INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, session_id, recorded_at) "
                        f"VALUES ('PGU-1', 'main', 'claude', '', 'older', '{now.isoformat()}');")
    home = folder / "older-home"
    path = home / ".claude/projects/-w/older.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in said(now, "z1") + said(now, "z2")))
    gate = type("Gate", (), {"state_store": None, "role_targets": {}, "is_working": lambda self, _t: False})()
    listener = SimpleNamespace(activity_gate=gate.is_working, ephemeral_roles={"main"}, logger=logging.getLogger("size"))
    with psycopg.connect(fixture.conninfo(cluster.socket_dir, cluster.port, "older", "ticket_board_listener"), autocommit=True) as conn:
        check(usage.run_usage(listener, conn, now=1.0, home=home) == 1, "recorded")
    check(fixture.psql(admin, "SELECT total_tokens FROM ticket_board.ticket_token_usage;").strip() == "234", "both calls' tokens")


def the_launcher_keeps_the_session(folder: Path) -> None:
    """A CLI faster than the launcher has already said which session it started; the launcher's first state keeps that."""
    from scripts.ticket_board.peer_identity import read_process

    role = SimpleNamespace(target="size:0.0")
    path = folder / pane_state_file_name(role.target)
    me = read_process(os.getpid())
    live = {"session_id": "mine", "at": 5.0, "pane_pid": me.pid, "pane_start_time": me.start_time}
    for start, kept in ((live, True), ({**live, "pane_start_time": me.start_time + 1}, False), ({**live, "pane_pid": 2 ** 22 + 1}, False),
                        ({"session_id": "mine"}, False), ("nonsense", False), (None, False)):
        path.write_text(json.dumps({"target": role.target, "state": "working", "source": "hook", "updated_at": 5.0, "last_session_start": start}))
        session_paths.seed_initial_pane_idle_state(role, pane_state_dir=folder, source="team_launcher.start")
        state = PaneHookStateStore(folder).read(role.target)
        check((state.state, state.source, state.last_session_start) == ("idle", "team_launcher.start", start if kept else None), (start, state))
    path.write_text("not json")
    session_paths.seed_initial_pane_idle_state(role, pane_state_dir=folder, source="team_launcher.start")
    check(PaneHookStateStore(folder).read(role.target).last_session_start is None, "an unreadable state is replaced")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1090m-") as raw, temporary_cluster(prefix="syrd1090m-", shutdown="immediate") as cluster:
        folder = Path(raw)
        the_launcher_keeps_the_session(folder)
        desk = Desk(cluster, "measured", folder / "home")
        try:
            ticket = resumed_in_the_same_conversation(desk)
            a_day_later(desk, ticket)
            other_work_in_the_session(desk)
            codex_and_agy(desk)
            finished_before_calls_were_counted(desk)
        finally:
            desk.board.close()
        an_older_board(cluster, folder)
    print(f"ticket_size_measure_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
