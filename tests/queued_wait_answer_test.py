#!/usr/bin/env python3
"""SYRD-1309: an answer to a wait on a ticket queued behind its implementer's active one is told when the ticket
takes up the slot, once; the Director is not told of an unresolved hand-off while the ticket queues.

On SYRD-1276 and SYRD-1282 app waited for ops on a ticket queued behind another of its own. Ops answered, the notice of
the answer was dropped at delivery as the ticket was not app's active one, and the Director was told of an unresolved
hand-off 30 minutes later, though it was answered.

A slot can move more than once (Audit, round 1): a notice queued for the owner and not yet typed is dropped when the
ticket loses the slot again, and an escalation is dropped while it waits. Told means typed, and the escalation is
re-armed at every take-up. Both are told apart by the wait: one already told or escalated says nothing of the next.

A write on the queued ticket and the end of the active one can cross (Audit, round 2): a comment deadlocked with the
take-up. Both orders are forced here by holding a row from a second session.

On production-built boards (router_role_board_test's: schema.sql, the real migrations, rbac.sql, the HTTP server and
the real listener, only the panes stood in for), one fresh board per case: main first from a git archive, then this
tree, fresh and upgraded. Time passes by moving a wait's own times back: the listener reads the real clock.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import fixture_processes  # SYRD-1252: a scenario child dies with this test, its cleanup first

ROOT = Path(__file__).resolve().parents[1]
#: Main's commit this ticket is cut from: the before-run's tree.
BEFORE = "488c16fc5bd1b5c5ddeae96cd4343c5edb777046"
MIGRATION = "pgu1175_syrd1309_queued_wait_answer.sql"
#: A board built by this tree runs these; "upgrade" needs main's tree, to answer before the migration.
FRESH = ("queued", "early", "untyped", "displaced", "late", "librarian_moved", "director_asks", "second",
         "reassigned", "new_visit", "race")
UPGRADED = ("queued", "upgrade", "race")
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, f"FAILED CHECK: {detail}"
    CHECKS += 1


class Rig:
    """One board, and what a case does with it."""

    def __init__(self, board, fixture, short, out: dict):
        self.board, self.fixture, self.short, self.out = board, fixture, short, out

    def deliver(self) -> list[list[str]]:
        """Listener passes, every pane idle before each, until nothing more is due: [role, message]."""
        board, got = self.board, []
        # An answer is held a moment before it is typed (SYRD-1276): the moment is over for this pass.
        board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                  "WHERE payload ? 'wait_answered' AND claimed_at IS NULL;")
        for _ in range(12):
            board.busy.clear()
            board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                      "WHERE last_error IS NOT NULL AND claimed_at IS NULL AND next_attempt_at > clock_timestamp() "
                      "AND (kind <> 'awaiting_role' OR payload->>'step' = '1');")
            batch = board.one_pass()
            if not batch:
                break
            got += [[target.split(":")[0].removeprefix("pgu-"), message] for target, message in batch]
        return got

    def about(self, ticket: str, sent: list[list[str]] | None = None) -> list[list[str]]:
        return [[role, message] for role, message in (self.deliver() if sent is None else sent)
                if any(line.startswith((f"{ticket} -- ", f"{ticket}: ")) for line in message.splitlines())]

    def elapse(self, ticket: str, minutes: int) -> list[list[str]]:
        """`minutes` pass for this ticket's wait: its reminders and escalation fall due sooner, and what the board
        remembers of the wait (its state, its queued rows, its trace) moves with it; then what is delivered."""
        back = f"interval '{minutes} minutes'"

        def moved(column: str, *path: str) -> str:
            at = ",".join(path)
            return f"jsonb_set({column}, '{{{at}}}', to_jsonb(({column} #>> '{{{at}}}')::timestamptz - {back}))"

        self.board.sql("UPDATE ticket_board.ticket_notification_state SET awaiting_answered_at = "
                       f"awaiting_answered_at - {back}, awaiting_since_at = awaiting_since_at - {back} "
                       f"WHERE ticket_id = '{ticket}' AND awaiting_since_at IS NOT NULL;")
        self.board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = next_attempt_at - "
                       f"{back}, payload = {moved('payload', 'awaiting_since_at')} "
                       f"WHERE ticket_id = '{ticket}' AND payload ? 'awaiting_since_at';")
        self.board.sql(f"UPDATE ticket_board.notification_trace SET detail = {moved('detail', 'payload', 'awaiting_since_at')} "
                       f"WHERE ticket_id = '{ticket}' AND detail->'payload' ? 'awaiting_since_at';")
        return self.about(ticket)

    def ticket(self, number: int, assignee: str = "app", deliver: bool = True) -> str:
        t = f"PGU-{number}"
        self.fixture.seed_postgres_ticket(self.board.admin, t, title=f"Fixture {t}", state="in_progress", assignee=assignee)
        if deliver:
            self.deliver()
        return t

    def awaiting(self, t: str) -> str:
        return self.board.sql(f"SELECT awaiting_role FROM ticket_board.ticket_notification_state WHERE ticket_id = '{t}';")

    def queued(self, t: str) -> str:
        return self.board.sql(f"SELECT ticket_board.ticket_serial_waiting('{t}')::text;")

    def act(self, t: str, action: str, actor: str, **payload) -> str:
        result = self.short(self.board.act(t, action, actor, **payload))
        self.out.setdefault("writes", []).append([t, action, actor, result])
        return str(result)

    def ask(self, t: str, actor: str, role: str) -> list[list[str]]:
        self.act(t, "request_dependency", actor, role=role, reason=f"Please look at this, {role}.")
        return self.about(t)

    def say(self, t: str, actor: str, text: str = "Here is my answer.") -> list[list[str]]:
        self.act(t, "add_comment", actor, text=text)
        return self.about(t)

    def manual(self, t: str, on: bool) -> None:
        self.board.app.update_ticket(t, {"manually_controlled": on}, caller_role="director")

    def displace(self, t: str, number: int, deliver: bool = True) -> str:
        """The Director takes `t` out of the slot for a moment, another ticket takes it, and `t` queues behind that one.
        With `deliver` false nothing is typed in between, and the other ticket's lower number wins the slot."""
        self.manual(t, True)
        other = self.ticket(number, deliver=deliver)
        self.manual(t, False)
        return other

    def words(self, t: str) -> list[list[str]]:
        """What is queued about a ticket's wait, not yet typed or dropped: [role, message]."""
        return json.loads(self.board.sql(
            "SELECT coalesce(jsonb_agg(jsonb_build_array(target_role, message) ORDER BY id), '[]') "
            f"FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{t}' AND kind = 'awaiting_role';"))

    def waiting(self) -> int:
        return int(self.board.sql("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                  "AND wait_event_type = 'Lock';"))

    def release(self, other: str, t: str) -> dict:
        """The other ticket ends; `t` takes up the slot: whether it did, and what is then delivered about it."""
        self.act(other, "cancel", "director")
        return {"queued": self.queued(t), "sent": self.about(t)}


def play_queued(rig: Rig, got: dict) -> None:
    # P is app's active ticket; Q is queued behind it, and app waits for ops on Q.
    p, q = rig.ticket(20), rig.ticket(21)
    got["queued"] = rig.queued(q)
    got["asked"] = rig.ask(q, "app", "ops")
    got["answer"] = rig.say(q, "ops", "It is the staging host.")
    got["while_31"] = rig.elapse(q, 31)  # thirty-one minutes pass while Q is still queued
    got["while_again"] = rig.elapse(q, 1)
    taken = rig.release(p, q)
    got["taken"], got["awaiting_after"] = taken["sent"], rig.awaiting(q)
    got["after_29"], got["after_31"], got["later"] = rig.elapse(q, 29), rig.elapse(q, 2), rig.elapse(q, 60)
    # An unanswered queued ticket escalates, as it always did.
    r = rig.ticket(22)  # queued behind Q, which is active
    got["r_asked"] = rig.ask(r, "app", "ops")
    got["r_escalation"] = rig.elapse(r, 5) + rig.elapse(r, 10) + rig.elapse(r, 15) + rig.elapse(r, 30)
    # An active ticket answered: told at once, as before.
    s = rig.ticket(23, "ops")
    got["s_asked"] = rig.ask(s, "ops", "audit")
    got["s_queued"] = rig.queued(s)
    got["s_answer"] = rig.say(s, "audit", "I will look tomorrow.")
    # A Librarian answers a queued ticket: the wait stands until the ticket is taken up, then ends.
    lib = rig.ticket(24)  # queued behind Q, which is active
    got["lib_asked"] = rig.ask(lib, "app", "librarian")
    got["lib_answer"] = rig.say(lib, "librarian", "One finding.")
    got["lib_awaiting_queued"] = rig.awaiting(lib)
    rig.act(q, "cancel", "director")  # R takes up the slot; Lib is still queued behind it
    rig.deliver()
    got["lib_taken"] = rig.release(r, lib)["sent"]
    got["lib_awaiting_after"] = rig.awaiting(lib)


def play_taken_again(rig: Rig, got: dict, other: str, q: str) -> None:
    """The slot moved away before anything reached app about Q; now the other ticket ends."""
    got["while"] = rig.elapse(q, 31)
    got["displaced_queued"] = rig.queued(q)
    got["taken"] = rig.release(other, q)
    got["after_31"], got["later"] = rig.elapse(q, 31), rig.elapse(q, 60)


def play_early(rig: Rig, got: dict) -> None:
    # Answered while queued; P ends, so Q takes the slot and the answer is queued; the slot moves before it is typed.
    p, q = rig.ticket(20), rig.ticket(21)
    rig.ask(q, "app", "ops")
    rig.say(q, "ops")
    rig.act(p, "cancel", "director")
    other = rig.displace(q, 10, deliver=False)
    got["between"] = rig.about(q)
    play_taken_again(rig, got, other, q)


def play_untyped(rig: Rig, got: dict) -> None:
    # Answered while active, the notice not typed yet when the slot moves.
    q = rig.ticket(21)
    rig.ask(q, "app", "ops")
    rig.act(q, "add_comment", "ops", text="Here is my answer.")
    other = rig.displace(q, 10, deliver=False)
    got["between"] = rig.about(q)
    play_taken_again(rig, got, other, q)


def play_displaced(rig: Rig, got: dict) -> None:
    # Answered and told while active; then queued behind another ticket, past the escalation's 30 minutes.
    q = rig.ticket(21)
    rig.ask(q, "app", "ops")
    got["told"] = rig.say(q, "ops")
    other = rig.displace(q, 22)
    got["between"] = rig.about(q)
    play_taken_again(rig, got, other, q)


def play_late(rig: Rig, got: dict) -> None:
    # Unanswered for 31 minutes while queued, escalated; only then answered; then taken up.
    p, q = rig.ticket(20), rig.ticket(21)
    rig.ask(q, "app", "ops")
    got["unanswered"] = rig.elapse(q, 31)
    got["answer"] = rig.say(q, "ops")
    got["displaced_queued"] = rig.queued(q)
    got["taken"] = rig.release(p, q)
    got["after_31"], got["later"] = rig.elapse(q, 31), rig.elapse(q, 60)


def play_librarian_moved(rig: Rig, got: dict) -> None:
    # The Librarian's wait ends as its notice is queued at take-up; the slot moves before it is typed.
    p, q = rig.ticket(20), rig.ticket(21)
    rig.ask(q, "app", "librarian")
    rig.say(q, "librarian", "One finding.")
    rig.act(p, "cancel", "director")
    other = rig.displace(q, 10, deliver=False)
    got["between"] = rig.about(q)
    got["ended"] = rig.awaiting(q)
    got["displaced_queued"] = rig.queued(q)
    got["taken"] = rig.release(other, q)


def play_director_asks(rig: Rig, got: dict) -> None:
    # The Director asks the owner, then the slot moves: the answer is for the Director, who is not queued.
    q = rig.ticket(21)
    rig.ask(q, "director", "app")
    other = rig.displace(q, 22)
    got["answer"] = rig.say(q, "app", "It is host A.")
    got["displaced_queued"] = rig.queued(q)
    got["while"] = rig.elapse(q, 31)
    got["taken"] = rig.release(other, q)
    got["after_31"], got["later"] = rig.elapse(q, 31), rig.elapse(q, 60)


def play_second(rig: Rig, got: dict) -> None:
    # A first wait told, escalated and cleared; a second one asked and answered while queued.
    q = rig.ticket(21)
    rig.ask(q, "app", "ops")
    got["first"] = rig.say(q, "ops")
    got["first_escalation"] = rig.elapse(q, 31)
    rig.act(q, "clear_awaiting_role", "app")
    rig.deliver()
    other = rig.displace(q, 22)
    rig.ask(q, "app", "ops")
    rig.say(q, "ops", "And again.")
    got["displaced_queued"] = rig.queued(q)
    got["while"] = rig.elapse(q, 31)  # its own escalation falls due while it queues, and is dropped
    got["taken"] = rig.release(other, q)
    got["after_31"], got["later"] = rig.elapse(q, 31), rig.elapse(q, 60)


def play_reassigned(rig: Rig, got: dict) -> None:
    # An ended Librarian wait, never typed, and the ticket is another role's before anyone takes it up.
    p, q = rig.ticket(20), rig.ticket(21)
    rig.ask(q, "app", "librarian")
    rig.say(q, "librarian", "One finding.")
    rig.act(p, "cancel", "director")
    rig.displace(q, 10, deliver=False)
    rig.act(q, "reassign", "director", assignee="ops", reason="app is busy")
    got["sent"] = rig.about(q)
    got["assignee"] = rig.board.where(q)[1]


def play_new_visit(rig: Rig, got: dict) -> None:
    # A Librarian's answer to an active ticket, never typed; the ticket leaves Implementation and later comes back.
    q = rig.ticket(21)
    rig.ask(q, "app", "librarian")
    rig.act(q, "add_comment", "librarian", text="One finding.")
    rig.act(q, "defer", "director", reason="Not now.")
    got["left"] = rig.about(q)
    other = rig.ticket(22)
    rig.act(q, "route", "director", state="analysis", assignee="director")
    rig.act(q, "route", "director", state="in_progress", assignee="app")
    got["displaced_queued"] = rig.queued(q)
    got["taken"] = rig.release(other, q)


def play_race(rig: Rig, got: dict) -> None:
    """A write on a queued ticket crossing the end of the active one, in each order, forced with a second session."""
    import psycopg

    board = rig.board

    def start(write):
        result: list[str] = []
        thread = threading.Thread(target=lambda: result.append(write()), daemon=True)
        thread.start()
        return thread, result

    def settled(thread, blocked: int) -> None:
        """Until `thread` has ended, or `blocked` sessions wait for a lock."""
        deadline = time.monotonic() + 60
        while thread.is_alive() and rig.waiting() < blocked:
            assert time.monotonic() < deadline, f"neither ended nor blocked: {rig.waiting()} waiting"
            time.sleep(0.05)

    def finished(*started) -> list[str]:
        for thread, _result in started:
            thread.join(60)
        return [result[0] if result else "STILL RUNNING" for _thread, result in started]

    def pair(number: int, role: str = "ops") -> tuple[str, str]:
        p, q = rig.ticket(number), rig.ticket(number + 1)
        rig.ask(q, "app", role)
        return p, q

    def done(q: str) -> None:
        rig.act(q, "cancel", "director")
        rig.deliver()

    # The active ticket's end first: held at the slot's record, after its first locks, with one write on Q beside it.
    writes = {"answer": lambda q: rig.act(q, "add_comment", "ops", text="Answer."),
              "ask": lambda q: rig.act(q, "request_dependency", "app", role="audit", reason="Audit, look too."),
              "more": lambda q: rig.act(q, "add_comment", "ops", text="More."),
              # The take-up ends a Librarian's answered wait: it writes the row the comment writes.
              "librarian": lambda q: rig.act(q, "add_comment", "director", text="A note.")}
    for number, (name, write) in zip((31, 33, 35, 37), writes.items()):
        p, q = pair(number, "librarian" if name == "librarian" else "ops")
        if name in ("more", "librarian"):
            rig.say(q, "librarian" if name == "librarian" else "ops")
        with psycopg.connect(board.admin) as hold:
            hold.execute("SELECT 1 FROM ticket_board.serial_focus WHERE implementer = 'app' FOR UPDATE")
            end = start(lambda: rig.act(p, "cancel", "director"))
            settled(end[0], 1)
            other = start(lambda: write(q))
            settled(other[0], 2)
            hold.rollback()
        got[name] = {"results": finished(end, other), "sent": rig.about(q)}
        done(q)
    # The comment first, not yet committed: the take-up waits for it and tells its answer.
    p, q = pair(41)
    with psycopg.connect(board.service) as comment:
        comment.execute("SELECT set_config('ticket_board.caller_role', 'ops', true)")
        comment.execute("SELECT ticket_board.add_comment(%s, %s, false)", (q, "Answer."))
        end = start(lambda: rig.act(p, "cancel", "director"))
        settled(end[0], 1)
        waited = end[0].is_alive()
        comment.commit()
    got["comment_first"] = {"results": finished(end), "waited": waited, "sent": rig.about(q)}
    done(q)
    # Whoever holds the queued ticket's notification row is not waited for: a writer that holds it and then updates the
    # ticket would deadlock with the take-up.
    p, q = pair(51)
    rig.say(q, "ops")
    with psycopg.connect(board.admin) as hold:
        hold.execute("SELECT 1 FROM ticket_board.ticket_notification_state WHERE ticket_id = %s FOR UPDATE", (q,))
        end = start(lambda: rig.act(p, "cancel", "director"))
        settled(end[0], 1)
        waited = end[0].is_alive()
        hold.rollback()
    got["row_held"] = {"results": finished(end), "waited": waited, "sent": rig.about(q)}
    done(q)
    # The Director asks an owner whose ticket is queued: the reader of the answer is not that owner.
    _active, q = rig.ticket(61), rig.ticket(62)
    rig.act(q, "request_dependency", "director", role="app", reason="Which host?")
    got["asked_queued_owner"] = {"queued": rig.queued(q), "words": rig.words(q)}


def play_upgrade(rig: Rig, got: dict, migrate) -> None:
    # Answered while queued on main's board, which drops the notice; this tree's migration runs; then taken up.
    p, q = rig.ticket(20), rig.ticket(21)
    rig.ask(q, "app", "ops")
    got["answer"] = rig.say(q, "ops")
    migrate(rig.board.admin)
    got["while"] = rig.elapse(q, 31)
    got["displaced_queued"] = rig.queued(q)
    got["taken"] = rig.release(p, q)
    got["after_31"], got["later"] = rig.elapse(q, 31), rig.elapse(q, 60)
    got["migrations"] = rig.board.sql("SELECT count(*) FROM ticket_board.schema_migrations "
                                      f"WHERE name = '{MIGRATION}';")


def scenario(root: Path, cases: list[str], upgrade_from: Path | None = None) -> dict:
    sys.path[:0] = [str(root), str(root / "tests")]
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    from board_stall_test import example, short
    import router_role_board_test as boards
    from scripts.ticket_board.documentation_gate import with_documentation_gate

    out: dict = {}
    real_migrate = boards.migrate
    with boards.temporary_cluster(prefix="syrd1309-pg-") as cluster:
        document = with_documentation_gate(example(), librarian={"runtime": "claude", "template_role": "main"})
        for name in cases:
            if name == "upgrade":
                # The board is made on main's tree and left there: this tree's migration runs mid-case.
                calls: list[int] = []

                def once(admin: str, source: Path = boards.ROOT) -> None:
                    calls.append(1)
                    if len(calls) == 1:
                        real_migrate(admin, source)

                boards.migrate = once
            try:
                board = boards.Board(cluster, name, document, before=upgrade_from)
            finally:
                boards.migrate = real_migrate
            got = out[name] = {}
            try:
                rig = Rig(board, boards.fixture, short, got)
                if name == "upgrade":
                    play_upgrade(rig, got, real_migrate)
                else:
                    globals()[f"play_{name}"](rig, got)
                    if upgrade_from is not None:
                        got["migrations"] = board.sql("SELECT count(*) FROM ticket_board.schema_migrations "
                                                      f"WHERE name = '{MIGRATION}';")
            finally:
                board.close()
    return out


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "config", "examples", "tests", "docs"],
                             check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return fixture_processes.keep_historical_panes_with_their_child(into)  # SYRD-1323: its router helper's panes


def run(tree: Path, cases: tuple[str, ...], upgrade_from: Path | None = None) -> dict:
    args = [sys.executable, str(Path(__file__).resolve()), "--scenario", str(tree), ",".join(cases)]
    if upgrade_from is not None:
        args.append(str(upgrade_from))
    result = subprocess.run(args, check=True, capture_output=True, text=True)
    return json.loads(result.stdout.strip().splitlines()[-1])


def roles(sent: list[list[str]]) -> list[str]:
    return [role for role, _message in sent]


def answered(sent: list[list[str]], who: str = "ops", reader: str = "app") -> int:
    return sum(role == reader and f"{who} answered your wait" in message for role, message in sent)


def escalated(sent: list[list[str]]) -> bool:
    return roles(sent) == ["director"] and "Unresolved handoff escalated to director" in sent[0][1]


def before(got: dict) -> None:
    """Main: the answer is never told, and the Director is told of an unresolved hand-off while Q queues."""
    check(answered(got["queued"]["taken"]) == 0, f"main drops the answer of a queued ticket: {got['queued']['taken']}")
    check("director" in roles(got["queued"]["while_31"]),
          f"main escalates a queued, answered wait to the Director: {got['queued']['while_31']}")


def queued_case(got: dict) -> None:
    check(roles(got["asked"]) == ["ops"], f"the wait reaches ops: {got['asked']}")
    check("app is told when it takes the ticket up." in got["asked"][0][1],
          f"a queued ticket's reminder says when its owner is told: {got['asked']}")
    check(got["queued"] == "true", f"Q waits in app's queue: {got['queued']}")
    check(got["answer"] == [], f"the answer of a queued ticket tells nobody at once: {got['answer']}")
    check(got["while_31"] == [] and got["while_again"] == [],
          f"no escalation while Q is queued, 31 minutes after the answer: {got['while_31']}")
    taken = got["taken"]
    check(roles(taken) == ["app", "app"] and sum("now your active ticket" in m for _r, m in taken) == 1
          and answered(taken) == 1, f"taken up: the hand-over, then the answer once: {taken}")
    check(got["after_29"] == [], f"the escalation's 30 minutes start when Q is taken up: {got['after_29']}")
    check(escalated(got["after_31"]), f"then the escalation, once: {got['after_31']}")
    check(got["later"] == [], f"nothing after the escalation: {got['later']}")
    check(got["awaiting_after"] == "ops", f"the wait stands for ops: {got['awaiting_after']}")
    check(roles(got["r_asked"]) == ["ops"], f"an unanswered queued ticket reaches ops: {got['r_asked']}")
    check(any(r == "director" and "Unresolved handoff escalated" in m for r, m in got["r_escalation"]),
          f"an unanswered queued ticket escalates as before: {got['r_escalation']}")
    check("audit" in roles(got["s_asked"]) and "ops is told." in got["s_asked"][0][1],
          f"an active ticket's reminder says its owner is told: {got['s_asked']}")
    check(got["s_queued"] == "false" and roles(got["s_answer"]) == ["ops"] and answered(got["s_answer"], "audit", "ops") == 1,
          f"an active ticket's answer is told at once: {got['s_queued']} {got['s_answer']}")
    check("the wait ends when the ticket is taken up." in got["lib_asked"][0][1],
          f"a queued ticket's reminder to a Librarian: {got['lib_asked']}")
    check(got["lib_answer"] == [] and got["lib_awaiting_queued"] == "librarian",
          f"a Librarian's answer to a queued ticket holds the wait: {got['lib_answer']} {got['lib_awaiting_queued']}")
    ended = [m for r, m in got["lib_taken"] if r == "app" and "librarian answered your wait" in m]
    check(len(ended) == 1 and "the wait has ended" in ended[0] and got["lib_awaiting_after"] == "",
          f"taken up: the Librarian's answer is told once and ends the wait: {got['lib_taken']} {got['lib_awaiting_after']}")


def lost_the_slot(name: str, got: dict) -> None:
    """A notice dropped before it was typed is told at the next take-up, and the escalation falls after that."""
    taken = got["taken"]
    check(got["displaced_queued"] == "true" and taken["queued"] == "false",
          f"{name}: Q queues and then takes up the slot: {got['displaced_queued']} {taken['queued']}")
    check(answered(got.get("between", got.get("answer", []))) == 0 and got["while"] == [],
          f"{name}: nothing of the answer and no escalation while Q queues: {got['while']}")
    check(answered(taken["sent"]) == 1, f"{name}: the answer is told once at take-up: {taken['sent']}")
    check(escalated(got["after_31"]) and got["later"] == [],
          f"{name}: one escalation, 30 minutes on: {got['after_31']} {got['later']}")


def candidate(got: dict) -> None:
    for name in got:
        if "migrations" in got[name]:
            check(got[name]["migrations"] == "1", f"{name}: the migration applied once: {got[name]['migrations']}")
    if "queued" in got:
        queued_case(got["queued"])
    later_cases(got)
    for name in ("early", "untyped", "upgrade"):
        if name in got:
            lost_the_slot(name, got[name])
    if "displaced" in got:
        case = got["displaced"]
        check(answered(case["told"]) == 1 and case["displaced_queued"] == "true" and case["while"] == [],
              f"displaced: told while active, then nothing while queued: {case['told']} {case['while']}")
        check(answered(case["taken"]["sent"]) == 0,
              f"displaced: an answer already told is not told again: {case['taken']['sent']}")
        check(escalated(case["after_31"]) and case["later"] == [],
              f"displaced: the escalation dropped while queued is re-armed: {case['after_31']} {case['later']}")
    if "late" in got:
        case = got["late"]
        check(roles(case["unanswered"]).count("director") == 1,  # an overdue reminder to ops comes with it
              f"late: unanswered, the Director is told: {case['unanswered']}")
        check(answered(case["taken"]["sent"]) == 1, f"late: the late answer is told at take-up: {case['taken']['sent']}")
        check(case["after_31"] == [] and case["later"] == [],
              f"late: an escalation already sent is not sent again: {case['after_31']} {case['later']}")
    if "librarian_moved" in got:
        case = got["librarian_moved"]
        check(case["ended"] == "" and case["displaced_queued"] == "true" and answered(case["between"], "librarian") == 0,
              f"librarian_moved: the wait ended and nothing was typed: {case['ended']} {case['between']}")
        check(answered(case["taken"]["sent"], "librarian") == 1,
              f"librarian_moved: the dropped notice of an ended wait is told at the next take-up: {case['taken']['sent']}")
    if "director_asks" in got:
        case = got["director_asks"]
        check(case["displaced_queued"] == "true" and answered(case["answer"], "app", "director") == 1,
              f"director_asks: the Director is told at once, though the ticket queues: {case['answer']}")
        check(case["while"] == [], f"director_asks: no escalation while it queues, answered: {case['while']}")
        check(answered(case["taken"]["sent"], "app", "director") == 0 and escalated(case["after_31"]) and case["later"] == [],
              f"director_asks: told once, escalation re-armed at take-up: {case['taken']['sent']} {case['after_31']}")


def later_cases(got: dict) -> None:
    if "second" in got:
        case = got["second"]
        check(answered(case["first"]) == 1 and escalated(case["first_escalation"]),
              f"second: the first wait is told and escalated: {case['first']} {case['first_escalation']}")
        check(case["displaced_queued"] == "true" and case["while"] == [] and answered(case["taken"]["sent"]) == 1,
              f"second: a later wait's held answer is told though an earlier one was: {case['taken']['sent']}")
        check(escalated(case["after_31"]) and case["later"] == [],
              f"second: a later wait is escalated though an earlier one was: {case['after_31']} {case['later']}")
    if "reassigned" in got:
        case = got["reassigned"]
        check(case["assignee"] == "ops" and not any("answered your wait" in m for _r, m in case["sent"]),
              f"reassigned: the former owner's ended wait is told to nobody: {case['assignee']} {case['sent']}")
    if "new_visit" in got:
        case = got["new_visit"]
        check(case["displaced_queued"] == "true" and case["taken"]["queued"] == "false",
              f"new_visit: it comes back queued and takes up the slot: {case['displaced_queued']} {case['taken']}")
        check(answered(case["left"], "librarian") == 0 and answered(case["taken"]["sent"], "librarian") == 0,
              f"new_visit: an answer of an earlier visit to the stage is not told: {case['taken']['sent']}")
    if "race" in got:
        case = got["race"]
        for name in ("answer", "ask", "more", "librarian", "comment_first", "row_held"):
            check(all(result == "ok" for result in case[name]["results"]),
                  f"race {name}: neither write is refused: {case[name]['results']}")
        for name in ("answer", "more", "comment_first", "row_held"):
            check(answered(case[name]["sent"]) == 1, f"race {name}: the answer is told once: {case[name]['sent']}")
        check(answered(case["librarian"]["sent"], "librarian") == 1,
              f"race librarian: the Librarian's answer is told once: {case['librarian']['sent']}")
        check(case["comment_first"]["waited"], "race comment_first: the take-up waits for the comment it follows")
        check(not case["row_held"]["waited"], "race row_held: the take-up does not wait for the notification row")
        asked = case["asked_queued_owner"]
        check(asked["queued"] == "true" and any(
            role == "app" and "director is told." in message for role, message in asked["words"])
            and not any("takes the ticket up" in message for _role, message in asked["words"]),
              f"race: the Director who asked a queued owner is not promised the take-up: {asked}")


def mirrors() -> None:
    """schema.sql's last copy of each function is this migration's, so fresh and upgraded boards agree."""
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()
    migration = (ROOT / "scripts/ticket_board/migrations" / MIGRATION).read_text()
    for name in ("answer_awaiting_role", "enqueue_awaiting_role_handoff", "settle_serial_focus",
                 "announce_held_wait_answer", "add_comment"):
        at = schema.rindex(f"CREATE OR REPLACE FUNCTION ticket_board.{name}(")
        body = schema[at:schema.index("\n$$;", schema.index("AS $$", at))]
        check(body in migration, f"schema.sql's last {name} is {MIGRATION}'s")


def main() -> int:
    if len(sys.argv) in (4, 5) and sys.argv[1] == "--scenario":
        print(json.dumps(scenario(Path(sys.argv[2]), sys.argv[3].split(","),
                                  Path(sys.argv[4]) if len(sys.argv) == 5 else None), default=str))
        return 0
    with tempfile.TemporaryDirectory(prefix="syrd1309-before.", dir="/tmp") as tmp:
        main_tree = tree_at(BEFORE, Path(tmp) / "before")
        if os.environ.get("SYRD1309_SKIP_BEFORE") != "1":
            before(run(main_tree, ("queued",)))
        mirrors()
        candidate(run(ROOT, FRESH))
        candidate(run(ROOT, UPGRADED, main_tree))
    print(f"queued_wait_answer_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
