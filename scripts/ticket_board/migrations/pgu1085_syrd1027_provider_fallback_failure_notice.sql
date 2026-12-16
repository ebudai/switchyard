-- SYRD-1027 (pgu1085): alert the Director once per episode when a provider fallback
-- switch or restore fails or is non-transiently refused.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.note_provider_fallback_failure(
    p_role text, p_episode text, p_message text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    anchor text;
    dedupe text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_provider_fallback_failure');
    IF btrim(coalesce(p_role, '')) = '' OR btrim(coalesce(p_episode, '')) = ''
            OR btrim(coalesce(p_message, '')) = '' OR length(p_message) > 4000 THEN
        RETURN false;
    END IF;
    dedupe := 'provider_fallback_failure:' || p_role || ':' || p_episode;
    PERFORM pg_advisory_xact_lock(hashtext(dedupe));
    IF EXISTS (SELECT 1 FROM ticket_board.ticket_notification_queue q WHERE q.dedupe_key = dedupe)
       OR EXISTS (SELECT 1 FROM ticket_board.notification_trace nt
                  WHERE nt.kind = 'ticket_update' AND nt.event = 'enqueue' AND nt.detail->>'dedupe_key' = dedupe) THEN
        RETURN false;
    END IF;
    anchor := coalesce(
        ticket_board.provider_hold_anchor(p_role),
        ticket_board.director_notice_anchor());
    IF anchor IS NULL THEN
        RETURN false;
    END IF;
    PERFORM ticket_board.enqueue_notification(
        anchor, 'ticket_update', 'director', p_message,
        jsonb_build_object('kind', 'provider_fallback_failure', 'id', anchor, 'target_role', 'director',
                           'role', p_role, 'episode', p_episode, 'message', p_message),
        dedupe);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_provider_fallback_failure(text, text, text) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_provider_fallback_failure(text, text, text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
