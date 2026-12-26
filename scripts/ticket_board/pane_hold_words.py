"""Why a notice waits for a role's pane, in words a person can use, and which roles have one waiting (SYRD-1089).

The queue says only `pane busy`: the listener finds a held notice again by those exact words. Why the pane was held is
the `busy_reason` of the notice's latest `gate_defer` trace, which the listener writes again whenever the reason
changes. The ticket view, `/api/diagnostics` and `switchyard status` all say it with these words.
"""

from __future__ import annotations

from typing import Any

PANE_BUSY = "pane busy"
WORDS = {
    "provider_starting": "its CLI has only just started",
    "pane_content_changed": "its screen is still changing",
    "foreign_runtime_pane_content_changed": "its screen is still changing",
    "hook_busy": "it is in the middle of a turn",
    "turn_on_screen": "it is in the middle of a turn",
    "hook_blocked": "it is waiting for an answer in its pane",
    "human_composing": "its prompt holds text nobody has sent",
    "pane_child_work": "a command it started is still running",
    "prior_turn_child_work": "a command an earlier turn started is still running",
    "no_hook_state": "its CLI has not reported to the board yet",
    "cursor_state_unavailable": "its pane could not be read",
    "working_timer_unobservable": "its pane could not be read",
    "claude_session_backgrounded": "its session was moved to the background",
    "startup_latch_unestablished": "its state from before the listener started is being checked",
}


def words(reason: str) -> str:
    """What a gate reason means; the reason itself when it has no words here."""
    from . import provider_prompt

    name = str(reason or "")
    if name.startswith(provider_prompt.PROVIDER_PROMPT_PREFIX):
        kind = provider_prompt.KINDS.get(name.removeprefix(provider_prompt.PROVIDER_PROMPT_PREFIX))
        if kind:
            return f"it is stopped at {kind[0]}"
    return WORDS.get(name, name)


def because(reason: Any) -> dict[str, str]:
    """The ticket view's field for a notice its pane holds; nothing when no pane does."""
    return {"waiting_because": words(_text(reason))} if reason else {}


#: Each role's undelivered notices held by its pane: how many, how long the oldest has waited, and the latest reason.
#: No ticket, message or path: `/api/diagnostics` is read by anyone who can reach the board (SYRD-904).
WAITING_SQL = """
SELECT q.target_role AS role, count(*)::int AS count,
       floor(extract(epoch FROM clock_timestamp() - min(q.created_at)))::int AS oldest_age_seconds,
       floor(extract(epoch FROM min(q.next_attempt_at) - clock_timestamp()))::int AS next_attempt_in_seconds,
       (array_agg(held.busy_reason ORDER BY held.id DESC NULLS LAST))[1] AS reason
FROM ticket_board.ticket_notification_queue q
LEFT JOIN LATERAL (
    SELECT t.id, t.busy_reason FROM ticket_board.notification_trace t
    WHERE t.notification_id = q.id AND t.event = 'gate_defer'
    ORDER BY t.ts DESC, t.id DESC LIMIT 1
) held ON true
WHERE q.dead_lettered_at IS NULL AND q.last_error = 'pane busy'
GROUP BY q.target_role ORDER BY q.target_role
"""


def _text(value: Any) -> Any:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def waiting(conn: Any) -> list[dict[str, Any]]:
    """The roles whose pane holds a notice back, and why."""
    names = ("role", "count", "oldest_age_seconds", "next_attempt_in_seconds", "reason")
    held = []
    for row in conn.execute(WAITING_SQL).fetchall():
        entry = {name: _text(row[name] if isinstance(row, dict) else row[at]) for at, name in enumerate(names)}
        entry["reason"] = entry["reason"] or PANE_BUSY
        held.append({**entry, "why": words(entry["reason"])})
    return held
