"""What a hand-off says of testing on a project that tests in batches (SYRD-1223).

The board says the rule when it hands a ticket over, so that a role follows it whatever its guide says: an upgrade leaves a
guide the project has edited as it is. It is read when the notice is sent, from the declared workflow, so turning batch
testing on, changing it or turning it off reaches every role with its next ticket — and, via an immediate `test_batch_rule`
notice (SYRD-1281), every implementer or eligible reviewer already holding handed-over work — and restarts nobody.

`sentence` is the words, used for the hand-off and for what `ticket-board-write batch-testing` shows. It names only commands
the project declares, and says the rule in words without them. `handoff` adds it after the ticket's test tier
(`test_tier.handoff`); a tier of `full` replaces the rule for that ticket. The words are few because a pane is typed 200
characters at most: a longer notice is a file the role has to open.
"""

from __future__ import annotations

import json
from typing import Any

#: The notices that hand a ticket to a role, as for the test tier.
HANDOFF_KINDS = frozenset({"transition"})
#: The immediate notice sent to roles already holding active work when batch testing turns on, off, or changes its rule (SYRD-1281).
RULE_KIND = "test_batch_rule"
#: `notification_trace.busy_reason` recorded when a batch-testing rule notice bypasses a running background command.
BYPASS_REASON = "batch_rule_background_child"
IMPLEMENTATION, REVIEW = "implementation", "review"


def sentence(part: str, *, full: bool = False, run: str | None = None, pick: str | None = None) -> str:
    """The rule for an implementer (IMPLEMENTATION) or for Audit (REVIEW), on a ticket of tier `full` or any other."""
    if part == IMPLEMENTATION:
        if full:
            return f"Run every test for this ticket{f': `{run}`' if run else ''}."
        return ("Testing is in batches: run only the tests this ticket touches"
                + (f", picked with `{pick}`," if pick else "") + " and record them.")
    if part == REVIEW:
        if full:
            return "Check that a run of every test is recorded for this ticket, and add focused checks."
        return "Testing is in batches: review the recorded test runs and add focused checks; do not run every test."
    return ""


def handoff(conn: Any, ticket_id: str, target_role: str, kind: str, message: str) -> str:
    """A transition notice as delivered: how to test the ticket, said after it. As it was where batch testing is off."""
    if kind not in HANDOFF_KINDS:
        return message
    try:
        result = conn.execute("SELECT ticket_board.ticket_test_rule(%s, %s)", (ticket_id, target_role))
        row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
        value = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else None
        value = value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else value
        rule = json.loads(value) if isinstance(value, str) else value
        said = sentence(rule["part"], full=rule["full"], run=rule["run"], pick=rule["pick"]) if isinstance(rule, dict) else ""
    except Exception:  # the notice itself is never held back by its rule
        return message
    if not said:
        return message
    return f"{message.rstrip()}{' ' if message.rstrip().endswith(('.', '!', '?')) else '. '}{said}"


def delivered_text(conn: Any, kind: str, payload: str, message: str) -> str:
    """Re-render a queued rule notice if its named ticket left before delivery and the role still holds another (SYRD-1281)."""
    if kind != RULE_KIND or conn is None:
        return message
    try:
        result = conn.execute("SELECT ticket_board.test_batch_rule_delivered_text(%s::jsonb)", (payload,))
        row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
        value = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else None
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8")
        return value if isinstance(value, str) and value else message
    except Exception:
        return message


def allows_background_bypass(
    listener: Any,
    *,
    kind: str,
    target: str,
    activity_trace: Any,
    composer_before: Any = None,
) -> bool:
    """Whether a batch-testing rule notice may be typed past a running background command (SYRD-1281).

    The notice is about a rule change (such as turning batch testing on while a role is running a full suite).
    It is delivered past a child-work hold when the runtime's own trusted hook says no turn is under way and
    the composer is empty; active turns, blocked prompts, non-empty composers, and untrusted hook state still hold.
    """
    if kind != RULE_KIND:
        return False
    from . import kickback_background_bypass

    gate = getattr(listener.activity_gate, "__self__", None)
    return kickback_background_bypass.trusted_idle_empty_composer(gate, target, activity_trace, composer_before)


def record_background_bypass(
    listener: Any,
    conn: Any,
    *,
    notification_id: int,
    ticket_id: str,
    target_role: str,
    kind: str,
    activity_trace: Any,
) -> None:
    """Log and trace `gate_bypass` when a batch-testing rule notice is delivered past a running background command."""
    holders = tuple(getattr(activity_trace, "holders", ()) or ())
    listener.logger.info(
        "Delivering batch-testing rule notification %s for %s (%s) past %s",
        notification_id,
        ticket_id,
        target_role,
        activity_trace.reason,
    )
    listener.ledger.trace(
        conn,
        notification_id=notification_id,
        ticket_id=ticket_id,
        target_role=target_role,
        kind=kind,
        event="gate_bypass",
        pane_busy=True,
        busy_reason=BYPASS_REASON,
        region_digest=activity_trace.region_digest,
        detail={
            "held_reason": activity_trace.reason,
            "holders": [holder.as_detail() for holder in holders],
            "phase": "pre_send_recheck",
        },
    )
