#!/usr/bin/env python3
"""SYRD-1090: a fallback provider with a size limit is not switched to, or given, a ticket above it.

The real fallback pass and the real delivery pass, over a board built the way production builds one; only the pane
relaunch itself is a stand-in, which registers the new process as a relaunched pane would.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402  (isolates the tmux bus)
import psycopg  # noqa: E402
from scripts.session_records import pane_state_file_name  # noqa: E402
from scripts.ticket_board import notify_listener as nl, pane_activity_gate, provider_fallback, quota_hold  # noqa: E402
from provider_fallback_ranked_test import DETERMINISTIC_MODELS  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_size_test import new_ticket  # noqa: E402

CHECKS = 0


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


class Said(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class Office:
    """`main`, ephemeral on Claude with the fallbacks given, and a listener that may switch it."""

    def __init__(self, cluster, name: str, folder: Path, fallbacks: Any, document: dict | None = None,
                 *, runtime: str = "claude") -> None:
        document = document or rrt.example(False)
        for role in document["roles"]:
            if role["name"] == "main":
                role.update(runtime=runtime, ephemeral=True, fallbacks=fallbacks)
        self.board = rrt.Board(cluster, name, document)
        self.state = folder / name
        self.state.mkdir(parents=True)
        targets = {r["name"]: r["target"] for r in document["roles"] if r.get("target")}
        for target in targets.values():
            (self.state / pane_state_file_name(target)).write_text(json.dumps(
                {"target": target, "state": "idle", "source": "test", "updated_at": time.time()}))
        self.gate = pane_activity_gate.PaneActivityGate(state_store=nl.PaneHookStateStore(self.state), process_table_reader=lambda: [])
        self.said = Said()
        logger = logging.getLogger(f"size-{name}")
        logger.setLevel(logging.INFO)
        logger.addHandler(self.said)
        self.sent: list[str] = []
        self.listener = nl.TicketBoardNotifyListener(
            conninfo=self.board.listener_url, sender=lambda _t, message: self.sent.append(message), activity_gate=self.gate.is_working,
            target_exists=lambda _t: True, submission_witness=lambda *_a: True, poll_seconds=0, project="pgu", logger=logger)
        self.listener.ranked_available_models = DETERMINISTIC_MODELS
        self.listener.fallback_switcher = self.relaunch
        self.switches: list[dict[str, Any]] = []
        self.clock = 0.0
        with psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            self.listener.refresh_workflow(conn)

    def relaunch(self, meta: dict[str, Any]) -> dict[str, Any]:
        self.switches.append(meta)
        runtime = meta["fallback_runtime"] if meta["action"] == "switch" else meta["primary_runtime"]
        self.board.sql(f"UPDATE ticket_board.role_runtime_assignments SET runtime = '{runtime}', generation = generation + 1 WHERE role = '{meta['role']}';")
        return {"status": "switched", "runtime": runtime, "model": meta.get("fallback_model")} if meta["action"] == "switch" else {"status": "restored"}

    def held(self, runtime: str) -> None:
        """`main`'s provider runs out."""
        until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        self.board.sql("INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, deadline, reset_at, evidence, evidence_at) "
                       f"SELECT 'main', '{runtime}', generation, 'held', '{until}', '{until}', '{{\"message\": \"out\"}}', clock_timestamp() "
                       "FROM ticket_board.role_runtime_assignments WHERE role = 'main';")

    def released(self) -> None:
        self.board.sql("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'reset', deadline = clock_timestamp() - interval '1 minute';")

    def turn(self) -> dict[str, Any] | None:
        """One fallback pass, and the switch it made if any."""
        self.clock += 1000
        before = len(self.switches)
        with psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            provider_fallback.run(self.listener, conn, environ={**os.environ, "TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"},
                                  clock=lambda: self.clock)
        assert not [line for line in self.said.lines if "pass failed" in line], self.said.lines
        return self.switches[-1] if len(self.switches) > before else None

    def sized(self, ticket: str, size: str | None) -> str:
        change = {"clear": True} if size is None else {"size": size}
        answer = self.board.act(ticket, "set_size", "director", reason="Said so.", **change)
        assert "ok" in answer, answer
        return ticket

    def deliver(self) -> None:
        self.board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() - interval '1 second';")
        with psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            quota_hold.run(self.listener, conn)
            self.listener.process_due_notifications(conn)

    def waiting(self, ticket: str) -> str:
        return self.board.sql(f"SELECT coalesce(string_agg(last_error, ';'), '') FROM ticket_board.ticket_notification_queue "
                              f"WHERE ticket_id = '{ticket}' AND target_role = 'main';")

    def clear_desk(self, *tickets: str) -> None:
        for ticket in tickets:
            answer = self.board.act(ticket, "force_move", "director", state="cancelled", assignee="unassigned")
            assert "ok" in answer, answer

    def home(self) -> None:
        """Back on Claude with nothing held, as when the operator restarts the role there."""
        self.released()
        self.board.sql("UPDATE ticket_board.role_runtime_assignments SET runtime = 'claude', generation = generation + 1 WHERE role = 'main';")
        assert self.turn() is None, self.switches[-1]

    def passed_over(self, provider: str) -> list[str]:
        return [line for line in self.said.lines if f"passes over {provider}:" in line]


