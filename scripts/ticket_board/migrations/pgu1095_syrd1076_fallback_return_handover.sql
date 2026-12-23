-- SYRD-1076: mid-ticket handover when a held fallback returns to a free primary.
-- Adds a 4-arg end_role_fallback(..., p_handover boolean) overload while keeping
-- the 3-arg overload unchanged for returns between tickets.

CREATE OR REPLACE FUNCTION ticket_board.end_role_fallback(
    p_role text, p_reason text, p_notify boolean, p_handover boolean)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_cur ticket_board.role_provider_fallbacks%ROWTYPE;
    v_hold ticket_board.provider_quota_holds%ROWTYPE;
    v_reg ticket_board.role_runtime_assignments%ROWTYPE;
    v_in_flight record;
    v_handoff_tickets text[] := ARRAY[]::text[];
    v_anchor text;
    v_msg text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('end_role_fallback');
    SELECT * INTO v_cur FROM ticket_board.role_provider_fallbacks f
     WHERE f.role = p_role AND f.ended_at IS NULL FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ended', false, 'role', p_role);
    END IF;
    IF coalesce(p_handover, false) THEN
        FOR v_hold IN SELECT * FROM ticket_board.provider_quota_holds h
                       WHERE h.role = p_role AND h.state IN ('held', 'released') FOR UPDATE LOOP
            PERFORM ticket_board.end_provider_hold(v_hold.id, 'fallback_switched');
        END LOOP;
    END IF;
    UPDATE ticket_board.role_provider_fallbacks
       SET ended_at = clock_timestamp(),
           end_reason = coalesce(nullif(btrim(p_reason), ''), 'primary_hold_cleared')
     WHERE id = v_cur.id;
    IF coalesce(p_handover, false) THEN
        UPDATE ticket_board.ticket_notification_queue q
           SET next_attempt_at = clock_timestamp()
         WHERE q.target_role = p_role
           AND q.dead_lettered_at IS NULL
           AND q.last_error LIKE 'provider_quota_hold%';
    END IF;
    IF p_notify THEN
        v_anchor := coalesce(ticket_board.provider_hold_anchor(p_role), ticket_board.director_notice_anchor());
        IF v_anchor IS NOT NULL THEN
            v_msg := format('%s returned from fallback %s (%s / %s) to primary (%s%s): %s.',
                            p_role, v_cur.fallback_index, v_cur.fallback_runtime, v_cur.fallback_model,
                            v_cur.primary_runtime,
                            CASE WHEN v_cur.primary_model <> '' THEN ' / ' || v_cur.primary_model ELSE '' END,
                            coalesce(nullif(btrim(p_reason), ''), 'primary_hold_cleared'));
            PERFORM ticket_board.enqueue_notification(
                v_anchor, 'ticket_update', 'director', v_msg,
                jsonb_build_object('kind', 'provider_fallback_return', 'id', v_anchor, 'role', p_role,
                                   'fallback_id', v_cur.id, 'primary_runtime', v_cur.primary_runtime,
                                   'primary_model', v_cur.primary_model, 'target_role', 'director',
                                   'message', v_msg),
                format('provider-fallback-return:%s', v_cur.id));
        END IF;
    END IF;
    IF coalesce(p_handover, false) THEN
        SELECT * INTO v_reg FROM ticket_board.role_runtime_assignments a WHERE a.role = p_role;
        FOR v_in_flight IN
            SELECT t.id, t.title, t.state
              FROM ticket_board.tickets t
              JOIN ticket_board.workflow_stages s ON s.name = t.state
             WHERE NOT s.is_terminal
               AND t.assignee = p_role
               AND NOT t.manually_controlled
               AND coalesce(t.queued_for_assignee, '') = ''
               AND coalesce(t.queued_behind_ticket, '') = ''
               AND NOT EXISTS (SELECT 1 FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved)
             ORDER BY t.ticket_number
        LOOP
            DELETE FROM ticket_board.ticket_context_restores WHERE ticket_id = v_in_flight.id AND role = p_role;
            DELETE FROM ticket_board.ticket_role_contexts WHERE ticket_id = v_in_flight.id AND role = p_role;
            INSERT INTO ticket_board.ticket_role_session_clears (ticket_id, role)
            VALUES (v_in_flight.id, p_role)
            ON CONFLICT (ticket_id, role) DO UPDATE SET cleared_at = clock_timestamp();
            PERFORM ticket_board.note_ticket_role_session(
                v_in_flight.id, p_role, v_cur.primary_runtime, coalesce(v_cur.primary_model, ''), '', v_reg.generation, NULL,
                '', NULL, false);
            IF NOT EXISTS (
                SELECT 1 FROM ticket_board.ticket_notification_queue q
                 WHERE q.ticket_id = v_in_flight.id AND q.target_role = p_role AND q.dead_lettered_at IS NULL
            ) THEN
                PERFORM ticket_board.enqueue_notification(
                    v_in_flight.id, 'transition', p_role,
                    format('%s -- %s continues here on its primary (%s%s) after fallback %s (%s / %s) hit a quota hold. '
                           'Check the current branch/worktree state and continue %s.',
                           v_in_flight.id, v_in_flight.title, v_cur.primary_runtime,
                           CASE WHEN coalesce(v_cur.primary_model, '') <> '' THEN ' / ' || v_cur.primary_model ELSE '' END,
                           v_cur.fallback_index, v_cur.fallback_runtime, v_cur.fallback_model,
                           v_in_flight.id),
                    jsonb_build_object('kind', 'provider_fallback_return_handoff', 'id', v_in_flight.id,
                                       'new_state', v_in_flight.state, 'state', v_in_flight.state,
                                       'assignee', p_role, 'target_role', p_role, 'fallback_id', v_cur.id,
                                       'primary_runtime', v_cur.primary_runtime, 'primary_model', coalesce(v_cur.primary_model, '')),
                    format('provider-fallback-return-handoff:%s:%s', v_cur.id, v_in_flight.id));
            END IF;
            v_handoff_tickets := v_handoff_tickets || v_in_flight.id;
        END LOOP;
    END IF;
    PERFORM pg_notify('ticket_board_events', jsonb_build_object('kind', 'provider_fallback', 'role', p_role)::text);
    RETURN jsonb_build_object('ended', true, 'id', v_cur.id, 'role', p_role,
                              'end_reason', coalesce(nullif(btrim(p_reason), ''), 'primary_hold_cleared'),
                              'handoff_tickets', to_jsonb(v_handoff_tickets));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.end_role_fallback(text, text, boolean, boolean) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.end_role_fallback(
    p_role text, p_reason text DEFAULT 'primary_hold_cleared', p_notify boolean DEFAULT true)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    RETURN ticket_board.end_role_fallback(p_role, p_reason, p_notify, false);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.end_role_fallback(text, text, boolean) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION ticket_board.end_role_fallback(text, text, boolean, boolean) TO ticket_board_listener;
