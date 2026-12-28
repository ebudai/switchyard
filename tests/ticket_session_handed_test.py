#!/usr/bin/env python3
"""SYRD-1161: a session row is a round once its ticket was given to the pane, and what a commit was made with is on record.

A real board, the listener's own functions over it, and transcripts written here and counted by hand.
`ticket_use_counted_live_test` has the whole way on real panes.

* `given`: rows a switch or a clear writes ahead: no round, no use, no missing count, and no end of another's round.
* `told_of`: which notices give a ticket, and which do not.
* `moved`: another provider's pane that finds a notice queued already, so that no hand-off is sent to it.
* `carried`: a round under way when the board began to record this, at its next notice.
* `committed`: the commit record names what ran: in the pane, on the fallback, or as the ticket was handed over.
* `older`: rows from before this was recorded, dated from the transcripts, or left unknown.
* `upgraded`: the migration, against a new board.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import router_role_board_test as rrt  # noqa: E402  (isolates the tmux bus)
import psycopg  # noqa: E402
import schema_function_drift  # noqa: E402
import ticket_usage_counted_test as counted  # noqa: E402
from scripts.ticket_board import complexity_evidence as evidence, complexity_usage as usage, provider_fallback  # noqa: E402
from scripts.ticket_board import schema_compatibility  # noqa: E402
from scripts.ticket_board.notification_eligibility import NotificationEligibility  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_size_measure_test import MODEL, Desk, said, told  # noqa: E402
from ticket_size_test import finish, new_ticket  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1116_syrd1161_session_handed.sql"
ANSWER, SONNET = counted.ANSWER, "claude-sonnet-5-6"
CHECKS = 0


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


now = counted.now


def after(at: datetime, **more: float) -> datetime:
    return at + timedelta(**more)


class Bench(Desk):
    """The desk, with main's own session directory and its pane's history."""

    def __init__(self, cluster: Any, name: str, folder: Path) -> None:
        super().__init__(cluster, name, folder / f"{name}-home")
        self.store = folder / f"{name}-store"
        counted.registered(self, "main", self.store)

    def listening(self, sql: str, *values: Any) -> Any:
        with psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            return conn.execute(sql, values).fetchone()

    def noted(self, ticket: str, *, runtime: str = "claude", model: str = MODEL, effort: str = "high", role: str = "main") -> int:
        """The row a clear, a relaunch or a switch writes before the ticket is sent."""
        with psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            return provider_fallback.note_session(conn, ticket_id=ticket, role=role, runtime=runtime, model=model, effort=effort)["id"]

    def sent(self, ticket: str, kind: str = "transition", payload: str = "", *, model: str = MODEL, role: str = "main") -> None:
        with psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            usage.on_delivered(self.listener, conn, ticket_id=ticket, target_role=role, kind=kind, payload=payload,
                               running_lookup=lambda *_a, **_k: (model, "high"))

    def focus(self, ticket: str) -> None:
        """The ticket is the one main is on, and nothing waits to be sent."""
        self.board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}';")
        self.board.sql("SELECT set_config('session_replication_role', 'replica', false); DELETE FROM ticket_board.serial_focus WHERE implementer = 'main'; "
                       f"INSERT INTO ticket_board.serial_focus (implementer, ticket_id) VALUES ('main', '{ticket}');")

    def hand_off_queued(self, ticket: str) -> None:
        self.board.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, dedupe_key) VALUES "
                       f"('{ticket}', 'transition', 'main', 'its hand-off', '{{}}', 'hand-off-{ticket}');")

    def fall_back(self, runtime: str, model: str, primary: str) -> None:
        """The switch of main to a fallback is on record."""
        self.board.sql("DELETE FROM ticket_board.role_provider_fallbacks; "
                       "INSERT INTO ticket_board.role_provider_fallbacks (role, fallback_index, primary_runtime, primary_model, primary_allowance, "
                       "from_runtime, from_model, fallback_runtime, fallback_model, fallback_effort, fallback_allowance, reason) VALUES "
                       f"('main', 1, '{primary}', '', '', '{primary}', '', '{runtime}', '{model}', 'high', '', 'provider_quota_hold');")

    def rows(self, ticket: str) -> list[dict]:
        return json.loads(self.board.sql(
            "SELECT coalesce(json_agg(json_build_object('model', model, 'effort', effort, 'session', session_id, 'commit', commit_hash, "
            "'mode', provider_mode, 'given', ticket_board.role_session_given(handed_at), 'at', "
            f"extract(epoch FROM nullif(handed_at, 'infinity'))) ORDER BY id), '[]') FROM ticket_board.ticket_role_sessions WHERE ticket_id = '{ticket}';"))

    def tokens(self, ticket: str) -> dict[int, int | None]:
        return {row["round"]: row["total"] for row in counted.rows(self.board, ticket)}

    def known(self, ticket: str) -> bool:
        return self.board.sql(f"SELECT ticket_board.ticket_implementer_tokens_known('{ticket}');").strip() == "t"

    def tickets(self, *titles: str) -> list[str]:
        return [new_ticket(self.board, title, assignee="main") for title in titles]

    def seen(self, **pane: Any) -> None:
        """The listener publishes what it sees in main's pane."""
        self.listening("SELECT ticket_board.note_listener_health(1, NULL, clock_timestamp(), 'b', %s::jsonb)",
                       json.dumps({"main": {"pane_up": True, "process_live": True, **pane}}))

    def commits(self, ticket: str, sha: str, actor: str = "") -> dict:
        self.board.sql(f"SELECT set_config('ticket_board.caller_role', 'main', false), set_config('ticket_board.workflow_actor', '{actor}', false); "
                       f"UPDATE ticket_board.tickets SET commit_hash = '{sha}' WHERE id = '{ticket}';")
        found = [row for row in self.rows(ticket) if row["commit"] == sha]
        check(len(found) == 1, f"one row has the commit: {self.rows(ticket)}")
        return found[0]

    def restarted_listener(self) -> None:
        self.listener.__dict__.pop("_complexity_usage_state", None)
        usage._NAMED.clear()
        for _ in range(12):
            self.look()