SMALL = {"runtime": "codex", "model": "gpt-6.1-terra", "max_size": "small"}
MEDIUM = {"runtime": "agy", "model": "gemini-4-neon-medium", "max_size": "medium"}


def listed(office: Office) -> None:
    board = office.board
    # A medium ticket goes past the small provider, and the log says why, once.
    ticket = office.sized(new_ticket(board, "Two pages", assignee="main"), "medium")
    office.held("claude")
    switch = office.turn()
    check(switch and (switch["fallback_runtime"], switch["fallback_index"], switch["reason"]) == ("agy", 2, "provider_quota_hold"), switch)
    check(office.passed_over("codex / gpt-6.1-terra") == [
        f"Provider fallback for main passes over codex / gpt-6.1-terra: it takes tickets up to small, and {ticket} is medium"], office.said.lines)
    check("warning" not in board.ticket(ticket)["size"], "agy takes it")
    office.home()
    # A small one may use it.
    office.sized(ticket, "small")
    office.held("claude")
    switch = office.turn()
    check(switch and switch["fallback_runtime"] == "codex", switch)
    office.home()
    # One with no size, or a large one, uses neither, and waits for the role's own provider.
    for size, words in ((None, "has no size"), ("large", "is large")):
        office.sized(ticket, size)
        office.held("claude")
        check(office.turn() is None and office.turn() is None, size)
        for provider in ("codex / gpt-6.1-terra", "agy / gemini-4-neon-medium"):
            check(sum(f"{ticket} {words}" in line for line in office.passed_over(provider)) == 1, (provider, size, office.said.lines))
        office.released()
    office.clear_desk(ticket)


def outgrown(office: Office) -> None:
    """The role is already on its small provider when a larger ticket reaches it."""
    board = office.board
    office.held("claude")
    switch = office.turn()
    check(switch and switch["fallback_runtime"] == "codex", f"a role with no ticket may wait on its small provider: {switch}")
    ticket = office.sized(new_ticket(board, "Bigger than that", assignee="main"), "medium")
    why = f"main is on its fallback codex / gpt-6.1-terra, which takes tickets up to small, and {ticket} is medium"
    check(board.ticket(ticket)["size"]["warning"] == why, board.ticket(ticket)["size"])
    office.deliver()
    check(not [m for m in office.sent if ticket in m], f"not handed over there: {office.sent}")
    check(office.waiting(ticket) == f"ticket_too_large: {why}", office.waiting(ticket))
    switch = office.turn()
    check(switch and (switch["fallback_runtime"], switch["reason"]) == ("agy", "ticket_too_large"), f"it moves on to one that takes it: {switch}")
    check((switch["primary_runtime"], switch["from_runtime"]) == ("claude", "codex"), "and still knows its own provider")
    office.deliver()
    check("ticket_too_large" not in office.waiting(ticket), office.waiting(ticket))
    check(office.turn() is None, "and stays there")
    office.home()
    # Nothing takes a large one: it waits, undelivered, until the role is back on its own provider.
    office.clear_desk(ticket)
    office.held("claude")
    check((office.turn() or {}).get("fallback_runtime") == "codex", office.switches[-1])
    ticket = office.sized(new_ticket(board, "Too big for both", assignee="main"), "large")
    check(office.turn() is None, office.switches[-1])
    office.deliver()
    check(office.waiting(ticket).startswith("ticket_too_large: ") and not [m for m in office.sent if ticket in m], office.waiting(ticket))
    office.released()
    switch = office.turn()
    check(switch and (switch["action"], switch["primary_runtime"]) == ("restore", "claude"), switch)
    office.deliver()
    check("ticket_too_large" not in office.waiting(ticket), office.waiting(ticket))
    office.clear_desk(ticket)

    # Work already begun in this conversation is not taken from it, whatever its size becomes.
    office.held("claude")
    check((office.turn() or {}).get("fallback_runtime") == "codex", office.switches[-1])
    ticket = office.sized(new_ticket(board, "Begun small", assignee="main"), "small")
    board.sql(f"SELECT ticket_board.record_role_session_clear('{ticket}', 'main');", board.listener_url)
    office.sized(ticket, "large")
    check(office.turn() is None, office.switches[-1])
    office.deliver()
    check("ticket_too_large" not in office.waiting(ticket), office.waiting(ticket))
    # A pulled ticket would be handed over as the answer to the claim, so a limited fallback claims nothing above its limit.
    check("codex / gpt-6.1-terra, which takes tickets up to small" in board.sql(
        f"SELECT ticket_board.fallback_size_excess('{ticket}', 'main', 'large');"), "the claim's own question")


