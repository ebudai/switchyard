-- SYRD-1235: do not balance a review away from a reviewer that is already
-- working on it -- holding a live execution lease for the ticket, or having
-- written on it (comment or field edit) since it was assigned.

CREATE OR REPLACE FUNCTION ticket_board.balance_review_stage_skipping(p_stage text, p_to text, p_now timestamptz,
                                                                     p_skip text[])
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE cfg jsonb := ticket_board.declared_workflow(); owners text[]; candidate record; busy_with text;
    moved ticket_board.tickets;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('balance_review_stage_skipping');
    SELECT ARRAY(SELECT jsonb_array_elements_text(x->'owners')) INTO owners
      FROM jsonb_array_elements(coalesce(cfg->'stages', '[]'::jsonb)) x WHERE x->>'name' = p_stage AND x->>'kind' = 'review';
    IF coalesce(cardinality(owners), 0) < 2 OR NOT p_to = ANY(owners) THEN
        RETURN jsonb_build_object('moved', false, 'reason', 'not an owner of a shared review stage');
    END IF;
    IF EXISTS (SELECT FROM ticket_board.tickets t WHERE t.state = p_stage AND t.assignee = p_to) THEN
        RETURN jsonb_build_object('moved', false, 'reason', 'it already holds work in this stage');
    END IF;
    IF ticket_board.role_provider_hold_is_current(p_to, p_now) THEN
        RETURN jsonb_build_object('moved', false, 'reason', 'its provider is held');
    END IF;
    FOR candidate IN
        SELECT t.id, t.assignee FROM ticket_board.tickets t JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
         WHERE t.state = p_stage AND t.assignee = ANY(owners) AND t.assignee <> p_to
           AND coalesce(btrim(ns.awaiting_role), '') = ''
           AND NOT ticket_board.ticket_has_unresolved_blockers(t.id)
           -- SYRD-873: the listener's own judgement of p_to: tickets whose hand-off to it would park.
           AND NOT t.id = ANY(coalesce(p_skip, '{}'::text[]))
           -- SYRD-873: the reviewer the Director placed it with keeps it while it stays in this stage.
           AND NOT ticket_board.review_placement_current(t.id)
           -- SYRD-875: a rework with the reviewer that kicked it back stays with it, handed over or not yet.
           AND NOT ticket_board.review_return_held(t.id)
           -- SYRD-1020: respect declared reviewer flag scopes (and exclusivity) before moving a review.
           AND ticket_board.review_role_accepts_ticket(cfg, p_stage, p_to, to_jsonb(t))
           AND NOT EXISTS (SELECT FROM ticket_board.notification_trace nt
                            WHERE nt.ticket_id = t.id AND nt.target_role = t.assignee AND nt.ticket_state_at_event = p_stage
                              AND nt.kind = 'transition' AND nt.event = 'send')
           -- SYRD-1235: a reviewer that already holds a live execution lease for this ticket, or has written
           -- on it (comment or field edit) since it was assigned, is already working on it.
           AND NOT EXISTS (SELECT FROM ticket_board.execution_leases el
                            WHERE el.role = t.assignee AND el.ticket_id = t.id AND el.ended_at IS NULL)
           AND NOT EXISTS (SELECT FROM ticket_board.ticket_comments c
                            WHERE c.ticket_id = t.id AND c.who = t.assignee
                              AND c.ts >= ns.current_assignment_at)
           AND NOT EXISTS (SELECT FROM ticket_board.ticket_field_audit fa
                            WHERE fa.ticket_id = t.id AND fa.actor = t.assignee
                              AND fa.ts >= ns.current_assignment_at)
         ORDER BY ns.entered_current_state_at, t.ticket_number
    LOOP
        busy_with := nullif(ticket_board.finish_current_stage_blocker(candidate.id, candidate.assignee, p_stage, p_now), '');
        CONTINUE WHEN busy_with IS NULL;  -- its reviewer's current ticket: never taken from it
        PERFORM set_config('ticket_board.review_balance_ticket', candidate.id, true);
        PERFORM set_config('ticket_board.workflow_actor', 'board', true);
        UPDATE ticket_board.tickets SET assignee = p_to
         WHERE id = candidate.id AND state = p_stage AND assignee = candidate.assignee
        RETURNING * INTO moved;
        PERFORM set_config('ticket_board.workflow_actor', '', true);
        PERFORM set_config('ticket_board.review_balance_ticket', '', true);
        CONTINUE WHEN moved.id IS NULL;  -- moved by someone else meanwhile
        PERFORM ticket_board.append_ticket_comment(moved.id, 'ticket_board_service', format(
            'Board balance in %s: %s -> %s. %s is reviewing %s, and %s was live and idle with nothing in %s, so this '
            'waiting review goes to it.', p_stage, candidate.assignee, p_to, candidate.assignee, busy_with, p_to, p_stage));
        PERFORM ticket_board.enqueue_transition_notification(
            moved.id, moved.title, p_stage, moved.state, moved.assignee, moved.updated_at, moved.ticket_number,
            moved.id || CASE WHEN moved.title <> '' THEN ' -- ' || moved.title ELSE '' END || ' is now assigned to you');
        RETURN jsonb_build_object('moved', true, 'ticket', moved.id, 'from', candidate.assignee, 'to', p_to, 'behind', busy_with);
    END LOOP;
    RETURN jsonb_build_object('moved', false, 'reason', 'no review is waiting');
END;
$$;
