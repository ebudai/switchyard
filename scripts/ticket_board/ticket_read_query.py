"""Read-only ticket row selection for the board's list and detail views.

The caller supplies its existing PostgreSQL connection. This query reads the
workflow and ticket rows in that transaction; it never creates one or writes.
"""

from __future__ import annotations

from typing import Any


def select_ticket_rows(conn: Any, ticket_id: str | None = None) -> list[dict[str, Any]]:
    where = "WHERE t.id = %s" if ticket_id is not None else ""
    params = (ticket_id,) if ticket_id is not None else ()
    from .workflow_config import read_configuration
    workflow = read_configuration(conn)
    configured = workflow is not None
    owner_sql = "ticket_board.transition_target_role(scoped.state, scoped.assignee)" if configured else """CASE
            WHEN scoped.state = 'in_progress' THEN NULLIF(scoped.assignee, 'unassigned')
            WHEN scoped.state IN ('analysis', 'dat', 'director_review') THEN 'director'
            WHEN scoped.state = 'inspection' THEN 'inspector'
            WHEN scoped.state = 'audit' THEN 'audit'
            ELSE NULL END"""
    if configured:
        # The persisted document has already passed workflow_config.validate,
        # but still quote stage names as data before embedding the compact
        # read-only scope. This avoids granting the board service execution
        # rights on Director-only workflow mutation helpers.
        active_stages = [
            str(stage["name"])
            for stage in workflow["stages"]
            if not stage["terminal"] and stage["kind"] != "draft"
        ]
        active_stage_sql = ", ".join(
            "'" + stage.replace("'", "''") + "'" for stage in active_stages
        ) or "NULL"
        scope_sql = f"scoped.state IN ({active_stage_sql})"
    else:
        scope_sql = "scoped.state IN ('analysis', 'in_progress', 'inspection', 'audit', 'dat', 'director_review')"
    # SYRD-537: a board older than the reminder snooze has nothing to call;
    # its tickets read as never snoozed rather than not at all.
    # SYRD-541's size review likewise.
    probe = conn.execute(
        "SELECT to_regprocedure('ticket_board.ticket_reminder_snooze(text,timestamptz)') IS NOT NULL AS snooze, "
        "to_regprocedure('ticket_board.ticket_size_review(text)') IS NOT NULL AS size_review, "
        "to_regprocedure('ticket_board.serial_queue()') IS NOT NULL AS serial_queue, "
        "to_regprocedure('ticket_board.ticket_privileged_jobs(text)') IS NOT NULL AS privileged_jobs, "
        "to_regprocedure('ticket_board.ticket_routing(text)') IS NOT NULL AS routing, "
        "to_regprocedure('ticket_board.ticket_context_continuation(text)') IS NOT NULL AS continuation, "
        "to_regprocedure('ticket_board.ticket_uat(text)') IS NOT NULL AS uat, "
        "to_regprocedure('ticket_board.user_wait_status(text)') IS NOT NULL AS user_wait, "
        "to_regprocedure('ticket_board.audit_return_status(text)') IS NOT NULL AS audit_return, "
        "to_regprocedure('ticket_board.ticket_provider_record(text)') IS NOT NULL AS provider_record, "
        "to_regprocedure('ticket_board.ticket_complexity_status(text)') IS NOT NULL AS complexity, "
        "to_regprocedure('ticket_board.ticket_size_status(text)') IS NOT NULL AS size, "
        "to_regprocedure('ticket_board.ticket_test_time(text)') IS NOT NULL AS test_time, "
        "to_regprocedure('ticket_board.ticket_cause_status(text)') IS NOT NULL AS cause"
    ).fetchone()
    present = (dict(probe) if isinstance(probe, dict)
               else {"snooze": probe[0], "size_review": probe[1], "serial_queue": probe[2],
                     "privileged_jobs": probe[3], "routing": probe[4],
                     "continuation": len(probe) > 5 and probe[5], "uat": len(probe) > 6 and probe[6],
                     "user_wait": len(probe) > 7 and probe[7], "audit_return": len(probe) > 8 and probe[8],
                     "provider_record": len(probe) > 9 and probe[9],
                     "complexity": len(probe) > 10 and probe[10], "size": len(probe) > 11 and probe[11],
                     "test_time": len(probe) > 12 and probe[12], "cause": len(probe) > 13 and probe[13]}
               if probe is not None else {})
    snooze_sql = (
        "ticket_board.ticket_reminder_snooze(t.id, clock_timestamp())" if present.get("snooze") else "NULL::jsonb"
    )
    size_sql = "ticket_board.ticket_size_review(t.id)" if present.get("size_review") else "NULL::jsonb"
    # SYRD-113: root's privileged jobs for the ticket; none on an older board.
    jobs_sql = "ticket_board.ticket_privileged_jobs(t.id)" if present.get("privileged_jobs") else "'[]'::jsonb"
    # SYRD-626: whether its first hand-off continued a conversation, and why; none on an older board.
    continuation_sql = ("ticket_board.ticket_context_continuation(t.id)" if present.get("continuation")
                        else "NULL::jsonb")
    # SYRD-629: the User's UAT instructions and questions; none on an older board.
    uat_sql = "ticket_board.ticket_uat(t.id)" if present.get("uat") else "NULL::jsonb"
    # SYRD-662: a wait on the User, the Director's or not; asked only of a ticket that waits on somebody.
    user_wait_sql = ("CASE WHEN COALESCE(notification_state.awaiting_role, '') <> '' "
                     "THEN ticket_board.user_wait_status(t.id) END" if present.get("user_wait") else "NULL::jsonb")
    # SYRD-673: where Audit's kick-back would return it; asked only of a ticket in a stage that kick-back
    # leaves, which the subquery reads from the workflow once per query.
    # SYRD-850: the deliverable a ticket serves, or why it is unplanned; read only on a board running the plan gate.
    from .plan_view import scope_sql as plan_scope_sql

    audit_return_sql = ("CASE WHEN t.state = ANY(ARRAY(SELECT x->>'from' FROM jsonb_array_elements("
                        "ticket_board.declared_workflow()->'transitions') x WHERE ticket_board.audit_return_transition(x))) "
                        "THEN ticket_board.audit_return_status(t.id) END" if present.get("audit_return") else "NULL::jsonb")
    provider_record_sql = ("ticket_board.ticket_provider_record(t.id)" if present.get("provider_record") else "NULL::jsonb")
    complexity_sql = ("ticket_board.ticket_complexity_status(t.id)" if present.get("complexity") else "NULL::jsonb")
    ticket_size_sql = "ticket_board.ticket_size_status(t.id)" if present.get("size") else "NULL::jsonb"  # SYRD-1090
    # SYRD-1127: asked only of a ticket with a recorded run, so a board read does not call it once per ticket.
    test_time_sql = ("CASE WHEN EXISTS (SELECT 1 FROM ticket_board.ticket_test_runs r WHERE r.ticket_id = t.id) "
                     "THEN ticket_board.ticket_test_time(t.id) END" if present.get("test_time") else "NULL::jsonb")
    # SYRD-1232: asked only of a ticket with a cause or that caused one, as the test time is.
    cause_sql = ("CASE WHEN EXISTS (SELECT 1 FROM ticket_board.ticket_causes c WHERE c.ticket_id = t.id "
                 "OR c.cause_ticket_id = t.id) THEN ticket_board.ticket_cause_status(t.id) END"
                 if present.get("cause") else "NULL::jsonb")
    # SYRD-599: what Router classifies against, and the record of its decisions. Asked only of a
    # ticket Router holds or has decided, so a board read does not read the workflow once per ticket.
    routing_sql = ("CASE WHEN t.assignee = 'router' OR EXISTS (SELECT 1 FROM ticket_board.router_decisions d "
                   "WHERE d.ticket_id = t.id) THEN ticket_board.ticket_routing(t.id) END"
                   if present.get("routing") else "NULL::jsonb")
    # SYRD-568: each implementer's queue, read once per query. A board older
    # than the queue has none, and every ticket reads as not queued.
    queue_sql = (
        "SELECT DISTINCT ON (q.ticket_id) q.* FROM ticket_board.serial_queue() q ORDER BY q.ticket_id, q.active DESC"
        if present.get("serial_queue") else
        "SELECT NULL::text AS implementer, NULL::text AS ticket_id, NULL::text AS state, NULL::integer AS queue_position, "
        "NULL::boolean AS active, NULL::text[] AS waiting_on, NULL::text AS active_ticket WHERE false"
    )
    return conn.execute(
        f"""
WITH serial_queue AS ({queue_sql}),
notification_scope AS (
    SELECT
        scoped.id,
        scoped.state,
        scoped.ticket_number,
        scoped.manually_controlled,
        scoped.queued_for_assignee,
        scoped.queued_behind_ticket,
        notification_state.entered_current_state_at,
        greatest(
            notification_state.entered_current_state_at,
            (to_jsonb(notification_state)->>'current_assignment_at')::timestamptz
        ) AS assignment_entered_at,
        COALESCE(notification_state.awaiting_role, '') AS awaiting_role,
        {owner_sql} AS owner_role,
        -- SYRD-568: waiting in an implementer's queue is not anybody's current work.
        COALESCE(serial_queue.active, true) AS serial_active
    FROM ticket_board.tickets scoped
    LEFT JOIN ticket_board.ticket_notification_state notification_state
        ON notification_state.ticket_id = scoped.id
    LEFT JOIN serial_queue ON serial_queue.ticket_id = scoped.id
    WHERE {scope_sql}
),
notification_candidates AS (
    SELECT
        notification_scope.id,
        notification_scope.state,
        notification_scope.ticket_number,
        notification_scope.owner_role,
        notification_scope.entered_current_state_at,
        -- Delivery can legitimately be deferred while the assigned pane is
        -- busy. Current-work visibility therefore comes from durable workflow
        -- ownership and serial-focus state, never from a successful send.
        -- A logical role, not merely a non-NULL value. An ownerless stage
        -- resolves to NULL, but a stage that names an owner as the empty
        -- string would partition every such ticket together and highlight one
        -- of them for a role nobody is: the invariant is one ticket per role,
        -- so the row has to name a role (SYRD-72).
        NULLIF(notification_scope.owner_role, '') IS NOT NULL
            AND NOT notification_scope.manually_controlled
            AND notification_scope.awaiting_role = ''
            AND notification_scope.queued_for_assignee = ''
            AND notification_scope.queued_behind_ticket = ''
            AND notification_scope.serial_active
            AND NOT EXISTS (
                SELECT FROM ticket_board.ticket_blockers blocker
                WHERE blocker.ticket_id = notification_scope.id
                  AND NOT blocker.resolved
            )
            AS is_actionable_current,
        sent.last_sent_at AS active_work_notified_at,
        queued.attempts AS active_work_delivery_attempts,
        queued.last_error AS active_work_delivery_last_error,
        queued.held_for AS active_work_delivery_held_for,
        queued.dead_lettered_at AS active_work_delivery_dead_lettered_at,
        queued.terminal_reason AS active_work_delivery_terminal_reason,
        queued.next_attempt_at AS active_work_delivery_next_attempt_at,
        queued.id IS NOT NULL AS active_work_delivery_queued,
        unconfirmed.last_unconfirmed_at AS active_work_delivery_unconfirmed_at,
        unconfirmed.unconfirmed_reason AS active_work_delivery_unconfirmed_reason,
        owner_write.confirmed_at AS active_work_delivery_confirmed_at,
        dropped.last_dropped_at AS active_work_delivery_dropped_at,
        dropped.dropped_reason AS active_work_delivery_dropped_reason,
        drop_owner_write.confirmed_at AS active_work_delivery_dropped_confirmed_at
    FROM notification_scope
    -- The owner's live runtime registration: a send before it reached a provider
    -- that has since been replaced, not the one running now (SYRD-595).
    LEFT JOIN ticket_board.role_runtime_assignments live ON live.role = notification_scope.owner_role
    LEFT JOIN LATERAL (
        SELECT max(trace.ts) AS last_sent_at
        FROM ticket_board.notification_trace trace
        WHERE trace.ticket_id = notification_scope.id
          AND trace.target_role = notification_scope.owner_role
          AND trace.kind = 'transition'
          AND trace.event = 'send'
          AND trace.ticket_state_at_event = notification_scope.state
          -- This VISIT to the stage, not any earlier one: a ticket sent to Ops,
          -- routed back to analysis and returned to Ops must not report the
          -- first visit's send while the second notice is pending or dead
          -- (SYRD-264 Final Sign-Off). A legacy row with no recorded entry is
          -- not bounded rather than hidden.
          AND (notification_scope.entered_current_state_at IS NULL
               OR trace.ts >= notification_scope.entered_current_state_at)
          AND (live.registered_at IS NULL OR trace.ts >= live.registered_at)
    ) sent ON true
    -- The notice that has NOT been delivered, if there is one: acknowledged
    -- notices are deleted, so a remaining row for this owner and this stage is
    -- either still pending or dead-lettered. Without this the board showed a
    -- ticket as the owner's current work -- which MEFP-1 was -- and nothing at
    -- all about its notice having been dead-lettered (SYRD-264).
    LEFT JOIN LATERAL (
        SELECT q.id, q.attempts, q.last_error, q.dead_lettered_at, q.terminal_reason,
               q.next_attempt_at,
               -- What its pane was last held for (SYRD-1089); the queue says only 'pane busy'.
               CASE WHEN q.last_error = 'pane busy' THEN (
                   SELECT held.busy_reason FROM ticket_board.notification_trace held
                   WHERE held.notification_id = q.id AND held.event = 'gate_defer'
                   ORDER BY held.ts DESC, held.id DESC LIMIT 1) END AS held_for
        FROM ticket_board.ticket_notification_queue q
        WHERE q.ticket_id = notification_scope.id
          AND q.target_role = notification_scope.owner_role
          AND q.kind = 'transition'
          AND COALESCE(q.payload->>'new_state', q.payload->>'state') = notification_scope.state
          AND (notification_scope.entered_current_state_at IS NULL
               OR q.created_at >= notification_scope.entered_current_state_at)
        ORDER BY q.id DESC
        LIMIT 1
    ) queued ON true
    -- Sent, and never seen to arrive: the recipient's own hooks recorded no
    -- turn afterwards, or there was no hook record to read. Not a send, so it
    -- cannot read as delivered -- which is how MEFP-1's Final Sign-Off notice
    -- was reported (SYRD-268). The latest one, with the listener's reason.
    -- A send that reached only a runtime since replaced is the same: nothing says
    -- the provider running now has it (SYRD-595).
    LEFT JOIN LATERAL (
        SELECT trace.ts AS last_unconfirmed_at,
               CASE WHEN trace.event = 'send' THEN 'sent_to_retired_runtime' ELSE trace.busy_reason END
                   AS unconfirmed_reason
        FROM ticket_board.notification_trace trace
        WHERE trace.ticket_id = notification_scope.id
          AND trace.target_role = notification_scope.owner_role
          AND trace.kind = 'transition'
          AND (trace.event = 'send_unconfirmed'
               OR (trace.event = 'send' AND trace.ts < live.registered_at))
          AND trace.ticket_state_at_event = notification_scope.state
          AND (notification_scope.entered_current_state_at IS NULL
               OR trace.ts >= notification_scope.entered_current_state_at)
        ORDER BY trace.ts DESC
        LIMIT 1
    ) unconfirmed ON true
    -- ... until the owner writes on the ticket itself: then it has the work, whichever provider was sent it. On
    -- pie, PIE-17 read "sent to retired runtime" a day after Ops took it, through Ops' own review request
    -- (SYRD-697).
    LEFT JOIN LATERAL (
        SELECT min(c.ts) AS confirmed_at
        FROM ticket_board.ticket_comments c
        WHERE c.ticket_id = notification_scope.id
          AND c.who = notification_scope.owner_role
          AND c.ts > unconfirmed.last_unconfirmed_at
    ) owner_write ON true
    -- SYRD-1299: a transition handoff dropped by the listener for this owner in
    -- this visit, when nothing was delivered or queued since. Reported as
    -- "dropped" with the reason unless the owner acted on the ticket afterwards.
    LEFT JOIN LATERAL (
        SELECT trace.ts AS last_dropped_at,
               trace.busy_reason AS dropped_reason
        FROM ticket_board.notification_trace trace
        WHERE trace.ticket_id = notification_scope.id
          AND trace.target_role = notification_scope.owner_role
          AND trace.kind = 'transition'
          AND trace.event = 'drop'
          AND trace.ticket_state_at_event = notification_scope.state
          AND (notification_scope.assignment_entered_at IS NULL
               OR trace.ts >= notification_scope.assignment_entered_at)
        ORDER BY trace.ts DESC, trace.id DESC
        LIMIT 1
    ) dropped ON true
    LEFT JOIN LATERAL (
        SELECT min(c.ts) AS confirmed_at
        FROM ticket_board.ticket_comments c
        WHERE c.ticket_id = notification_scope.id
          AND c.who = notification_scope.owner_role
          AND c.ts > dropped.last_dropped_at
    ) drop_owner_write ON true
),
active_work AS (
    SELECT
        notification_candidates.id,
        notification_candidates.owner_role,
        notification_candidates.active_work_notified_at,
        notification_candidates.active_work_delivery_attempts,
        notification_candidates.active_work_delivery_last_error,
        notification_candidates.active_work_delivery_held_for,
        notification_candidates.active_work_delivery_dead_lettered_at,
        notification_candidates.active_work_delivery_terminal_reason,
        notification_candidates.active_work_delivery_next_attempt_at,
        notification_candidates.active_work_delivery_queued,
        notification_candidates.active_work_delivery_unconfirmed_at,
        notification_candidates.active_work_delivery_unconfirmed_reason,
        notification_candidates.active_work_delivery_confirmed_at,
        notification_candidates.active_work_delivery_dropped_at,
        notification_candidates.active_work_delivery_dropped_reason,
        notification_candidates.active_work_delivery_dropped_confirmed_at,
        -- There is exactly one visible current ticket per logical owner. The
        -- send timestamp remains separate evidence and does not rank work.
        notification_candidates.is_actionable_current
            AND row_number() OVER (
                PARTITION BY notification_candidates.owner_role
                ORDER BY notification_candidates.is_actionable_current DESC,
                    notification_candidates.entered_current_state_at NULLS LAST,
                    notification_candidates.ticket_number
            ) = 1 AS active_work_highlight
    FROM notification_candidates
)
SELECT
    t.id,
    t.title,
    t.body,
    t.state,
    t.assignee,
    t.parent_id,
    t.origin_project,
    t.external_source_ref,
    t.blocked_reason,
    t.queued_for_assignee,
    t.queued_behind_ticket,
    t.implementation,
    t.audit_prompt,
    t.audit_signoff,
    t.needs_audit,
    t.needs_inspection,
    t.inspector_signoff,
    t.needs_user_signoff,
    t.user_signoff,
    t.regression,
    t.manually_controlled,
    t.commit_hash,
    t.commit_exempt,
    COALESCE(to_jsonb(t)->'workflow_flags', '{{}}'::jsonb) AS workflow_flags,
    t.created_text,
    t.updated_text,
    active_work.owner_role AS active_work_owner_role,
    active_work.active_work_notified_at,
    active_work.active_work_delivery_attempts,
    active_work.active_work_delivery_last_error,
    active_work.active_work_delivery_held_for,
    active_work.active_work_delivery_dead_lettered_at,
    active_work.active_work_delivery_terminal_reason,
    active_work.active_work_delivery_next_attempt_at,
    COALESCE(active_work.active_work_delivery_queued, false) AS active_work_delivery_queued,
    active_work.active_work_delivery_unconfirmed_at,
    active_work.active_work_delivery_unconfirmed_reason,
    active_work.active_work_delivery_confirmed_at,
    active_work.active_work_delivery_dropped_at,
    active_work.active_work_delivery_dropped_reason,
    active_work.active_work_delivery_dropped_confirmed_at,
    COALESCE(active_work.active_work_highlight, false) AS active_work_highlight,
    COALESCE(notification_state.awaiting_role, '') AS awaiting_role,
    {snooze_sql} AS reminder_snooze,
    {size_sql} AS size_review,
    {jobs_sql} AS privileged_jobs,
    {routing_sql} AS routing,
    {continuation_sql} AS context_continuation,
    {uat_sql} AS uat,
    {user_wait_sql} AS user_wait,
    {audit_return_sql} AS audit_return,
    {plan_scope_sql(workflow)} AS plan_scope,
    {provider_record_sql} AS provider_record,
    {complexity_sql} AS complexity,
    {ticket_size_sql} AS size,
    {test_time_sql} AS test_time,
    {cause_sql} AS cause,
    COALESCE(
        (SELECT array_agg(b.blocker_ticket_id ORDER BY b.position)
         FROM ticket_board.ticket_blockers b
         WHERE b.ticket_id = t.id
           AND NOT b.resolved),
        ARRAY[]::text[]
    ) AS blocked_by,
    COALESCE(
        (SELECT jsonb_agg(jsonb_build_object('id', b.blocker_ticket_id, 'resolved', b.resolved) ORDER BY b.position)
         FROM ticket_board.ticket_blockers b
         WHERE b.ticket_id = t.id),
        '[]'::jsonb
    ) AS blockers,
    COALESCE(
        (SELECT jsonb_agg(jsonb_build_object('who', c.who, 'text', c.text, 'ts', c.ts_text, 'urgent', c.urgent) ORDER BY c.position)
         FROM ticket_board.ticket_comments c
         WHERE c.ticket_id = t.id),
        '[]'::jsonb
    ) AS comments,
    COALESCE(
        (SELECT jsonb_agg(jsonb_build_object('path', a.path, 'metadata', a.metadata) ORDER BY a.position)
         FROM ticket_board.ticket_attachments a
         WHERE a.ticket_id = t.id),
        '[]'::jsonb
    ) AS screenshots,
    -- SYRD-568: where the ticket stands in its implementer's queue, if it is in one.
    CASE WHEN serial_queue.ticket_id IS NULL THEN NULL ELSE jsonb_build_object(
        'implementer', serial_queue.implementer, 'position', serial_queue.queue_position,
        'active', serial_queue.active, 'waiting_on', to_jsonb(serial_queue.waiting_on),
        'active_ticket', serial_queue.active_ticket) END AS serial_queue
FROM ticket_board.tickets t
LEFT JOIN active_work ON active_work.id = t.id
LEFT JOIN serial_queue ON serial_queue.ticket_id = t.id
LEFT JOIN ticket_board.ticket_notification_state notification_state
    ON notification_state.ticket_id = t.id
{where}
ORDER BY t.ticket_number
;
""",
        params,
    ).fetchall()
