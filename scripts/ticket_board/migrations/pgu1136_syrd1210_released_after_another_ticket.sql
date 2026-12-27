-- SYRD-1210: a ticket released from a hold does not go on in another ticket's conversation.
--
-- An owner that had a ticket before its hold was told of the hold's end by an update, and never cleared, also when it had
-- been handed another ticket meanwhile. On a board with no pull policy hand_over_after_hold now hands the ticket over
-- again in that case: the listener clears for it once (SYRD-1188), and the hand-off says what ended the hold.
-- role_current_tickets no longer counts such a ticket as open in the role's pane, so a provider switch does not take it
-- along and record the new pane as holding it. schema.sql carries the same.

BEGIN;

-- SYRD-1210: whether p_role has left p_ticket's conversation for another ticket's, and is cleared when it gets the ticket
-- back: an ephemeral role, on a board with no pull policy, whose pane was cleared for another ticket since it last had
-- this one. role_session_left_behind is the listener's question, which asks it of ephemeral roles only.
CREATE OR REPLACE FUNCTION ticket_board.ticket_left_behind(p_ticket text, p_role text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.declared_scheduling() IS NULL
       AND EXISTS (SELECT FROM ticket_board.workflow_roles r
                    WHERE r.name = p_role AND coalesce((r.definition->>'ephemeral')::boolean, false))
       AND ticket_board.ticket_context_superseded(p_ticket, p_role);
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_left_behind(text, text) FROM PUBLIC;

-- SYRD-1167: the tickets p_role is on, or, when it is on none, the one it takes next. The rest of its queue only waits:
-- nothing about it has started, whatever provider the role runs on meanwhile.
--   * In an implementation stage an implementer is on the ticket that holds its slot (ticket_current_reserved_ticket).
--   * In any other stage nothing holds a slot: the role is on what it was handed, and else takes next what it is told
--     of first.
-- `begun`: the role was handed the ticket before, so it is no first hand-off. `open_here`: and its conversation is the
-- pane's now, since it was handed over in this assignment, or no other ticket's conversation has begun since. Not while it
-- waits on somebody, or for the hand-off that the end of its hold queued, once the role has left it for another (SYRD-1210).
CREATE OR REPLACE FUNCTION ticket_board.role_current_tickets(p_role text)
RETURNS TABLE(ticket_id text, begun boolean, open_here boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH slot AS MATERIALIZED (
        -- Router holds unrouted work in Implementation and is no implementer: it has no slot there.
        SELECT i.has_one, CASE WHEN i.has_one THEN ticket_board.ticket_current_reserved_ticket(p_role) END AS holder
          FROM (SELECT ticket_board.ticket_is_implementer_assignee(p_role) AS has_one) i
    ), mine AS MATERIALIZED (
        SELECT t.id, t.ticket_number, t.id IS NOT DISTINCT FROM slot.holder AS holds_slot, ns.current_assignment_at,
               ticket_board.ticket_context_entered_at(t.id, p_role) AS entered_at,
               ticket_board.ticket_was_handed_over(t.id, p_role) AS handed_over
          FROM ticket_board.tickets t
          JOIN ticket_board.workflow_stages s ON s.name = t.state
          JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
         CROSS JOIN slot
         WHERE NOT s.is_terminal
           AND t.assignee = p_role
           AND NOT t.manually_controlled
           AND coalesce(t.queued_for_assignee, '') = ''
           AND coalesce(t.queued_behind_ticket, '') = ''
           AND NOT EXISTS (SELECT FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved)
           AND (t.id IS NOT DISTINCT FROM slot.holder
                OR NOT (slot.has_one AND coalesce(ticket_board.declared_stage_kind(t.state), '') = 'implementation'))
    ), judged AS MATERIALIZED (
        SELECT m.id, m.ticket_number, m.holds_slot, m.entered_at IS NOT NULL OR m.handed_over AS begun,
               (m.handed_over OR coalesce(m.entered_at >= m.current_assignment_at, false)
                OR (m.entered_at IS NOT NULL AND NOT ticket_board.ticket_context_superseded(m.id, p_role)))
               AND NOT (ticket_board.ticket_left_behind(m.id, p_role)
                        AND (ticket_board.ticket_is_held(m.id) OR EXISTS (
                            SELECT FROM ticket_board.ticket_notification_queue q
                             WHERE q.ticket_id = m.id AND q.target_role = p_role AND q.kind = 'transition'
                               AND q.dead_lettered_at IS NULL))) AS open_here
          FROM mine m
    )
    SELECT j.id, j.begun, j.open_here
      FROM judged j
     WHERE j.holds_slot OR j.open_here
        OR (NOT EXISTS (SELECT FROM judged o WHERE o.holds_slot OR o.open_here)
            AND j.id = (SELECT w.id FROM judged w
                         ORDER BY (SELECT min(q.id) FROM ticket_board.ticket_notification_queue q
                                    WHERE q.ticket_id = w.id AND q.target_role = p_role AND q.kind = 'transition'
                                      AND q.dead_lettered_at IS NULL) NULLS LAST, w.ticket_number
                         LIMIT 1))
     ORDER BY j.ticket_number;
$$;
REVOKE ALL ON FUNCTION ticket_board.role_current_tickets(text) FROM PUBLIC;

-- Hand the ticket to its owner, now that a hold on it ended (p_ended says how), if the owner was never handed it in this
-- assignment, or has left it for another ticket since (SYRD-1210), and nothing else holds it. The hand-off says what ended the hold, with the reason a release recorded, and
-- takes the place of the owner's change notice. One hand-off: one still queued from before the hold is kept, and says so
-- too. An owner that has the ticket, and nothing since, gets its change notice as before.
--
-- Not for the Director, who has one conversation and is told of changes, nor for an owner that ended the hold itself.
-- p_moment is how long it waits for the comment that usually follows (SYRD-797).
CREATE OR REPLACE FUNCTION ticket_board.hand_over_after_hold(p_ticket text, p_ended text, p_moment interval)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    t ticket_board.tickets%ROWTYPE;
    v_role text;
    v_actor text := coalesce(nullif(current_setting('ticket_board.caller_role', true), ''), 'the board');
    v_ended text := p_ended;
    v_said text := '';
    v_message text;
    v_told ticket_board.ticket_notification_queue%ROWTYPE;
    v_queued ticket_board.ticket_notification_queue%ROWTYPE;
    v_again integer;
BEGIN
    IF current_setting('ticket_board.suppress_transition_notify', true) = 'on' THEN
        RETURN false;
    END IF;
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket;
    v_role := ticket_board.transition_target_role(t.state, t.assignee);
    IF v_role IS NULL OR v_role IN ('director', v_actor) OR coalesce(t.queued_for_assignee, '') <> ''
       OR EXISTS (SELECT FROM ticket_board.workflow_stages s WHERE s.name = t.state AND s.is_terminal)
       OR ticket_board.ticket_is_held(t.id) OR ticket_board.ticket_serial_waiting(t.id)
       OR ticket_board.ticket_was_handed_over(t.id, v_role) AND NOT ticket_board.ticket_left_behind(t.id, v_role) THEN
        RETURN false;
    END IF;

    SELECT q.* INTO v_queued FROM ticket_board.ticket_notification_queue q
     WHERE q.ticket_id = t.id AND q.target_role = v_role AND q.kind = 'transition' AND q.dead_lettered_at IS NULL
       AND q.payload->>'new_state' = t.state
     ORDER BY q.id LIMIT 1;
    IF v_queued.id IS NOT NULL THEN
        -- Typed into the pane already, its proof still open (SYRD-565): it is handed over.
        IF EXISTS (SELECT FROM ticket_board.notification_proofs p
                    WHERE p.notification_id = v_queued.id AND p.state IN ('unsubmitted', 'receipt_pending')) THEN
            RETURN false;
        END IF;
        -- The listener is writing this very row, and may next wait for the ticket this transaction holds. It goes out as
        -- it is, and the owner is told of the change on its own.
        SELECT q.* INTO v_queued FROM ticket_board.ticket_notification_queue q WHERE q.id = v_queued.id FOR UPDATE SKIP LOCKED;
        IF NOT FOUND THEN
            RETURN false;
        END IF;
        -- A blocking ticket that was done sent a second one.
        WITH again AS (
            DELETE FROM ticket_board.ticket_notification_queue d WHERE d.id IN (
                SELECT q.id FROM ticket_board.ticket_notification_queue q
                 WHERE q.ticket_id = t.id AND q.target_role = v_role AND q.kind = 'transition' AND q.dead_lettered_at IS NULL
                   AND q.payload->>'new_state' = t.state AND q.id > v_queued.id AND q.claimed_at IS NULL
                   FOR UPDATE SKIP LOCKED)
            RETURNING d.id, d.payload)
        SELECT count(*) INTO v_again FROM again a, LATERAL (
            SELECT ticket_board.record_notification_trace(t.id, a.id, v_role, 'transition', 'drop', NULL,
                'one_hand_off', NULL, jsonb_build_object('payload', a.payload, 'kept', v_queued.id))) traced;
    END IF;

    SELECT q.* INTO v_told FROM ticket_board.ticket_notification_queue q
     WHERE q.dedupe_key = 'ticket_update:' || t.id || ':' || v_role AND q.dead_lettered_at IS NULL
       AND NOT EXISTS (SELECT FROM ticket_board.notification_proofs p
                        WHERE p.notification_id = q.id AND p.state IN ('unsubmitted', 'receipt_pending'))
       FOR UPDATE SKIP LOCKED;
    IF v_told.payload->>'change_summary' LIKE 'external blocker released (%' THEN
        -- What the release said, and by whom. Another way out than a blocker's is said after it.
        v_actor := coalesce(v_told.payload->>'actor', v_actor);
        v_ended := (v_told.payload->>'change_summary')
                   || CASE WHEN p_ended IS NULL OR p_ended = 'its blockers were cleared' THEN '' ELSE '; ' || p_ended END;
    END IF;
    IF v_ended IS NOT NULL THEN
        v_said := ', released by ' || v_actor || ': ' || v_ended;
    END IF;

    IF p_moment > interval '0' AND v_queued.payload ? 'moment' THEN  -- cleared once more: a comment may follow this one
        UPDATE ticket_board.ticket_notification_queue q SET next_attempt_at = clock_timestamp() + p_moment
         WHERE q.id = v_queued.id AND q.claimed_at IS NULL;
    END IF;
    IF v_queued.id IS NOT NULL AND v_said <> '' AND position(v_said IN v_queued.message) = 0 THEN
        IF v_queued.claimed_at IS NULL THEN
            UPDATE ticket_board.ticket_notification_queue q
               SET message = q.message || v_said,
                   payload = q.payload || jsonb_build_object('message', q.message || v_said, 'actor', v_actor),
                   revision = q.revision + 1, updated_at = clock_timestamp()
             WHERE q.id = v_queued.id;
        ELSE
            -- Claimed, and not typed yet: the listener asks for the row before it types (SYRD-883), so the one it took is
            -- never sent, and this one is.
            PERFORM ticket_board.record_notification_trace(t.id, v_queued.id, v_role, 'transition', 'drop', NULL,
                'released_after_claim', NULL, jsonb_build_object('payload', v_queued.payload));
            DELETE FROM ticket_board.ticket_notification_queue q WHERE q.id = v_queued.id;
            v_message := v_queued.message || v_said;
        END IF;
    ELSIF v_queued.id IS NULL THEN
        v_message := ticket_board.transition_message(t.id, t.title, NULL, t.state,
                                                     ticket_board.ticket_state_already_announced(t.id, v_role, t.state)) || v_said;
    END IF;
    IF v_message IS NOT NULL THEN
        PERFORM ticket_board.enqueue_notification(
            t.id, 'transition', v_role, v_message,
            coalesce(v_queued.payload, '{}'::jsonb) || jsonb_build_object(
                'kind', 'transition', 'id', t.id, 'title', t.title, 'new_state', t.state, 'assignee', t.assignee,
                'updated_at', t.updated_at, 'ticket_number', t.ticket_number, 'target_role', v_role,
                'message', v_message, 'actor', v_actor)
                || CASE WHEN v_queued.id IS NULL AND p_moment > interval '0' THEN '{"moment": true}'::jsonb ELSE '{}'::jsonb END,
            'transition:hold_ended:' || t.id || ':' || v_role || ':' || pg_current_xact_id()::text,
            clock_timestamp() + CASE WHEN v_queued.id IS NULL THEN p_moment ELSE interval '0' END);
    END IF;

    IF v_told.id IS NOT NULL THEN
        PERFORM ticket_board.record_notification_trace(t.id, v_told.id, v_role, v_told.kind, 'drop', NULL,
            'handed_over_instead', NULL, jsonb_build_object('payload', v_told.payload));
        DELETE FROM ticket_board.ticket_notification_queue q WHERE q.id = v_told.id;
    END IF;
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.hand_over_after_hold(text, text, interval) FROM PUBLIC;

COMMIT;
