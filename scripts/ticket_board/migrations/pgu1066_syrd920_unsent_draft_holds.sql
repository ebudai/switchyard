-- SYRD-920 (pgu1066): a composer hold is about one draft. On 2026-11-28 a lone `-` in main's prompt held every
-- notice for main for about 22 minutes, and SYRD-570's alert, due after 30, never came. The listener now hands
-- note_composer_hold the draft it read (sha256, length, an excerpt with no control characters) and the pane; a
-- different draft closes the episode (draft_changed) and opens a new one, so the alert -- once per episode, after the
-- window, now 5 minutes by default -- is about a draft nobody has touched for that long, and names it. The old
-- four-argument note stays, as a wrapper without a draft, for a listener older than this. board_diagnostics() lists
-- the holds (deliveries.unsent_drafts).
--
-- schema.sql carries the same.

BEGIN;

ALTER TABLE ticket_board.composer_hold_episodes
    DROP CONSTRAINT IF EXISTS composer_hold_episodes_clear_reason_check,
    ADD CONSTRAINT composer_hold_episodes_clear_reason_check CHECK (clear_reason IS NULL
        OR clear_reason IN ('delivered', 'superseded', 'dead_lettered', 'work_resumed', 'draft_changed')),
    ADD COLUMN IF NOT EXISTS draft_sha256 text CHECK (draft_sha256 IS NULL OR draft_sha256 ~ '^[0-9a-f]{64}$'),
    ADD COLUMN IF NOT EXISTS draft_length integer CHECK (draft_length IS NULL OR draft_length >= 0),
    ADD COLUMN IF NOT EXISTS draft_excerpt text CHECK (draft_excerpt IS NULL OR length(draft_excerpt) <= 40),
    ADD COLUMN IF NOT EXISTS target text;

CREATE OR REPLACE FUNCTION ticket_board.close_composer_hold(p_episode_id bigint, p_how text, p_ticket_id text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    ep ticket_board.composer_hold_episodes%ROWTYPE;
    notice text;
BEGIN
    UPDATE ticket_board.composer_hold_episodes
    SET cleared_at = clock_timestamp(), clear_reason = p_how
    WHERE id = p_episode_id AND cleared_at IS NULL
    RETURNING * INTO ep;
    IF NOT FOUND OR ep.alert_notification_id IS NULL THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT FROM ticket_board.ticket_notification_queue a WHERE a.id = ep.alert_notification_id) THEN
        -- Not sent yet: the Director need never hear about a hold that is over.
        PERFORM ticket_board.record_notification_trace(
            a.ticket_id, a.id, a.target_role, a.kind, 'discard', NULL, 'composer_hold_cleared', NULL,
            jsonb_build_object('reason', 'composer_hold_cleared', 'episode', ep.id, 'clear_reason', p_how))
        FROM ticket_board.ticket_notification_queue a WHERE a.id = ep.alert_notification_id;
        DELETE FROM ticket_board.ticket_notification_queue WHERE id = ep.alert_notification_id;
        RETURN;
    END IF;
    IF p_ticket_id IS NULL OR NOT EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = p_ticket_id) THEN
        RETURN;  -- nothing to say it on
    END IF;
    notice := format('The composer hold on %s''s pane (%s) reported at %s has ended: %s.',
                     ep.target_role, array_to_string(ep.ticket_ids, ', '),
                     to_char(ep.alerted_at, 'YYYY-MM-DD HH24:MI:SS TZ'),
                     CASE p_how WHEN 'delivered' THEN 'its ticket notices were delivered'
                                WHEN 'superseded' THEN 'its ticket notices were no longer needed and were dropped'
                                WHEN 'dead_lettered' THEN 'its ticket notices were dead-lettered'
                                WHEN 'draft_changed' THEN 'its draft changed, so someone is at it; if the new one '
                                    'sits unchanged, that is a new hold, told on its own'
                                ELSE format('%s is working again, so its notices wait behind that work as usual',
                                            ep.target_role) END);
    PERFORM ticket_board.enqueue_notification(
        p_ticket_id, 'ticket_update', 'director', notice,
        jsonb_build_object('kind', 'composer_hold', 'id', p_ticket_id, 'target_role', 'director',
                           'episode', ep.id, 'role', ep.target_role, 'cleared', p_how, 'message', notice),
        'composer_hold_cleared:' || ep.id);
