"""Deliver a role's active kick-back past another ticket's background command (SYRD-1247).

A finished turn's running command normally holds a role's pane (SYRD-984), so a
new turn does not collide with work still running under it. When a role is idle
at an empty prompt and a kicked-back ticket has become its active ticket, a
long test run for one of the role's *other* tickets would otherwise stall that
kick-back for an hour or more.

The rule: a kick-back hand-off (`kind == "transition"`, entered its current
stage via a `return` transition, and not a queue announcement) is delivered
past a child-work hold when all three hold:

1. The runtime's own trusted hook says the turn is over, and nothing is in the
   composer.
2. The returned ticket is the role's active ticket.
3. Every command holding the pane belongs to another ticket of the role, by its
   execution lease (including nested sessions folded into a lease) or its git
   worktree. A command whose ticket is not known, or that belongs to the
   returned ticket itself, holds as today.

Nothing is stopped. The delivered notice names each running command and its
ticket, says not to work in its worktree, and explains that its run goes on,
its result is kept, and that ticket can be submitted once it is the active
ticket again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import background_child, execution_lease_pass
from .notification_activity_hold import CHILD_HOLD_REASONS
from .pane_activity_gate import TRUSTED_IDLE_SOURCES

#: `notification_trace.busy_reason` recorded when a kick-back bypasses another ticket's running command.
BYPASS_REASON = "kickback_other_ticket_child"
#: Legacy review stages that return to `in_progress` on a board without a declared workflow.
_LEGACY_RETURN_FROM = frozenset({"inspection", "audit", "dat", "user_review", "director_review", "documentation"})


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value)


def _col(row: Any, name: str, index: int) -> Any:
    return row[name] if isinstance(row, dict) else row[index]


def _is_return_transition(workflow: dict[str, Any] | None, previous_state: str, current_state: str) -> bool:
    """Whether `previous_state -> current_state` is a kick-back (`return`) transition."""
    if not previous_state or not current_state or previous_state == current_state:
        return False
    if not isinstance(workflow, dict):
        return current_state == "in_progress" and previous_state in _LEGACY_RETURN_FROM
    stage_kind = {
        str(stage.get("name") or ""): str(stage.get("kind") or "")
        for stage in workflow.get("stages") or ()
        if isinstance(stage, dict)
    }
    for tr in workflow.get("transitions") or ():
        if not isinstance(tr, dict) or tr.get("primitive") != "return":
            continue
        if tr.get("from") != previous_state:
            continue
        if tr.get("to") == current_state:
            return True
        # SYRD-673: audit_kick_back returns to the ticket's substantive origin stage.
        if tr.get("action") == "audit_kick_back" and stage_kind.get(current_state) == "implementation":
            return True
    return False


def _is_implementation_stage(workflow: dict[str, Any] | None, state: str) -> bool:
    if not isinstance(workflow, dict):
        return state == "in_progress"
    return any(
        isinstance(stage, dict) and stage.get("name") == state and stage.get("kind") == "implementation"
        for stage in workflow.get("stages") or ()
    )


def _is_router_role(workflow: dict[str, Any] | None, role: str) -> bool:
    if not isinstance(workflow, dict):
        return role == "router"
    return any(
        isinstance(entry, dict) and entry.get("name") == role and entry.get("kind") == "router"
        for entry in workflow.get("roles") or ()
    )


def _table_exists(conn: Any, relation: str) -> bool:
    row = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (relation,)).fetchone()
    return background_child._one_value(row)


def is_active_kickback(
    conn: Any,
    workflow: dict[str, Any] | None,
    *,
    ticket_id: str,
    target_role: str,
    kind: str,
    payload: str,
    eligibility: Any,
    terminal_states: set[str],
) -> bool:
    """Whether this notice hands `target_role` a kicked-back ticket that is its active ticket."""
    if conn is None or not ticket_id or not target_role or target_role == "director" or kind != "transition":
        return False
    if eligibility is not None and eligibility._announced_queue_identity(payload) is not None:
        return False
    row = conn.execute(
        """
        SELECT t.state, t.assignee, t.manually_controlled, ns.previous_state,
               EXISTS (
                   SELECT FROM ticket_board.ticket_blockers b
                    WHERE b.ticket_id = t.id AND NOT b.resolved
               ) AS has_blocker,
               EXISTS (
                   SELECT FROM ticket_board.notification_trace nt
                    WHERE nt.ticket_id = t.id
                      AND nt.target_role = t.assignee
                      AND nt.ticket_state_at_event = t.state
                      AND nt.kind = 'transition'
                      AND nt.event = 'send'
                      AND nt.ts >= ns.entered_current_state_at
               ) AS already_handed_over
          FROM ticket_board.tickets t
          JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
         WHERE t.id = %s
        """,
        (ticket_id,),
    ).fetchone()
    if row is None:
        return False
    state = _text(_col(row, "state", 0))
    assignee = _text(_col(row, "assignee", 1))
    manually_controlled = bool(_col(row, "manually_controlled", 2))
    previous_state = _text(_col(row, "previous_state", 3))
    has_blocker = bool(_col(row, "has_blocker", 4))
    already_handed_over = bool(_col(row, "already_handed_over", 5)) if (
        (isinstance(row, dict) and "already_handed_over" in row) or (not isinstance(row, dict) and len(row) > 5)
    ) else False
    if assignee != target_role or state in terminal_states or manually_controlled or has_blocker or already_handed_over:
        return False
    if not _is_return_transition(workflow, previous_state, state):
        return False
    if _is_implementation_stage(workflow, state) and not _is_router_role(workflow, target_role):
        if _table_exists(conn, "ticket_board.serial_focus"):
            focus = conn.execute(
                "SELECT ticket_id FROM ticket_board.serial_focus WHERE implementer = %s",
                (target_role,),
            ).fetchone()
            active_id = _text(_col(focus, "ticket_id", 0)) if focus is not None else ""
            if active_id != ticket_id:
                return False
    return True


def trusted_idle_empty_composer(gate: Any, target: str, activity_trace: Any, composer_before: Any = None) -> bool:
    """Whether the pane is held only by child work while the runtime's trusted hook says idle and the composer is empty."""
    if activity_trace is None or not getattr(activity_trace, "busy", False):
        return False
    if getattr(activity_trace, "reason", "") not in CHILD_HOLD_REASONS:
        return False
    if composer_before is not None and getattr(composer_before, "available", False) and getattr(composer_before, "active", False):
        return False
    state_store = getattr(gate, "state_store", None)
    if state_store is None or not callable(getattr(state_store, "read", None)):
        return False
    state = state_store.read(target)
    return state is not None and state.state == "idle" and state.source in TRUSTED_IDLE_SOURCES


