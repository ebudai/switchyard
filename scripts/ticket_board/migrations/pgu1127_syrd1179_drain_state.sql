-- SYRD-1179: what the listener last saw of a drain: draining or drained, and who is still working. One row per pause,
-- overwritten every couple of seconds while the drain stands; only shown.
-- schema.sql carries the same.

BEGIN;

CREATE TABLE IF NOT EXISTS ticket_board.work_pause_drain (
    pause_id bigint PRIMARY KEY REFERENCES ticket_board.work_pauses(id) ON DELETE CASCADE,
    state jsonb NOT NULL,
    seen_at timestamptz NOT NULL
);
REVOKE ALL ON ticket_board.work_pause_drain FROM PUBLIC;

-- The listener's look, kept only while that pause is the standing drain.
CREATE OR REPLACE FUNCTION ticket_board.note_work_pause_drain(p_pause bigint, p_state jsonb)
RETURNS boolean LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH noted AS (
        INSERT INTO ticket_board.work_pause_drain AS d (pause_id, state, seen_at)
        SELECT p.id, p_state, clock_timestamp() FROM ticket_board.work_pauses p
         WHERE p.id = p_pause AND p.ended_at IS NULL AND p.mode = 'drain'
        ON CONFLICT (pause_id) DO UPDATE SET state = EXCLUDED.state, seen_at = EXCLUDED.seen_at
        RETURNING 1)
    SELECT EXISTS (SELECT FROM noted);
$$;
REVOKE ALL ON FUNCTION ticket_board.note_work_pause_drain(bigint, jsonb) FROM PUBLIC;

-- The standing drain's last look, or NULL. `fresh` only when it was taken in the last 15 seconds and after the pause
-- last changed mode: an older one says nothing about now.
CREATE OR REPLACE FUNCTION ticket_board.work_pause_drain_status()
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT d.state || jsonb_build_object('seen_at', d.seen_at, 'fresh',
               d.seen_at > clock_timestamp() - interval '15 seconds'
               AND d.seen_at > coalesce((p.changes->-1->>'at')::timestamptz, p.began_at))
      FROM ticket_board.work_pause_drain d JOIN ticket_board.work_pauses p ON p.id = d.pause_id
     WHERE p.ended_at IS NULL AND p.mode = 'drain';
$$;
REVOKE ALL ON FUNCTION ticket_board.work_pause_drain_status() FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_work_pause_drain(bigint, jsonb) TO ticket_board_listener;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.work_pause_drain_status() TO ticket_board_service;
    END IF;
END $$;

COMMIT;
