#!/usr/bin/env python3
"""SYRD-1167: a role moves to its fallback with the ticket it is on; what waits in its queue starts later, on its own provider.

Whole listener passes over real panes, the real switch helper and a real board, as in `role_session_loss_live_test`. On
2026-12-24 a switch marked a role's whole queue as started, and the role then stayed on its fallback for nine hours after
its own provider was free.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import provider_fallback_live_start_test as rig  # noqa: E402  (isolates the tmux bus)
import role_session_loss_live_test as live  # noqa: E402

Tenant, check, text = live.Tenant, rig.check, rig.text
SONNET = "claude-sonnet-5-6"  # Claude's model for level 2; level 3 is the role's own


def queue(p: Tenant) -> list[str]:
    """One ticket to work on and three that wait, one of them for another ticket."""
    tickets = [p.ticket() for _ in range(4)]
    for ticket, level in zip(tickets, (3, 2, 3, 3)):
        p.rate(ticket, level)
    p.fixture.post_json(p.base, f"/api/tickets/{tickets[3]}/actions/set_blockers", {"blocked_by": [tickets[2]], "blocked_reason": "waits for it"}, caller="director")
    blocked = p.aconn.execute("SELECT count(*) FROM ticket_board.ticket_blockers WHERE ticket_id = %s AND NOT resolved", (tickets[3],)).fetchone()[0]
    check(blocked == 1, f"{tickets[3]} is blocked: {blocked}")
    return tickets


def marks(p: Tenant, tickets: list[str]) -> dict[str, list[str]]:
    """What the board holds about main and each ticket that says it was started."""
    found: dict[str, list[str]] = {}
    for what, table, column in (("clear", "ticket_role_session_clears", "role"), ("session", "ticket_role_sessions", "role"),
                                ("notice", "ticket_notification_queue", "target_role")):
        extra = " AND payload->>'kind' LIKE 'provider_fallback%%'" if what == "notice" else ""
        for row in p.aconn.execute(f"SELECT DISTINCT ticket_id FROM ticket_board.{table} WHERE {column} = 'main'{extra}").fetchall():
            found.setdefault(text(row[0]), []).append(what)
    return {ticket: sorted(found.get(ticket, [])) for ticket in tickets}


def about(p: Tenant, ticket: str) -> list[str]:
    return [message for message in p.told_main() if message.startswith(ticket) or f" {ticket} " in message]


def on_fallback(p: Tenant) -> list[str]:
    """main works on the first of its tickets when its provider runs out, and goes on with it on the fallback."""
    tickets = queue(p)
    p.start_primary()
    p.until(lambda: about(p, tickets[0]), "the first ticket reaches the role")
    p.sent.clear()
    p.quota(p.primary)
    p.until(lambda: p.fallback_state()["mode"] == "fallback" and about(p, tickets[0]), "it goes on with it on the fallback")
    p.passes(3)
    only_the_first(p, tickets)
    return tickets


def only_the_first(p: Tenant, tickets: list[str]) -> None:
    found = marks(p, tickets)
    check({"clear", "session"} <= set(found[tickets[0]]) and not any(found[t] for t in tickets[1:]),
          f"only the ticket it works on moved with it: {found}")
    check(len(about(p, tickets[0])) == 1 and not any(about(p, t) for t in tickets[1:]), f"and only that has a notice: {p.told_main()}")


def goes_home(p: Tenant, tickets: list[str], level_model: str = SONNET) -> None:
    """The hold ends in the middle of the ticket; the role goes back when that is done, before it starts the next."""
    fallback = p.running()
    p.hold_ends()
    p.passes(4)
    check(p.fallback_state()["mode"] == "fallback" and p.running() == fallback, f"not in the middle of it: {p.fallback_state()} {p.helpers()}")
    p.sent.clear()
    before = len(p.helpers())
    p.fixture.post_json(p.base, f"/api/tickets/{tickets[0]}/actions/cancel", {"reason": "done with it"}, caller="director")
    where: list[tuple[str, str]] = []

    def given() -> bool:
        if about(p, tickets[1]):
            where.append((p.running(), p.fallback_state()["mode"]))
            return True
        p.store.write(p.role.target, "idle", source="gemini.Stop" if p.running() == "agy" else f"{p.running()}.Stop")  # its turn ends
        return False

    p.until(given, "the next ticket reaches the role")
    check(where == [(p.primary, "primary")], f"on its own provider: {where} {p.helpers()}")
    check(p.helpers()[before].startswith("restore"), f"it went back first: {p.helpers()[before:]}")
    p.passes(3)
    check(p.running() == p.primary and level_model in p.argv(), f"on the model for the ticket's level: {p.argv()} {p.applied()}")
    fresh = p.aconn.execute(
        "SELECT count(*) FROM ticket_board.ticket_role_session_clears c JOIN ticket_board.role_provider_fallbacks f ON f.role = c.role "
        "WHERE c.ticket_id = %s AND c.role = 'main' AND c.cleared_at > f.ended_at AND f.ended_at = (SELECT max(ended_at) FROM "
        "ticket_board.role_provider_fallbacks)", (tickets[1],)).fetchone()[0]
    traced = p.aconn.execute("SELECT count(*) FROM ticket_board.notification_trace WHERE ticket_id = %s AND target_role = 'main' "
                             "AND event = 'session_clear'", (tickets[1],)).fetchone()[0]
    check(fresh == 1 and traced >= 1, f"in a conversation of its own, from the listener's clear: {fresh} {traced} {p.sent}")
    found = marks(p, tickets)
    check(len(about(p, tickets[1])) == 1 and not found[tickets[2]] and not found[tickets[3]] and not p.told_director(),
          f"and the rest still waits, not started: {found} {p.told_main()}")


def declared(p: Tenant) -> None:
    goes_home(p, on_fallback(p))


def ranked(p: Tenant) -> None:
    goes_home(p, on_fallback(p))


def second_switch(p: Tenant) -> None:
    """The fallback runs out as well while the role is on the same ticket."""
    tickets = on_fallback(p)
    first = p.running()
    p.sent.clear()
    p.quota(first, limit="gemini")
    p.until(lambda: p.running() not in ("", first) and about(p, tickets[0]), "on to the second fallback, with the ticket")
    p.passes(3)
    check(p.fallback_state()["fallback_index"] == 2, p.fallback_state())
    only_the_first(p, tickets)
    goes_home(p, tickets)


def between_tickets(p: Tenant) -> None:
    """Nothing was started when the provider ran out: the next ticket starts on the fallback, and the others wait on."""
    tickets = queue(p)
    p.start_primary()
    p.quota(p.primary)
    p.until(lambda: p.fallback_state()["mode"] == "fallback" and about(p, tickets[0]), "the first ticket starts on the fallback")
    p.passes(3)
    found = marks(p, tickets)
    check("clear" in found[tickets[0]] and not any(found[t] for t in tickets[1:]), f"that one alone: {found}")
    goes_home(p, tickets)


CODEX = {"runtime": "codex", "model": rig.MODELS["codex"], "effort": "high"}
AGY = {"runtime": "agy", "model": live.MEDIUM}
live.CASES = {declared: {"fallbacks": [AGY]}, ranked: {"fallbacks": live.RANKED}, second_switch: {"fallbacks": [AGY, CODEX]},
              between_tickets: {"fallbacks": [AGY]}}


if __name__ == "__main__":
    raise SystemExit(live.main(__file__))