def given(desk: Bench) -> None:
    working, waiting = desk.tickets("Under way", "Waits its turn")
    desk.noted(working)
    desk.noted(waiting)
    check([r["given"] for r in desk.rows(working) + desk.rows(waiting)] == [False, False], "neither was given yet")
    desk.look()
    check(desk.tokens(working) == desk.tokens(waiting) == {}, "and neither used anything")
    desk.pane("main", "one")
    counted.history(desk.store, "main", ("one", now()))
    desk.sent(working)
    row, = desk.rows(working)
    check(row["given"] and abs(row["at"] - time.time()) < 30, f"the first is now, in the row it had: {desk.rows(working)}")
    desk.sent(working)
    check([r["at"] for r in desk.rows(working)] == [row["at"]], "told of it again, it was given when it was given")
    worked = lambda ticket: desk.board.sql(f"SELECT ticket_board.ticket_had_implementation('{ticket}');")  # noqa: E731
    check((worked(working), worked(waiting)) == ("t", "f"), "nobody has implemented the one that waits")
    # Another switch, while the first is under way: its row comes after the first's, and is no round.
    desk.noted(waiting, model=SONNET)
    stages = lambda: desk.board.sql("SELECT string_agg(ticket_id, ' ' ORDER BY ticket_id) FROM ticket_board.ticket_stage_periods "  # noqa: E731
                                    f"WHERE handed_at IS NOT NULL AND ticket_id IN ('{working}', '{waiting}');")
    ends = lambda: desk.board.sql("SELECT coalesce(extract(epoch FROM ticket_board.role_round_end(id)), 0) FROM "  # noqa: E731
                                  f"ticket_board.ticket_role_sessions WHERE ticket_id = '{working}';")
    check(stages() == working and float(ends()) == 0, f"only the first's stay has begun, and it goes on: {stages()} {ends()}")
    desk.transcript("one", said(after(now(), seconds=5), "w1"), said(after(now(), seconds=9), "w2"))
    desk.look()
    check(desk.tokens(working) == {1: 2 * ANSWER} and desk.tokens(waiting) == {}, f"{desk.tokens(working)} {desk.tokens(waiting)}")
    check(desk.known(working) and not desk.known(waiting), "nothing of the first is missing, and nothing is claimed for the second")

    # The second's turn, in the same conversation: the first ends there.
    time.sleep(0.01)
    start = after(now(), minutes=10)
    desk.sent(waiting, model=SONNET)
    desk.board.sql(f"UPDATE ticket_board.ticket_role_sessions SET handed_at = '{start.isoformat()}' WHERE ticket_id = '{waiting}' "
                   "AND handed_at < 'infinity';")
    desk.transcript("one", said(after(now(), seconds=5), "w1"), said(after(now(), seconds=9), "w2"), said(after(start, seconds=5), "x1"))
    desk.board.sql(f"UPDATE ticket_board.ticket_role_sessions SET session_id = 'one' WHERE ticket_id = '{waiting}' AND handed_at < 'infinity';")
    desk.look()
    check(desk.tokens(working) == {1: 2 * ANSWER} and [t for t in desk.tokens(waiting).values()] == [ANSWER],
          f"each its own: {desk.tokens(working)} {desk.tokens(waiting)}")
    finish(desk.board, waiting)
    check(desk.known(waiting), f"the row that was never its turn is no missing count: {desk.rows(waiting)}")
    calls = desk.board.sql(f"SELECT ticket_board.ticket_implementer_calls('{waiting}');")
    check(calls == "1", f"nor missing from its calls: {calls!r}")
    facts = json.loads(desk.board.sql(f"SELECT ticket_board.model_results_tickets(ARRAY['{waiting}'])::text;"))
    check([(r["model"], r["at"]) for r in facts[0]["rounds"]] == [(SONNET, start.timestamp())], f"nor a round of the results: {facts}")
    check(abs(float(ends()) - start.timestamp()) < 0.01, f"the first round ends where the second begins: {ends()}")


