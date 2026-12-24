-- SYRD-1105: an owner the board is already prompting about an unresolved turn is not nudged too (SYRD-595).
--
-- SYRD-962 sent the idle nudge to the owner. role_stall_notice_is_current refused `nudge` only to the Director, so an
-- owner with an open stall episode got a repair prompt, then a nudge, then another prompt -- and was still nudged after
-- the Director was told nothing more would be sent to it. Now, for the ticket the owner is being prompted about:
--   * role_stall_notice_is_current refuses the owner's nudge, in both phases;
--   * both producers skip it, so its nudge interval and count are not spent, and it comes when due once that is over;
--   * one queued before the prompting began gives back what queuing it spent when it is discarded.
-- schema.sql carries the same.

-- SYRD-1105: whether the board is already prompting this role about an unresolved turn on this ticket -- an open stall
-- episode it owns, in either phase, or its repair prompt on the way (this round's, as delivery reads it). Such an owner
-- is sent no idle nudge beside it (SYRD-595).
CREATE OR REPLACE FUNCTION ticket_board.owner_stall_prompting(p_ticket_id text, p_role text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.role_stall_episodes e
                   WHERE e.ticket_id = p_ticket_id AND e.owner_role = p_role AND e.closed_at IS NULL)
        OR EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                   LEFT JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = q.ticket_id
                   WHERE q.ticket_id = p_ticket_id AND q.target_role = p_role AND q.kind = 'unresolved_turn_repair'
                     AND q.dead_lettered_at IS NULL
                     AND q.created_at >= coalesce((to_jsonb(ns)->>'current_assignment_at')::timestamptz, q.created_at));
