#!/usr/bin/env python3
"""SYRD-1161: a ticket's use is counted for it, whatever its role was moved to meanwhile, and its commit names what made it.

On syrd (2026-12-24, release 8c5fcfae) main's credits ran out and the board moved it to another CLI. The switch wrote a session
row for every ticket main held. A queued one's row ended the round of the ticket really under way and took its 25 million
tokens; the row of the ticket under way named no session, and had no count. Commits were filed under the fallback's own model.

SYRD-1155's rig: the listener's own passes, the switch helper as the process it is, real panes and a real board. The CLIs
are stand-ins that also write what Claude Code does: a session start and a transcript, with one answer to each notice.

* `switched`: moved as its ticket arrives, with a second ticket waiting; then that one's turn, on the model of its level.
* `overtaken`: the Director changes the ticket while its provider is held, so that is all the fallback is told at first.
* `restarted`: started again on another model in the middle of a ticket, which it then commits.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import role_session_loss_live_test as live  # noqa: E402

rig, check, text = live.rig, live.check, live.text
rig.MODELS["claude-sdk"] = "claude-opus-5-6"
SONNET, OPUS = "claude-sonnet-5-6", "claude-opus-5-6"
#: What one answer of `answer` uses.
ANSWER = 117


class Tenant(live.Tenant):
    """The rig's panes, with a conversation in each: its hook's records and its transcript."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.talks: list[str] = []
        self.pane_of_talk: int | None = None
        self.answers_of: dict[str, int] = {}
        super().__init__(*args, **kwargs)
        from scripts.ticket_board import complexity_usage

        complexity_usage.USAGE_INTERVAL_SECONDS = 0.0
        self.own = self.tmp / "store/roles/main"
        self.own.mkdir(parents=True)
        write = self.store.write

        def keeping(target: str, state: str, **said: Any) -> Path:
            """As the pane's hook script does: the session start stays on record."""
            path = self.store._target_path(target)
            start = json.loads(path.read_text()).get("last_session_start") if path.exists() else None
            path = write(target, state, **said)
            if start:
                path.write_text(json.dumps({**json.loads(path.read_text()), "last_session_start": start}))
            return path

        self.store.write = keeping

    def register(self) -> None:
        super().register()
        pane = self.launcher.pane_pid_for_role(self.role)
        if self.__dict__.get("own") is None or pane is None or not self.registered():
            return
        self.aconn.execute("UPDATE ticket_board.role_runtime_assignments SET session_dir = %s WHERE role = 'main'", (str(self.own),))
        if pane != self.pane_of_talk and self.running().startswith("claude"):
            self.pane_of_talk = pane
            self.opened(pane, "startup")

    def opened(self, pane: int, source: str) -> None:
        """The CLI starts a conversation, and its hook says so."""
        from scripts.ticket_board.peer_identity import read_process

        session = f"talk-{len(self.talks) + 1}"
        self.talks.append(session)
        path = self.store._target_path(self.role.target)
        state = json.loads(path.read_text()) if path.exists() else {"target": self.role.target, "state": "idle", "source": "claude.SessionStart",
                                                                    "updated_at": time.time()}
        state["last_session_start"] = {"session_id": session, "at": time.time(), "source": source, "pane_pid": pane,
                                       "pane_start_time": read_process(pane).start_time}
        path.write_text(json.dumps(state))
        with (self.own / "pgu-main_0.0.resume.log").open("a") as fh:
            fh.write(json.dumps({"event": "recorded", "session_id": session, "time": time.time()}) + "\n")

    def send(self, target: str, message: str) -> dict:
        if target == self.role.target and self.running().startswith("claude"):
            if message.startswith("/clear"):
                self.opened(self.launcher.pane_pid_for_role(self.role), "clear")
            elif not message.startswith("/"):
                self.answer(message)
        return super().send(target, message)

    def answer(self, message: str) -> None:
        """The conversation takes the notice, answers once, and is then interrupted."""
        argv = self.argv()
        at, session = datetime.now(timezone.utc).isoformat(), self.talks[-1]
        usage = {"input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10, "output_tokens": 5}
        self.answers_of[session] = self.answers_of.get(session, 0) + 1
        records = [{"type": "user", "timestamp": at, "message": {"role": "user", "content": message}},
                   {"type": "assistant", "timestamp": at, "effort": "high",
                    "message": {"id": f"{session}-{self.answers_of[session]}", "model": argv[argv.index("--model") + 1], "usage": usage}},
                   {"type": "assistant", "timestamp": at, "message": {"id": f"{session}-stop", "model": "<synthetic>", "usage": {
                       key: 0 for key in usage}}}]
        path = Path(os.environ["HOME"]) / ".claude/projects/-work" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write("".join(json.dumps(record) + "\n" for record in records))

    # -- what the test asks --------------------------------------------------------------------------------------
    def rounds(self, ticket: str) -> list[dict[str, Any]]:
        """The ticket's session rows, and what was counted for each."""
        return json.loads(text(self.aconn.execute(
            "SELECT coalesce(json_agg(json_build_object('runtime', s.runtime, 'model', s.model, 'effort', s.effort, 'mode', s.provider_mode, "
            "'session', s.session_id, 'commit', s.commit_hash, 'tokens', u.total_tokens, 'counted_model', u.model) ORDER BY s.id), '[]')::text "
            "FROM (SELECT x.*, row_number() OVER (PARTITION BY role ORDER BY id) AS n FROM ticket_board.ticket_role_sessions x "
            "WHERE ticket_id = %s AND role = 'main') s LEFT JOIN ticket_board.ticket_token_usage u "
            "ON u.ticket_id = s.ticket_id AND u.role = s.role AND u.round = s.n", (ticket,)).fetchone()[0]))

    def known(self, ticket: str) -> bool:
        return bool(self.aconn.execute("SELECT ticket_board.ticket_implementer_tokens_known(%s)", (ticket,)).fetchone()[0])

    def commits(self, ticket: str, sha: str) -> dict[str, Any]:
        """The role's commit is recorded; the row that has it."""
        self.passes(2)  # the listener has published what runs in the pane
        self.aconn.execute("SELECT set_config('ticket_board.caller_role', 'main', false)")
        self.aconn.execute("UPDATE ticket_board.tickets SET commit_hash = %s WHERE id = %s", (sha, ticket))
        named = [one for one in self.rounds(ticket) if one["commit"] == sha]
        check(len(named) == 1, f"one row has the commit: {self.rounds(ticket)}")
        return named[0]


def on_credits(p: Tenant) -> None:
    """The primary bills API credits, which a stand-in key pays for."""
    from scripts.ticket_board import api_credits

    key = p.home / api_credits.DEFAULT_KEY_REL_PATH
    key.parent.mkdir(mode=0o700, parents=True)
    key.write_text("sk-ant-stand-in")
    key.chmod(0o600)
    p.listener.api_credits_prober = lambda: {"status": "exhausted", "message": "Your credit balance is too low"}
    p.start_primary()
    p.wait(lambda: p.pane_of_talk == p.launcher.pane_pid_for_role(p.role), "its conversation is on record")
    p.quota("claude-sdk", limit="anthropic_api_credits", session=p.talks[-1])  # another's would end the hold as a new session


def both_open(p: Tenant) -> tuple[str, str]:
    """Two tickets of main's, on the board as main's own: it is on the first, and the second waits."""
    first, second = p.ticket(), p.ticket()
    real = p.aconn.execute
    real("SELECT set_config('session_replication_role', 'replica', false)")
    real("UPDATE ticket_board.tickets SET queued_for_assignee = '', queued_behind_ticket = '' WHERE id = ANY (%s)", ([first, second],))
    real("DELETE FROM ticket_board.ticket_notification_queue WHERE target_role = 'main' AND ticket_id = %s", (second,))
    real("SELECT set_config('session_replication_role', 'origin', false)")
    return first, second


def switched(p: Tenant) -> None:
    first, second = both_open(p)
    p.rate(first, 3)
    p.rate(second, 2)
    on_credits(p)
    p.until(lambda: p.running() == "claude" and any(first in said for said in p.told_main()), "the fallback has the first ticket")
    p.until(lambda: p.fallback_state()["mode"] == "fallback", "and the switch is recorded")
    p.passes(3)
    given = len([said for said in p.told_main() if first in said])
    counted = [one for one in p.rounds(first) if one["tokens"]]
    check(sum(one["tokens"] for one in counted) == given * ANSWER, f"all of its answers are the first's: {given} {p.rounds(first)}")
    check(all(one["session"] in p.talks and one["counted_model"] == OPUS for one in counted), f"by name, and never <synthetic>: {counted}")
    check(p.known(first), f"and nothing of it is missing: {p.rounds(first)}")
    check(all(one["tokens"] is None and not one["session"] for one in p.rounds(second)), f"the one that waits used nothing: {p.rounds(second)}")
    row = p.commits(first, "1" * 40)
    check((row["runtime"], row["model"], row["effort"], row["mode"]) == ("claude", OPUS, "high", "fallback"), f"its commit: {row}")

    p.fixture.post_json(p.base, f"/api/tickets/{first}/actions/cancel", {"reason": "not needed after all"}, caller="director")
    p.store.write(p.role.target, "idle", source="claude.Stop")
    before = p.rounds(first)

    def its_turn() -> bool:
        p.store.write(p.role.target, "idle", source="claude.Stop")
        return any(second in said for said in p.told_main())

    p.until(its_turn, "then the second reaches the role")
    p.passes(3)
    given = len([said for said in p.told_main() if second in said])
    check(sum(one["tokens"] or 0 for one in p.rounds(second)) == given * ANSWER and p.known(second), f"its own answers: {given} {p.rounds(second)}")
    row = p.commits(second, "4" * 40)
    check((row["runtime"], row["model"], row["effort"], row["mode"]) == ("claude", SONNET, "high", "fallback"),
          f"its commit names the level's model, not the fallback's own: {p.rounds(second)}")
    kept = p.rounds(first)[:len(before)]  # it was also told of the cancelling, which is a round after those
    check([one["tokens"] for one in kept] == [one["tokens"] for one in before], f"and the first keeps its: {p.rounds(first)}")


def overtaken(p: Tenant) -> None:
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    p.wait(lambda: p.pane_of_talk == p.launcher.pane_pid_for_role(p.role), "its conversation is on record")
    p.until(lambda: p.told_main(), "it has its ticket")
    p.passes(2)
    check([one["tokens"] for one in p.rounds(ticket)] == [ANSWER] and p.known(ticket), f"its one answer: {p.rounds(ticket)}")
    p.quota("claude", session=p.talks[-1])
    p.fixture.post_json(p.base, f"/api/tickets/{ticket}/actions/edit_fields", {"body": "changed while it was held"}, caller="director")
    p.sent.clear()
    p.until(lambda: p.running() == "codex" and p.told_main(), "the fallback is told of it")
    check("was changed by director" in p.told_main()[0], f"of the change, before any hand-off: {p.told_main()}")
    p.until(lambda: p.fallback_state()["mode"] == "fallback", "and the switch is recorded")
    rows = p.aconn.execute("SELECT runtime, ticket_board.role_session_given(handed_at) FROM ticket_board.ticket_role_sessions "
                           "WHERE ticket_id = %s AND role = 'main' ORDER BY id", (ticket,)).fetchall()
    check([(text(runtime), given) for runtime, given in rows] == [("claude", True), ("codex", True)], f"it has the ticket from there on: {rows}")
    p.passes(2)
    check([one["tokens"] for one in p.rounds(ticket)] == [ANSWER, None] and not p.known(ticket),
          f"what it used is not known, and the first round's is not all: {p.rounds(ticket)}")
    p.commits(ticket, "3" * 40)
    check(not p.known(ticket), f"nor after its commit: {p.rounds(ticket)}")


def restarted(p: Tenant) -> None:
    ticket = p.ticket()
    p.start_primary()
    p.until(lambda: p.told_main(), "it has its ticket")
    check(OPUS in p.argv(), p.argv())
    entry = json.loads(p.config_path.read_text())
    entry["roles"][0].update(model=SONNET, effort="medium")
    p.config_path.write_text(json.dumps(entry))
    p.config = p.launcher.load_project_config("pgu", p.config_path)
    p.role = next(r for r in p.config.roles if r.role == "main")
    p.tmux("kill-session", "-t", "=pgu-main")
    p.start_primary()
    check(SONNET in p.argv(), p.argv())
    p.store.write(p.role.target, "busy", source="claude.UserPromptSubmit")  # it goes on at once: no notice can reach it
    row = p.commits(ticket, "2" * 40)
    check((row["model"], row["effort"]) == (SONNET, "medium"), f"the commit is the new model's: {p.rounds(ticket)}")
    check([one["model"] for one in p.rounds(ticket)][0] == OPUS, f"and the round it was handed over in stays: {p.rounds(ticket)}")


live.Tenant = Tenant
CASES = {switched: {"primary": "claude-sdk", "fallbacks": [{"runtime": "claude", "model": OPUS, "effort": "high"}]},
         overtaken: {"fallbacks": [{"runtime": "codex", "model": rig.MODELS["codex"]}]},
         restarted: {"fallbacks": []}}

if __name__ == "__main__":
    live.CASES = CASES
    raise SystemExit(live.main(__file__))