def told_of(desk: Bench) -> None:
    ticket, = desk.tickets("Told in many ways")
    desk.listener.eligibility = SimpleNamespace(
        _announced_queue_identity=lambda payload: NotificationEligibility._announced_queue_identity(None, payload))
    desk.sent(ticket, payload=json.dumps({"queued_for": "main", "reserved_by": "PGU-1"}))
    check(desk.rows(ticket) == [], "reserved for later is not given")
    # A blocker dropped the hand-off, and its end sends an update instead.
    desk.focus(ticket)
    other, = desk.tickets("Not the one it is on")
    desk.board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{other}';")
    desk.sent(other, "ticket_update")
    check(desk.rows(other) == [], "an update on a ticket that waits is none")
    desk.hand_off_queued(ticket)
    desk.sent(ticket, "ticket_update")
    check(desk.rows(ticket) == [], f"nor is one that overtakes the hand-off: {desk.rows(ticket)}")
    desk.board.sql(f"INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) VALUES ('{ticket}', '{other}', 0);")
    desk.focus(ticket)
    desk.sent(ticket, "ticket_update")
    check(desk.rows(ticket) == [], f"nor one on a ticket that is blocked: {desk.rows(ticket)}")
    desk.board.sql(f"DELETE FROM ticket_board.ticket_blockers WHERE ticket_id = '{ticket}';")
    desk.focus(ticket)
    desk.sent(ticket, "ticket_update")
    check([r["given"] for r in desk.rows(ticket)] == [True], f"the update is what starts the work: {desk.rows(ticket)}")
    desk.sent(ticket, "ticket_update", model=SONNET)
    check(len(desk.rows(ticket)) == 1, "and the next one starts nothing")
    # It comes back to the role, on another CLI by now, and an update overtakes the hand-off that will clear the pane first.
    desk.board.sql(f"UPDATE ticket_board.ticket_notification_state SET current_assignment_at = clock_timestamp() WHERE ticket_id = '{ticket}';")
    desk.hand_off_queued(ticket)
    desk.listener.role_runtimes["main"] = "codex"
    desk.sent(ticket, "ticket_update")
    check(len(desk.rows(ticket)) == 1, f"that round has not begun: {desk.rows(ticket)}")
    desk.focus(ticket)
    desk.sent(ticket, "ticket_update")
    check([r["given"] for r in desk.rows(ticket)] == [True, True], f"with no hand-off to come, it has: {desk.rows(ticket)}")
    desk.listener.role_runtimes["main"] = "claude"

    # What a transcript says of it.
    at = now()
    path = desk.transcript(
        "notices", told(at, "T-1 -- A entered Implementation: it was waiting in your queue and is now your active ticket"),
        told(at, "T-2 -- B (in in_progress, that you own) was changed by director: body -- re-read it before continuing."),
        told(at, "please read /tmp/x.txt (NUDGE T-3 -- C, cut sho)"),
        [{"type": "user", "timestamp": at.isoformat(), "message": {"content": [{"type": "tool_result", "content": [
            {"type": "text", "text": "NUDGE T-3 -- C, cut short: it is yours in in_progress and your pane has been idle on it."}]}]}}],
        told(at, "please read /tmp/y.txt (T-4 -- D, cut sho)"), told(at, "T-5 is still yours and this turn ended without resolving it."),
        told(at, "T-6 -- E continues here on fallback 1 (claude / x) after a hold."), told(at, "<task-notification>\nT-7 -- F entered Implementation"),
        [{**told(at, "T-8 -- G entered Implementation")[0], "isCompactSummary": True}], told(at, "Look at T-9 -- it entered Implementation"),
        told(at, "T-10 -- H is queued for main: serial focus is held by T-1"))
    found = [(ticket, gives) for _at, ticket, gives in evidence.tickets_named(path, usage._parse_iso_ts)]
    check(found == [("T-1", True), ("T-2", False), ("T-3", True), ("T-4", False), ("T-5", True), ("T-6", True), ("T-10", False)], found)