END;
$$;

-- A gate deferral. A composer hold under a trusted idle hook (p_composer) opens or
-- joins the role's episode, and tells the Director once it has lasted
-- p_alert_after; any other deferral means the role is working, which ends it.
-- SYRD-920: the draft the composer holds (its sha256, length, an excerpt with no
-- control characters, and the pane) comes with it. A different draft is a new
-- stall -- someone is at it -- so the episode closes (draft_changed) and a new one
-- opens: an episode lasts exactly as long as one draft sits unchanged, and the
-- alert says so. A NULL draft is a composer that could not be read.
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
    IF FOUND AND ep.draft_sha256 IS DISTINCT FROM v_sha THEN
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
        target = coalesce(EXCLUDED.target, e.target)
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

-- SYRD-570's four arguments, for a listener older than SYRD-920: no draft, so one stall per hold as before.
CREATE OR REPLACE FUNCTION ticket_board.note_composer_hold(
    p_notification_id bigint, p_reason text, p_composer boolean, p_alert_after interval)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.note_composer_hold(p_notification_id, p_reason, p_composer, p_alert_after,
                                            NULL::text, NULL::integer, NULL::text, NULL::text);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.board_diagnostics()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    now_at timestamptz := clock_timestamp();
    health ticket_board.listener_health;
    v_running boolean;
