-- SYRD-1257: on a pull board, a reviewer whose provider restarted while its ticket was held is told of the release.
--
-- The listener puts a restarted conversation back only for tickets in implementation, and a change notice never starts a
-- restore, so the notice the end of a hold queued was held (ticket_context_hold) for good; when manual control ended,
-- nothing was queued at all. The board cannot see a pane, so hand_over_after_hold now leaves a note on the conversation
-- of an ephemeral owner outside implementation that already had the ticket, and the listener, which can, has it handed
-- over when the pane no longer holds that conversation: restored as any hand-off, or parked with the Director told.
-- schema.sql carries the same.

BEGIN;

-- SYRD-1257: a hold on the ticket ended while this role already had it: what hand_over_after_hold leaves for the
-- listener, which alone sees whether the pane still holds this conversation.
ALTER TABLE ticket_board.ticket_role_contexts ADD COLUMN IF NOT EXISTS hold_ended jsonb;

-- SYRD-1257: the conversations hand_over_after_hold left a note on, for the listener to look at.
CREATE OR REPLACE FUNCTION ticket_board.hold_ended_contexts()
RETURNS SETOF jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('hold_ended_contexts');
    RETURN QUERY SELECT to_jsonb(x) FROM ticket_board.ticket_role_contexts x WHERE x.hold_ended IS NOT NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.hold_ended_contexts() FROM PUBLIC;

-- Hand the ticket to its owner, now that a hold on it ended (p_ended says how), if the owner was never handed it in this
-- assignment, or has left it for another ticket since (SYRD-1210), or its pane no longer holds the conversation
-- (SYRD-1257), and nothing else holds it. The hand-off says what ended the hold, with the reason a release recorded, and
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
       OR ticket_board.ticket_is_held(t.id) OR ticket_board.ticket_serial_waiting(t.id) THEN
        RETURN false;
    END IF;
    IF ticket_board.ticket_was_handed_over(t.id, v_role) AND NOT ticket_board.ticket_left_behind(t.id, v_role)
       AND NOT EXISTS (SELECT FROM ticket_board.ticket_role_contexts x
                        WHERE x.ticket_id = t.id AND x.role = v_role AND x.hold_ended ? 'displaced') THEN
        -- SYRD-1257: if the pane's provider restarted it does not hold this conversation, and outside implementation
        -- nothing puts it back. Only the listener sees the pane, so it is left a note to look; settle_hold_ended_context
        -- calls again when it finds it so. A row somebody holds is being set aside and is not waited for: whoever holds
        -- it may next wait for the ticket this transaction holds.
        UPDATE ticket_board.ticket_role_contexts x
           SET hold_ended = jsonb_build_object(
                   'ended', p_ended, 'actor', v_actor, 'due', clock_timestamp() + p_moment,
                   'assigned', (SELECT ns.current_assignment_at FROM ticket_board.ticket_notification_state ns
                                 WHERE ns.ticket_id = t.id),
                   'told', (SELECT q.id FROM ticket_board.ticket_notification_queue q
                             WHERE q.dedupe_key = 'ticket_update:' || t.id || ':' || v_role AND q.dead_lettered_at IS NULL))
         WHERE (x.ticket_id, x.role) IN (SELECT c.ticket_id, c.role FROM ticket_board.ticket_role_contexts c
                                          WHERE c.ticket_id = t.id AND c.role = v_role FOR NO KEY UPDATE SKIP LOCKED)
           AND coalesce(ticket_board.declared_stage_kind(t.state), '') <> 'implementation'
           AND EXISTS (SELECT FROM ticket_board.workflow_roles r
                        WHERE r.name = v_role AND coalesce((r.definition->>'ephemeral')::boolean, false));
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

-- SYRD-1257: what the listener found for a note hand_over_after_hold left. A conversation the pane no longer holds is
-- handed over after all. One it holds is done with once the change notice of the release has gone: until then a restart
-- still loses it. A ticket that has moved since tells of itself.
CREATE OR REPLACE FUNCTION ticket_board.settle_hold_ended_context(p_ticket text, p_role text, p_displaced boolean)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE note jsonb;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('settle_hold_ended_context');
    -- The ticket, then the row, as every operation that ends a hold takes them: it holds the ticket and writes the row at
    -- its commit. Neither is waited for; what somebody is writing is looked at again on the next pass.
    PERFORM FROM ticket_board.tickets t WHERE t.id = p_ticket FOR NO KEY UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    SELECT x.hold_ended INTO note FROM ticket_board.ticket_role_contexts x
     WHERE x.ticket_id = p_ticket AND x.role = p_role FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT FROM ticket_board.ticket_notification_state ns
                WHERE ns.ticket_id = p_ticket AND ns.current_assignment_at = (note->>'assigned')::timestamptz) THEN
        IF p_displaced THEN
            UPDATE ticket_board.ticket_role_contexts x SET hold_ended = note || '{"displaced": true}'::jsonb
             WHERE x.ticket_id = p_ticket AND x.role = p_role;
            -- Said, and judged, as by whoever ended the hold, for this one statement.
            PERFORM set_config('ticket_board.caller_role', note->>'actor', true);
            PERFORM ticket_board.hand_over_after_hold(p_ticket, note->>'ended',
                greatest(interval '0', (note->>'due')::timestamptz - clock_timestamp()));
        ELSIF EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                       WHERE q.id = (note->>'told')::bigint AND q.dead_lettered_at IS NULL) THEN
            RETURN;
        END IF;
    END IF;
    UPDATE ticket_board.ticket_role_contexts x SET hold_ended = NULL WHERE x.ticket_id = p_ticket AND x.role = p_role;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.settle_hold_ended_context(text, text, boolean) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.hold_ended_contexts() TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION ticket_board.settle_hold_ended_context(text, text, boolean) TO ticket_board_listener;
    END IF;
END;
$$;

COMMIT;