def moved(desk: Bench) -> None:
    """The switch sends "continues here on fallback" only when nothing is queued for the ticket."""
    codex = "gpt-5.5-codex"

    def under_way(title: str) -> str:
        ticket, = desk.tickets(title)
        desk.listener.role_runtimes["main"] = "claude"
        desk.board.sql("DELETE FROM ticket_board.role_provider_fallbacks;")
        desk.pane("main", ticket)
        desk.sent(ticket)
        desk.focus(ticket)
        an_hour_ago = after(now(), hours=-1)
        desk.board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = '{0}', current_assignment_at = '{0}' "
                       "WHERE ticket_id = '{1}'; UPDATE ticket_board.ticket_role_sessions SET recorded_at = '{0}', handed_at = '{0}' "
                       "WHERE ticket_id = '{1}';".format(an_hour_ago.isoformat(), ticket))
        counted.history(desk.store, "main", (ticket, an_hour_ago))
        desk.transcript(ticket, said(after(an_hour_ago, minutes=5), f"{ticket}-1"))
        desk.look()
        check(desk.tokens(ticket) == {1: ANSWER} and desk.known(ticket), f"its primary's answer: {desk.rows(ticket)} {desk.tokens(ticket)}")
        return ticket

    def on_codex() -> None:
        desk.listener.role_runtimes["main"] = "codex"

    ticket = under_way("Changed while its provider was held")
    on_codex()
    desk.fall_back("codex", codex, "claude")
    desk.noted(ticket, runtime="codex", model=codex)
    check([r["given"] for r in desk.rows(ticket)] == [True, False], f"written ahead: {desk.rows(ticket)}")
    desk.hand_off_queued(ticket)  # the listener sends it again to a new pane; the update overtakes that, and keeps the pane busy
    desk.sent(ticket, "ticket_update", model=codex)
    check([(r["mode"], r["given"]) for r in desk.rows(ticket)] == [("primary", True), ("fallback", True)], f"the update gave it: {desk.rows(ticket)}")
    desk.look()
    check(desk.tokens(ticket) == {1: ANSWER} and not desk.known(ticket), f"what the fallback used is not known: {desk.tokens(ticket)}")
    at = desk.rows(ticket)[1]["at"]
    desk.sent(ticket, "ticket_update", model=codex)
    desk.sent(ticket, model=codex)
    check([r["at"] for r in desk.rows(ticket)][1:] == [at], f"and the next notices change nothing: {desk.rows(ticket)}")
    desk.commits(ticket, "a" * 40)
    check(not desk.known(ticket), f"nor does its commit: {desk.rows(ticket)}")

    # The notice can reach the new pane before the switch to it is on record.
    ticket = under_way("Sent before the switch was recorded")
    on_codex()
    desk.hand_off_queued(ticket)
    desk.sent(ticket, "ticket_update", model=codex)
    desk.fall_back("codex", codex, "claude")
    desk.noted(ticket, runtime="codex", model=codex)
    check([(r["mode"], r["given"]) for r in desk.rows(ticket)] == [("primary", True), ("fallback", True)], f"one row for it: {desk.rows(ticket)}")
    check(not desk.known(ticket), "and its use is not known")

    # SYRD-1236: noted with no model before the switch is recorded, then noted again after it
    # (whether the second call passes no model or the fallback model): one fallback row with the model.
    for late_model in ("", codex):
        ticket = under_way(f"Noted with no model before switch ({late_model or 'empty'})")
        on_codex()
        desk.noted(ticket, runtime="codex", model="")
        desk.fall_back("codex", codex, "claude")
        desk.noted(ticket, runtime="codex", model=late_model)
        check([(r["mode"], r["model"], r["given"]) for r in desk.rows(ticket)]
              == [("primary", MODEL, True), ("fallback", codex, False)],
              f"one fallback row with its model filled in ({late_model!r}): {desk.rows(ticket)}")

    # On the same CLI only the row written ahead tells the two panes apart, whatever the first one says.
    ticket = under_way("The same CLI on another model")
    desk.fall_back("claude", SONNET, "claude")
    desk.noted(ticket, model=SONNET)
    desk.sent(ticket, "ticket_update", model=SONNET)
    check([(r["model"], r["given"]) for r in desk.rows(ticket)] == [(MODEL, True), (SONNET, True)], f"the newest row decides: {desk.rows(ticket)}")

    # Nothing told of it at all, and it was committed there: the first round's use is not all of it.
    ticket = under_way("Never seen given")
    on_codex()
    desk.fall_back("codex", codex, "claude")
    desk.noted(ticket, runtime="codex", model=codex)
    desk.board.sql("UPDATE ticket_board.role_runtime_assignments SET runtime = 'codex' WHERE role = 'main';")
    desk.commits(ticket, "b" * 40)
    check([r["given"] for r in desk.rows(ticket)] == [True, False, True] and not desk.known(ticket), f"not known: {desk.rows(ticket)}")
    # A commit on the primary, once it is back, is of the round the primary had.
    ticket = under_way("Back before it was given")
    desk.fall_back("codex", codex, "claude")
    desk.noted(ticket, runtime="codex", model=codex)
    desk.board.sql("DELETE FROM ticket_board.role_provider_fallbacks; "
                   "UPDATE ticket_board.role_runtime_assignments SET runtime = 'claude' WHERE role = 'main';")
    desk.commits(ticket, "c" * 40)
    check(len(desk.rows(ticket)) == 3 and desk.known(ticket), f"of the first round: {desk.rows(ticket)}")

    # One written ahead before the round began says nothing of its commit.
    ticket, = desk.tickets("Written ahead, and given on another model")
    desk.noted(ticket, model=SONNET)
    desk.pane("main", ticket)
    desk.sent(ticket)
    desk.transcript(ticket, said(after(now(), seconds=2), f"{ticket}-1"))
    desk.look()
    desk.seen(model=SONNET, effort="medium")
    desk.commits(ticket, "d" * 40)
    check([r["given"] for r in desk.rows(ticket)] == [False, True, True] and desk.known(ticket), f"all of it is known: {desk.rows(ticket)}")

    # A reviewer has no serial focus, and a persistent role's pane is not cleared for a ticket.
    ticket, other = desk.tickets("For review", "For review too")
    for one in (ticket, other):
        check("ok" in desk.board.act(one, "force_move", "director", state="audit", assignee="audit"), "submitted")
        desk.board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{one}';")
    audits = lambda one: [r["given"] for r in desk.rows(one)]  # noqa: E731
    desk.sent(ticket, "ticket_update", role="audit")
    check(audits(ticket) == [], f"a persistent role is told of a change, and nothing waited: {desk.rows(ticket)}")
    desk.noted(ticket, role="audit")
    desk.sent(ticket, "ticket_update", role="audit")
    check(audits(ticket)[-1:] == [True], f"the row written ahead was for this: {desk.rows(ticket)}")
    desk.listener.ephemeral_roles.add("audit")
    desk.noted(other, role="audit")
    desk.sent(other, "ticket_update", role="audit")
    check(audits(other) == [True], f"and an ephemeral reviewer's: {desk.rows(other)}")


