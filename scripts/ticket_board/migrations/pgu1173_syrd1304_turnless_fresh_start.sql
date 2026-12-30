-- SYRD-1304 (pgu1173): a role that never had a conversation, restarted, was reported as having lost one. Its
-- conversation's file is written only with its first message, so a missing file alone proves nothing. The launcher
-- now reports a refused resume only when a turn began in that conversation (scripts/fresh_start_note.py), so a
-- notice reaches this function only for a conversation that had turns. Its words no longer claim that the
-- conversation is still where the provider keeps it, which a file that is gone does not show.
--
-- The function keeps its signature and its other notices; only the words of the fresh-start notice change.
CREATE OR REPLACE FUNCTION ticket_board.note_fresh_start(p_role text, p_note jsonb)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_session text;
    v_event text;
    v_detail text;
    added integer;
    anchor text;
    notice text;
    queued bigint;
BEGIN
    IF p_note IS NULL OR jsonb_typeof(p_note) <> 'object' OR btrim(coalesce(p_role, '')) = '' THEN
        RETURN false;
    END IF;
    v_session := coalesce(p_note->>'session_id', '');
    v_event := btrim(coalesce(p_note->>'event', ''));
    v_detail := left(btrim(regexp_replace(coalesce(p_note->>'detail', ''), '[[:cntrl:]]+', ' ', 'g')), 500);
    -- Audit's kick-back: the id is a role's word, typed into the Director's pane and the record's key -- a
    -- conversation id's shape or nothing, never a control character or a space.
    IF v_session !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' OR v_event !~ '^[a-z_]{1,64}$' THEN
        RETURN false;
    END IF;
    INSERT INTO ticket_board.fresh_start_reports (role, session_id, event, detail)
    VALUES (p_role, v_session, v_event, v_detail)
    ON CONFLICT (role, session_id) DO NOTHING;
    GET DIAGNOSTICS added = ROW_COUNT;
    IF added = 0 THEN
        RETURN false;
    END IF;
    anchor := ticket_board.director_notice_anchor();  -- SYRD-953's: about a role's pane, not a ticket
    IF anchor IS NULL THEN
        RETURN true;  -- recorded; a board with no ticket has nothing to hang a notice on
    END IF;
    notice := CASE WHEN v_event = 'agy_switch_refused' THEN
        -- The pane resumed, but a conversation its provider had left: its record refused the one it moved to.
        format('%s resumed %s at its launch, but its provider had moved to another conversation in its worktree, which '
               'its record refused and the launcher could not take (%s)%s. Its latest context may not be in that pane.',
               p_role, v_session, v_event, CASE WHEN v_detail = '' THEN '' ELSE ': ' || v_detail END)
    ELSE
        format('%s started a fresh conversation at its launch instead of resuming %s (%s)%s. Its earlier context '
               'is not in that pane: nothing was resumed.',
               p_role, v_session, v_event, CASE WHEN v_detail = '' THEN '' ELSE ': ' || v_detail END)
    END;
    queued := ticket_board.enqueue_notification(
        anchor, 'ticket_update', 'director', notice,
        jsonb_build_object('kind', 'fresh_start', 'id', anchor, 'target_role', 'director', 'role', p_role,
                           'session_id', v_session, 'event', v_event, 'message', notice),
        'fresh_start:' || p_role || ':' || v_session);
    UPDATE ticket_board.fresh_start_reports SET notification_id = queued WHERE role = p_role AND session_id = v_session;
    RETURN true;
END;
$$;

REVOKE EXECUTE ON FUNCTION ticket_board.note_fresh_start(text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_fresh_start(text, jsonb) TO ticket_board_service;
