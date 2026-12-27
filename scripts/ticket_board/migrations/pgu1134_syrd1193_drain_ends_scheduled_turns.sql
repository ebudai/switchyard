-- SYRD-1193 (pgu1134): a drain interrupts the turn a role's own scheduled prompt began during it.
--
-- The listener decides which turns a pause ends (work_pause); this records each once, and until now refused every one
-- in a drain. schema.sql carries the same.
CREATE OR REPLACE FUNCTION ticket_board.note_work_pause_interrupt(p_pause bigint, p_role text, p_runtime text,
                                                                  p_turn double precision, p_detail jsonb)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE cur ticket_board.work_pauses; prior ticket_board.work_pause_roles;
BEGIN
    SELECT * INTO cur FROM ticket_board.work_pauses WHERE id = p_pause AND ended_at IS NULL;
    IF cur.id IS NULL OR ticket_board.role_paused(p_role) IS DISTINCT FROM p_pause THEN RETURN false; END IF;
    SELECT * INTO prior FROM ticket_board.work_pause_roles WHERE pause_id = p_pause AND role = p_role FOR UPDATE;
    IF prior.interrupted_at IS NOT NULL AND prior.turn_started_at IS NOT DISTINCT FROM p_turn THEN RETURN false; END IF;
    INSERT INTO ticket_board.work_pause_roles AS w (pause_id, role, runtime, turn_started_at, interrupted_at, interrupt)
    VALUES (p_pause, p_role, coalesce(p_runtime, ''), p_turn, clock_timestamp(), p_detail)
    ON CONFLICT (pause_id, role) DO UPDATE
       SET runtime = EXCLUDED.runtime, turn_started_at = EXCLUDED.turn_started_at,
           interrupted_at = EXCLUDED.interrupted_at, interrupt = EXCLUDED.interrupt,
           settled = NULL, settled_at = NULL;
    RETURN true;
END;
$$;