def carried(desk: Bench) -> None:
    """A round from before, still under way: it was a round since its row was written, and stays that."""
    began = after(now(), minutes=-60)
    answers = [after(began, minutes=n) for n in range(1, 6)]

    def under_way(title: str, session: str, runtime: str, model: str) -> str:
        ticket, = desk.tickets(title)
        desk.listener.role_runtimes["main"] = runtime
        desk.board.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = '{0}', current_assignment_at = '{0}' "
                       "WHERE ticket_id = '{1}';".format(after(began, minutes=-2).isoformat(), ticket))
        desk.past(ticket, "main", session, began, runtime=runtime)
        desk.board.sql(f"UPDATE ticket_board.ticket_role_sessions SET model = '{model}', effort = 'high' WHERE ticket_id = '{ticket}';")
        counted.history(desk.store, "main", (session, after(began, seconds=-5)))
        desk.pane("main", session)
        return ticket

    def told_again(ticket: str, model: str, what: str) -> None:
        desk.sent(ticket, model=model)
        row, = desk.rows(ticket)
        check(row["at"] is None and row["given"], f"{what}: it keeps when it was written: {row}")

    ticket = under_way("Its hand-over cannot be read", "claude-talk", "claude", MODEL)
    desk.transcript("claude-talk", *[said(at, f"k{n}") for n, at in enumerate(answers)])
    desk.restarted_listener()
    check(desk.tokens(ticket) == {1: 5 * ANSWER}, f"counted since its row was written: {desk.tokens(ticket)}")
    told_again(ticket, MODEL, "claude")
    again = now()
    desk.transcript("claude-talk", *[said(at, f"k{n}") for n, at in enumerate(answers)],
                    told(again, f"{ticket} -- Its hand-over is active again in Implementation"), said(after(again, seconds=5), "k9"))
    desk.look()
    check(desk.tokens(ticket) == {1: 6 * ANSWER} and desk.known(ticket), f"nothing is lost: {desk.tokens(ticket)}")
    desk.restarted_listener()  # and it looks for a hand-over again, and can read the later one
    check(desk.rows(ticket)[0]["at"] is None and desk.tokens(ticket) == {1: 6 * ANSWER}, f"{desk.rows(ticket)} {desk.tokens(ticket)}")
    finish(desk.board, ticket)

    # Its conversation answered, and a later one was told of the ticket.
    ticket = under_way("Told again in another conversation", "first-talk", "claude", MODEL)
    desk.transcript("first-talk", said(answers[0], "f1"))
    counted.history(desk.store, "main", ("later-talk", answers[2]))
    desk.transcript("later-talk", told(answers[2], f"{ticket} -- Told again is active again in Implementation"), said(answers[3], "f2"))
    desk.restarted_listener()
    row, = desk.rows(ticket)
    check(row["at"] is None and row["session"] == "first-talk" and not desk.known(ticket), f"in two conversations, so not known: {row}")
    finish(desk.board, ticket)

    # The same, where the board never had a name for its conversation.
    ticket = under_way("Its conversation has no name", "", "claude", MODEL)
    counted.history(desk.store, "main", ("nameless", began))
    desk.transcript("nameless", said(answers[0], "n1"), told(answers[2], f"{ticket} -- Its conversation is active again in Implementation"),
                    said(answers[3], "n2"))
    desk.pane("main", "nameless")
    desk.restarted_listener()
    check(desk.rows(ticket)[0]["at"] is None, f"at work before the notice that can be read: {desk.rows(ticket)}")
    finish(desk.board, ticket)

    model, session = "gpt-5.5-codex", "11111111-2222-4333-8444-555555555555"
    ticket = under_way("On a CLI whose notices are not read", session, "codex", model)

    def codex(*times: datetime) -> None:
        path = desk.home / f".codex/sessions/2026/12/25/rollout-2026-12-25T00-00-00-{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [{"timestamp": times[0].isoformat(), "type": "session_meta", "payload": {"id": session, "timestamp": times[0].isoformat()}},
                   {"timestamp": times[0].isoformat(), "type": "turn_context", "payload": {"model": model, "effort": "high"}}]
        for n, at in enumerate(times, 1):
            used = {"input_tokens": 100 * n, "cached_input_tokens": 0, "output_tokens": 17 * n, "reasoning_output_tokens": 0, "total_tokens": ANSWER * n}
            records.append({"timestamp": at.isoformat(), "type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": used, "last_token_usage": used}}})
        path.write_text("".join(json.dumps(r) + "\n" for r in records))

    codex(*answers)
    desk.look()
    check(desk.tokens(ticket) == {1: 5 * ANSWER}, desk.tokens(ticket))
    told_again(ticket, model, "codex")
    codex(*answers, after(now(), seconds=5))
    desk.look()
    check(desk.tokens(ticket) == {1: 6 * ANSWER} and desk.known(ticket), f"nothing is lost here either: {desk.tokens(ticket)}")


