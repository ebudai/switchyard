"""An ephemeral role's conversation is not cleared for another ticket while one it was handed is still open (SYRD-1132).

On syrd (2026-12-24) Audit ended its turn on SYRD-1090 with its own VM check still running and no verdict yet. Eleven
seconds later SYRD-1095 entered Audit, and the listener cleared Audit's conversation for it: the review was gone.
Nothing held the notice. The check was 45 s old, so it had no execution lease yet, and a quiet leftover without one is
delivered past (SYRD-984). "Finish current" asks only roles the workflow declares serial, and Audit declares nothing.

So a hand-off (`SESSION_CLEAR_KINDS`, the kinds that clear) to an ephemeral role waits while another ticket is open in
that role's conversation. A ticket is open there while all of these hold:

* it is assigned to the role, in a stage that is not terminal;
* the role was told it is its to do, since it entered this stage and this assignment. Its hand-off (`transition`) being
  sent says so. So does any other notice about it once no hand-off is queued: its hand-off may have been given up on.
  While the hand-off is queued, an update hands nothing over (SYRD-513). A hold drops the queued one, and its end
  queues another (SYRD-1150);
* the role can act on it: it is not manually controlled, has no unresolved blocker, and no wait on another role is
  recorded on it, however old (SYRD-619's reading of a wait);
* an implementer's ticket in Implementation is the one holding its slot. The board alone decides whose turn that is
  (`serial_focus`), so this never holds the ticket the board has just made active.

Every way a ticket can leave the role changes one of those, and they are read again at each look: nothing is remembered
here, and no clock releases the hold. A role that went quiet is the unresolved-turn prompt's to report, about the open
ticket; the waiting one counts as not yet handed over there (SYRD-513). Both tickets may have been handed over, when a
wait on the first ended while the role worked on the second: then the later hand-off is the work under way, as in
SYRD-581, which is a strict order, so two tickets never wait on each other.

It asks about one role's tickets, never a stage's: a second auditor is not held by the first one's review.
"""

from __future__ import annotations

from typing import Any

#: The reason a held notice records, before the ticket it waits for. `notification_wait_reason` names it by this word.
OPEN_TICKET = "open_ticket"
#: How often a held notice is looked at again, at most. `release` makes it due in the round after the open ticket's end;
#: the ledger's doubling delay would reach five minutes in a long review (SYRD-542).
REQUEUE_SECONDS = 30.0
#: What a notice held for the shared allowance records when it is this ticket it waits for (shared_allowance).
SHARED_WAIT = "waits for open ticket"

HELD_SQL = """
SELECT id, ticket_id, target_role FROM ticket_board.ticket_notification_queue
 WHERE dead_lettered_at IS NULL AND next_attempt_at > clock_timestamp()
   AND (starts_with(last_error, %(open)s) OR last_error = %(shared)s)
 ORDER BY next_attempt_at, id
"""

OPEN_TICKET_SQL = """
WITH role_tickets AS (
    SELECT t.id, t.ticket_number, t.state, t.manually_controlled, coalesce(ns.awaiting_role, '') AS awaiting_role,
           coalesce(told.handed_at, CASE WHEN NOT EXISTS (
               SELECT FROM ticket_board.ticket_notification_queue q
                WHERE q.ticket_id = t.id AND q.target_role = %(role)s AND q.kind = 'transition'
                  AND q.dead_lettered_at IS NULL) THEN told.first_at END) AS handed_over_at
    FROM ticket_board.tickets t
    JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
    CROSS JOIN LATERAL (
        SELECT max(nt.ts) FILTER (WHERE nt.kind = 'transition') AS handed_at, min(nt.ts) AS first_at
          FROM ticket_board.notification_trace nt
         WHERE nt.ticket_id = t.id AND nt.target_role = %(role)s
           AND nt.event IN ('send', 'send_unconfirmed') AND nt.ts >= ns.current_assignment_at) told
    WHERE t.assignee = %(role)s AND t.state = ANY(%(open_states)s::text[])
)
SELECT o.id
FROM role_tickets o
LEFT JOIN role_tickets asked ON asked.id = %(ticket)s
WHERE o.id <> %(ticket)s
  AND o.handed_over_at IS NOT NULL
  AND (asked.handed_over_at IS NULL OR (o.handed_over_at, o.ticket_number) > (asked.handed_over_at, asked.ticket_number))
  AND NOT o.manually_controlled
  AND o.awaiting_role IN ('', %(role)s)
  AND NOT EXISTS (SELECT FROM ticket_board.ticket_blockers b WHERE b.ticket_id = o.id AND NOT b.resolved)
  AND (NOT o.state = ANY(%(slot_states)s::text[])
       OR EXISTS (SELECT FROM ticket_board.serial_focus f WHERE f.implementer = %(role)s AND f.ticket_id = o.id))
ORDER BY o.handed_over_at DESC, o.ticket_number DESC
LIMIT 1
"""


