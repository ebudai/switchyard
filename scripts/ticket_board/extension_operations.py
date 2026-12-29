"""Board-level operations that live in their own modules, behind one route (SYRD-537, SYRD-541).

The server admits each through its role policy as for any operation, then hands
it here; nothing in this module decides authority, which the database checks.
"""

from __future__ import annotations

from typing import Any

from . import (attempt_restart, audit_return, autonomous_mode_ops, batch_testing_ops, board_diagnostics, break_glass, blocker_explanation, blocker_review, cohort_ops, complexity_ops, provider_fallback, provider_hold_ops, context_continuation, director_notice, documentation_candidate, execution_lease_ops, model_results, model_tries_ops, pull_queue, reminder_snooze, shared_allowance_ops,
               plan_candidate, plan_view, project_completion, recovery_packet, reopen_restore, report_intake, research_finding, review_answers, review_trials, router_role, size_review, ticket_size, uat_instructions, ui_delegation,
               ticket_causes, user_events, user_wait, work_pause_ops)

OPERATIONS = (reminder_snooze.OPERATIONS | size_review.OPERATIONS | report_intake.OPERATIONS
              | router_role.OPERATIONS | ui_delegation.OPERATIONS | context_continuation.OPERATIONS
              | uat_instructions.OPERATIONS | execution_lease_ops.OPERATIONS | cohort_ops.OPERATIONS
              | provider_hold_ops.OPERATIONS | user_wait.OPERATIONS | audit_return.OPERATIONS | director_notice.OPERATIONS
              | blocker_explanation.OPERATIONS | blocker_review.OPERATIONS | reopen_restore.OPERATIONS
              | work_pause_ops.OPERATIONS | autonomous_mode_ops.OPERATIONS | research_finding.OPERATIONS
              | plan_candidate.OPERATIONS | project_completion.OPERATIONS | complexity_ops.OPERATIONS | ticket_size.OPERATIONS
              | review_trials.OPERATIONS | model_results.OPERATIONS | model_tries_ops.OPERATIONS
              | batch_testing_ops.OPERATIONS | ticket_causes.OPERATIONS
              | attempt_restart.OPERATIONS)

#: What a verdict carries besides the move: Audit's complexity calibration, and the review measurements (SYRD-1082).
Verdict = tuple[dict[str, Any] | None, dict[str, Any] | None]


def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str,
            ticket_id: str | None = None, handler: Any = None) -> dict[str, Any]:
    if operation in director_notice.OPERATIONS:  # SYRD-714: the calling pane is the handler's to name
        return director_notice.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id,
                                       handler=handler)
    if operation in blocker_explanation.OPERATIONS:  # SYRD-723: so is the owner's runtime
        return blocker_explanation.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id,
                                           handler=handler)
    if operation in blocker_review.OPERATIONS:  # SYRD-726: and the owner asking for a review
        return blocker_review.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id,
                                      handler=handler)
    if operation in reopen_restore.OPERATIONS:  # SYRD-746: the Director restores a mistaken reopen
        return reopen_restore.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in reminder_snooze.OPERATIONS:
        if ticket_id is not None:
            raise ValueError(f"{operation} names its tickets in the request, not the path")
        return reminder_snooze.perform(app, operation, payload, caller_role=caller_role)
    if operation in router_role.OPERATIONS:  # SYRD-599
        return router_role.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in report_intake.OPERATIONS:  # SYRD-548
        if ticket_id is not None:
            raise ValueError(f"{operation} is a board policy, not a ticket's")
        return report_intake.perform(app, operation, payload, caller_role=caller_role)
    if operation in context_continuation.OPERATIONS:  # SYRD-626
        return context_continuation.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in uat_instructions.OPERATIONS:  # SYRD-629
        return uat_instructions.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in user_wait.OPERATIONS:  # SYRD-662
        return user_wait.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in audit_return.OPERATIONS:  # SYRD-673
        return audit_return.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in execution_lease_ops.OPERATIONS:  # SYRD-616
        return execution_lease_ops.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in work_pause_ops.OPERATIONS:  # SYRD-756
        return work_pause_ops.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in autonomous_mode_ops.OPERATIONS:  # SYRD-1038
        return autonomous_mode_ops.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in provider_hold_ops.OPERATIONS:  # SYRD-644
        return provider_hold_ops.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in cohort_ops.OPERATIONS:  # SYRD-628
        return cohort_ops.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in ui_delegation.OPERATIONS:  # SYRD-598
        return ui_delegation.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in plan_candidate.OPERATIONS:  # SYRD-843: a ticket's deliverable, and the Director's scope change
        return plan_candidate.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in project_completion.OPERATIONS:  # SYRD-924: the User marks the project complete; the Director may reopen
        return project_completion.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in research_finding.OPERATIONS:  # SYRD-842: the Director's research brief
        return research_finding.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in complexity_ops.OPERATIONS:  # SYRD-1036: per-ticket complexity and project mappings
        return complexity_ops.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in ticket_size.OPERATIONS:  # SYRD-1090
        return ticket_size.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in ticket_causes.OPERATIONS:  # SYRD-1232
        return ticket_causes.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in attempt_restart.OPERATIONS:  # SYRD-1262: Audit's or the Director's
        return attempt_restart.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in model_results.OPERATIONS:  # SYRD-1101: the Director's alone
        return model_results.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in model_tries_ops.OPERATIONS:  # SYRD-1102: the Director's alone
        return model_tries_ops.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in batch_testing_ops.OPERATIONS:  # SYRD-1221: the record of test batches
        return batch_testing_ops.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    if operation in review_trials.OPERATIONS:  # SYRD-1082: the Director's alone
        return review_trials.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)
    return size_review.perform(app, operation, payload, caller_role=caller_role, ticket_id=ticket_id)