def committed(desk: Bench) -> None:
    first, second, third, fourth, fifth, sixth = desk.tickets("Same", "Another model", "On the fallback", "Seen before", "Never given", "By another")
    desk.board.sql("UPDATE ticket_board.role_runtime_assignments SET runtime = 'claude' WHERE role = 'main';")
    desk.sent(first)
    desk.seen(model=MODEL, effort="high")
    row = desk.commits(first, "1" * 40)
    check((row["model"], row["effort"], len(desk.rows(first))) == (MODEL, "high", 1), f"on its round: {desk.rows(first)}")

    desk.sent(second)
    desk.seen(model=SONNET, effort="medium")
    row = desk.commits(second, "2" * 40)
    check((row["model"], row["effort"]) == (SONNET, "medium") and desk.rows(second)[0]["model"] == MODEL
          and desk.rows(second)[0]["commit"] is None, f"what runs now, and the round stays as it was: {desk.rows(second)}")

    # Seen before the ticket was handed over: that was another ticket's model.
    desk.seen(model=SONNET, effort="medium")
    desk.sent(fourth)
    row = desk.commits(fourth, "4" * 40)
    check((row["model"], row["effort"], len(desk.rows(fourth))) == (MODEL, "high", 1), f"as it was handed over: {desk.rows(fourth)}")

    # What was last seen in a pane whose process is gone is not what made it.
    gone, = desk.tickets("Its process is gone")
    desk.sent(gone)
    desk.seen(model=SONNET, effort="medium", process_live=False)
    row = desk.commits(gone, "8" * 40)
    check((row["model"], row["effort"], len(desk.rows(gone))) == (MODEL, "high", 1), f"as it was handed over: {desk.rows(gone)}")

    # The row a switch wrote ahead is not what a commit was made in: its hand-over was not recorded, so its use is not known.
    desk.noted(fifth)
    row = desk.commits(fifth, "5" * 40)
    check(len(desk.rows(fifth)) == 2 and not desk.rows(fifth)[0]["given"] and row["model"] == MODEL, desk.rows(fifth))
    desk.board.sql(f"INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime) VALUES ('{fifth}', 'app', 'claude'); "
                   "INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, stage, runtime, total_tokens, usage_source) "
                   f"VALUES ('{fifth}', 'app', 1, 'in_progress', 'claude', 5, 'claude_jsonl');")
    check(not desk.known(fifth), "a commit without a counted round leaves the ticket unknown, whatever is counted for another role")

    # Recorded by somebody else later on, when main's pane is on something else.
    desk.sent(sixth)
    desk.seen(model=SONNET, effort="medium")
    row = desk.commits(sixth, "6" * 40, actor="somebody")
    check(row["model"] == MODEL and len(desk.rows(sixth)) == 1, f"as it was handed over: {desk.rows(sixth)}")

    # On the fallback, whose own entry names another model than the ticket was started on.
    desk.sent(third, model=SONNET)  # its pane has it before the switch is recorded
    check([r["mode"] for r in desk.rows(third)] == ["primary"], desk.rows(third))
    desk.fall_back("claude", MODEL, "claude-sdk")
    desk.noted(third, model=SONNET)
    check([(r["mode"], r["given"]) for r in desk.rows(third)] == [("fallback", True)], f"one hand-over, one row: {desk.rows(third)}")
    row = desk.commits(third, "3" * 40)
    check((row["model"], row["effort"], len(desk.rows(third))) == (SONNET, "high", 1), f"not the entry's model: {desk.rows(third)}")
    lone, = desk.tickets("Nothing recorded but the commit")
    row = desk.commits(lone, "7" * 40)
    check((row["model"], row["effort"], row["mode"]) == (MODEL, "high", "fallback"), f"the entry, where nothing else says: {row}")
    desk.board.sql("DELETE FROM ticket_board.role_provider_fallbacks;")


