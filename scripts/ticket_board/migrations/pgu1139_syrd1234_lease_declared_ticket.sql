-- SYRD-1234: fill in a lease's ticket_id when a later declaration names a ticket
-- and the lease was first recorded with none. Once a lease has a ticket, a later
-- declaration in the same shell does not overwrite it.

CREATE OR REPLACE FUNCTION ticket_board.observe_execution_lease(
    p_role text, p_child text, p_pid integer, p_pgid integer, p_start_ticks bigint, p_started_at timestamptz,
    p_command text, p_ticket_id text, p_turn_started_at timestamptz, p_deadline timestamptz, p_source text,
    p_hard boolean, p_evidence jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    l ticket_board.execution_leases%ROWTYPE;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('observe_execution_lease');
    SELECT * INTO l FROM ticket_board.execution_leases WHERE role = p_role AND child = p_child FOR UPDATE;
    IF FOUND THEN
        IF l.ended_at IS NULL AND l.ticket_id IS NULL AND btrim(coalesce(p_ticket_id, '')) <> '' THEN
            UPDATE ticket_board.execution_leases
               SET ticket_id = (SELECT t.id FROM ticket_board.tickets t WHERE t.id = p_ticket_id)
             WHERE id = l.id
            RETURNING * INTO l;
        END IF;
        RETURN ticket_board.observe_execution_lease_again(l, p_turn_started_at, p_deadline, p_source, p_hard, p_evidence);
    END IF;
    INSERT INTO ticket_board.execution_leases (role, child, ticket_id, turn_started_at, pid, pgid, start_ticks, started_at,
                                               command, deadline, deadline_source, hard, evidence)
    VALUES (p_role, p_child, (SELECT t.id FROM ticket_board.tickets t WHERE t.id = p_ticket_id), p_turn_started_at,
            p_pid, p_pgid, p_start_ticks, p_started_at, left(coalesce(p_command, ''), 240), p_deadline, p_source,
            coalesce(p_hard, false), jsonb_build_array(p_evidence))
    ON CONFLICT (role, child) DO NOTHING
    RETURNING * INTO l;
    IF FOUND THEN
        RETURN to_jsonb(l);
    END IF;
    -- Another listener recorded it in between.
    SELECT * INTO l FROM ticket_board.execution_leases WHERE role = p_role AND child = p_child FOR UPDATE;
    IF l.ended_at IS NULL AND l.ticket_id IS NULL AND btrim(coalesce(p_ticket_id, '')) <> '' THEN
        UPDATE ticket_board.execution_leases
           SET ticket_id = (SELECT t.id FROM ticket_board.tickets t WHERE t.id = p_ticket_id)
         WHERE id = l.id
        RETURNING * INTO l;
    END IF;
    RETURN ticket_board.observe_execution_lease_again(l, p_turn_started_at, p_deadline, p_source, p_hard, p_evidence);
END;
$$;