def before_create(payload: dict[str, Any], *, caller_role: str | None) -> None:
    complexity_ops.before_create(payload, caller_role=caller_role)


def after_create(app: Any, payload: dict[str, Any], created: dict[str, Any], *, caller_role: str | None) -> dict[str, Any]:
    return complexity_ops.after_create(app, payload, created, caller_role=caller_role)


def before_transition(app: Any, ticket_id: str, action: str, payload: dict[str, Any], *, caller_role: str) -> Verdict:
    """What the board measures, and a documentation decision (SYRD-624) and a research move (SYRD-842) and the plan gate
    (SYRD-843) check, before a declared transition."""
    answers = review_answers.pop(app, ticket_id, action, payload, caller_role=caller_role)  # SYRD-1082
    audit_cx = complexity_ops.pop_audit_complexity(action, payload)
    complexity_ops.check_audit_complexity(app, ticket_id, action, audit_cx, caller_role=caller_role)
    documentation_candidate.before_transition(app, ticket_id, action, payload, caller_role=caller_role)
    research_finding.before_transition(app, ticket_id, action, payload, caller_role=caller_role)
    plan_candidate.before_transition(app, ticket_id, action, payload, caller_role=caller_role)  # SYRD-843
    size_review.scan_for_transition(app, ticket_id, action, payload, caller_role=caller_role)
    return audit_cx, review_answers.with_commit(app, ticket_id, answers)


def before_legacy_transition(app: Any, ticket_id: str, action: str, payload: dict[str, Any], *, caller_role: str) -> Verdict:
    """The same for a verdict of Audit's on a board with no declared workflow; nothing for any other operation."""
    if action not in review_answers.VERDICTS:
        return None, None
    payload = dict(payload)
    answers = review_answers.pop(app, ticket_id, action, payload, caller_role=caller_role)
    audit_cx = complexity_ops.pop_audit_complexity(action, payload)
    complexity_ops.check_audit_complexity(app, ticket_id, action, audit_cx, caller_role=caller_role)
    return audit_cx, review_answers.with_commit(app, ticket_id, answers)


def run_transition(
    app: Any, ticket_id: str, action: str, payload: dict[str, Any], verdict: Verdict, *, caller_role: str
) -> dict[str, Any]:
    return complexity_ops.run_workflow_transition(app, ticket_id, action, payload, *verdict, caller_role=caller_role)


