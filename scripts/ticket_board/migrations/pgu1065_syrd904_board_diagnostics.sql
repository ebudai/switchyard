-- SYRD-904 (pgu1065): a read-only diagnostics answer on every board. The listener, which runs as the tenant's owner,
-- publishes its own health and what it sees of each role's pane (note_listener_health); board_diagnostics() answers
-- from the database alone, so the board service never reads an owner file to say how a tenant is doing.
--
-- schema.sql carries the same.

BEGIN;

-- SYRD-904: what the listener last said of itself and of each role's pane. One row; the listener rewrites it every
-- few seconds (scripts/ticket_board/listener_health.py), and a row not rewritten for a minute reads as not running.
CREATE TABLE IF NOT EXISTS ticket_board.listener_health (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    pid integer NOT NULL CHECK (pid > 0),
    process_started_at timestamptz,
    connected_at timestamptz NOT NULL,
    build_id text NOT NULL DEFAULT '',
    -- role -> {pane_up, process_live, model}, as note_listener_health kept it: nothing else gets in.
    panes jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(panes) = 'object'),
    published_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- The listener's own report. Only the listener writes it, and only what is kept here reaches the board: a boolean or
-- null for the pane and its process, and a model name of plain characters, for each role the board declares.
CREATE OR REPLACE FUNCTION ticket_board.note_listener_health(p_pid integer, p_process_started_at timestamptz,
                                                             p_connected_at timestamptz, p_build_id text,
                                                             p_panes jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_panes jsonb := '{}'::jsonb;
    item record;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_listener_health');
    IF jsonb_typeof(p_panes) = 'object' THEN
        FOR item IN SELECT r.name, p_panes -> r.name AS seen FROM ticket_board.workflow_roles r
                     WHERE jsonb_typeof(p_panes -> r.name) = 'object' LOOP
            v_panes := v_panes || jsonb_build_object(item.name, jsonb_build_object(
                'pane_up', CASE WHEN jsonb_typeof(item.seen -> 'pane_up') = 'boolean' THEN item.seen -> 'pane_up' END,
                'process_live', CASE WHEN jsonb_typeof(item.seen -> 'process_live') = 'boolean'
                                     THEN item.seen -> 'process_live' END,
                'model', CASE WHEN item.seen ->> 'model' ~ '^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,79}$'
                              THEN item.seen ->> 'model' END));
        END LOOP;
    END IF;
    INSERT INTO ticket_board.listener_health AS h (singleton, pid, process_started_at, connected_at, build_id, panes,
                                                   published_at)
    VALUES (true, p_pid, p_process_started_at, p_connected_at,
            CASE WHEN p_build_id ~ '^[A-Za-z0-9._:+-]{1,80}$' THEN p_build_id ELSE '' END, v_panes, clock_timestamp())
    ON CONFLICT (singleton) DO UPDATE
       SET pid = EXCLUDED.pid, process_started_at = EXCLUDED.process_started_at,
           connected_at = EXCLUDED.connected_at, build_id = EXCLUDED.build_id, panes = EXCLUDED.panes,
           published_at = EXCLUDED.published_at;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_listener_health(integer, timestamptz, timestamptz, text, jsonb) FROM PUBLIC;

-- Why a pending notice waits, as a short name: its last error cut at the first ':', '(' or ' until ', kept only when
-- it is one snake_case word (role_runtime_unassigned, work_paused, provider_quota_hold ...) or one of the listener's
-- three spaced reasons (pane busy, finish current, board write in flight). Anything else -- a raw send error, say --
-- is 'other', so no free text the listener once recorded reaches the answer.
CREATE OR REPLACE FUNCTION ticket_board.notification_wait_reason(p_last_error text)
RETURNS text LANGUAGE sql IMMUTABLE SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE
        WHEN p_last_error IS NULL OR btrim(p_last_error) = '' THEN 'queued'
        WHEN k.reason ~ '^[a-z][a-z0-9_]{0,62}$' OR k.reason IN ('pane busy', 'finish current', 'board write in flight')
            THEN k.reason
        ELSE 'other'
    END
    FROM (SELECT btrim(regexp_replace(p_last_error, '\s*(\(|:|\suntil\s).*$', '')) AS reason) k;
$$;
REVOKE ALL ON FUNCTION ticket_board.notification_wait_reason(text) FROM PUBLIC;

-- The answer GET /api/diagnostics serves (scripts/ticket_board/board_diagnostics.py adds the board's own build and
-- start). Every value is a role name, a runtime, a tmux target, a time, a count or a short reason: no token, no
-- message or payload, no path, and nothing from any file.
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
                                        WHERE q.dead_lettered_at >= now_at - interval '1 day')),
        'work_pause', (SELECT jsonb_build_object('mode', p.mode, 'began_at', p.began_at, 'began_by', p.began_by,
                                                 'reason', p.reason, 'stop_since', p.stop_since)
                         FROM ticket_board.work_pauses p WHERE p.ended_at IS NULL),
        'schema', (SELECT m.name FROM ticket_board.schema_migrations m ORDER BY m.seq DESC LIMIT 1));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.board_diagnostics() FROM PUBLIC;

COMMIT;
