"""What a hand-off says of testing on a project that tests in batches (SYRD-1223).

The board says the rule when it hands a ticket over, so that a role follows it whatever its guide says: an upgrade leaves a
guide the project has edited as it is. It is read when the notice is sent, from the declared workflow, so turning batch
testing on, changing it or turning it off reaches every role with its next ticket and restarts nobody.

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
