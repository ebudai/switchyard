"""A project's `completed` flag, and who is told when a project not marked complete has no work set up (SYRD-924).

The User (2026-11-29): "a boolean for a project that signals that the project has been completed. without that set to
true, if no tickets are on the board (backlog, done, cancelled excluded) then the director gets a notification stating
that the project is incomplete but no work has been set up"; "if that happens twice in a row, the second notification
goes to me via pushover"; "only the user can set the project to complete".

* **The flag** is the board's (`ticket_board.project_completion`), false by default. `set_project_completed` is the
  one way to change it, with a reason, and every change is recorded. Only the User marks a project complete -- from the
  board page, as the User -- and the database refuses every role, the Director included. The User or the Director may
  reopen it: lowering it only re-arms the notices.
* **Work** is a ticket in a declared stage that is neither terminal nor a parking stage (Backlog's shape), by shape and
  never by name; triage, User Review, held and blocked tickets all count.
* **The listener asks the board on every pass** (`note_project_idle`, so at its start too): while the project is not
  complete and nothing is in work, an empty spell runs. After `GRACE_SECONDS` of it, with no ticket changing stage in
  that time -- a ticket finishing and its successor filed a moment later is not an empty board -- the Director gets one
  notice. If nothing changes in `ESCALATE_SECONDS` more, the board records one event for the User's phone bridge
  (`project_incomplete`, SYRD-714's rules), and nothing further in that spell; it never goes back to the Director.
  Work entering, or the project marked complete, ends the spell: its notice, if still queued, is not delivered
  (`notice_is_current`), and its phone event no longer stands.
* **Read-only:** `GET /api/project-completion` -- the flag, who set it, when and why, the counts, the spell -- and the
  `project` key of `GET /api/diagnostics`. No ticket ids.
"""

from __future__ import annotations

import json
from typing import Any

OPERATIONS = frozenset({"set_project_completed"})
NOTICE_KIND = "project_incomplete"
PATH = "/api/project-completion"
#: How long a board must have stood empty, with no ticket changing stage, before the Director is told.
GRACE_SECONDS = 60
#: How long after the Director's notice, with nothing set up, the User's phone is told.
ESCALATE_SECONDS = 30 * 60


def _value(row: Any, key: str) -> Any:
    value = row[key] if isinstance(row, dict) else row[0]
    return json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value


def _present(conn: Any, signature: str) -> bool:
    row = conn.execute("SELECT to_regprocedure(%s) IS NOT NULL AS present", (signature,)).fetchone()
    return bool(row["present"] if isinstance(row, dict) else row[0]) if row is not None else False


def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str,
            ticket_id: str | None = None) -> dict[str, Any]:
    """Mark the project complete or reopen it; the database decides who may."""
    if operation not in OPERATIONS:
        raise ValueError(f"unknown operation {operation}")
    if ticket_id is not None:
        raise ValueError(f"{operation} is the project's, not a ticket's")
    unknown = set(payload) - {"completed", "reason"}
    if unknown:
        raise ValueError(f"{operation} does not take {', '.join(sorted(unknown))}")
    completed, reason = payload.get("completed"), payload.get("reason", "")
    if type(completed) is not bool:
        raise ValueError(f"{operation} takes completed: true (mark complete) or false (reopen)")
    if not isinstance(reason, str):
        raise ValueError(f"{operation}'s reason is text")
    with app._pg_connect() as conn:
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            row = conn.execute("SELECT ticket_board.set_project_completed(%s, %s) AS result",
                               (completed, reason)).fetchone()
    return {"project_completion": _value(row, "result")}


def status(app: Any, _query: Any = None) -> dict[str, Any]:
    """The flag and the empty spell, read-only; "not available" on a board older than it."""
    with app._pg_connect() as conn:
        if not _present(conn, "ticket_board.project_completion_status()"):
            return {"available": False}
        row = conn.execute("SELECT ticket_board.project_completion_status() AS status").fetchone()
    return {"available": True, **_value(row, "status")}


def run(listener: Any, conn: Any) -> dict | None:
    """One pass: let the board judge the empty spell, notify the Director, or record the User's event."""
    if not _present(conn, "ticket_board.note_project_idle(integer, integer, timestamptz)"):
        return None
    try:
        row = conn.execute("SELECT ticket_board.note_project_idle(%s, %s) AS result",
                           (GRACE_SECONDS, ESCALATE_SECONDS)).fetchone()
    except Exception as exc:  # one pass's failure is logged; the next pass asks again from the board's own state
        listener.logger.warning("project idle evaluation failed: %s", str(exc).splitlines()[0] if str(exc) else exc)
        return None
    result = _value(row, "result")
    told = getattr(listener, "project_idle_told", None)
    if told is None:
        told = listener.project_idle_told = set()
    episode = result.get("episode") if isinstance(result, dict) else None
    if episode and ("director", episode) not in told and (result.get("notification") or result.get("no_anchor")):
        told.add(("director", episode))
        listener.logger.info("project not marked complete and no work set up: %s", "Director told"
                             if result.get("notification") else "no ticket to carry the Director's notice")
    if episode and result.get("escalated") and ("user", episode) not in told:
        told.add(("user", episode))
        listener.logger.info("project still not complete, still no work set up: escalated to the User (phone bridge "
                             "event %s); never back to the Director", result.get("user_event"))
    return result


def notice_is_current(conn: Any, payload: Any) -> bool:
    """The Director's notice is delivered only while its spell is on and the project is not complete."""
    row = conn.execute("SELECT ticket_board.project_incomplete_notice_is_current(%s::jsonb) AS current",
                       (payload if isinstance(payload, str) else json.dumps(payload),)).fetchone()
    return bool(row["current"] if isinstance(row, dict) else row[0]) if row is not None else False
