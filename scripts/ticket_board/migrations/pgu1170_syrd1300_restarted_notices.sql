-- SYRD-1300: a provider restart left two roles of a pull board without their ticket. A reviewer whose ticket was not
-- held was never restored, so a notice about it (a comment) was held (ticket_context_hold) for good. An implementer
-- whose ticket was held was restored during the hold and told to continue it. The listener now restores for a notice
-- about a ticket its owner has, and leaves a held ticket's implementer until the hold ends. An answered wait does not
-- hold its owner back, and an owner told to wait is told when the last hold ends.

-- SYRD-1300: whether the ticket's holds keep its owner from going on. A wait that has been answered does not: only its
-- owner ends it, by acting on the answer or clearing it.
CREATE OR REPLACE FUNCTION ticket_board.ticket_holds_owner(p_ticket text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce((
        SELECT ticket_board.ticket_is_held(t.id)
               AND (t.manually_controlled OR t.parked OR ticket_board.ticket_has_unresolved_blockers(t.id)
                    OR NOT coalesce(ns.awaiting_answered_at >= ns.awaiting_since_at, false))
          FROM ticket_board.tickets t
          LEFT JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
         WHERE t.id = p_ticket), false);
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_holds_owner(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.ticket_context_status(p_ticket text, p_role text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('ticket_context_status');
    IF ticket_board.declared_scheduling() IS NULL THEN RETURN jsonb_build_object('superseded', false); END IF;
    RETURN jsonb_build_object(
        'superseded', ticket_board.ticket_context_superseded(p_ticket, p_role),
        'context', (SELECT to_jsonb(x) FROM ticket_board.ticket_role_contexts x WHERE x.ticket_id=p_ticket AND x.role=p_role),
        'open', (SELECT to_jsonb(r) FROM ticket_board.ticket_context_restores r
                  WHERE r.ticket_id=p_ticket AND r.role=p_role AND r.outcome IS NULL),
        'last', (SELECT to_jsonb(r) FROM ticket_board.ticket_context_restores r
                  WHERE r.ticket_id=p_ticket AND r.role=p_role ORDER BY r.id DESC LIMIT 1),
        'parked', ticket_board.ticket_context_parked(p_ticket, p_role),
        -- The checkout as the author LEFT this ticket: recorded when the pane
        -- entered its next ticket's conversation (SYRD-540, SYRD-626, SYRD-1246).
        'left_checkout', (SELECT e.checkout FROM ticket_board.ticket_context_entries(p_role) e
                           WHERE e.ticket_id<>p_ticket AND e.kind IN ('clear', 'continuation', 'restore') AND e.bound
                             AND e.at > greatest(
                                 ticket_board.ticket_context_entered_at(p_ticket, p_role),
                                 coalesce((SELECT max(r.resolved_at) FROM ticket_board.ticket_context_restores r
                                            WHERE r.ticket_id=p_ticket AND r.role=p_role
                                              AND r.outcome='confirmed' AND r.delivered_at IS NOT NULL),
                                          '-infinity'::timestamptz))
                           ORDER BY e.at LIMIT 1),
        -- The ticket's own topic: what it last asked to publish.
        'topic', (SELECT jsonb_build_object('ref', pr.ref, 'commit', pr.commit_hash, 'state', pr.state)
                    FROM ticket_board.publication_requests pr
                   WHERE pr.ticket_id=p_ticket AND pr.state IN ('requested', 'published') ORDER BY pr.id DESC LIMIT 1),
        'continuation', (SELECT to_jsonb(k) FROM ticket_board.ticket_context_continuations k
                          WHERE k.ticket_id=p_ticket AND k.role=p_role),
        -- SYRD-1300: whether the ticket's holds keep its owner back, and the kind of the stage p_role has it in ('' for a
        -- stage with no kind; NULL when it is not p_role's): what a notice about it may restore a restarted pane for.
        'held', ticket_board.ticket_holds_owner(p_ticket),
        'own_stage', (SELECT coalesce(ticket_board.declared_stage_kind(t.state), '') FROM ticket_board.tickets t
                       WHERE t.id=p_ticket AND t.assignee=p_role));
END;
$$;

-- SYRD-1300: what a restart's restored note says about going on: held, the role whose answer is to be acted on, or
-- neither. A note that says to wait is remembered on the attempt, so that the end of the hold is told (tell_hold_over).
CREATE OR REPLACE FUNCTION ticket_board.restart_note(p_attempt bigint)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE v_ticket text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('restart_note');
    SELECT r.ticket_id INTO v_ticket FROM ticket_board.ticket_context_restores r WHERE r.id = p_attempt;
    -- The ticket first, as whatever ends a hold takes it: its end then comes before this read or after the mark.
    PERFORM FROM ticket_board.tickets t WHERE t.id = v_ticket FOR NO KEY UPDATE;
    IF ticket_board.ticket_holds_owner(v_ticket) THEN
        -- A row somebody holds is being set aside and is not waited for.
        UPDATE ticket_board.ticket_context_restores r
           SET checkout_detail = r.checkout_detail || '{"owed_hold_end": true}'
         WHERE r.id IN (SELECT x.id FROM ticket_board.ticket_context_restores x
                         WHERE x.id = p_attempt FOR UPDATE SKIP LOCKED);
        RETURN jsonb_build_object('held', true);
    END IF;
    RETURN jsonb_build_object('held', false, 'answered_by', (
        SELECT ns.awaiting_role FROM ticket_board.ticket_notification_state ns
         WHERE ns.ticket_id = v_ticket AND ticket_board.ticket_is_held(v_ticket)));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.restart_note(bigint) FROM PUBLIC;

-- SYRD-1300: an owner told to wait is told once when the last hold ends, where that end sent it no notice of its own.
CREATE OR REPLACE FUNCTION ticket_board.tell_hold_over(p_ticket text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    t ticket_board.tickets%ROWTYPE;
    v_actor text := coalesce(nullif(current_setting('ticket_board.caller_role', true), ''), 'the board');
    v_waits text;
    v_message text;
BEGIN
    IF current_setting('ticket_board.suppress_transition_notify', true) = 'on'
       OR ticket_board.ticket_holds_owner(p_ticket) THEN
        RETURN;
    END IF;
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket;
    UPDATE ticket_board.ticket_context_restores r SET checkout_detail = r.checkout_detail - 'owed_hold_end'
     WHERE r.id IN (SELECT x.id FROM ticket_board.ticket_context_restores x
                     WHERE x.ticket_id = p_ticket AND x.role = t.assignee AND x.checkout_detail ? 'owed_hold_end'
                       FOR UPDATE SKIP LOCKED);
    -- Nothing owed, ended by the owner itself, or not its work to go on with now.
    IF NOT FOUND OR v_actor = t.assignee OR coalesce(t.queued_for_assignee, '') <> ''
       OR EXISTS (SELECT FROM ticket_board.workflow_stages s WHERE s.name = t.state AND s.is_terminal)
       OR ticket_board.ticket_serial_waiting(t.id) THEN
        RETURN;
    END IF;
    -- This end's own notice, queued by the operation that ended it, says enough.
    IF EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                WHERE q.ticket_id = p_ticket AND q.target_role = t.assignee AND q.dead_lettered_at IS NULL
                  AND q.kind IN ('transition', 'ticket_update') AND q.claimed_at IS NULL
                  AND q.updated_at >= transaction_timestamp()) THEN
        RETURN;
    END IF;
    SELECT ns.awaiting_role INTO v_waits FROM ticket_board.ticket_notification_state ns
     WHERE ns.ticket_id = p_ticket AND ticket_board.ticket_is_held(p_ticket);
    v_message := format('%s: the hold on it has ended. %s -- %s', t.id,
                        CASE WHEN v_waits IS NULL THEN format('Continue %s.', t.id)
                             ELSE format('%s has answered your wait: read its comments, then act or clear-awaiting-role.',
                                         v_waits) END, t.title);
    PERFORM ticket_board.enqueue_notification(
        t.id, 'ticket_update', t.assignee, v_message,
        jsonb_build_object('kind', 'ticket_update', 'id', t.id, 'title', t.title, 'state', t.state, 'assignee', t.assignee,
                           'updated_at', t.updated_at, 'ticket_number', t.ticket_number, 'target_role', t.assignee,
                           'message', v_message, 'actor', v_actor, 'change_summary', 'hold ended'),
        'hold_over:' || t.id || ':' || t.assignee || ':' || pg_current_xact_id()::text);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.tell_hold_over(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.note_hold_ended()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    IF TG_TABLE_NAME = 'ticket_blockers' THEN
        -- A blocking ticket that is done sends its own hand-off (notify_unblocked_dependents), which says so.
        PERFORM ticket_board.hand_over_after_hold(OLD.ticket_id,
            CASE WHEN TG_OP = 'DELETE' THEN 'its blockers were cleared' END, interval '0');
        PERFORM ticket_board.tell_hold_over(OLD.ticket_id);  -- SYRD-1300
    ELSIF TG_TABLE_NAME = 'tickets' THEN
        IF EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = NEW.id AND t.state = NEW.state) THEN
            PERFORM ticket_board.hand_over_after_hold(NEW.id, 'manual control ended', interval '0');
        END IF;
        PERFORM ticket_board.tell_hold_over(NEW.id);  -- SYRD-1300
    ELSIF EXISTS (SELECT FROM ticket_board.ticket_notification_state ns
                   WHERE ns.ticket_id = NEW.ticket_id AND ns.current_assignment_at = NEW.current_assignment_at) THEN
        -- Not a wait that ended because the ticket moved: the move tells of itself.
        PERFORM ticket_board.hand_over_after_hold(NEW.ticket_id, format('the wait on %s was cleared', OLD.awaiting_role),
                                                  interval '30 seconds');
        PERFORM ticket_board.tell_hold_over(NEW.ticket_id);  -- SYRD-1300
    END IF;
    RETURN NULL;
END;
$$;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.restart_note(bigint) TO ticket_board_listener;
    END IF;
END $$;