def after_transition(
    app: Any, ticket_id: str, action: str, verdict: Verdict, ticket: dict[str, Any], *, caller_role: str
) -> dict[str, Any]:
    return complexity_ops.after_audit_transition(app, ticket_id, action, *verdict, ticket, caller_role=caller_role)


def ticket_fields(row: Any) -> dict[str, Any]:
    """The ticket JSON's extension fields, from the read query's row.

    reminder_snooze is scheduling, not delivery status, and null unless the
    ticket is snoozed (SYRD-537); size_review is the packet's size evidence and
    null until a candidate is measured (SYRD-541); serial_queue is the ticket's
    place in its implementer's queue, and null outside one (SYRD-568);
    privileged_jobs is root's record of each privileged job asked for the
    ticket, as the board service read it (SYRD-113); routing is what Router
    classifies against while it holds the ticket, and its decisions after,
    null on a ticket Router never touched (SYRD-599); context_continuation is
    whether its first hand-off continued its author's conversation and why, or
    the Director's request that it start fresh, null when neither (SYRD-626);
    uat is the User's current UAT instructions and questions, null when there are
    none (SYRD-629); user_wait is its wait on the User -- the Director's request,
    or why it is not valid and the repair -- null when it waits on nobody of the
    kind (SYRD-662); audit_return is where Audit's kick-back would return it, or
    why it would be refused and the repair -- null outside the stage that
    kick-back leaves (SYRD-673); plan_scope is the deliverable it serves, or why it
    is unplanned, on a board running the plan gate, null otherwise (SYRD-850); size is how many
    model calls it was judged to need and what it took, null when nothing is known (SYRD-1090); test_time is the clock
    time it spent testing and its longest runs, null when no run is recorded (SYRD-1127); cause is what caused it and
    what it caused, null where neither (SYRD-1232).
    """
    return {"reminder_snooze": row.get("reminder_snooze"), "size_review": row.get("size_review"),
            "serial_queue": row.get("serial_queue"), "privileged_jobs": row.get("privileged_jobs") or [],
            "routing": row.get("routing"), "context_continuation": row.get("context_continuation"),
            "uat": row.get("uat"), "user_wait": row.get("user_wait"), "audit_return": row.get("audit_return"),
            "plan_scope": row.get("plan_scope"), "provider_record": row.get("provider_record"),
            "complexity": row.get("complexity"), "size": row.get("size"), "test_time": row.get("test_time"),
            "cause": row.get("cause")}


def reservation_fields(app: Any) -> dict[str, Any]:
    """GET /api/reservations beside each implementer's slot: the ready queue
    (SYRD-539) and each implementer's assigned queue (SYRD-568)."""
    return {"pull_queue": pull_queue.status(app), "queues": serial_queues(app)}


def serial_queues(app: Any) -> dict[str, list[dict[str, Any]]]:
    """Each implementer's assigned implementation work in the order it will be taken (SYRD-568).

    The board's own order (ticket_board.serial_queue): the active ticket, then
    the tickets that can start, then the blocked ones. Empty on a board older
    than the queue.
    """
    with app._pg_connect() as conn:
        present = conn.execute("SELECT to_regprocedure('ticket_board.serial_queue()') IS NOT NULL AS present").fetchone()
        if not (present["present"] if isinstance(present, dict) else present[0]):
            return {}
        rows = conn.execute(
            "SELECT implementer, ticket_id, state, queue_position, active, waiting_on FROM ticket_board.serial_queue()"
        ).fetchall()
    queues: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        queues.setdefault(str(row["implementer"]), []).append({
            "ticket": str(row["ticket_id"]), "state": str(row["state"]), "position": int(row["queue_position"]),
            "active": bool(row["active"]), "waiting_on": [str(t) for t in row["waiting_on"] or []],
        })
    return queues


def context_recovery(app: Any, role: str) -> dict[str, Any]:
    """GET /api/context-recovery/<role>: what a launch of the role must resume (SYRD-626)."""
    return context_continuation.recovery(app, role)


def reminder_snoozes(app: Any) -> list[dict[str, Any]]:
    return reminder_snooze.batches(app)


