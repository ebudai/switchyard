-- SYRD-1155: a role left without a session by a switch that failed is started again by the board.
--
-- A switch of provider or model ends the role's old pane before it starts the new one. On 2026-12-24 three replacements
-- could not start, and nothing started those roles again for up to 53 minutes. The loss is kept here, not in the
-- listener's memory: the second start waits for a quota hold to end, which can be days and a listener restart away.
-- role_session_loss.py decides when to start and what. schema.sql carries the same.

BEGIN;

CREATE TABLE IF NOT EXISTS ticket_board.role_session_losses (
    id bigserial PRIMARY KEY,
    role text NOT NULL CHECK (btrim(role) <> ''),
    -- What was being done when the session was lost: the switch, its ticket, what the launcher said.
    loss jsonb NOT NULL,
    lost_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    -- Starts the board made since. The first is made at once, the second when the provider's hold ends.
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error text NOT NULL DEFAULT '',
    ended_at timestamptz,
    end_reason text CHECK (end_reason IN ('started', 'running', 'stopped', 'gave_up'))
);
CREATE UNIQUE INDEX IF NOT EXISTS role_session_losses_open
    ON ticket_board.role_session_losses (role) WHERE ended_at IS NULL;
REVOKE ALL ON ticket_board.role_session_losses FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.role_session_losses_id_seq FROM PUBLIC;

-- A role lost its session. One already on record keeps its starts: the same loss is never counted twice.
CREATE OR REPLACE FUNCTION ticket_board.note_role_session_lost(p_role text, p_loss jsonb)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_id bigint;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_role_session_lost');
    IF NOT EXISTS (SELECT FROM ticket_board.workflow_roles w WHERE w.name = p_role) THEN
        RAISE EXCEPTION 'unknown role %', p_role;
    END IF;
    INSERT INTO ticket_board.role_session_losses (role, loss) VALUES (p_role, coalesce(p_loss, '{}'::jsonb))
    ON CONFLICT (role) WHERE ended_at IS NULL DO UPDATE SET loss = EXCLUDED.loss
    RETURNING id INTO v_id;
    RETURN v_id;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_role_session_lost(text, jsonb) FROM PUBLIC;

-- Every role still without a session, with what decides whether it may be started now.
CREATE OR REPLACE FUNCTION ticket_board.open_role_session_losses()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('open_role_session_losses');
    RETURN (SELECT coalesce(jsonb_agg(jsonb_build_object(
                       'id', l.id, 'role', l.role, 'loss', l.loss, 'attempts', l.attempts,
                       'paused', ticket_board.role_paused(l.role) IS NOT NULL,
                       'pid', a.process_pid, 'start_time', a.process_start_time) ORDER BY l.id), '[]'::jsonb)
              FROM ticket_board.role_session_losses l
              LEFT JOIN ticket_board.role_runtime_assignments a ON a.role = l.role
             WHERE l.ended_at IS NULL);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.open_role_session_losses() FROM PUBLIC;

-- One start was made, or passed over because its provider is held, and the role still has no session.
CREATE OR REPLACE FUNCTION ticket_board.note_role_session_start(p_id bigint, p_error text)
RETURNS integer LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_attempts integer;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_role_session_start');
    UPDATE ticket_board.role_session_losses l
       SET attempts = l.attempts + 1, last_error = left(coalesce(p_error, ''), 2000)
     WHERE l.id = p_id AND l.ended_at IS NULL
     RETURNING l.attempts INTO v_attempts;
    RETURN v_attempts;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_role_session_start(bigint, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.end_role_session_loss(p_id bigint, p_reason text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('end_role_session_loss');
    UPDATE ticket_board.role_session_losses l SET ended_at = clock_timestamp(), end_reason = p_reason
     WHERE l.id = p_id AND l.ended_at IS NULL;
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.end_role_session_loss(bigint, text) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.note_role_session_lost(text, jsonb),
            ticket_board.open_role_session_losses(),
            ticket_board.note_role_session_start(bigint, text),
            ticket_board.end_role_session_loss(bigint, text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
