"""Which tickets a role is on, for the passes that move it between providers (SYRD-1167).

A role with one ticket under way and several waiting is on one ticket. The board says which one
(`ticket_board.role_current_tickets`): the ticket that holds an implementer's slot, or what a reviewer was handed; and,
when the role is on none, the one it takes next. What waits behind that has not started, whatever the role runs on.

A role whose own provider is free again goes back before it starts its next ticket. The pass that takes it back
(`provider_fallback.run`) comes before the deliveries of a round, handles one role at a time, and leaves a working pane
alone. So a ticket can become deliverable between two such passes, and would start on the fallback. `hold_delivery` keeps
it for that long. It never keeps it for good: after `RETURN_SECONDS` the ticket starts where the role is.
"""

from __future__ import annotations

import time
from typing import Any, Mapping

#: How long a ticket waits for its role to go back first. A switch takes well under a minute; another role's may come first.
RETURN_SECONDS = 120.0
LOOK_AGAIN_SECONDS = 2.0


def _rows(conn: Any, role: str) -> list[tuple[str, bool]]:
    from .provider_fallback import _text

    rows = conn.execute("SELECT ticket_id, open_here FROM ticket_board.role_current_tickets(%s)", (role,)).fetchall()
    return [(_text(ticket), bool(open_here)) for ticket, open_here in (row.values() if isinstance(row, dict) else row for row in rows)]


def current(conn: Any, role: str) -> list[str]:
    """What the role is on, or else the one ticket it takes next."""
    return [ticket for ticket, _open_here in _rows(conn, role)]


def queue(conn: Any, role: str) -> list[str]:
    """Everything the role could be given now: what it is on, and all that waits for it."""
    from .provider_fallback import _text

    rows = conn.execute(
        "SELECT t.id FROM ticket_board.tickets t "
        "JOIN ticket_board.workflow_stages s ON s.name = t.state "
        "WHERE NOT s.is_terminal AND t.assignee = %s AND NOT t.manually_controlled "
        "AND coalesce(t.queued_for_assignee, '') = '' AND coalesce(t.queued_behind_ticket, '') = '' "
        "AND NOT EXISTS (SELECT 1 FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved) "
        "ORDER BY t.ticket_number",
        (role,),
    ).fetchall()
    return [_text(r["id"] if isinstance(r, dict) else r[0]) for r in rows]


def goes_back(conn: Any, role_def: Mapping[str, Any], role: str, fallback: Mapping[str, Any], *, before: str = "") -> bool:
    """Whether the role leaves its fallback for its own provider now, or, with `before`, before it starts that ticket.

    Not while that provider is held; not in the middle of a ticket, whose conversation the pane holds; and not for a
    ticket that was refused its share there, which is why the role was moved (SYRD-1104)."""
    from . import provider_fallback, shared_allowance

    if provider_fallback._target_hold(conn, fallback["primary_runtime"], fallback["primary_model"], billing=str(role_def.get("billing") or ""),
                                      allowance=str(fallback.get("primary_allowance") or "")).get("held"):
        return False
    rows = _rows(conn, role)
    tickets = [ticket for ticket, _open_here in rows]
    if any(open_here for _ticket, open_here in rows) or before and before not in tickets:
        return False
    return fallback["reason"] != shared_allowance.REASON or not shared_allowance.refused(conn, role, tickets)


def hold_delivery(listener: Any, conn: Any, notification_id: int, attempts: int, role: str, ticket: str, phase: str) -> bool:
    """True while the role's next ticket waits for the role to go back to its own provider, which is free again.

    Whatever the notice is: the first one about a ticket starts it."""
    from . import provider_fallback, quota_hold, shared_allowance

    role_def = shared_allowance._role_def(listener, role) if ticket else None
    if role_def is None or not shared_allowance._has_fallbacks(role_def) or not provider_fallback._present(listener, conn):
        return False
    fallback = provider_fallback._active_fallback_map(conn).get(role)
    if fallback is None or not goes_back(conn, role_def, role, fallback, before=ticket):
        return False
    since = listener.__dict__.setdefault("_waits_for_return", {}).setdefault((fallback["id"], ticket), time.monotonic())
    if time.monotonic() - since >= RETURN_SECONDS:
        listener.logger.info("%s starts on %s's fallback: the role did not go back to its own provider in %.0f s", ticket, role, RETURN_SECONDS)
        return False
    listener.logger.info("Holding notification %s for %s at %s: %s goes back to its own provider first", notification_id, ticket, phase, role)
    listener.ledger.requeue(conn, notification_id, attempts, f"{quota_hold.HOLD_ERROR}: {role} goes back to its own provider first",
                            delay_seconds=LOOK_AGAIN_SECONDS)
    return True