def open_ticket(conn: Any, workflow: dict[str, Any], ticket_id: str, role: str) -> str:
    """The ticket open in `role`'s conversation that a hand-off of `ticket_id` must wait for, or ""."""
    router = any(r["name"] == role and r.get("kind") == "router" for r in workflow["roles"])
    open_states = [s["name"] for s in workflow["stages"] if not s.get("terminal")]
    # Router holds unrouted work in Implementation without a slot there.
    slot_states = [] if router else [s["name"] for s in workflow["stages"] if s.get("kind") == "implementation"]
    result = conn.execute(OPEN_TICKET_SQL, {"role": role, "ticket": ticket_id, "open_states": open_states,
                                            "slot_states": slot_states})
    row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
    if row is None:
        return ""
    value = row["id"] if isinstance(row, dict) else row[0]
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def hold_delivery(listener: Any, conn: Any, notification_id: int, attempts: int, kind: str, target_role: str,
                  ticket_id: str, payload: str, phase: str) -> bool:
    """True when this hand-off waits for the ticket open in the role's conversation: requeued, with that as its reason.

    Asked at claim, and again just before the send, where a clear could follow: the open ticket's wait or blocker can
    end while the notice waits for the pane. A queue announcement hands nothing over, and an ended ticket's notice has
    its own rule (SYRD-734); neither is held. A failed read raises, as the clear's own does: it is no evidence that the
    conversation is free.
    """
    from .notification_session_clear import SESSION_CLEAR_KINDS

    if kind not in SESSION_CLEAR_KINDS or target_role not in listener.ephemeral_roles:
        return False
    if listener.eligibility._announced_queue_identity(payload) is not None or listener.eligibility.terminal(conn, ticket_id):
        return False
    waits_for = open_ticket(conn, listener.workflow, ticket_id, target_role)
    if not waits_for:
        return False
    listener.logger.info("Holding notification %s for %s at %s: %s is still open in %s's conversation",
                         notification_id, ticket_id, phase, waits_for, target_role)
    listener.ledger.trace_deferral_once(
        conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role, kind=kind,
        event="finish_current_defer", pane_busy=True, busy_reason=OPEN_TICKET,
        detail=lambda: {"current_ticket_id": waits_for, "attempts": attempts, "phase": phase})
    listener.ledger.requeue(conn, notification_id, attempts, f"{OPEN_TICKET}: {waits_for} is still open with {target_role}",
                            delay_seconds=REQUEUE_SECONDS)
    return True


def release(listener: Any, conn: Any) -> None:
    """Make due each held notice whose role has nothing open for it any more, in the order they would have come due.

    Nothing about a ticket leaving a role touches the notice that waits for it, so a freed role sat out the rest of
    REQUEUE_SECONDS (SYRD-1173). Only the deadline moves: the claim and the pre-send check still ask. Run once a round,
    ahead of the delivery pass and never inside it, so a notice held again waits its full delay (SYRD-1109).
    """
    from .shared_allowance import HOLD_ERROR

    workflow = getattr(listener, "workflow", None)
    if not isinstance(workflow, dict):
        return
    result = conn.execute(HELD_SQL, {"open": f"{OPEN_TICKET}:", "shared": f"{HOLD_ERROR}: {SHARED_WAIT}"})
    for row in result.fetchall() if hasattr(result, "fetchall") else []:
        values = [row[key] for key in ("id", "ticket_id", "target_role")] if isinstance(row, dict) else list(row)
        notification_id, ticket_id, role = (v.decode("utf-8") if isinstance(v, bytes) else v for v in values)
        if open_ticket(conn, workflow, ticket_id, role):
            continue
        listener.logger.info("Notification %s for %s is due: nothing is open in %s's conversation for it now",
                             notification_id, ticket_id, role)
        conn.execute("SELECT ticket_board.requeue_notification(%s::bigint, interval '0', '')", (notification_id,))
