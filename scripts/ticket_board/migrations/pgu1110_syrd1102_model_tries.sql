-- SYRD-1102: the board finds the cheapest model and effort for each complexity level by trying, and uses it.
--
--   * a round also records what its tokens are worth, what it took of a plan's allowance and how long it waited;
--   * model_try_* hold the switch, what each ticket started with, and what was settled for each level. No role may read
--     them: that a ticket was a try is the Director's to see, through model_try_facts();
--   * model_results_facts() keeps its answer; its body is model_results_tickets(), which model_try_facts() shares.
-- Everything is worked out in model_choice.py and model_tries.py. schema.sql carries the same.

BEGIN;

-- What a round used, beside its tokens. NULL is not known, never a zero:
--   rated_usd         its tokens at the list prices of the models that answered. What it was worth, not what it cost us;
--   allowance_points  percentage points of a plan's weekly allowance, where the provider reports what is left (agy);
--   waited_seconds    time a free model's provider had no room.
ALTER TABLE ticket_board.ticket_token_usage
    ADD COLUMN IF NOT EXISTS rated_usd numeric CHECK (rated_usd >= 0),
    ADD COLUMN IF NOT EXISTS allowance_points numeric CHECK (allowance_points >= 0),
    ADD COLUMN IF NOT EXISTS waited_seconds numeric CHECK (waited_seconds >= 0);

-- What the board recorded of every finished ticket an implementer's session is known for, and how many it left out.
-- A value the board does not know is NULL. `history` is only for a ticket that was already there when the measuring
-- began (ticket_measure_past): what the board's record of its own notices says of it, or NULL where that is not whole.
-- For the functions that check who asks; NULL is every finished ticket.
CREATE OR REPLACE FUNCTION ticket_board.model_results_tickets(p_tickets text[])
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_auditors text[];
    v_tickets jsonb;