def ranked(office: Office) -> None:
    board = office.board
    ticket = office.sized(new_ticket(board, "Ranked", assignee="main"), "medium")
    check("ok" in board.act(ticket, "set_complexity", "director", complexity=2, reason="Two modules."), "rated")
    office.held("claude")
    switch = office.turn()
    check(switch and switch["fallback_runtime"] == "codex" and switch["fallback_level"] == 2, f"agy-gemini is ranked first, and too small: {switch}")
    check(office.passed_over("agy-gemini") == [f"Provider fallback for main passes over agy-gemini: it takes tickets up to small, and {ticket} is medium"],
          office.said.lines)
    office.home()
    office.sized(ticket, "small")
    office.held("claude")
    switch = office.turn()
    check(switch and switch["fallback_runtime"] == "agy", switch)
    # The limit of a ranked fallback is found under its provider's name.
    for runtime, allowance, excess in (("agy", "gemini", True), ("agy", "", True), ("agy", "claude", False), ("codex", "", False)):
        board.sql(f"UPDATE ticket_board.role_provider_fallbacks SET fallback_runtime = '{runtime}', fallback_allowance = '{allowance}' WHERE ended_at IS NULL;")
        said = board.sql(f"SELECT coalesce(ticket_board.fallback_size_excess('{ticket}', 'main', 'medium'), '');")
        check(("takes tickets up to small" in said) == excess, (runtime, allowance, said))


def pulled(office: Office) -> None:
    """The role asks for work itself, on its small fallback: the answer is the ticket, so it is only one that fits."""
    board = office.board
    ready: dict[Any, str] = {}
    for size in (None, "medium", "small", "large"):  # the small one is not the oldest
        ticket = new_ticket(board, f"Ready {size}", state="analysis")
        answer = board.act(ticket, "admit", "director")
        check("ok" in answer and board.where(ticket)[0] == "ready", answer)
        ready[size] = office.sized(ticket, size) if size else ticket
    asks = lambda: check("ok" in board.as_role_sql("main", "SELECT ticket_board.claim_ready_ticket('main')"), "main asks for work")  # noqa: E731
    may = lambda: [s for s, t in ready.items() if board.sql(f"SELECT ticket_board.ticket_ready_for_pull('{t}', 'main');") == "t"]  # noqa: E731
    check(may() == [None, "medium", "small", "large"], f"on its own provider, any of them: {may()}")
    office.held("claude")
    switch = office.turn()
    check(switch and switch["fallback_runtime"] == "codex", switch)
    check(may() == ["small"], f"on its small fallback, the small one: {may()}")
    # Even one the Director pinned to it waits for another provider.
    board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET queued_for_assignee = 'main' WHERE id = '{ready['large']}';")
    check(may() == ["small"], f"pinned to it or not: {may()}")
    asks()
    check(board.where(ready["small"]) == ["in_progress", "main"], board.where(ready["small"]))
    check(all(board.where(ready[s])[0] == "ready" for s in (None, "medium", "large")), "and nothing else")
    office.clear_desk(ready["small"])
    asks()
    check(all(board.where(ready[s])[0] == "ready" for s in (None, "medium", "large")), "with no small one left, it claims nothing")
    office.home()
    asks()
    check(board.where(ready["large"]) == ["in_progress", "main"], "back on its own provider it takes what the Director pinned to it")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1090f-") as raw, temporary_cluster(prefix="syrd1090f-", shutdown="immediate") as cluster:
        for name, fallbacks, parts, document in (
                ("listed", [SMALL, MEDIUM], (listed, outgrown), None), ("pulled", [SMALL], (pulled,), rrt.pull_router()),
                ("ranked", {"mode": "ranked", "max_size": {"agy-gemini": "small"}}, (ranked,), None)):
            office = Office(cluster, name, Path(raw), fallbacks, document)
            try:
                for part in parts:
                    part(office)
            finally:
                office.board.close()
    print(f"ticket_size_fallback_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
