-- SYRD-1192: the Director is told when the User pauses work.
--
-- pause_work queues one notice to the Director when somebody other than the Director sets a pause or changes its mode:
-- the mode, the reason, and to start and message nobody until it ends. work_pause_notice_is_current drops it once
-- that pause has ended or changed again. A pause the Director sets queues none.
-- schema.sql carries the same.

BEGIN;

-- SYRD-1192: the Director is told of a pause, or a change of its mode, that the Director did not set: the User sets
-- one on the board page, and the Director had no other way to learn of it. One notice for each, on the Director's own
-- anchor ticket; a board with no ticket has nowhere to hang it and no work to hold.
CREATE OR REPLACE FUNCTION ticket_board.tell_director_of_work_pause(p_pause ticket_board.work_pauses)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    anchor text := ticket_board.director_notice_anchor();
    change integer := jsonb_array_length(p_pause.changes);
BEGIN
    IF anchor IS NULL THEN RETURN; END IF;
    -- What to do comes before the reason: the Director's pane is typed only a notice's first 200 characters.
    PERFORM ticket_board.enqueue_notification(
        anchor, 'ticket_update', 'director', format(
            'WORK PAUSED: the User set %s. Until it ends, start nothing and message no role (`ticket-board-read '
            'pause`). Reason: %s', CASE p_pause.mode WHEN 'drain' THEN 'a drain' ELSE 'stop now' END,
            left(coalesce(p_pause.changes->-1->>'reason', p_pause.reason), 300)),
        jsonb_build_object('kind', 'work_pause_director', 'reason', 'work_pause_director', 'pause', p_pause.id,
                           'change', change, 'mode', p_pause.mode, 'id', anchor, 'target_role', 'director'),
        format('work-pause-director:%s:%s', p_pause.id, change));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.tell_director_of_work_pause(ticket_board.work_pauses) FROM PUBLIC;

-- Set the pause, or change its mode. The Director or the User, with a reason; repeating the standing mode changes
-- nothing. Returns what stands.
CREATE OR REPLACE FUNCTION ticket_board.pause_work(p_mode text, p_reason text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text;
    cur ticket_board.work_pauses;
    now_at timestamptz := clock_timestamp();
BEGIN
    actor := ticket_board.work_pause_actor('pause_work');
    IF p_mode IS NULL OR p_mode NOT IN ('drain', 'stop') THEN
        RAISE EXCEPTION 'a pause is drain or stop, not %', coalesce(p_mode, 'nothing');
    END IF;
    IF btrim(coalesce(p_reason, '')) = '' THEN RAISE EXCEPTION 'pausing work needs a reason'; END IF;
    PERFORM pg_advisory_xact_lock(hashtext('ticket_board.work_pauses'));
    SELECT * INTO cur FROM ticket_board.work_pauses WHERE ended_at IS NULL FOR UPDATE;
    IF cur.id IS NULL THEN
        INSERT INTO ticket_board.work_pauses (mode, began_at, began_by, reason, stop_since)
        VALUES (p_mode, now_at, actor, left(btrim(p_reason), 500), CASE WHEN p_mode = 'stop' THEN now_at END)
        RETURNING * INTO cur;
        PERFORM pg_notify('ticket_board_state_transition',
                          jsonb_build_object('kind', 'work_pause', 'pause', cur.id, 'mode', cur.mode)::text);
        IF actor <> 'director' THEN PERFORM ticket_board.tell_director_of_work_pause(cur); END IF;
        RETURN jsonb_build_object('pause', cur.id, 'began', true, 'changed', true, 'mode', cur.mode, 'by', actor);
    END IF;
    IF cur.mode = p_mode THEN
        RETURN jsonb_build_object('pause', cur.id, 'began', false, 'changed', false, 'mode', cur.mode,
                                  'by', cur.began_by);
    END IF;
    UPDATE ticket_board.work_pauses
       SET mode = p_mode,
           stop_since = CASE WHEN p_mode = 'stop' THEN now_at END,
           changes = changes || jsonb_build_array(jsonb_build_object(
               'at', now_at, 'by', actor, 'from', cur.mode, 'to', p_mode, 'reason', left(btrim(p_reason), 500)))
     WHERE id = cur.id RETURNING * INTO cur;
    PERFORM pg_notify('ticket_board_state_transition',
                      jsonb_build_object('kind', 'work_pause', 'pause', cur.id, 'mode', cur.mode)::text);
    IF actor <> 'director' THEN PERFORM ticket_board.tell_director_of_work_pause(cur); END IF;
    RETURN jsonb_build_object('pause', cur.id, 'began', false, 'changed', true, 'mode', cur.mode, 'by', actor);
END;
$$;

-- Whether a queued pause notice is still worth sending: a resume notice while its pause is over and no later pause has
-- begun since -- one that waited out a second pause would say work resumed after the wrong one; the Director's
-- background report while its pause stands.
CREATE OR REPLACE FUNCTION ticket_board.work_pause_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE p_payload->>'kind'
        WHEN 'work_resumed' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NOT NULL)
            AND NOT EXISTS (SELECT FROM ticket_board.work_pauses p WHERE p.id > (p_payload->>'pause')::bigint)
        -- SYRD-1151: the Director's list of who was not started, for as long as the resume it came with is the latest.
        WHEN 'work_resume_not_started' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NOT NULL)
            AND NOT EXISTS (SELECT FROM ticket_board.work_pauses p WHERE p.id > (p_payload->>'pause')::bigint)
        WHEN 'work_pause_background' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NULL)
        -- SYRD-1192: the Director's word of the User's pause, while that pause stands as it was told.
        WHEN 'work_pause_director' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NULL
               AND jsonb_array_length(p.changes) = (p_payload->>'change')::int)
        ELSE true END;
$$;

COMMIT;
