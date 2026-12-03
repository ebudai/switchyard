-- SYRD-974 (pgu1077): an owner's idle-stall nudge waits out its provider hold (regression from SYRD-962).
--
-- SYRD-962 sent the nudge to the idle owner; a role under a provider quota hold then had its nudge queued and held
-- with its work, and at the reset both went out -- two attempts where SYRD-644 hands over once -- and the second,
-- failing, renewed the hold (provider_quota_hold_test). Both producers' owner branches now skip a role whose
-- nudge_owner_held is true: role_provider_hold_is_current (a work pause, an account hold, a quota hold before its
-- deadline or released within ten minutes), or a quota hold the listener has not yet released. Skipped, not queued
-- behind the hold: queued, it would be a second hand-over at the release. The Director's own triage branch and the
-- escalations are unchanged. schema.sql carries the same.

-- SYRD-974: whether an owner's nudge must wait out its provider hold -- skipped, never queued: a quota hold hands its
-- held work over once at its reset (SYRD-644), and a nudge queued meanwhile went out beside it, a second attempt that
-- renewed the hold. role_provider_hold_is_current (a pause, an account hold, a quota hold before its deadline or
-- released within ten minutes), or a quota hold past its deadline the listener has not released yet, or one that ended
-- within ten minutes for this registration (a new session, a normal turn end): it starts over on its own, as after a
-- release.
CREATE OR REPLACE FUNCTION ticket_board.nudge_owner_held(p_role text, p_now timestamptz)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce(ticket_board.role_provider_hold_is_current(p_role, p_now), false) OR EXISTS (
        SELECT FROM ticket_board.provider_quota_holds h
        JOIN ticket_board.role_runtime_assignments a ON a.role = h.role AND a.generation = h.generation
        WHERE h.role = p_role
          AND (h.state = 'held' OR (h.state = 'ended' AND h.ended_at > p_now - interval '10 minutes')));
$$;
REVOKE ALL ON FUNCTION ticket_board.nudge_owner_held(text, timestamptz) FROM PUBLIC;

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
