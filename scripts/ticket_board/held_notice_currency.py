"""Currency and hold-age annotation for delayed board notices (SYRD-1017).

On 2026-12-11 (sapi, SAPI-208) the Director routed a ticket to Ops and also
messaged Ops directly, so Ops started at once. The board's own `transition`
notice ("entered Implementation") was held for ~5 minutes while Ops's pane was
busy. Ops finished its turn by filing `request-dependency --role director`
(`awaiting_role = director`). The instant Ops went idle, the listener delivered
both the `awaiting_role` notice to the Director and the 5-minute-old
`transition` notice to Ops 2 seconds apart. Ops read the stale transition as a
fresh instruction and resumed editing while waiting on the Director.

Two checks close that gap without schema migrations:
* **`overtaken_transition_reason`**: at `claim`, `pre_send_recheck`, and
  `held_recheck` (under `hold_for_delivery`, which serializes with
  `set_awaiting_role`), drop a non-terminal `transition` notice when an active
  `awaiting_role` handoff to another role was established at or after the
  notice was queued, or when a newer assignment (`current_assignment_at >
  q.created_at`) replaced it.
* **`annotate_held_text`**: when a notice that still holds is delivered after
  one or more requeues (`attempts > 1`) and has waited at least
  `HELD_NOTICE_MIN_AGE_SECONDS`, append its hold age — e.g. `(held 4m51s while
  the pane was busy)` — so the receiving role can weigh it against work it has
  already done. Immediate deliveries, sub-threshold retries, and pure
  serial-focus or open-ticket (`finish_current_defer`-only, SYRD-1132) queue waits are left untouched.
"""

from __future__ import annotations

import json
from typing import Any

#: Minimum age (seconds) before a requeued notice carries a hold-age annotation.
HELD_NOTICE_MIN_AGE_SECONDS = 30.0
TERMINAL_TRANSITION_STATES = frozenset({"done", "closed", "cancelled"})


def _value(row: Any, key: str, index: int) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    return row[index] if len(row) > index else None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def format_hold_age(seconds: float) -> str:
    """Format a non-negative hold duration concisely (e.g. `45s`, `4m51s`, `1h05m`)."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, rem = divmod(total, 60)
        return f"{minutes}m{rem:02d}s" if rem else f"{minutes}m"
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    return f"{hours}h{minutes:02d}m" if minutes else f"{hours}h"


def overtaken_transition_reason(
    conn: Any,
    *,
    notification_id: int,
    ticket_id: str,
    target_role: str,
    kind: str,
    payload: str,
) -> str | None:
    """Why a queued `transition` notice has been overtaken before delivery, or None while it holds."""
    if kind != "transition" or conn is None:
        return None
    try:
        parsed = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    if str(parsed.get("new_state") or "").strip().lower() in TERMINAL_TRANSITION_STATES:
        return None
    if bool(parsed.get("required_final_review_handoff")):
        return None
    result = conn.execute(
        """
SELECT ns.awaiting_role,
       ns.awaiting_since_at,
       ns.current_assignment_at,
       q.created_at AS queued_at,
       ticket_board.ticket_awaiting_role_is_active(
           ns.awaiting_role, ns.awaiting_since_at, clock_timestamp()
       ) AS wait_is_active
FROM ticket_board.ticket_notification_queue q
JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = q.ticket_id
WHERE q.id = %s AND q.ticket_id = %s
""",
        (notification_id, ticket_id),
    )
    row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
    if row is None or (not isinstance(row, dict) and len(row) < 5):
        return None
    awaiting_role = _text(_value(row, "awaiting_role", 0)).strip().lower()
    awaiting_since_at = _value(row, "awaiting_since_at", 1)
    current_assignment_at = _value(row, "current_assignment_at", 2)
    queued_at = _value(row, "queued_at", 3)
    wait_is_active = bool(_value(row, "wait_is_active", 4))
    target = str(target_role or "").strip().lower()
    if (
        wait_is_active
        and awaiting_role
        and awaiting_role != target
        and awaiting_since_at is not None
        and queued_at is not None
        and awaiting_since_at >= queued_at
    ):
        return f"awaiting {awaiting_role} since {awaiting_since_at} (queued at {queued_at})"
    if (
        current_assignment_at is not None
        and queued_at is not None
        and current_assignment_at > queued_at
    ):
        return f"superseded by newer assignment at {current_assignment_at} (queued at {queued_at})"
    return None


def annotate_held_text(
    conn: Any,
    *,
    notification_id: int | None,
    attempts: int,
    message: str,
    min_age_seconds: float = HELD_NOTICE_MIN_AGE_SECONDS,
) -> str:
    """Append the queue hold age to a requeued notice's delivered text when delayed past `min_age_seconds`."""
    if conn is None or notification_id is None or attempts <= 1 or not message:
        return message
    result = conn.execute(
        """
SELECT EXTRACT(EPOCH FROM (clock_timestamp() - q.created_at)) AS age_seconds,
       coalesce(q.last_error, '') AS last_error,
       (
           SELECT EXTRACT(EPOCH FROM (clock_timestamp() - min(nt.ts)))
           FROM ticket_board.notification_trace nt
           WHERE nt.notification_id = q.id
             AND nt.event = 'gate_defer'
       ) AS pane_busy_age_seconds,
       EXISTS (
           SELECT 1
           FROM ticket_board.notification_trace nt
           WHERE nt.notification_id = q.id
             AND nt.event = 'finish_current_defer'
       ) AS held_for_finish_current
FROM ticket_board.ticket_notification_queue q
WHERE q.id = %s
""",
        (notification_id,),
    )
    row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
    if row is None or (not isinstance(row, dict) and len(row) < 4):
        return message
    age_seconds = _float(_value(row, "age_seconds", 0))
    if age_seconds is None:
        return message
    last_error = _text(_value(row, "last_error", 1)).strip()
    pane_busy_age = _float(_value(row, "pane_busy_age_seconds", 2))
    held_for_finish_current = bool(_value(row, "held_for_finish_current", 3))
    if pane_busy_age is not None or last_error == "pane busy":
        reported_age = pane_busy_age if (held_for_finish_current and pane_busy_age is not None) else age_seconds
        if reported_age < min_age_seconds:
            return message
        suffix = f"(held {format_hold_age(reported_age)} while the pane was busy)"
    elif held_for_finish_current and (last_error in ("", "finish current") or last_error.startswith("open_ticket:")):
        return message
    elif age_seconds >= min_age_seconds:
        suffix = f"(held {format_hold_age(age_seconds)} before delivery)"
    else:
        return message
    trimmed = message.rstrip()
    return f"{trimmed}\n{suffix}" if "\n" in trimmed else f"{trimmed} {suffix}"
