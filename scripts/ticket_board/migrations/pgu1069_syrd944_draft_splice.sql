-- SYRD-944 (pgu1069): a board notice typed into a person's half-written message is told to the Director, once.
--
-- sapi (2026-11-28): "One of the two arrived spliced into the middle of a User message in the Director's pane, so the
-- User's request was unreadable until they resent it." The listener now never types into a composer holding a draft
-- (it reads it right before directorctl runs, and directorctl reads it again right before its keys). tmux cannot make
-- that look and the keys one step, so a person who begins typing in the milliseconds between them gets the notice's
-- text in their draft; directorctl sees it before Enter and presses none, so nothing is submitted. Then the listener
-- calls note_draft_splice: one Director notice per notification, naming the pane, so the person knows to look at what
-- they wrote. The notice itself waits and is typed once that composer is empty. Nothing touches the draft.
CREATE TABLE IF NOT EXISTS ticket_board.draft_splices (
    notification_id bigint PRIMARY KEY,
    ticket_id text NOT NULL,
    target_role text NOT NULL,
    pane text NOT NULL,
    noticed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    alert_notification_id bigint
);

CREATE OR REPLACE FUNCTION ticket_board.note_draft_splice(p_notification_id bigint, p_pane text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    q ticket_board.ticket_notification_queue%ROWTYPE;
    added integer;
    notice text;
    alert_id bigint;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_draft_splice');
    IF btrim(coalesce(p_pane, '')) = '' THEN
        RETURN false;
    END IF;
    SELECT * INTO q FROM ticket_board.ticket_notification_queue
    WHERE id = p_notification_id AND dead_lettered_at IS NULL;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    INSERT INTO ticket_board.draft_splices (notification_id, ticket_id, target_role, pane)
    VALUES (q.id, q.ticket_id, q.target_role, left(p_pane, 200))
    ON CONFLICT (notification_id) DO NOTHING;
    GET DIAGNOSTICS added = ROW_COUNT;
    IF added = 0 THEN
        RETURN false;
    END IF;
    notice := format('A board notice for %s (%s) was typed into a message someone had half-written in %s''s pane '
        '(%s): their text was not sent, and it now holds the notice''s words too. Ask them to check that message '
        'before sending it. The notice itself is delivered once that pane''s composer is empty.',
        q.target_role, q.ticket_id, q.target_role, left(p_pane, 200));
    alert_id := ticket_board.enqueue_notification(
        q.ticket_id, 'ticket_update', 'director', notice,
        jsonb_build_object('kind', 'draft_splice', 'id', q.ticket_id, 'target_role', 'director',
                           'role', q.target_role, 'pane', left(p_pane, 200), 'notification_id', q.id,
                           'message', notice),
        'draft_splice:' || q.id);
    UPDATE ticket_board.draft_splices SET alert_notification_id = alert_id WHERE notification_id = q.id;
    RETURN true;
END;
$$;

REVOKE ALL ON ticket_board.draft_splices FROM PUBLIC;
GRANT SELECT ON ticket_board.draft_splices TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.note_draft_splice(bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_draft_splice(bigint, text) TO ticket_board_listener;