def execution_lease_status(app: Any, query: dict[str, list[str]]) -> dict[str, Any]:
    """SYRD-616: GET /api/execution-leases[?role=R&all=1], read-only."""
    return execution_lease_ops.status(app, role=(query.get("role") or [""])[0],
                                      include_ended=(query.get("all") or [""])[0] in ("1", "true"))


def provider_hold_status(app: Any) -> dict[str, Any]:
    """SYRD-644: GET /api/provider-holds, read-only."""
    return provider_hold_ops.status(app)


def cohort_status(app: Any) -> dict[str, Any]:
    """SYRD-628: GET /api/cohorts, read-only."""
    return cohort_ops.status(app)


#: Read-only routes answered from here: the path, and what answers it from the app and the query string.
READ_ROUTES = {
    "/api/cohorts": lambda app, _query: cohort_status(app),  # SYRD-628
    "/api/provider-holds": lambda app, _query: provider_hold_status(app),  # SYRD-644
    provider_fallback.PATH: provider_fallback.status,  # SYRD-1025: active runtime/model and fallback state, read-only
    user_events.PATH: user_events.read,  # SYRD-714: the phone bridge's read; changes nothing
    user_events.NOTICES_PATH: user_events.read_notices,  # SYRD-1018: Director's notify-user delivery status; read-only
    "/api/report-ancestry": lambda app, _query: report_ancestry_status(app),  # SYRD-721
    "/api/director-capacity": lambda app, _query: director_capacity_status(app),  # SYRD-728
    work_pause_ops.PATH: work_pause_ops.status,  # SYRD-756: the pause, read-only
    autonomous_mode_ops.PATH: autonomous_mode_ops.status,  # SYRD-1038: autonomous mode, read-only
    recovery_packet.PATH: recovery_packet.serve,  # SYRD-737: a safety hold's recovery packet, read-only
    break_glass.PATH: break_glass.status,  # SYRD-739: the newest break-glass grants, never a token
    plan_view.PATH: plan_view.status,  # SYRD-850: the plan gate's plan, read-only; none without the gate
    board_diagnostics.PATH: board_diagnostics.serve,  # SYRD-904: roles, listener, pending deliveries; nothing secret
    project_completion.PATH: project_completion.status,  # SYRD-924: the completed flag and the empty spell, read-only
    batch_testing_ops.PATH: batch_testing_ops.status,  # SYRD-1221: the record of test batches, read-only
    complexity_ops.PATH: complexity_ops.report,  # SYRD-1036: per-level complexity & token usage report, read-only
    complexity_ops.CATALOG_PATH: complexity_ops.catalog,  # SYRD-1037: searchable complexity catalog, read-only
    shared_allowance_ops.PATH: shared_allowance_ops.status,  # SYRD-1104: shares of the account's allowances, read-only
}
#: Posts that only root's own services on the host may make; each checks that itself, from the kernel.
ROOT_ROUTES = {
    user_events.DELIVERY_PATH: user_events.record_delivery,  # SYRD-1018: the phone bridge's delivery status
    shared_allowance_ops.PATH: shared_allowance_ops.record,  # SYRD-1104: the answers to this board's asks
}


def director_capacity_status(app: Any) -> dict[str, Any]:
    """SYRD-728: the Director's capacity alert, if one stands, and its open episode; read-only."""
    from . import director_capacity

    return director_capacity.status(app)


def report_ancestry_status(app: Any) -> dict[str, Any]:
    """SYRD-721: where this board's project can file reports, read-only, as the board page shows it. The board service
    reads no tenant file, so each credential is as root's records say it was issued; never a token."""
    from . import report_ancestry

    return report_ancestry.describe(str(getattr(app, "project", "")), directory=report_ancestry.registry_dir(),
                                    from_records=True,
                                    ask=lambda url: report_ancestry.ask_identity(url, timeout=2.0))


def board_stall_status(app: Any) -> dict[str, Any]:
    """SYRD-637: the board stall alert's state, read-only."""
    from . import board_stall

    return board_stall.status(app)