BEGIN
    SELECT coalesce(array_agg(DISTINCT o.name), ARRAY['audit']) INTO v_auditors
      FROM jsonb_array_elements(coalesce(ticket_board.declared_workflow()->'stages', '[]'::jsonb)) s,
           jsonb_array_elements_text(coalesce(s->'owners', '[]'::jsonb)) o(name)
     WHERE ticket_board.review_measure_stage(s->>'name') = 'review';
    WITH numbered AS (
        SELECT s.*, row_number() OVER (PARTITION BY s.ticket_id, s.role ORDER BY s.id) AS round_no
          FROM ticket_board.ticket_role_sessions s
          JOIN ticket_board.tickets t ON t.id = s.ticket_id AND t.state = 'done'
         WHERE p_tickets IS NULL OR s.ticket_id = ANY (p_tickets)
    ), rounds AS (
        SELECT s.ticket_id, bool_or(ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')) AS built,
               jsonb_agg(jsonb_build_object(
                   'role', s.role, 'audits', s.role = ANY (v_auditors), 'runtime', s.runtime, 'model', s.model,
                   'effort', s.effort, 'family', s.model_family, 'fallback', s.provider_mode = 'fallback',
                   'at', extract(epoch FROM s.recorded_at),
                   -- A row the commit record added by itself (complexity_usage.COMMIT_ONLY).
                   'commit_only', s.session_id = '' AND s.commit_hash IS NOT NULL AND s.effort = '' AND s.complexity IS NULL
                                  AND s.updated_at < s.recorded_at + interval '1 second',
                   'partial', u.usage_source IS NOT DISTINCT FROM 'partial',  -- in a second conversation too: no count
                   'models', u.models, 'calls', u.model_calls, 'counted_model', u.model, 'counted_effort', u.effort,
                   'tokens', u.total_tokens, 'cost_usd', u.cost_usd,
                   'input_tokens', u.input_tokens, 'cached_tokens', u.cached_input_tokens,
                   'cache_write_tokens', u.cache_write_tokens, 'output_tokens', u.output_tokens,
                   'rated_usd', u.rated_usd, 'allowance_points', u.allowance_points, 'waited_seconds', u.waited_seconds)
                   ORDER BY s.id) AS list
          FROM numbered s
          LEFT JOIN ticket_board.ticket_token_usage u
                 ON u.ticket_id = s.ticket_id AND u.role = s.role AND u.round = s.round_no
         WHERE s.role = ANY (v_auditors) OR ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
         GROUP BY s.ticket_id
    ), stays AS (
        SELECT p.ticket_id, jsonb_agg(jsonb_build_object(
                   'kind', p.kind, 'role', p.role, 'handed', extract(epoch FROM p.handed_at),
                   'left', extract(epoch FROM p.left_at),
                   'to', ticket_board.model_results_stage(p.left_to))
                   ORDER BY p.id) AS list
          FROM ticket_board.ticket_stage_periods p WHERE p.left_at IS NOT NULL GROUP BY p.ticket_id
    ), answers AS (
        SELECT a.ticket_id, jsonb_agg(jsonb_build_object(
                   'action', a.action, 'at', extract(epoch FROM a.recorded_at),
                   'problems', a.problems, 'missed', a.missed, 'base', a.base_commit) ORDER BY a.id) AS list
          FROM ticket_board.ticket_review_answers a GROUP BY a.ticket_id
    ), published AS (
        SELECT p.ticket_id, jsonb_agg(extract(epoch FROM p.finished_at) ORDER BY p.id) AS returns
          FROM ticket_board.publication_attempts p WHERE p.state = 'returned' GROUP BY p.ticket_id
    ), moves AS (
        SELECT n.ticket_id, min(n.id) AS id, min(n.ts) AS at,
               min(n.detail->'payload'->>'old_state') AS was, min(n.detail->'payload'->>'new_state') AS now
          FROM ticket_board.notification_trace n
          JOIN ticket_board.ticket_measure_past h ON h.ticket_id = n.ticket_id AND h.reviews IS NOT NULL
         WHERE n.event = 'enqueue' AND n.kind = 'transition' AND (p_tickets IS NULL OR n.ticket_id = ANY (p_tickets))
           AND n.detail->'payload'->>'old_state' <> n.detail->'payload'->>'new_state'
         GROUP BY n.ticket_id, n.detail->>'dedupe_key'
    ), moved AS (
        SELECT m.ticket_id, jsonb_agg(jsonb_build_object(
                   'at', extract(epoch FROM m.at),
                   'from', ticket_board.model_results_stage(m.was),
                   'to', ticket_board.model_results_stage(m.now))
                   ORDER BY m.id) AS list
          FROM moves m GROUP BY m.ticket_id
    ), handed AS (
        SELECT n.ticket_id, jsonb_agg(jsonb_build_object('at', extract(epoch FROM n.ts), 'role', n.target_role) ORDER BY n.id) AS list
          FROM ticket_board.notification_trace n
          JOIN ticket_board.ticket_measure_past h ON h.ticket_id = n.ticket_id AND h.reviews IS NOT NULL
         WHERE n.event = 'send' AND n.kind = 'transition' AND (p_tickets IS NULL OR n.ticket_id = ANY (p_tickets))
           AND n.target_role = n.ticket_assignee_at_event
           AND ticket_board.review_measure_stage(n.ticket_state_at_event) = 'implementation'
         GROUP BY n.ticket_id
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object(
               'id', t.id, 'commit', btrim(coalesce(t.commit_hash, '')) <> '',
               'done_at', extract(epoch FROM n.entered_current_state_at),
               -- As it was first rated or corrected: what Audit raised after a kick-back is not the level it was built at.
               'level', CASE WHEN lv.found THEN lv.complexity ELSE c.complexity END,
               'ratings', coalesce(rt.list, '[]'::jsonb),
               'rounds', r.list, 'stays', coalesce(s.list, '[]'::jsonb), 'answers', coalesce(a.list, '[]'::jsonb),
               'measured', h.ticket_id IS NULL OR (h.reviews = 0 AND h.implementation_seconds = 0),
               'publisher_returns', coalesce(p.returns, '[]'::jsonb),
               'history', CASE WHEN h.reviews IS NOT NULL THEN jsonb_build_object(
                   'moves', coalesce(m.list, '[]'::jsonb), 'handed', coalesce(d.list, '[]'::jsonb)) END)
               ORDER BY t.ticket_number), '[]'::jsonb)
      INTO v_tickets
      FROM ticket_board.tickets t
      JOIN rounds r ON r.ticket_id = t.id AND r.built
      LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
      LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
      LEFT JOIN LATERAL (SELECT true AS found, y.complexity FROM ticket_board.ticket_complexity_history y
                          WHERE y.ticket_id = t.id AND y.source <> 'audit_raise' ORDER BY y.id DESC LIMIT 1) lv ON true
      LEFT JOIN LATERAL (SELECT jsonb_agg(jsonb_build_object(
                             'rated', v.rated_complexity, 'verdict', v.verdict, 'action', v.action,
                             'at', extract(epoch FROM v.ts)) ORDER BY v.id) AS list
                           FROM ticket_board.ticket_complexity_verdicts v WHERE v.ticket_id = t.id) rt ON true
      LEFT JOIN ticket_board.ticket_measure_past h ON h.ticket_id = t.id
      LEFT JOIN published p ON p.ticket_id = t.id
      LEFT JOIN stays s ON s.ticket_id = t.id
      LEFT JOIN answers a ON a.ticket_id = t.id
      LEFT JOIN moved m ON m.ticket_id = t.id
      LEFT JOIN handed d ON d.ticket_id = t.id
     WHERE t.state = 'done';
    RETURN v_tickets;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.model_results_tickets(text[]) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.model_results_facts()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.current_app_actor();
