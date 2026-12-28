"""The Detective: an optional role that judges what a test batch left over (SYRD-1231).

A batch that ends with failures is to be judged: is the product at fault, a test, or the surroundings, and is the blamed
commit the right one? Without this role the Director does that. Where a project has one, the board hands it the batch
instead: once, for all of the failures together, and never for a batch that passed.

Its one capability is `test_batch`. With it the database lets it judge a failure, file the ticket for a cause and record
the result of a batch that is to be judged (`ticket_board.test_batch_writer`, `finish_test_batch`), and refuses it every
other write. It owns no stage and makes no move, so no ticket is ever its own.

It is ephemeral: its conversation is cleared before each hand-off, and all it needs is in the record. So a hand-off can be
made again at any time, and is (`run`, on every pass of the listener; `ticket_board.check_test_batch_hand_off` decides):

* its process is newer than the hand-off: a switch to its fallback provider, or a restart;
* its turn ended some minutes ago and the batch is not finished.

After four hand-offs, or three hours, the Director gets the batch, so that none is stuck with a role that cannot work. While
work is paused it is handed nothing: the notice waits like every role's (`work_pause`).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

ROLE = "detective"
KIND = "support"
CAPABILITY = "test_batch"
SKILL = "switchyard-detective"
NOTICE_KIND = "test_batch_judge"
#: What its cleared session reads before the notice; the other roles' line names a ticket, and this is about a batch.
CLEARED_PREFACE = ("You are the Detective, and your session was just cleared for this test batch. Before anything else, load the "
                   f"{SKILL} skill and follow it: judge what the batch left over, and change no code.")


def detective_role(cfg: dict[str, Any] | None) -> dict[str, Any] | None:
    """The document's Detective, active or not, or None."""
    return next((role for role in (cfg or {}).get("roles", []) if CAPABILITY in (role.get("capabilities") or [])), None)


def validate(cfg: dict[str, Any], need: Callable[[bool, str], None]) -> None:
    """The document's half of ticket_board.validate_detective_declaration, rule for rule."""
    need(all(role["name"] == ROLE for role in cfg["roles"] if CAPABILITY in role["capabilities"]),
         "invalid detective role: test_batch belongs to the role named detective alone")
    detective = detective_role(cfg)
    if detective is None:
        return
    need(detective["capabilities"] == [CAPABILITY] and detective["kind"] == KIND,
         "invalid detective role: it is of kind support and its capabilities are exactly test_batch")
    need(detective.get("serial") is not True, "invalid detective role: detective never holds a serial slot")
    need(not any(ROLE in stage["owners"] or (stage["notify"]["kind"] == "fixed_role" and stage["notify"]["role"] == ROLE)
                 for stage in cfg["stages"]), "invalid detective role: detective owns no stage")
    need(not any(ROLE in move["actors"] or move.get("relays_decision_of") == ROLE for move in cfg["transitions"]),
         "invalid detective role: detective makes no move")
    need(not detective["active"] or detective.get("target") is not None,
         "invalid detective role: an active detective needs a runtime and pane target to be told about a batch")


def _value(row: Any) -> Any:
    return None if row is None else (next(iter(row.values())) if isinstance(row, dict) else row[0])


def _idle_since(listener: Any) -> datetime | None:
    """When the Detective's pane ended its last turn; None while it works, or where the pane cannot be read."""
    gate = getattr(listener.activity_gate, "__self__", None)
    target = listener.role_targets.get(ROLE)
    if gate is None or not hasattr(gate, "state_store") or not target:
        return None
    try:
        state = gate.state_store.read(target)
    except OSError:
        return None
    return datetime.fromtimestamp(state.updated_at, timezone.utc) if state is not None and state.state == "idle" else None


def run(listener: Any, conn: Any) -> str | None:
    """One pass: the board hands a batch over again, or to the Director, when the Detective will not finish it as it is.
    Returns who got it, or None."""
    if detective_role(getattr(listener, "workflow", None)) is None:
        return None
    try:
        present = getattr(listener, "_batch_detective_present", None)
        if present is None:
            present = listener._batch_detective_present = bool(_value(conn.execute(
                "SELECT to_regprocedure('ticket_board.check_test_batch_hand_off(timestamptz)') IS NOT NULL").fetchone()))
        got = _value(conn.execute("SELECT ticket_board.check_test_batch_hand_off(%s::timestamptz)", (_idle_since(listener),)).fetchone()) \
            if present else None
    except Exception as exc:  # one pass's failure is logged; the next pass asks again from the board's own state
        listener.logger.warning("the Detective's test batch could not be looked at: %s", str(exc).splitlines()[0] if str(exc) else exc)
        return None
    if got:
        got = got.decode() if isinstance(got, bytes) else str(got)
        listener.logger.info("test batch to be judged: handed to %s", got)
    return got or None