def _resolve_origins(
    conn: Any,
    gate: Any,
    *,
    target_role: str,
    target: str,
    holders: tuple[background_child.Holder, ...],
) -> dict[str, dict[str, Any]]:
    """Resolve each holder's ticket by lease (direct or nested session) or git worktree."""
    origins = background_child.origins(conn, holders)
    missing = [holder for holder in holders if holder.key not in origins]
    if not missing:
        return origins
    if not _table_exists(conn, "ticket_board.execution_leases"):
        return origins
    pane_pid_of = getattr(gate, "_pane_pid", None)
    table_reader = getattr(gate, "process_table_reader", None)
    if not callable(pane_pid_of) or not callable(table_reader):
        return origins
    pane_pid = pane_pid_of(target)
    if pane_pid is None:
        return origins
    try:
        table = table_reader()
        proc_root = Path(getattr(gate, "proc_root", "/proc"))
        leased = execution_lease_pass.leased_tickets(conn, target_role, missing, table, proc_root, pane_pid)
    except Exception:
        return origins
    wanted = sorted({tid for tid in leased.values() if tid})
    if not wanted:
        return origins
    rows = conn.execute(
        "SELECT id, state, assignee FROM ticket_board.tickets WHERE id = ANY(%s::text[])",
        (wanted,),
    ).fetchall()
    known = {
        _text(_col(row, "id", 0)): {
            "id": _text(_col(row, "id", 0)),
            "state": _text(_col(row, "state", 1)),
            "assignee": _text(_col(row, "assignee", 2)),
        }
        for row in rows
    }
    for holder in missing:
        tid = leased.get(holder.key, "")
        if tid in known:
            origins[holder.key] = known[tid]
    return origins