def older(desk: Bench) -> None:
    """As syrd's board had them: NULL, which says nothing."""
    began = after(now(), hours=-30)
    at = lambda minutes: after(began, minutes=minutes)  # noqa: E731
    entered = lambda ticket: f"{ticket} -- Some work entered Implementation"  # noqa: E731
    early, late, waiting, twice, moved, resumed, committing, quiet, model, foreign = desk.tickets(
        "Under way", "Next in the same conversation", "Only waited", "Written twice", "Conversation replaced", "Resumed", "Only a commit",
        "No notice that can be read", "Commit under another model", "Committed, and told in no conversation")

    def past(ticket: str, session: str, when: datetime, **more: Any) -> None:
        desk.past(ticket, "main", session, when, **more)

    # Three rows of one switch, not in the order they were given; the third ticket's row had taken the use of the first two.
    past(late, "", at(0))
    past(early, "", after(at(0), seconds=0.002))
    past(waiting, "shared", after(at(0), seconds=0.004))
    desk.board.sql("INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, stage, runtime, session_id, total_tokens, usage_source) "
                   f"VALUES ('{waiting}', 'main', 1, 'in_progress', 'claude', 'shared', {3 * ANSWER}, 'claude_jsonl');")
    desk.board.sql("INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, stage, runtime, session_id, total_tokens, model_calls, models, "
                   f"usage_source) VALUES ('{early}', 'main', 1, 'in_progress', 'claude', 'shared', 0, 0, '[]', 'claude_jsonl');")
    counted.history(desk.store, "main", ("shared", at(-0.5)))
    desk.transcript("shared", told(at(0.01), entered(early)), said(at(1), "e1"),
                    told(at(10), f"{late} -- Work (in in_progress, that you own) was changed by director: body"), said(at(15), "e2"), told(at(20), entered(late)), said(at(21), "l1"), said(at(22), "l2"))
    # A delivery and the switch that is recorded after it: one hand-over.
    past(twice, "", at(60))
    past(twice, "", after(at(60), seconds=0.01), runtime="claude-sdk")
    counted.history(desk.store, "main", ("second", at(59)))
    desk.transcript("second", told(after(at(60), seconds=-0.3), entered(twice)), said(at(61), "t1"))
    # Named for a conversation that never got a transcript; the notice went to one taken up later, which had other work before.
    past(moved, "replaced", at(90))
    counted.history(desk.store, "main", ("replaced", at(89)), ("second", at(91)))
    with (desk.home / ".claude/projects/-work/second.jsonl").open("a") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in told(at(92), entered(moved)) + said(at(93), "m1") + said(at(94), "m2") + said(at(95), "m3")))
    # Resumed by the launcher for its ticket, and first told of a change to it.
    past(resumed, "", at(120))
    (desk.store / "roles/main/main_0.0.resume.log").open("a").write(json.dumps(
        {"event": "resumed", "session_id": "resumed", "time": at(119).timestamp()}) + "\n")
    desk.transcript("resumed", said(at(100), "r0"), told(at(121), f"{resumed} -- Work (in in_progress, that you own) was changed by director: blockers"),
                    said(at(122), "r1"), told(at(130), f"{resumed} -- Work is active again in Implementation"), said(at(131), "r2"))
    # agy had it as a queued ticket, and Claude did the work: only the commit is recorded, under the fallback's model.
    past(committing, "", at(150), runtime="agy")
    counted.commit_only(desk, committing, "main", at(170))
    counted.history(desk.store, "main", ("committing", at(155)))
    desk.transcript("committing", told(at(156), entered(committing)), said(at(157), "c1", model=SONNET), said(at(165), "c2", model=SONNET),
                    said(at(171), "c3", model="later-model"))
    # Its conversation holds no notice: nothing says it was not given.
    past(quiet, "", at(200))
    counted.history(desk.store, "main", ("quiet", at(199)))
    desk.transcript("quiet", said(at(201), "q1"))
    # A round, and its commit's row with the model the pane was registered with.
    past(model, "", at(240))
    counted.commit_only(desk, model, "main", at(250))
    counted.history(desk.store, "main", ("model", at(239)))
    desk.transcript("model", told(at(240.01), entered(model)), said(at(241), "d1", model=SONNET))
    # The pane then went on with a ticket that has no row at all, and with one that no notice names.
    past(foreign, "", at(270))
    commit = "UPDATE ticket_board.ticket_role_sessions SET commit_hash = 'abc1234', updated_at = recorded_at + interval '1 hour' WHERE ticket_id = "
    desk.board.sql(f"{commit}'{foreign}';")
    counted.history(desk.store, "main", ("stranger", at(260)))
    desk.transcript("stranger", told(at(261), entered("PGU-99")), said(at(262), "s1"), said(at(271), "s2"))
    every = (early, late, waiting, twice, moved, resumed, committing, quiet, model, foreign)
    for ticket in every:
        finish(desk.board, ticket)
    desk.restarted_listener()

    check([desk.tokens(t) for t in (early, late)] == [{1: 2 * ANSWER}, {1: 2 * ANSWER}], [desk.tokens(t) for t in every])
    check([r["given"] for r in desk.rows(waiting)] == [False] and desk.known(early) and desk.known(late), f"never given: {desk.rows(waiting)}")
    check(not desk.known(waiting), "and nothing is known of its use")
    check([r["given"] for r in desk.rows(twice)] == [False, True] and desk.tokens(twice) == {2: ANSWER}, (desk.rows(twice), desk.tokens(twice)))
    check(desk.tokens(waiting) == {}, f"what was counted for it was the others' use: {desk.tokens(waiting)}")
    check(desk.known(twice), "the row written twice is not missing")
    check(desk.rows(moved)[0]["session"] == "second" and desk.tokens(moved) == {1: 3 * ANSWER}, (desk.rows(moved), desk.tokens(moved)))
    check(desk.tokens(resumed) == {1: 2 * ANSWER} and abs((desk.rows(resumed)[0]["at"] or 0) - at(121).timestamp()) < 0.01, desk.rows(resumed))
    row = desk.rows(committing)[1]
    check((row["model"], row["effort"], row["session"]) == (SONNET, "high", "committing"), f"what ran at the commit: {desk.rows(committing)}")
    check(desk.tokens(committing).get(2) == 3 * ANSWER, f"a round of its own: {desk.tokens(committing)}")
    check(desk.rows(quiet)[0]["at"] is None and desk.rows(quiet)[0]["given"], f"left as it was: {desk.rows(quiet)}")
    check([(r["model"], r["effort"], r["session"]) for r in desk.rows(model)][1] == (SONNET, "high", ""), desk.rows(model))
    check(desk.tokens(model) == {1: ANSWER} and desk.known(model), f"and it is no second round: {desk.tokens(model)}")
    check(desk.tokens(foreign) == {} and not desk.known(foreign), f"another ticket's conversation is not its own: {desk.rows(foreign)}")
    before = [desk.rows(t) for t in every]
    desk.restarted_listener()
    check([desk.rows(t) for t in every] == before, "another start of the listener changes nothing")