BEGIN
    SELECT * INTO health FROM ticket_board.listener_health WHERE singleton;
    v_running := health.published_at IS NOT NULL AND health.published_at >= now_at - interval '60 seconds';
    RETURN jsonb_build_object(
        'generated_at', now_at,
        'roles', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                       'role', r.name,
                       'active', r.active,
                       'runtime', r.runtime,
                       'target', r.target,
                       'state', CASE
                           WHEN NOT r.active OR r.runtime IS NULL THEN 'inactive'
                           WHEN a.role IS NOT NULL AND r.live IS TRUE THEN 'registered'
                           WHEN a.role IS NOT NULL AND r.live IS FALSE THEN 'registered, process gone'
                           WHEN a.role IS NOT NULL THEN 'registered, process unknown'
                           WHEN r.pane_up IS TRUE THEN 'pane up, not registered'
                           WHEN r.pane_up IS FALSE THEN 'no pane, not registered'
                           ELSE 'not registered, pane unknown' END,
                       'pane', jsonb_build_object('up', r.pane_up, 'process_live', r.live,
                                                  'seen_at', CASE WHEN r.seen THEN health.published_at END),
                       'registration', CASE WHEN a.role IS NULL THEN NULL ELSE jsonb_build_object(
                           'runtime', a.runtime, 'target', a.actual_target, 'registered_at', a.registered_at,
                           'generation', a.generation,
                           'matches_declaration', a.runtime IS NOT DISTINCT FROM r.runtime
                                                  AND a.actual_target IS NOT DISTINCT FROM r.target) END,
                       'model', r.model) ORDER BY r.name)
              FROM (SELECT w.name,
                           CASE WHEN jsonb_typeof(w.definition -> 'active') = 'boolean'
                                THEN (w.definition ->> 'active')::boolean ELSE false END AS active,
                           nullif(w.definition ->> 'runtime', '') AS runtime,
                           nullif(w.definition ->> 'target', '') AS target,
                           v_running AND health.panes ? w.name AS seen,
                           CASE WHEN v_running THEN (health.panes -> w.name ->> 'pane_up')::boolean END AS pane_up,
                           CASE WHEN v_running THEN (health.panes -> w.name ->> 'process_live')::boolean END AS live,
                           CASE WHEN v_running THEN health.panes -> w.name ->> 'model' END AS model
                      FROM ticket_board.workflow_roles w) r
              LEFT JOIN ticket_board.role_runtime_assignments a ON a.role = r.name), '[]'::jsonb),
        'listener', jsonb_build_object(
            'running', v_running,
            'pid', health.pid,
            'process_started_at', health.process_started_at,
            'connected_at', health.connected_at,
            'published_at', health.published_at,
            'seconds_since_published', floor(extract(epoch FROM now_at - health.published_at))::integer,
            'build_id', nullif(health.build_id, ''),
            'last_delivery', (SELECT jsonb_build_object('at', t.ts, 'role', t.target_role, 'kind', t.kind)
                                FROM ticket_board.notification_trace t
                               WHERE t.event IN ('send', 'send_unconfirmed')
                               ORDER BY t.ts DESC, t.id DESC LIMIT 1)),
        'deliveries', jsonb_build_object(
            'pending', coalesce((
                SELECT jsonb_agg(jsonb_build_object(
                           'reason', p.reason, 'count', p.n,
                           'oldest_age_seconds', floor(extract(epoch FROM now_at - p.oldest))::integer,
                           'next_attempt_at', p.next_at,
                           'next_attempt_in_seconds', floor(extract(epoch FROM p.next_at - now_at))::integer,
                           'roles', p.roles) ORDER BY p.n DESC, p.reason)
                  FROM (SELECT g.reason, sum(g.n)::integer AS n, min(g.oldest) AS oldest, min(g.next_at) AS next_at,
                               jsonb_object_agg(g.target_role, g.n) AS roles
                          FROM (SELECT ticket_board.notification_wait_reason(q.last_error) AS reason, q.target_role,
                                       count(*) AS n, min(q.created_at) AS oldest, min(q.next_attempt_at) AS next_at
                                  FROM ticket_board.ticket_notification_queue q
                                 WHERE q.claimed_at IS NULL AND q.dead_lettered_at IS NULL
                                 GROUP BY 1, 2) g
                         GROUP BY g.reason) p), '[]'::jsonb),
            'in_flight', (SELECT count(*) FROM ticket_board.ticket_notification_queue q
                           WHERE q.claimed_at IS NOT NULL AND q.dead_lettered_at IS NULL),
            'dead_lettered_last_day', (SELECT count(*) FROM ticket_board.ticket_notification_queue q
                                        WHERE q.dead_lettered_at >= now_at - interval '1 day'),
            -- SYRD-920: notices held behind a role's unsent draft, one entry per hold, with how long that draft has
            -- sat unchanged. Lengths and counts only: no draft text, no ticket (the alert names those).
            'unsent_drafts', coalesce((
                SELECT jsonb_agg(jsonb_build_object(
                           'reason', CASE WHEN e.draft_sha256 IS NULL THEN 'unreadable composer' ELSE 'unsent draft' END,
                           'role', e.target_role, 'target', e.target,
                           'draft_age_seconds', floor(extract(epoch FROM now_at - e.held_since))::integer,
                           'draft_length', e.draft_length,
                           'notices', (SELECT count(*) FROM ticket_board.ticket_notification_queue h
                                        WHERE h.id = ANY(e.notification_ids) AND h.dead_lettered_at IS NULL),
                           'director_told', e.alerted_at IS NOT NULL) ORDER BY e.held_since)
                  FROM ticket_board.composer_hold_episodes e WHERE e.cleared_at IS NULL), '[]'::jsonb)),
        'work_pause', (SELECT jsonb_build_object('mode', p.mode, 'began_at', p.began_at, 'began_by', p.began_by,
                                                 'reason', p.reason, 'stop_since', p.stop_since)
                         FROM ticket_board.work_pauses p WHERE p.ended_at IS NULL),
        'schema', (SELECT m.name FROM ticket_board.schema_migrations m ORDER BY m.seq DESC LIMIT 1));
END;
$$;

REVOKE EXECUTE ON FUNCTION ticket_board.note_composer_hold(bigint, text, boolean, interval, text, integer, text, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_composer_hold(bigint, text, boolean, interval, text, integer, text, text)
    TO ticket_board_listener;

COMMIT;
