-- SYRD-950 (pgu1076): a role that had a conversation to resume, starting a fresh one at its launch, is told to the
-- Director, once per role and conversation.
--
-- rlg's 2026-12-01 launch started roles fresh with nothing but a line on the launching terminal and an entry in the
-- pane's own resume history, which only the tenant's account can read. The launcher now notes each start that leaves a
-- conversation behind (the provider's store does not hold it, its provenance refuses it, a resume failed, or a record
-- the role resumed before is gone; not a deliberate fresh start, an ephemeral role or a role's first start), and the
-- pane hands that note to its board in its runtime registration. note_fresh_start records it and queues one Director
-- ticket_update, on director_notice_anchor()'s ticket (SYRD-953). A resume of a conversation its agy had left, its
-- record refusing the one agy moved to, is told too (agy_switch_refused), in its own words. It is called by the registration's own
-- statement, after register_role_runtime has published the pane: only the board service runs it.
CREATE TABLE IF NOT EXISTS ticket_board.fresh_start_reports (
    role text NOT NULL,
    session_id text NOT NULL,
    event text NOT NULL,
    detail text NOT NULL DEFAULT '',
    noticed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    notification_id bigint,
    PRIMARY KEY (role, session_id)
);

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
               'is not in that pane: nothing was resumed, though its last conversation is still where the '
               'provider keeps it.',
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

REVOKE ALL ON ticket_board.fresh_start_reports FROM PUBLIC;
GRANT SELECT ON ticket_board.fresh_start_reports TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.note_fresh_start(text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_fresh_start(text, jsonb) TO ticket_board_service;