BEGIN
    IF NOT ticket_board.actor_is_director(v_actor) THEN
        RAISE EXCEPTION '% cannot call model_results', v_actor USING ERRCODE = '42501';
    END IF;
    RETURN jsonb_build_object(
        'tickets', ticket_board.model_results_tickets(NULL),
        'finished', (SELECT count(*) FROM ticket_board.tickets t WHERE t.state = 'done'),
        'cancelled', (SELECT count(*) FROM ticket_board.tickets t WHERE t.state = 'cancelled'));
END;
$$;

-- The setting of the tries, for the whole project. Off until the Director turns it on.
CREATE TABLE IF NOT EXISTS ticket_board.model_try_settings (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    enabled boolean NOT NULL DEFAULT false,
    one_in integer NOT NULL DEFAULT 5 CHECK (one_in BETWEEN 2 AND 100),
    pinned integer[] NOT NULL DEFAULT '{}' CHECK (pinned <@ ARRAY[1, 2, 3]),
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- What each ticket started with, and whether that was a try. Written once, before the ticket's first work.
CREATE TABLE IF NOT EXISTS ticket_board.model_try_tickets (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    role text NOT NULL,
    level integer NOT NULL CHECK (level IN (1, 2, 3)),
    guarded boolean NOT NULL,
    tried boolean NOT NULL,
    runtime text NOT NULL,
    model text NOT NULL,
    effort text NOT NULL DEFAULT '',
    ways text[] NOT NULL,  -- every way of paying it could have been given (model_cost.WAYS): only alike ones are compared
    decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ended_why text NOT NULL DEFAULT '',
    counted_at timestamptz
);
CREATE INDEX IF NOT EXISTS model_try_tickets_role ON ticket_board.model_try_tickets (role, decided_at);

-- What was settled for each level (model_choice.Level.state), and every change with its figures.
CREATE TABLE IF NOT EXISTS ticket_board.model_try_levels (
    level integer PRIMARY KEY CHECK (level IN (1, 2, 3)),
    state jsonb NOT NULL,
    changes jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(changes) = 'array'),
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- What a provider said was left of a weekly allowance.
CREATE TABLE IF NOT EXISTS ticket_board.allowance_readings (
    allowance text NOT NULL,
    read_at timestamptz NOT NULL,
    remaining numeric NOT NULL CHECK (remaining BETWEEN 0 AND 1),
    reset_at timestamptz,
    PRIMARY KEY (allowance, read_at)
);
REVOKE ALL ON ticket_board.model_try_settings, ticket_board.model_try_tickets, ticket_board.model_try_levels,
    ticket_board.allowance_readings FROM PUBLIC;

-- What the listener needs to know before a hand-over. `runtimes` are the CLIs the role's tickets were started with here,
-- so that a pane left on another one goes back to the role's own; they are given with the tries off too.
CREATE OR REPLACE FUNCTION ticket_board.model_try_start(p_ticket text, p_role text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_role text := lower(btrim(coalesce(p_role, '')));
    v_runtimes jsonb;
    v_set ticket_board.model_try_settings%ROWTYPE;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('model_try_start');
    SELECT coalesce(jsonb_agg(DISTINCT y.runtime), '[]'::jsonb) INTO v_runtimes
      FROM ticket_board.model_try_tickets y WHERE y.role = v_role;
    SELECT * INTO v_set FROM ticket_board.model_try_settings WHERE singleton;
    IF NOT coalesce(v_set.enabled, false) THEN
        RETURN jsonb_build_object('enabled', false, 'runtimes', v_runtimes);
    END IF;
    RETURN (SELECT jsonb_build_object(
        'enabled', true, 'runtimes', v_runtimes, 'one_in', v_set.one_in, 'pinned', to_jsonb(v_set.pinned),
        'levels', (SELECT coalesce(jsonb_object_agg(l.level, l.state), '{}'::jsonb) FROM ticket_board.model_try_levels l),
        'decision', (SELECT to_jsonb(y) FROM ticket_board.model_try_tickets y WHERE y.ticket_id = t.id),
        'begun', EXISTS (SELECT FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = t.id
                          AND ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')),
        'sent_back', EXISTS (SELECT FROM ticket_board.ticket_stage_periods p WHERE p.ticket_id = t.id AND p.kind IN ('review', 'final')
                              AND ticket_board.review_measure_stage(p.left_to) = 'implementation'),
        'words', t.title || ' ' || coalesce(c.reason, ''),
        'size', (SELECT z.size FROM ticket_board.ticket_sizes z WHERE z.ticket_id = t.id))
      FROM ticket_board.tickets t LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
     WHERE t.id = p_ticket);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.model_try_start(text, text) FROM PUBLIC;

-- What a ticket starts with. Before its first work it may still change, as its role or its rating can; after that never.
CREATE OR REPLACE FUNCTION ticket_board.record_model_try(
    p_ticket text, p_role text, p_level integer, p_guarded boolean, p_tried boolean, p_runtime text, p_model text, p_effort text,
    p_ways text[])
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_model_try');
    IF EXISTS (SELECT FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = p_ticket
                AND ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')) THEN
        RETURN false;
    END IF;
    INSERT INTO ticket_board.model_try_tickets AS y (ticket_id, role, level, guarded, tried, runtime, model, effort, ways)
    SELECT t.id, lower(btrim(p_role)), p_level, p_guarded, p_tried, p_runtime, p_model, coalesce(p_effort, ''), p_ways
      FROM ticket_board.tickets t WHERE t.id = p_ticket
    ON CONFLICT (ticket_id) DO UPDATE SET role = EXCLUDED.role, level = EXCLUDED.level, guarded = EXCLUDED.guarded,
        tried = EXCLUDED.tried, runtime = EXCLUDED.runtime, model = EXCLUDED.model, effort = EXCLUDED.effort,
        ways = EXCLUDED.ways, decided_at = clock_timestamp(), ended_why = '';
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_model_try(text, text, integer, boolean, boolean, text, text, text, text[]) FROM PUBLIC;

-- The ticket could not start with it: it goes on with the normal setting, and is no evidence.
CREATE OR REPLACE FUNCTION ticket_board.end_model_try(p_ticket text, p_why text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('end_model_try');
    UPDATE ticket_board.model_try_tickets SET ended_why = left(btrim(p_why), 500)
     WHERE ticket_id = p_ticket AND ended_why = '' AND btrim(coalesce(p_why, '')) <> '';
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.end_model_try(text, text) FROM PUBLIC;

-- Everything the choice is made from: for the listener, which decides, and for the Director's command.
CREATE OR REPLACE FUNCTION ticket_board.model_try_facts()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    IF ticket_board.current_actor_role() = 'ticket_board_service' THEN
        IF NOT ticket_board.actor_is_director(ticket_board.current_app_actor()) THEN
            RAISE EXCEPTION '% cannot call model_tries', ticket_board.current_app_actor() USING ERRCODE = '42501';
        END IF;
    ELSE
        PERFORM ticket_board.require_ticket_board_listener('model_try_facts');
    END IF;
    RETURN jsonb_build_object(
        'settings', coalesce((SELECT to_jsonb(s) - 'singleton' FROM ticket_board.model_try_settings s),
                             '{"enabled": false, "one_in": 5, "pinned": []}'::jsonb),
        'mappings', coalesce((SELECT m.mappings FROM ticket_board.project_complexity_config m WHERE m.singleton), '{}'::jsonb),
        'levels', (SELECT coalesce(jsonb_object_agg(l.level, to_jsonb(l) - 'level'), '{}'::jsonb) FROM ticket_board.model_try_levels l),
        'decisions', (SELECT coalesce(jsonb_agg(to_jsonb(y) || jsonb_build_object(
                          'decided_at', extract(epoch FROM y.decided_at), 'counted_at', extract(epoch FROM y.counted_at), 'state', t.state)
                          ORDER BY y.decided_at, y.ticket_id), '[]'::jsonb)
                        FROM ticket_board.model_try_tickets y JOIN ticket_board.tickets t ON t.id = y.ticket_id),
        'tickets', ticket_board.model_results_tickets(ARRAY(
            SELECT y.ticket_id FROM ticket_board.model_try_tickets y WHERE y.decided_at > clock_timestamp() - interval '180 days')));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.model_try_facts() FROM PUBLIC;

-- When a round of a role ended: it left the stage, or the role was given other work. NULL while it goes on.
CREATE OR REPLACE FUNCTION ticket_board.role_round_end(p_session bigint)
RETURNS timestamptz LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT least(
        (SELECT min(p.left_at) FROM ticket_board.ticket_stage_periods p
          WHERE p.ticket_id = s.ticket_id AND p.role = s.role AND p.left_at > s.recorded_at),
        (SELECT min(n.recorded_at) FROM ticket_board.ticket_role_sessions n WHERE n.role = s.role AND n.id > s.id))
      FROM ticket_board.ticket_role_sessions s WHERE s.id = p_session;
$$;
REVOKE ALL ON FUNCTION ticket_board.role_round_end(bigint) FROM PUBLIC;

-- What an agy round took of its weekly allowance: the last reading before it less the first one after it. Not known, and
-- left so, when another round on the same allowance ran meanwhile, no reading is near enough, or the week began anew.
CREATE OR REPLACE FUNCTION ticket_board.settle_allowance_points()
RETURNS integer LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_done integer;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('settle_allowance_points');
    WITH numbered AS (
        SELECT s.id, s.ticket_id, s.role, s.recorded_at AS began,
               row_number() OVER (PARTITION BY s.ticket_id, s.role ORDER BY s.id) AS round_no
          FROM ticket_board.ticket_role_sessions s
         WHERE s.ticket_id IN (SELECT y.ticket_id FROM ticket_board.model_try_tickets y JOIN ticket_board.tickets t ON t.id = y.ticket_id
                                WHERE t.state <> 'done' OR t.updated_at > clock_timestamp() - interval '1 day')
    ), rounds AS (
        SELECT n.*, u.id AS usage_id, u.allowance_bucket, ticket_board.role_round_end(n.id) AS ended
          FROM numbered n JOIN ticket_board.ticket_token_usage u
            ON u.ticket_id = n.ticket_id AND u.role = n.role AND u.round = n.round_no
         WHERE u.allowance_bucket LIKE 'agy:%' AND u.allowance_points IS NULL AND u.usage_source <> 'partial'
    ), measured AS (
        SELECT r.usage_id, (b.remaining - a.remaining) * 100 AS points
          FROM rounds r
          JOIN LATERAL (SELECT * FROM ticket_board.allowance_readings x WHERE x.allowance = r.allowance_bucket AND x.read_at <= r.began
                           AND x.read_at > r.began - interval '15 minutes' ORDER BY x.read_at DESC LIMIT 1) b ON true
          JOIN LATERAL (SELECT * FROM ticket_board.allowance_readings x WHERE x.allowance = r.allowance_bucket AND x.read_at >= r.ended
                           AND x.read_at < r.ended + interval '15 minutes' ORDER BY x.read_at LIMIT 1) a ON true
         WHERE a.remaining > 0 AND a.remaining <= b.remaining
           AND a.reset_at BETWEEN b.reset_at - interval '1 hour' AND b.reset_at + interval '1 hour'
           AND NOT EXISTS (
               SELECT FROM ticket_board.ticket_role_sessions o
                WHERE o.runtime = 'agy' AND o.id <> r.id AND o.recorded_at < a.read_at
                  AND o.recorded_at > b.read_at - interval '2 days'
                  AND 'agy:' || CASE ticket_board.model_family('agy', o.model) WHEN 'claude' THEN 'claude' ELSE 'gemini' END = r.allowance_bucket
                  AND coalesce(ticket_board.role_round_end(o.id), a.read_at) > b.read_at)
    )
    UPDATE ticket_board.ticket_token_usage u SET allowance_points = m.points FROM measured m WHERE u.id = m.usage_id;
    GET DIAGNOSTICS v_done = ROW_COUNT;
    RETURN v_done;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.settle_allowance_points() FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.note_allowance_reading(
    p_allowance text, p_remaining numeric, p_reset_at timestamptz, p_read_at timestamptz)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_allowance_reading');
    INSERT INTO ticket_board.allowance_readings (allowance, read_at, remaining, reset_at)
    VALUES (p_allowance, p_read_at, p_remaining, p_reset_at) ON CONFLICT DO NOTHING;
    DELETE FROM ticket_board.allowance_readings WHERE read_at < clock_timestamp() - interval '14 days';
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_allowance_reading(text, numeric, timestamptz, timestamptz) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.record_ticket_round_use(
    p_ticket text, p_role text, p_round integer, p_rated_usd numeric, p_waited_seconds numeric)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_ticket_round_use');
    UPDATE ticket_board.ticket_token_usage SET rated_usd = p_rated_usd,
           waited_seconds = greatest(waited_seconds, p_waited_seconds)  -- a new pane's record begins with none
     WHERE ticket_id = p_ticket AND role = lower(btrim(coalesce(p_role, ''))) AND round = greatest(coalesce(p_round, 1), 1);
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_round_use(text, text, integer, numeric, numeric) FROM PUBLIC;

-- The finished tickets nothing was decided from yet, by level, once their last round has been counted; NULL while the
-- tries are off. An agy round waits for the reading after it.
CREATE OR REPLACE FUNCTION ticket_board.model_tries_to_count()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('model_tries_to_count');
    IF NOT EXISTS (SELECT FROM ticket_board.model_try_settings s WHERE s.enabled) THEN
        RETURN NULL;
    END IF;
    RETURN (SELECT coalesce(jsonb_object_agg(x.level, x.tickets), '{}'::jsonb) FROM (
        SELECT y.level, jsonb_agg(y.ticket_id) AS tickets
          FROM ticket_board.model_try_tickets y
          JOIN ticket_board.tickets t ON t.id = y.ticket_id AND t.state = 'done'
          LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
         WHERE y.counted_at IS NULL
           AND coalesce(n.entered_current_state_at, t.updated_at) < clock_timestamp() - CASE WHEN EXISTS (
               SELECT FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = t.id AND u.allowance_bucket LIKE 'agy:%' AND u.allowance_points IS NULL)
               THEN interval '20 minutes' ELSE interval '2 minutes' END
         GROUP BY y.level) x);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.model_tries_to_count() FROM PUBLIC;

-- What was settled after those tickets, and the Director's one notice of a change. The notice needs a ticket to go with
-- and takes the one any notice to the Director takes, never the ticket that decided it.
CREATE OR REPLACE FUNCTION ticket_board.save_model_try_level(
    p_level integer, p_state jsonb, p_changes jsonb, p_tickets text[], p_message text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_changes jsonb := coalesce(p_changes, '[]'::jsonb);
    v_anchor text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('save_model_try_level');
    INSERT INTO ticket_board.model_try_levels AS l (level, state, changes) VALUES (p_level, p_state, v_changes)
    ON CONFLICT (level) DO UPDATE SET state = EXCLUDED.state, changes = l.changes || EXCLUDED.changes,
        changed_at = CASE WHEN l.state = EXCLUDED.state THEN l.changed_at ELSE clock_timestamp() END;
    UPDATE ticket_board.model_try_tickets SET counted_at = clock_timestamp() WHERE ticket_id = ANY (p_tickets) AND counted_at IS NULL;
    v_anchor := ticket_board.director_notice_anchor();
    IF jsonb_array_length(v_changes) > 0 AND btrim(coalesce(p_message, '')) <> '' AND v_anchor IS NOT NULL THEN
        PERFORM ticket_board.enqueue_notification(v_anchor, 'ticket_update', 'director', p_message,
            jsonb_build_object('kind', 'model_choice', 'id', v_anchor, 'target_role', 'director', 'message', p_message),
            'model_choice:' || p_level || ':' || (SELECT jsonb_array_length(l.changes) FROM ticket_board.model_try_levels l WHERE l.level = p_level));
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.save_model_try_level(integer, jsonb, jsonb, text[], text) FROM PUBLIC;

-- The Director's switch, share and pins. NULL leaves a part as it is.
CREATE OR REPLACE FUNCTION ticket_board.set_model_tries(p_enabled boolean, p_one_in integer, p_pin integer, p_unpin integer)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.current_app_actor();
    v_row ticket_board.model_try_settings%ROWTYPE;
BEGIN
    IF NOT ticket_board.actor_is_director(v_actor) THEN
        RAISE EXCEPTION '% cannot call model_tries', v_actor USING ERRCODE = '42501';
    END IF;
    INSERT INTO ticket_board.model_try_settings (singleton) VALUES (true) ON CONFLICT DO NOTHING;
    UPDATE ticket_board.model_try_settings s
       SET enabled = coalesce(p_enabled, s.enabled), one_in = coalesce(p_one_in, s.one_in),
           pinned = ARRAY(SELECT DISTINCT x FROM unnest(s.pinned || p_pin) x WHERE x IS NOT NULL AND x IS DISTINCT FROM p_unpin ORDER BY x),
           changed_at = clock_timestamp()
     RETURNING * INTO v_row;
    RETURN to_jsonb(v_row) - 'singleton';
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.set_model_tries(boolean, integer, integer, integer) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.model_try_start(text, text),
            ticket_board.record_model_try(text, text, integer, boolean, boolean, text, text, text, text[]),
            ticket_board.end_model_try(text, text),
            ticket_board.model_try_facts(),
            ticket_board.settle_allowance_points(),
            ticket_board.note_allowance_reading(text, numeric, timestamptz, timestamptz),
            ticket_board.record_ticket_round_use(text, text, integer, numeric, numeric),
            ticket_board.model_tries_to_count(),
            ticket_board.save_model_try_level(integer, jsonb, jsonb, text[], text) TO ticket_board_listener;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.model_try_facts(),
            ticket_board.set_model_tries(boolean, integer, integer, integer) TO ticket_board_service;
    END IF;
END $$;

COMMIT;
