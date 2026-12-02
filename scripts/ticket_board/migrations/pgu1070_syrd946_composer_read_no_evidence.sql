-- SYRD-946 (pgu1070): a composer read that failed is no evidence that a draft changed.
--
-- SYRD-920 closes a composer-hold episode as draft_changed when the draft read differs from the episode's, so someone
-- typing is never reported. `IS DISTINCT FROM` also counted a failed read (NULL: read_composer could not read the
-- pane, or cursor_state_unavailable) against a draft as a change, so a stuck draft whose reads failed now and then
-- restarted its clock on every flip and could go unreported again -- what SYRD-920 exists to stop. And an episode
-- SYRD-570 opened, with no draft, closed as draft_changed at its first fingerprinted deferral after the deploy, telling
-- the Director a draft changed that had not.
--
-- Now only two drafts read, and different, close an episode; a failed read keeps the episode's draft and its clock, and
-- an episode with no draft takes the first one read, staying open (told or not). schema.sql carries the same.

CREATE OR REPLACE FUNCTION ticket_board.note_composer_hold(
    p_notification_id bigint, p_reason text, p_composer boolean, p_alert_after interval,
    p_draft_sha256 text, p_draft_length integer, p_draft_excerpt text, p_target text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    now_at timestamptz := clock_timestamp();
    q ticket_board.ticket_notification_queue%ROWTYPE;
    ep ticket_board.composer_hold_episodes%ROWTYPE;
    held_ids bigint[];
    held_tickets text[];
    most_attempts integer;
    project text := coalesce(nullif(ticket_board.declared_workflow()->>'project', ''), '<project>');
    notice text;
    alert_id bigint;
    v_sha text := CASE WHEN p_draft_sha256 ~ '^[0-9a-f]{64}$' THEN p_draft_sha256 END;
    v_length integer := CASE WHEN v_sha IS NOT NULL AND p_draft_length >= 0 THEN p_draft_length END;
    v_excerpt text := CASE WHEN v_sha IS NOT NULL
                           THEN left(regexp_replace(coalesce(p_draft_excerpt, ''), '[[:cntrl:]]', '', 'g'), 40) END;
    v_target text := CASE WHEN p_target ~ '^[A-Za-z0-9_.:@%-]{1,128}$' THEN p_target END;
    minutes bigint;
    unchanged text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_composer_hold');
    SELECT * INTO q FROM ticket_board.ticket_notification_queue
    WHERE id = p_notification_id AND dead_lettered_at IS NULL;
    -- The Director's own pane is not alerted about: the alert would wait there too.
    IF NOT FOUND OR q.target_role = 'director' THEN
        RETURN;
    END IF;
    SELECT * INTO ep FROM ticket_board.composer_hold_episodes
    WHERE target_role = q.target_role AND cleared_at IS NULL FOR UPDATE;
    IF NOT coalesce(p_composer, false) THEN
        IF FOUND THEN
            PERFORM ticket_board.close_composer_hold(ep.id, 'work_resumed', q.ticket_id);
        END IF;
        RETURN;
    END IF;
    -- SYRD-946: only a different draft read is a new stall. A read that failed (NULL) is no evidence: the episode keeps
    -- its draft and its clock; an episode with none yet takes the first one read (the join below), without closing.
    IF FOUND AND ep.draft_sha256 IS NOT NULL AND v_sha IS NOT NULL AND ep.draft_sha256 <> v_sha THEN
        PERFORM ticket_board.close_composer_hold(ep.id, 'draft_changed', q.ticket_id);
    END IF;
    INSERT INTO ticket_board.composer_hold_episodes AS e
        (target_role, reason, held_since, last_held_at, notification_ids, ticket_ids,
         draft_sha256, draft_length, draft_excerpt, target)
    VALUES (q.target_role, p_reason, now_at, now_at, ARRAY[q.id], ARRAY[q.ticket_id], v_sha, v_length, v_excerpt,
            v_target)
    ON CONFLICT (target_role) WHERE cleared_at IS NULL DO UPDATE
    SET last_held_at = now_at,
        reason = EXCLUDED.reason,
        notification_ids = CASE WHEN q.id = ANY(e.notification_ids) THEN e.notification_ids
                                ELSE e.notification_ids || q.id END,
        ticket_ids = CASE WHEN q.ticket_id = ANY(e.ticket_ids) THEN e.ticket_ids
                          ELSE e.ticket_ids || q.ticket_id END,
        target = coalesce(EXCLUDED.target, e.target),
        draft_sha256 = coalesce(e.draft_sha256, EXCLUDED.draft_sha256),
        draft_length = CASE WHEN e.draft_sha256 IS NULL THEN EXCLUDED.draft_length ELSE e.draft_length END,
        draft_excerpt = CASE WHEN e.draft_sha256 IS NULL THEN EXCLUDED.draft_excerpt ELSE e.draft_excerpt END
    RETURNING * INTO ep;
    IF ep.alerted_at IS NOT NULL OR now_at - ep.held_since < p_alert_after THEN
        RETURN;
    END IF;
    SELECT array_agg(h.id ORDER BY h.id), array_agg(DISTINCT h.ticket_id), max(h.attempts)
    INTO held_ids, held_tickets, most_attempts
    FROM ticket_board.ticket_notification_queue h
    WHERE h.id = ANY(ep.notification_ids) AND h.dead_lettered_at IS NULL;
    minutes := floor(extract(epoch FROM now_at - ep.held_since) / 60)::bigint;
    unchanged := CASE WHEN ep.draft_sha256 IS NULL
        THEN format('a composer whose text cannot be read (%s)', ep.reason)
        ELSE format('an unsent draft that has not changed in that time: %s character%s, "%s"',
                    ep.draft_length, CASE WHEN ep.draft_length = 1 THEN '' ELSE 's' END, ep.draft_excerpt) END;
    notice := format(
        '%s''s pane%s has held %s ticket notice%s (%s) for %s minute%s, %s delivery attempt%s, behind %s. %s''s own '
        'hook says its turn is over. Nothing was typed into, cleared or sent: the board never types over a draft. If a '
        'person is writing there, leave it: the notices go out once the line is sent or emptied. If it is leftover '
        'text nobody is writing, look with `switchyard attach %s %s` and empty the composer yourself; the next delivery '
        'pass sends them.',
        ep.target_role, CASE WHEN ep.target IS NULL THEN '' ELSE format(' (%s)', ep.target) END,
        cardinality(held_ids), CASE WHEN cardinality(held_ids) = 1 THEN '' ELSE 's' END,
        array_to_string(held_tickets, ', '), minutes, CASE WHEN minutes = 1 THEN '' ELSE 's' END,
        most_attempts, CASE WHEN most_attempts = 1 THEN '' ELSE 's' END,
        unchanged, ep.target_role, project, ep.target_role);
    alert_id := ticket_board.enqueue_notification(
        q.ticket_id, 'ticket_update', 'director', notice,
        jsonb_build_object('kind', 'composer_hold', 'id', q.ticket_id, 'target_role', 'director',
                           'episode', ep.id, 'role', ep.target_role, 'reason', ep.reason, 'target', ep.target,
                           'held_since', ep.held_since, 'attempts', most_attempts,
                           'draft_length', ep.draft_length, 'draft_excerpt', ep.draft_excerpt,
                           'notification_ids', to_jsonb(held_ids), 'message', notice),
        'composer_hold:' || ep.id);
    UPDATE ticket_board.composer_hold_episodes
    SET alerted_at = now_at, alert_notification_id = alert_id
    WHERE id = ep.id;
END;
$$;
