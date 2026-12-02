"""What a creating request asked for, so the board can place a new ticket with the Router by default (SYRD-941).

The User (2026-11-29): "the router should be the default assignee, you shouldn't have to do anything for that". The
placement itself is the database's (`ticket_board.place_new_ticket`, the first BEFORE INSERT trigger on tickets): on
a board whose declared workflow runs an active Router, a ticket landing in triage unassigned goes into the
Implementation stage assigned to the Router, unless the plan gate or a stopped Router keeps it there, which the board
then says. What only this side knows is whether the request *named* a state or an assignee: an explicit
`--state analysis` keeps triage, an explicit `--assignee <Implementation owner>` is a direct route, and a request
naming neither gets the default. That is noted here per request (`requested_state`) and handed to the database as
the one-shot transaction setting `ticket_board.new_ticket_placement` when the creating transaction sets its caller
(`apply`, from `app._pg_set_caller_role`). `ui_delegation.begin_request`, run at the start of every POST, clears it.
"""

from __future__ import annotations

import contextvars
from typing import Any, Mapping

SETTING = "ticket_board.new_ticket_placement"
DEFAULT = "default"
_asked: contextvars.ContextVar[str] = contextvars.ContextVar("new_ticket_placement", default="")


def begin() -> None:
    """A new request: nothing asked yet."""
    _asked.set("")


def requested_state(payload: Mapping[str, Any], *, fixed: str | None = None) -> str:
    """The state a create request asks for, as the server always read it -- `analysis` when it names none -- noting
    what it named: neither a state nor an assignee is the board's default; an assignee and no state, that owner."""
    named_state = fixed is None and any(str(payload.get(key) or "").strip() for key in ("initial_state", "state"))
    assignee = str(payload.get("assignee") or "").strip().lower()
    named_assignee = assignee not in ("", "unassigned")
    _asked.set("" if named_state else f"assignee:{assignee}" if named_assignee else DEFAULT)
    if fixed is not None:
        return fixed
    return str(payload.get("initial_state", payload.get("state", "analysis"))).strip() or "analysis"


def apply(conn: Any) -> None:
    """Hand what this request asked to the database, for the one insert it makes; once."""
    asked = _asked.get()
    if asked:
        _asked.set("")
        conn.execute("SELECT set_config(%s, %s, true);", (SETTING, asked))