$$;
REVOKE ALL ON FUNCTION ticket_board.owner_stall_prompting(text, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.role_stall_notice_is_current(p_ticket_id text, p_target_role text, p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE
        -- Its episode still escalated, and nothing since what it saw (SYRD-675).
        WHEN p_payload->>'kind' = 'stall_escalation' THEN p_target_role = 'director'
             AND ticket_board.role_stall_escalation_stale_reason(p_payload, clock_timestamp()) IS NULL
        ELSE NOT coalesce((
            -- About a turn of a provider that has since been replaced: the one running now never had it.
            SELECT CASE p_payload->>'kind'
                WHEN 'unresolved_turn_repair' THEN CASE WHEN p_payload->>'turn_id' ~ '^\d{4}-\d\d-\d\d[T ]'
                    THEN (p_payload->>'turn_id')::timestamptz < a.registered_at ELSE false END
                WHEN 'capacity_retry' THEN (
                    SELECT max((f->>'observed_at')::timestamptz) < a.registered_at
                    FROM ticket_board.provider_capacity_episodes ce, jsonb_array_elements(ce.failures) f
                    WHERE ce.id::text = p_payload->>'episode')
                ELSE false END
            FROM ticket_board.role_runtime_assignments a WHERE a.role = p_target_role), false)
        -- The owner's repair prompt on its way is the owner's turn to be told, episode or not yet. Not the
        -- handoff about that prompt itself (unresolved_turn): it comes a grace later, and only when the prompt
        -- is still not delivered, or was not answered (SYRD-584).
        AND NOT (p_target_role = 'director'
                 AND p_payload->>'kind' IN ('nudge', 'escalation')
                 AND coalesce(p_payload->>'reason', '') <> 'permission_prompt'
                 AND EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                             LEFT JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = q.ticket_id
                             WHERE q.ticket_id = p_ticket_id AND q.kind = 'unresolved_turn_repair'
                               AND q.dead_lettered_at IS NULL
                               -- In this round: an earlier round's is never delivered (SYRD-527). to_jsonb keeps
                               -- a board without the SYRD-514 column readable: no column, no bound.
                               AND q.created_at >= coalesce((to_jsonb(ns)->>'current_assignment_at')::timestamptz,
                                                            q.created_at)))
        -- Nor the owner's idle nudge beside that prompt, or during its episode (SYRD-1105).
        AND NOT (p_payload->>'kind' = 'nudge' AND ticket_board.owner_stall_prompting(p_ticket_id, p_target_role))
        AND NOT EXISTS (
            SELECT FROM ticket_board.role_stall_episodes e
            WHERE e.ticket_id = p_ticket_id AND e.closed_at IS NULL
              AND (
                  -- Never the Director's other stall notices about it: before the escalation the owner is the
                  -- one being told, and after it the escalation is the one message.
                  (p_target_role = 'director'
                   AND p_payload->>'kind' IN ('unresolved_turn', 'nudge', 'escalation')
                   AND coalesce(p_payload->>'reason', '') <> 'permission_prompt')
                  -- The owner's repair prompt is the attempt; its other automatic reminder is not another one,
                  -- and a phase allows only so many.
                  OR (p_target_role = e.owner_role AND e.phase = 'role' AND p_payload->>'kind' = 'idle_reminder')
                  OR (p_target_role = e.owner_role AND e.phase = 'role' AND p_payload->>'kind' = 'unresolved_turn_repair'
                      AND (SELECT count(DISTINCT tr.notification_id) FROM ticket_board.notification_trace tr
                           WHERE tr.ticket_id = e.ticket_id AND tr.target_role = e.owner_role
                             AND tr.kind = 'unresolved_turn_repair' AND tr.event IN ('send', 'send_unconfirmed')
                             AND tr.ts >= e.phase_started_at) >= e.max_attempts)
                  -- Escalated: no automatic prompt to the owner until the Director hands it back.
                  OR (p_target_role = e.owner_role AND e.phase = 'director'
                      AND p_payload->>'kind' IN ('unresolved_turn_repair', 'idle_reminder', 'capacity_retry'))
              ))
    END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.notify_due_nudges(
    p_now timestamptz DEFAULT clock_timestamp(),
    p_cadence interval DEFAULT interval '30 minutes',
    p_escalate_after integer DEFAULT 3
)
RETURNS integer
LANGUAGE plpgsql
VOLATILE
AS $$
DECLARE
    candidate record;
    delivered_count integer := 0;
    target_role text;
    payload jsonb;
BEGIN
    FOR candidate IN
        SELECT DISTINCT ON (candidates.owner_role)
            candidates.id,
            candidates.title,
            candidates.state,
            candidates.assignee,
            candidates.ticket_number,
            candidates.last_activity_at,
            candidates.entered_current_state_at,
            candidates.last_nudged_at,
            candidates.nudge_count,
            candidates.dedupe_key,
            candidates.owner_role,
            candidates.target_role,
            candidates.owner_nudge
        FROM (
            SELECT
                t.id,
                t.title,
                t.state,
                t.assignee,
                t.ticket_number,
                ns.last_activity_at,
                ns.entered_current_state_at,
                ns.last_nudged_at,
                ns.nudge_count,
                -- SYRD-962 (Audit's kick-back): the backstop's nudge about an owner's ticket follows the idle-stall
                -- nudge to the owner -- same target, dedupe and text. The listener delivers it only to an idle pane
                -- with an empty composer, so a wedged pane holds it; the PRIORITY escalation it counts toward stays
                -- the Director's. Addressed to the Director it was dropped with nobody told, and spent the owner's
                -- cadence besides.
                'nudge:' || t.id || ':' || ticket_board.nudge_target_role(t.state, t.assignee) AS dedupe_key,
                ticket_board.nudge_target_role(t.state, t.assignee) AS owner_role,
                ticket_board.nudge_target_role(t.state, t.assignee) AS target_role,
                true AS owner_nudge,
                CASE t.state
                    WHEN 'inspection' THEN 2
                    WHEN 'audit' THEN 4
                    WHEN 'dat' THEN 5
                    WHEN 'director_review' THEN 5
                    ELSE 5
                END AS priority
            FROM ticket_board.tickets t
            JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
            WHERE NOT ticket_board.ticket_reminders_snoozed(t.id, p_now)  -- SYRD-537
              AND (CASE WHEN ticket_board.declared_workflow() IS NULL THEN t.state IN ('inspection', 'audit', 'dat', 'director_review') ELSE ticket_board.transition_target_role(t.state,t.assignee) IS NOT NULL AND NOT (SELECT is_terminal FROM ticket_board.workflow_stages WHERE name=t.state) END)
              AND NOT t.manually_controlled
              AND ticket_board.nudge_target_role(t.state, t.assignee) IS NOT NULL
              AND ticket_board.unpaused_since(ns.entered_current_state_at, p_now) <= p_now - p_cadence
              AND (ns.last_nudged_at IS NULL OR ticket_board.unpaused_since(ns.last_nudged_at, p_now) <= p_now - p_cadence)
              AND NOT EXISTS (
                  SELECT 1
                  FROM ticket_board.ticket_blockers tb
                  LEFT JOIN ticket_board.tickets blocker ON blocker.id = tb.blocker_ticket_id
                  WHERE tb.ticket_id = t.id
                    AND (blocker.id IS NULL OR blocker.state NOT IN ('done', 'cancelled'))
              )
              AND NOT ticket_board.ticket_awaiting_role_is_active(
                  ns.awaiting_role,
                  ns.awaiting_since_at,
                  p_now
              )
              -- A durable capacity wait is not unattended work. While the
              -- reservation this ticket names still holds that implementer, the
              -- director cannot legally route it into that lane, so "advance it
              -- or hand it off" asks for something the board itself refuses. The
              -- backlog guard beside this one answers the same question for a
              -- ticket whose own assignee is the reserved implementer; a
              -- declarative queue destination is usually analysis/director, so
              -- only the durable fields know what it is waiting for (SYRD-109).
              AND NOT ticket_board.ticket_serial_focus_reservation_is_current(
                  t.id,
                  t.queued_for_assignee,
                  t.queued_behind_ticket
              )
              AND NOT ticket_board.notification_delivery_in_backoff(
                  t.id,
                  ticket_board.nudge_target_role(t.state, t.assignee),
                  p_now,
                  p_cadence
              )
              AND NOT ticket_board.notification_delivery_in_backoff(
                  t.id,
                  'director',
                  p_now,
                  p_cadence
              )
              AND NOT ticket_board.nudge_owner_held(ticket_board.nudge_target_role(t.state, t.assignee), p_now)  -- SYRD-974
              AND NOT ticket_board.owner_stall_prompting(t.id, ticket_board.nudge_target_role(t.state, t.assignee))  -- SYRD-1105
              -- SYRD-962: and, as there, not on top of a resume notice within a cadence of it.
              AND NOT EXISTS (
                  SELECT 1 FROM ticket_board.work_pause_roles wr
                   WHERE wr.role = ticket_board.nudge_target_role(t.state, t.assignee)
                     AND wr.resumed_notice_at > p_now - p_cadence
              )

            UNION ALL

            SELECT
                t.id,
                t.title,
                t.state,
                t.assignee,
                t.ticket_number,
                ns.last_activity_at,
                ns.entered_current_state_at,
                ns.last_nudged_at,
                ns.nudge_count,
                'nudge:' || t.id || ':director' AS dedupe_key,
                'director' AS owner_role,
                'director' AS target_role,
                false AS owner_nudge,
                CASE t.state
                    WHEN 'analysis' THEN 0
                    WHEN 'backlog' THEN 6
                    ELSE 7
                END AS priority
            FROM ticket_board.tickets t
            JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
            WHERE NOT ticket_board.ticket_reminders_snoozed(t.id, p_now)  -- SYRD-537
              AND (
                    (
                        t.state = 'analysis'
                        AND NOT t.manually_controlled
                        AND NOT ticket_board.ticket_can_auto_advance_analysis(
                            t.state,
                            t.assignee,
                            t.implementation,
                            t.manually_controlled,
                            t.id
                        )
                    )
                    OR (
                        t.state = 'backlog'
                        AND t.assignee <> 'unassigned'
                        AND NOT t.parked
                        AND NOT ticket_board.ticket_is_queued_for_reserved_implementer(
                            t.id,
                            t.state,
                            t.assignee,
                            t.parked,
                            t.manually_controlled
                        )
                    )
                )
              AND ticket_board.unpaused_since(ns.entered_current_state_at, p_now) <= p_now - p_cadence
              AND (ns.last_nudged_at IS NULL OR ticket_board.unpaused_since(ns.last_nudged_at, p_now) <= p_now - p_cadence)
              AND NOT EXISTS (
                  SELECT 1
                  FROM ticket_board.ticket_blockers tb
                  LEFT JOIN ticket_board.tickets blocker ON blocker.id = tb.blocker_ticket_id
                  WHERE tb.ticket_id = t.id
                    AND (blocker.id IS NULL OR blocker.state NOT IN ('done', 'cancelled'))
              )
              -- A durable capacity wait is not unattended work. While the
              -- reservation this ticket names still holds that implementer, the
              -- director cannot legally route it into that lane, so "advance it
              -- or hand it off" asks for something the board itself refuses. The
              -- backlog guard beside this one answers the same question for a
              -- ticket whose own assignee is the reserved implementer; a
              -- declarative queue destination is usually analysis/director, so
              -- only the durable fields know what it is waiting for (SYRD-109).
              AND NOT ticket_board.ticket_serial_focus_reservation_is_current(
                  t.id,
                  t.queued_for_assignee,
                  t.queued_behind_ticket
              )
              AND NOT ticket_board.notification_delivery_in_backoff(t.id, 'director', p_now, p_cadence)
        ) AS candidates
        ORDER BY candidates.owner_role,
            candidates.priority,
            candidates.ticket_number
    LOOP
        target_role := candidate.target_role;
        IF candidate.nudge_count >= p_escalate_after
           AND candidate.last_nudged_at IS NOT NULL
           AND candidate.last_activity_at <= candidate.last_nudged_at THEN
            target_role := 'director';
            payload := jsonb_build_object(
                'kind', 'escalation',
                'id', candidate.id,
                'title', candidate.title,
                'target_role', target_role,
                'message', 'PRIORITY ' || candidate.id || ' -- ' || candidate.title || ' appears stuck for ' || candidate.assignee || '; check/reassign'
            );
        ELSE
            payload := jsonb_build_object(
                'kind', 'nudge',
                'spent', jsonb_build_object('at', p_now, 'last_nudged_at', candidate.last_nudged_at,
                                            'nudge_count', candidate.nudge_count),
                'id', candidate.id,
                'title', candidate.title,
                'state', candidate.state,
                'assignee', candidate.assignee,
                'target_role', target_role,
                'message', CASE WHEN candidate.owner_nudge
                                THEN ticket_board.owner_nudge_message(candidate.id, candidate.title, candidate.state)
                                ELSE ticket_board.nudge_message(candidate.id, candidate.title, candidate.state,
                                                                candidate.assignee) END
            );
            RAISE WARNING 'wedged-pane nudge backstop fired for % targeting % (%s since transition)',
                candidate.id,
                target_role,
                floor(extract(epoch FROM p_now - candidate.entered_current_state_at))::integer || 's';
        END IF;

        PERFORM ticket_board.enqueue_notification(
            candidate.id,
            (payload ->> 'kind'),
            target_role,
            (payload ->> 'message'),
            payload,
            CASE
                WHEN (payload ->> 'kind') = 'escalation' THEN 'escalation:' || candidate.id || ':' || target_role
                ELSE candidate.dedupe_key
            END
        );
        UPDATE ticket_board.ticket_notification_state
        SET last_nudged_at = p_now,
            nudge_count = CASE
                WHEN candidate.last_activity_at > coalesce(candidate.last_nudged_at, '-infinity'::timestamptz) THEN 1
                ELSE nudge_count + 1
            END
        WHERE ticket_id = candidate.id;
        delivered_count := delivered_count + 1;
    END LOOP;

    RETURN delivered_count;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.notify_idle_stall_nudges(
    p_idle_since_by_role jsonb,
    p_now timestamptz DEFAULT clock_timestamp(),
    p_grace interval DEFAULT interval '45 seconds',
    p_cadence interval DEFAULT interval '30 minutes',
    p_escalate_after integer DEFAULT 2,
    p_work_observed_at_by_role jsonb DEFAULT '{}'::jsonb
)
RETURNS integer
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    candidate record;
    delivered_count integer := 0;
    target_role text;
    payload jsonb;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('notify_idle_stall_nudges');

    p_idle_since_by_role := coalesce(p_idle_since_by_role, '{}'::jsonb);
    p_work_observed_at_by_role := coalesce(p_work_observed_at_by_role, '{}'::jsonb);

    IF p_idle_since_by_role = '{}'::jsonb THEN
        RETURN 0;
    END IF;

    FOR candidate IN
        SELECT DISTINCT ON (candidates.owner_role)
            candidates.id,
            candidates.title,
            candidates.state,
            candidates.assignee,
            candidates.ticket_number,
            candidates.last_activity_at,
            candidates.entered_current_state_at,
            candidates.idle_since_at,
            candidates.last_nudged_at,
            candidates.nudge_count,
            candidates.work_observed_at,
            candidates.dedupe_key,
            candidates.owner_role,
            candidates.target_role,
            candidates.owner_nudge
        FROM (
            SELECT
                t.id,
                t.title,
                t.state,
                t.assignee,
                t.ticket_number,
                ns.last_activity_at,
                ns.entered_current_state_at,
                (p_idle_since_by_role ->> ticket_board.nudge_target_role(t.state, t.assignee))::timestamptz AS idle_since_at,
                ns.last_nudged_at,
                ns.nudge_count,
                CASE
                    WHEN p_work_observed_at_by_role ? ticket_board.nudge_target_role(t.state, t.assignee)
                        THEN (p_work_observed_at_by_role ->> ticket_board.nudge_target_role(t.state, t.assignee))::timestamptz
                    ELSE NULL
                END AS work_observed_at,
                -- SYRD-962 (the User, 2026-12-02: "Remind the role"): the idle owner's own pane is nudged; the Director
                -- gets only the PRIORITY escalation below, once the nudges go unanswered.
                'nudge:' || t.id || ':' || ticket_board.nudge_target_role(t.state, t.assignee) AS dedupe_key,
                ticket_board.nudge_target_role(t.state, t.assignee) AS owner_role,
                ticket_board.nudge_target_role(t.state, t.assignee) AS target_role,
                true AS owner_nudge,
                CASE t.state
                    WHEN 'inspection' THEN 2
                    WHEN 'audit' THEN 4
                    WHEN 'dat' THEN 5
                    ELSE 5
                END AS priority
            FROM ticket_board.tickets t
            JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
            WHERE NOT ticket_board.ticket_reminders_snoozed(t.id, p_now)  -- SYRD-537
              AND (CASE WHEN ticket_board.declared_workflow() IS NULL THEN t.state IN ('in_progress', 'inspection', 'audit', 'dat') ELSE ticket_board.transition_target_role(t.state,t.assignee) IS NOT NULL AND NOT (SELECT is_terminal FROM ticket_board.workflow_stages WHERE name=t.state) END)
              AND NOT t.manually_controlled
              AND ticket_board.nudge_target_role(t.state, t.assignee) IS NOT NULL
              AND p_idle_since_by_role ? ticket_board.nudge_target_role(t.state, t.assignee)
              AND ticket_board.unpaused_since(greatest(
                    ns.entered_current_state_at,
                    (p_idle_since_by_role ->> ticket_board.nudge_target_role(t.state, t.assignee))::timestamptz
                  ), p_now) <= p_now - p_grace
              AND (ns.last_nudged_at IS NULL OR ticket_board.unpaused_since(ns.last_nudged_at, p_now) <= p_now - p_cadence)
              AND NOT EXISTS (
                  SELECT 1
                  FROM ticket_board.ticket_blockers tb
                  LEFT JOIN ticket_board.tickets blocker ON blocker.id = tb.blocker_ticket_id
                  WHERE tb.ticket_id = t.id
                    AND (blocker.id IS NULL OR blocker.state NOT IN ('done', 'cancelled'))
              )
              AND NOT ticket_board.ticket_awaiting_role_is_active(
                  ns.awaiting_role,
                  ns.awaiting_since_at,
                  p_now
              )
              -- A durable capacity wait is not unattended work. While the
              -- reservation this ticket names still holds that implementer, the
              -- director cannot legally route it into that lane, so "advance it
              -- or hand it off" asks for something the board itself refuses. The
              -- backlog guard beside this one answers the same question for a
              -- ticket whose own assignee is the reserved implementer; a
              -- declarative queue destination is usually analysis/director, so
              -- only the durable fields know what it is waiting for (SYRD-109).
              AND NOT ticket_board.ticket_serial_focus_reservation_is_current(
                  t.id,
                  t.queued_for_assignee,
                  t.queued_behind_ticket
              )
              AND NOT ticket_board.notification_delivery_in_backoff(
                  t.id,
                  ticket_board.nudge_target_role(t.state, t.assignee),
                  p_now,
                  p_cadence
              )
              AND NOT ticket_board.notification_delivery_in_backoff(
                  t.id,
                  'director',
                  p_now,
                  p_cadence
              )
              AND NOT ticket_board.nudge_owner_held(ticket_board.nudge_target_role(t.state, t.assignee), p_now)  -- SYRD-974
              AND NOT ticket_board.owner_stall_prompting(t.id, ticket_board.nudge_target_role(t.state, t.assignee))  -- SYRD-1105
              -- SYRD-962: a role a resume told to carry on (SYRD-951) is not nudged as well within a cadence of it.
              AND NOT EXISTS (
                  SELECT 1 FROM ticket_board.work_pause_roles wr
                   WHERE wr.role = ticket_board.nudge_target_role(t.state, t.assignee)
                     AND wr.resumed_notice_at > p_now - p_cadence
              )

            UNION ALL

            SELECT
                t.id,
                t.title,
                t.state,
                t.assignee,
                t.ticket_number,
                ns.last_activity_at,
                ns.entered_current_state_at,
                (p_idle_since_by_role ->> 'director')::timestamptz AS idle_since_at,
                ns.last_nudged_at,
                ns.nudge_count,
                CASE
                    WHEN p_work_observed_at_by_role ? 'director'
                        THEN (p_work_observed_at_by_role ->> 'director')::timestamptz
                    ELSE NULL
                END AS work_observed_at,
                'nudge:' || t.id || ':director' AS dedupe_key,
                'director' AS owner_role,
                'director' AS target_role,
                false AS owner_nudge,
                CASE t.state
                    WHEN 'analysis' THEN 0
                    WHEN 'backlog' THEN 6
                    ELSE 7
                END AS priority
            FROM ticket_board.tickets t
            JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
            WHERE NOT ticket_board.ticket_reminders_snoozed(t.id, p_now)  -- SYRD-537
              AND (
                    (
                        t.state = 'analysis'
                        AND NOT t.manually_controlled
                        AND NOT ticket_board.ticket_can_auto_advance_analysis(
                            t.state,
                            t.assignee,
                            t.implementation,
                            t.manually_controlled,
                            t.id
                        )
                    )
                    OR (
                        t.state = 'backlog'
                        AND t.assignee <> 'unassigned'
                        AND NOT t.parked
                        AND NOT ticket_board.ticket_is_queued_for_reserved_implementer(
                            t.id,
                            t.state,
                            t.assignee,
                            t.parked,
                            t.manually_controlled
                        )
                    )
                )
              AND p_idle_since_by_role ? 'director'
              AND ticket_board.unpaused_since(greatest(ns.entered_current_state_at, (p_idle_since_by_role ->> 'director')::timestamptz), p_now) <= p_now - p_grace
              AND (ns.last_nudged_at IS NULL OR ticket_board.unpaused_since(ns.last_nudged_at, p_now) <= p_now - p_cadence)
              AND NOT EXISTS (
                  SELECT 1
                  FROM ticket_board.ticket_blockers tb
                  LEFT JOIN ticket_board.tickets blocker ON blocker.id = tb.blocker_ticket_id
                  WHERE tb.ticket_id = t.id
                    AND (blocker.id IS NULL OR blocker.state NOT IN ('done', 'cancelled'))
              )
              -- A durable capacity wait is not unattended work. While the
              -- reservation this ticket names still holds that implementer, the
              -- director cannot legally route it into that lane, so "advance it
              -- or hand it off" asks for something the board itself refuses. The
              -- backlog guard beside this one answers the same question for a
              -- ticket whose own assignee is the reserved implementer; a
              -- declarative queue destination is usually analysis/director, so
              -- only the durable fields know what it is waiting for (SYRD-109).
              AND NOT ticket_board.ticket_serial_focus_reservation_is_current(
                  t.id,
                  t.queued_for_assignee,
                  t.queued_behind_ticket
              )
              AND NOT ticket_board.notification_delivery_in_backoff(t.id, 'director', p_now, p_cadence)
        ) AS candidates
        ORDER BY candidates.owner_role,
            candidates.priority,
            candidates.ticket_number
    LOOP
        target_role := candidate.target_role;
        IF candidate.nudge_count >= p_escalate_after
           AND candidate.last_nudged_at IS NOT NULL
           AND candidate.last_activity_at <= candidate.last_nudged_at
           AND coalesce(candidate.work_observed_at, '-infinity'::timestamptz) <= candidate.last_nudged_at THEN
            target_role := 'director';
            payload := jsonb_build_object(
                'kind', 'escalation',
                'id', candidate.id,
                'title', candidate.title,
                'target_role', target_role,
                'message', 'PRIORITY ' || candidate.id || ' -- ' || candidate.title || ' appears stuck for ' || candidate.assignee || '; check/reassign'
            );
        ELSE
            payload := jsonb_build_object(
                'kind', 'nudge',
                'spent', jsonb_build_object('at', p_now, 'last_nudged_at', candidate.last_nudged_at,
                                            'nudge_count', candidate.nudge_count),
                'id', candidate.id,
                'title', candidate.title,
                'state', candidate.state,
                'assignee', candidate.assignee,
                'target_role', target_role,
                'message', CASE WHEN candidate.owner_nudge
                                THEN ticket_board.owner_nudge_message(candidate.id, candidate.title, candidate.state)
                                ELSE ticket_board.nudge_message(candidate.id, candidate.title, candidate.state,
                                                                candidate.assignee) END
            );
        END IF;

        PERFORM ticket_board.enqueue_notification(
            candidate.id,
            (payload ->> 'kind'),
            target_role,
            (payload ->> 'message'),
            payload,
            CASE
                WHEN (payload ->> 'kind') = 'escalation' THEN 'escalation:' || candidate.id || ':' || target_role
                ELSE candidate.dedupe_key
            END
        );
        UPDATE ticket_board.ticket_notification_state
        SET last_nudged_at = p_now,
            nudge_count = CASE
                WHEN greatest(
                    candidate.last_activity_at,
                    coalesce(candidate.work_observed_at, '-infinity'::timestamptz)
                ) > coalesce(candidate.last_nudged_at, '-infinity'::timestamptz) THEN 1
                ELSE nudge_count + 1
            END
        WHERE ticket_id = candidate.id;
        delivered_count := delivered_count + 1;
    END LOOP;

    RETURN delivered_count;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.discard_notification(
    p_notification_id bigint,
    p_reason text
)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('discard_notification');
    IF btrim(coalesce(p_reason, '')) = '' THEN
        RAISE EXCEPTION 'discard_notification requires a non-empty reason';
    END IF;
    IF ticket_board.notification_delivery_superseded(p_notification_id, 'discard_superseded') THEN
        RETURN;
    END IF;

    -- Removes a queued notification that was never delivered, WITHOUT the
    -- delivery accounting in ack_notification. That function bumps
    -- ticket_notification_state.idle_reminder_count for an idle_reminder, and
    -- notify_idle_turn_end_nudges reads idle_reminder_count >= 1 on a
    -- non-director owner as "already reminded", switching the next wave to an
    -- escalation addressed to the director. Acking a reminder that was
    -- suppressed because its owner is working would therefore tell the director
    -- the owner was reminded and ignored it, when nothing was ever delivered
    -- (SYRD-32).
    PERFORM ticket_board.record_notification_trace(
        q.ticket_id,
        q.id,
        q.target_role,
        q.kind,
        'discard',
        NULL,
        left(p_reason, 500),
        NULL,
        jsonb_build_object('attempts', q.attempts, 'payload', q.payload, 'reason', p_reason)
    )
    FROM ticket_board.ticket_notification_queue q
    WHERE q.id = p_notification_id;

    -- SYRD-1105: an owner's nudge dropped because the owner is being prompted never happened: its nudge interval and
    -- count are given back, unless something has spent them again since.
    UPDATE ticket_board.ticket_notification_state ns
       SET last_nudged_at = (q.payload #>> '{spent,last_nudged_at}')::timestamptz,
           nudge_count = (q.payload #>> '{spent,nudge_count}')::integer
      FROM ticket_board.ticket_notification_queue q
     WHERE q.id = p_notification_id AND ns.ticket_id = q.ticket_id AND q.kind = 'nudge'
       AND ns.last_nudged_at = (q.payload #>> '{spent,at}')::timestamptz
       AND ticket_board.owner_stall_prompting(q.ticket_id, q.target_role);

    DELETE FROM ticket_board.ticket_notification_queue
    WHERE id = p_notification_id;
END;
$$;