def evaluate(
    conn: Any,
    *,
    workflow: dict[str, Any] | None,
    eligibility: Any,
    gate: Any,
    ticket_id: str,
    target_role: str,
    kind: str,
    payload: str,
    target: str,
    activity_trace: Any,
    composer_before: Any,
    terminal_states: set[str],
) -> list[tuple[background_child.Holder, dict[str, Any]]]:
    """Return `(holder, origin)` pairs when all kick-back bypass conditions hold, else `[]`."""
    if not trusted_idle_empty_composer(gate, target, activity_trace, composer_before):
        return []
    holders = tuple(getattr(activity_trace, "holders", ()) or ())
    if not holders:
        return []
    if not is_active_kickback(
        conn,
        workflow,
        ticket_id=ticket_id,
        target_role=target_role,
        kind=kind,
        payload=payload,
        eligibility=eligibility,
        terminal_states=terminal_states,
    ):
        return []
    try:
        origins = _resolve_origins(conn, gate, target_role=target_role, target=target, holders=holders)
    except Exception:
        return []
    matched: list[tuple[background_child.Holder, dict[str, Any]]] = []
    for holder in holders:
        origin = origins.get(holder.key)
        if not origin:
            return []
        if origin["id"] == ticket_id:
            return []
        if origin.get("assignee") != target_role or origin.get("state") in terminal_states:
            return []
        matched.append((holder, origin))
    return sorted(matched, key=lambda pair: (pair[1]["id"], pair[0].pid))


def check_listener_bypass(
    listener: Any,
    conn: Any,
    *,
    notification_id: int,
    ticket_id: str,
    target_role: str,
    kind: str,
    payload: str,
    target: str,
    activity_trace: Any,
    composer_before: Any,
    phase: str,
) -> list[tuple[background_child.Holder, dict[str, Any]]]:
    """Evaluate the kick-back bypass for `listener` without recording a trace yet."""
    del notification_id, phase
    return evaluate(
        conn,
        workflow=listener.workflow,
        eligibility=listener.eligibility,
        gate=getattr(listener.activity_gate, "__self__", None),
        ticket_id=ticket_id,
        target_role=target_role,
        kind=kind,
        payload=payload,
        target=target,
        activity_trace=activity_trace,
        composer_before=composer_before,
        terminal_states=listener.activity_hold._terminal_states(),
    )


def record_bypass(
    listener: Any,
    conn: Any,
    *,
    notification_id: int,
    ticket_id: str,
    target_role: str,
    kind: str,
    activity_trace: Any,
    pairs: list[tuple[background_child.Holder, dict[str, Any]]],
) -> None:
    """Log and trace `gate_bypass` once the kick-back notice is ready to be sent."""
    if not pairs:
        return
    listener.logger.info(
        "Delivering kick-back notification %s for %s past %s owned by %s",
        notification_id,
        ticket_id,
        activity_trace.reason,
        ", ".join(sorted({origin["id"] for _, origin in pairs})),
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
            "holders": [{**holder.as_detail(), "ticket": origin} for holder, origin in pairs],
            "phase": "pre_send_recheck",
        },
    )


def keep_model_reason(pairs: list[tuple[background_child.Holder, dict[str, Any]]]) -> str:
    """Explain why the pane's current model is kept when a kick-back bypasses another ticket's running command."""
    if not pairs:
        return ""
    tickets = ", ".join(sorted({origin["id"] for _, origin in pairs}))
    return f"kept pane model while background command for {tickets} is running (kick-back bypass)"


def append_note(message: str, ticket_id: str, pairs: list[tuple[background_child.Holder, dict[str, Any]]]) -> str:
    """Append `bypass_note` when `pairs` is non-empty, else return `message` unchanged."""
    return f"{message}\n\n{bypass_note(ticket_id, pairs)}" if pairs else message


def bypass_note(ticket_id: str, pairs: list[tuple[background_child.Holder, dict[str, Any]]]) -> str:
    """The note appended to a kick-back notice delivered past another ticket's running command(s)."""
    tickets = sorted({origin["id"] for _, origin in pairs})
    lines = []
    for holder, origin in pairs:
        cmd = f" (`{holder.summary}`)" if holder.summary else ""
        where = f" in {holder.cwd}" if holder.cwd else ""
        lines.append(f"- {origin['id']}: pid {holder.pid}{cmd}{where}")
    plural = len(pairs) > 1
    noun = "commands" if plural else "command"
    verb = "are" if plural else "is"
    worktree_phrase = "their worktrees" if len(tickets) > 1 else "its worktree"
    if len(tickets) == 1:
        other_desc = (
            f"Its run goes on and its result is kept; {tickets[0]} is waiting in your queue behind {ticket_id} "
            f"and can be submitted once it is the active ticket again."
        )
    else:
        joined = ", ".join(tickets)
        other_desc = (
            f"Their runs go on and their results are kept; {joined} are waiting in your queue behind {ticket_id} "
            f"and can be submitted once each is the active ticket again."
        )
    header = (
        f"Note: a background {noun} for your other ticket {verb} still running under this pane and was not stopped:"
        if not plural
        else f"Note: background {noun} for your other ticket(s) {verb} still running under this pane and were not stopped:"
    )
    return "\n".join([header, *lines, f"Do not work in {worktree_phrase}. {other_desc}"])
