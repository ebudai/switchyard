-- SYRD-1188: a ticket's next round does not start in another ticket's conversation.
--
-- A ticket that came back to an ephemeral role was handed over with no clear, also when the role had been handed another
-- ticket in between, as SYRD-135 had decided. On a board with no pull policy the listener now clears for it, once:
-- role_session_left_behind asks, and record_role_session_clear records the clear again. schema.sql carries the same.

BEGIN;

-- SYRD-1188: whether p_role's pane has been cleared for another ticket since it last had p_ticket's conversation, on a
-- board with no pull policy. The ticket's next hand-off then starts on a cleared one: SYRD-135 had the clear once per
-- ticket and role, and a later round was done in the other ticket's conversation. With a pull policy the ticket's own
-- conversation is restored instead (SYRD-540, SYRD-875), so the answer there is always no. Only a clear moves a pane
-- on: news of another ticket writes none.
CREATE OR REPLACE FUNCTION ticket_board.role_session_left_behind(p_ticket_id text, p_role text)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('role_session_left_behind');
    RETURN ticket_board.declared_scheduling() IS NULL AND ticket_board.ticket_context_superseded(p_ticket_id, p_role);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.role_session_left_behind(text, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.record_role_session_clear(p_ticket_id text, p_role text)
RETURNS boolean
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE recorded integer := 0;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_role_session_clear');
    -- SYRD-1188: a ticket the pane had left is recorded again, so that the listener, restarted or not, sends no second
    -- clear, and the ticket the pane was on is now the one left behind.
    INSERT INTO ticket_board.ticket_role_session_clears(ticket_id, role)
    VALUES (p_ticket_id, p_role)
    ON CONFLICT (ticket_id, role) DO UPDATE SET cleared_at = clock_timestamp()
     WHERE ticket_board.declared_scheduling() IS NULL
       AND ticket_board.ticket_context_superseded(p_ticket_id, p_role);
    GET DIAGNOSTICS recorded = ROW_COUNT;
    RETURN recorded > 0;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_role_session_clear(text, text) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.role_session_left_behind(text, text) TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION ticket_board.record_role_session_clear(text, text) TO ticket_board_listener;
    END IF;
END;
$$;

COMMIT;