def older_waits(desk: Bench) -> None:
    """Until an older row is dated, the time it has may be wrong: nothing is counted from it. Nor does it begin a later stay."""
    began = after(now(), hours=-5)
    first, second = desk.tickets("Dated last", "Dated first")
    for n, ticket in enumerate((first, second)):
        desk.past(ticket, "main", "one", after(began, seconds=n * 0.002))
    counted.history(desk.store, "main", ("one", after(began, minutes=-1)))
    entered = lambda ticket: f"{ticket} -- Some work entered Implementation"  # noqa: E731
    desk.transcript("one", told(began, entered(first)), said(after(began, minutes=1), "a1"), told(after(began, minutes=5), entered(second)),
                    said(after(began, minutes=6), "b1"), said(after(began, minutes=7), "b2"))
    with mock.patch.object(usage, "DATING_SECONDS", -1.0):  # one a pass
        desk.look()
        check([desk.rows(t)[0]["at"] is None for t in (first, second)] == [True, False], "the newer one is dated")
        check(desk.tokens(first) == {}, f"the other's use waits for its time: {desk.tokens(first)}")
        check(desk.tokens(second) == {1: 2 * ANSWER}, desk.tokens(second))
        desk.look()
    check(desk.tokens(first) == {1: ANSWER}, f"and is its own: {desk.tokens(first)}")
    stays = desk.board.sql(f"SELECT count(*) || ' ' || count(handed_at) FROM ticket_board.ticket_stage_periods WHERE ticket_id = '{first}';")
    check(stays == "1 0", f"the stay it is in now began after that hand-over, which is not its own: {stays}")


def upgraded(cluster: Any, root: Path) -> None:
    with mock.patch.object(rrt, "MIGRATION", MIGRATION):
        before = rrt.before_tree(root / "before")
    old, fresh = rrt.build_board(cluster, "shipped", before=before), rrt.build_board(cluster, "fresh")
    psql = lambda sql, board=old: counted.fixture.psql(board, sql).strip()  # noqa: E731
    counted.fixture.seed_postgres_ticket(old, "PGU-1", title="Worked on a fallback", assignee="director")
    # The hand-over on a level's model, the commit filed under the fallback's own; then the same on the primary, which stands.
    for mode, index, model, effort, sha, seconds in (("fallback", 1, "gemini-4-neon-medium", "", "", 0), ("fallback", 1, "gemini-4-neon-high", "", "a", 9),
                                                     ("primary", None, "gemini-4-neon-low", "", "", 20), ("primary", None, "other", "", "b", 30)):
        psql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, model_family, effort, provider_mode, fallback_index, "
             f"commit_hash, recorded_at, updated_at) SELECT 'PGU-1', 'main', 'agy', '{model}', 'gemini', '{effort}', '{mode}', {index or 'NULL'}, "
             f"nullif('{sha}', ''), a, a FROM (SELECT timestamptz '2026-12-24 12:00+00' + interval '{seconds} seconds' AS a) x;")
    for _ in range(2):
        for one in schema_function_drift.migrations_from(MIGRATION):
            psql(one.read_text())
        check(psql("SELECT string_agg(model, ' ' ORDER BY id) FROM ticket_board.ticket_role_sessions;")
              == "gemini-4-neon-medium gemini-4-neon-medium gemini-4-neon-low other", "the commit's row has the round's model")
        check(psql("SELECT count(*) FROM ticket_board.ticket_role_sessions WHERE handed_at IS NULL;") == "4", "and nothing is claimed of older rows")
    for what, query in {
        "functions": "SELECT p.oid::regprocedure::text || ' ' || md5(pg_get_functiondef(p.oid)) || ' ' || coalesce(array_to_string(ARRAY("
                     "SELECT a::text FROM unnest(proacl) a ORDER BY 1), ','), '') FROM pg_proc p WHERE pronamespace = 'ticket_board'::regnamespace "
                     "AND prokind = 'f' ORDER BY 1;",
        "columns": "SELECT table_name || '.' || column_name || ' ' || data_type || coalesce(column_default, '') || is_nullable "
                   "FROM information_schema.columns WHERE table_schema = 'ticket_board' ORDER BY 1;",
    }.items():
        one, other = set(psql(query, fresh).splitlines()), set(psql(query).splitlines())
        check(one and one == other, (what, sorted(one ^ other)[:6]))
    check(schema_compatibility.DECLARED[MIGRATION.name].compatible is True, "an older release runs on it")
    schema_function_drift.assert_no_drift(*{name for name in re.findall(r"FUNCTION ticket_board\.(\w+)\(", MIGRATION.read_text())
                                            if MIGRATION == schema_function_drift.owning_migration(name)}
                                          - {"note_ticket_role_session"})  # two forms of it: compared above


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="s1161-") as raw, temporary_cluster(prefix="s1161-", shutdown="immediate") as cluster:
        for part in (given, told_of, moved, carried, committed, older, older_waits):
            desk = Bench(cluster, part.__name__, Path(raw))
            try:
                part(desk)
            finally:
                desk.board.close()
        upgraded(cluster, Path(raw))
    print(f"ticket_session_handed_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
