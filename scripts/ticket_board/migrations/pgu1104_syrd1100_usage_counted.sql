-- SYRD-1100: the complexity report counts only what each ticket's own work used.
--
--   * counts recorded before are unknown until the listener reads their transcripts again, from each round's hand-off;
--   * ticket_token_usage holds what a claude-sdk session says it cost;
--   * the report leaves out tickets cancelled without implementation, averages tokens only over tickets whose
--     implementer's tokens are known, and lists the finished ones where they are not;
--   * a run of equal ratings is a notice to the Director, once, instead of a box on the board page.
-- schema.sql carries the same.

BEGIN;

-- SYRD-1100: what a turn's provider said it cost, for a role that is billed by the token.
ALTER TABLE ticket_board.ticket_token_usage
    ADD COLUMN IF NOT EXISTS cost_usd numeric(14, 6) CHECK (cost_usd IS NULL OR cost_usd >= 0);
-- The level of the run of equal ratings the Director has been told about; a different rating ends the run.
ALTER TABLE ticket_board.project_complexity_config
    ADD COLUMN IF NOT EXISTS streak_notice_level integer;

-- Counts recorded before SYRD-1100 charged a resumed conversation whole to one ticket and could land on the wrong round.
-- They are unknown until the listener has read the round's transcript again; one whose transcript is gone stays so.
-- A count made since carries its model calls, so running this again changes nothing.
UPDATE ticket_board.ticket_token_usage
   SET input_tokens = NULL, cached_input_tokens = NULL, cache_write_tokens = NULL, output_tokens = NULL,
       reasoning_tokens = NULL, total_tokens = NULL, usage_source = 'unknown', updated_at = clock_timestamp()
 WHERE usage_source IN ('claude_jsonl', 'codex_jsonl') AND model_calls IS NULL;

-- Whether anyone implemented the ticket: a commit, or a usage or session row of an implementer.
CREATE OR REPLACE FUNCTION ticket_board.ticket_had_implementation(p_ticket text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.tickets t
                    WHERE t.id = p_ticket AND coalesce(btrim(t.commit_hash), '') <> '')
        OR EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                    WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, u.stage))
        OR EXISTS (SELECT FROM ticket_board.ticket_role_sessions s
                    WHERE s.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(s.role, 'in_progress'));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_had_implementation(text) FROM PUBLIC;

-- Cancelled with no commit and no implementer's usage: a ticket nobody implemented, which no report counts.
CREATE OR REPLACE FUNCTION ticket_board.ticket_cancelled_unworked(p_ticket text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.tickets t
                    WHERE t.id = p_ticket AND t.state = 'cancelled' AND coalesce(btrim(t.commit_hash), '') = '')
       AND NOT EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                        WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, u.stage));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_cancelled_unworked(text) FROM PUBLIC;

-- A ticket's implementer tokens are known when some implementer round has a count and none lacks one.
CREATE OR REPLACE FUNCTION ticket_board.ticket_implementer_tokens_known(p_ticket text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                    WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, u.stage)
                      AND coalesce(u.total_tokens, u.input_tokens, u.output_tokens) IS NOT NULL)
       AND NOT EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                        WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, u.stage)
                          AND coalesce(u.total_tokens, u.input_tokens, u.output_tokens) IS NULL)
       AND NOT EXISTS (
               SELECT FROM (SELECT x.*, row_number() OVER (PARTITION BY x.role ORDER BY x.id) AS round_no
                              FROM ticket_board.ticket_role_sessions x WHERE x.ticket_id = p_ticket) s
                WHERE ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
                  -- a row the commit record added after an earlier one is part of that round
                  AND NOT (s.round_no > 1 AND s.session_id = '' AND s.commit_hash IS NOT NULL AND s.effort = ''
                           AND s.complexity IS NULL AND s.updated_at < s.recorded_at + interval '1 second')
                  AND NOT EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                                   WHERE u.ticket_id = p_ticket AND u.role = s.role AND u.round = s.round_no));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_implementer_tokens_known(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.record_ticket_token_cost(
    p_ticket text, p_role text, p_round integer, p_cost numeric)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_ticket_token_cost');
    UPDATE ticket_board.ticket_token_usage
       SET cost_usd = p_cost, updated_at = clock_timestamp()
     WHERE ticket_id = p_ticket AND role = lower(btrim(coalesce(p_role, ''))) AND round = greatest(coalesce(p_round, 1), 1);
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_token_cost(text, text, integer, numeric) FROM PUBLIC;

-- The conversation a round was worked in, found afterwards in the pane's own history.
CREATE OR REPLACE FUNCTION ticket_board.rebind_ticket_role_session(p_id bigint, p_session_id text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('rebind_ticket_role_session');
    UPDATE ticket_board.ticket_role_sessions SET session_id = btrim(p_session_id)
     WHERE id = p_id AND btrim(coalesce(p_session_id, '')) <> '';
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.rebind_ticket_role_session(bigint, text) FROM PUBLIC;

-- A commit stays on the round that made it, rather than adding one no conversation is recorded for.
CREATE OR REPLACE FUNCTION ticket_board.record_ticket_commit_provenance()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := coalesce(nullif(current_setting('ticket_board.workflow_actor', true), ''),
                             ticket_board.current_app_actor());
    v_role text;
    v_fb ticket_board.role_provider_fallbacks%ROWTYPE;
    v_reg ticket_board.role_runtime_assignments%ROWTYPE;
    v_health jsonb;
    v_rt text := '';
    v_model text := '';
    v_mode text := 'primary';
    v_fb_idx integer := NULL;
    v_fb_reason text := '';
    v_family text := '';
    v_last ticket_board.ticket_role_sessions%ROWTYPE;
BEGIN
    IF NEW.commit_hash IS NULL OR btrim(NEW.commit_hash) = ''
       OR NEW.commit_hash IS NOT DISTINCT FROM OLD.commit_hash THEN
        RETURN NEW;
    END IF;
    SELECT name INTO v_role FROM ticket_board.workflow_roles
     WHERE name = v_actor AND coalesce(definition->>'runtime', '') <> '';
    IF v_role IS NULL THEN
        SELECT name INTO v_role FROM ticket_board.workflow_roles
         WHERE name = OLD.assignee AND coalesce(definition->>'runtime', '') <> '';
    END IF;
    IF v_role IS NULL THEN
        SELECT name INTO v_role FROM ticket_board.workflow_roles
         WHERE name = NEW.assignee AND coalesce(definition->>'runtime', '') <> '';
    END IF;
    IF v_role IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT * INTO v_reg FROM ticket_board.role_runtime_assignments a WHERE a.role = v_role;
    SELECT * INTO v_fb FROM ticket_board.role_provider_fallbacks f WHERE f.role = v_role AND f.ended_at IS NULL;
    SELECT h.panes INTO v_health FROM ticket_board.listener_health h WHERE h.singleton;
    IF v_fb.id IS NOT NULL AND (v_reg.runtime IS NULL OR v_reg.runtime = v_fb.fallback_runtime) THEN
        v_mode := 'fallback';
        v_fb_idx := v_fb.fallback_index;
        v_fb_reason := v_fb.reason;
        v_rt := v_fb.fallback_runtime;
        v_model := v_fb.fallback_model;
    ELSE
        SELECT coalesce(v_reg.runtime, r.definition->>'runtime', '') INTO v_rt
          FROM ticket_board.workflow_roles r WHERE r.name = v_role;
        v_model := coalesce(v_health -> v_role ->> 'model', '');
    END IF;
    v_family := ticket_board.model_family(v_rt, v_model);
    SELECT * INTO v_last FROM ticket_board.ticket_role_sessions s
     WHERE s.ticket_id = NEW.id AND s.role = v_role
     ORDER BY s.id DESC LIMIT 1;
    IF FOUND
       AND v_last.runtime = v_rt
       AND v_last.model_family = v_family  -- the reported model can lag the one the hand-off switched to (SYRD-1100)
       AND v_last.provider_mode = v_mode
       AND v_last.fallback_index IS NOT DISTINCT FROM v_fb_idx THEN
        UPDATE ticket_board.ticket_role_sessions
           SET commit_hash = NEW.commit_hash, updated_at = clock_timestamp()
         WHERE id = v_last.id;
    ELSE
        INSERT INTO ticket_board.ticket_role_sessions (
            ticket_id, role, runtime, model, model_family, provider_mode, fallback_index,
            fallback_reason, generation, commit_hash
        ) VALUES (
            NEW.id, v_role, v_rt, v_model, v_family, v_mode, v_fb_idx,
            v_fb_reason, v_reg.generation, NEW.commit_hash
        );
    END IF;
    IF v_mode = 'fallback' THEN
        PERFORM ticket_board.check_ticket_cross_model_fallback(NEW.id, v_role, v_fb_idx, v_rt, v_model);
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_commit_provenance() FROM PUBLIC;

-- A round the pane worked in a second conversation too: no number, over anything counted for it before.
CREATE OR REPLACE FUNCTION ticket_board.record_ticket_usage_partial(
    p_ticket text, p_role text, p_round integer, p_stage text, p_runtime text, p_session_id text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_ticket_usage_partial');
    INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, stage, runtime, session_id, usage_source)
    VALUES (p_ticket, lower(btrim(p_role)), greatest(coalesce(p_round, 1), 1), btrim(coalesce(p_stage, '')),
            lower(btrim(coalesce(p_runtime, ''))), btrim(coalesce(p_session_id, '')), 'partial')
    ON CONFLICT (ticket_id, role, round) DO UPDATE
       SET input_tokens = NULL, cached_input_tokens = NULL, cache_write_tokens = NULL, output_tokens = NULL,
           reasoning_tokens = NULL, total_tokens = NULL, model_calls = NULL, cost_usd = NULL, usage_source = 'partial',
           updated_at = clock_timestamp();
    PERFORM ticket_board.refresh_ticket_size_outcome(p_ticket);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_usage_partial(text, text, integer, text, text, text) FROM PUBLIC;

-- The calibration reminder: the Director is told once when the last four or more rated tickets share one level, and
-- again only after a different rating has ended that run.
CREATE OR REPLACE FUNCTION ticket_board.note_complexity_streak()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_level integer;
    v_count integer;
    v_tickets text;
    v_newest text;
    v_told integer;
    v_message text;
BEGIN
    WITH recent AS (
        SELECT c.ticket_id, c.complexity, row_number() OVER (ORDER BY c.updated_at DESC, c.ticket_id DESC) AS n
          FROM ticket_board.ticket_complexity c
         WHERE c.complexity IS NOT NULL AND NOT ticket_board.ticket_cancelled_unworked(c.ticket_id)
         ORDER BY n LIMIT 10
    ),
    run AS (
        SELECT r.* FROM recent r
         WHERE r.n < coalesce((SELECT min(o.n) FROM recent o
                                WHERE o.complexity <> (SELECT f.complexity FROM recent f WHERE f.n = 1)), 11)
    )
    SELECT min(complexity), count(*), string_agg(ticket_id, ', ' ORDER BY n), min(ticket_id) FILTER (WHERE n = 1)
      INTO v_level, v_count, v_tickets, v_newest
      FROM run;
    IF v_level IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT c.streak_notice_level INTO v_told FROM ticket_board.project_complexity_config c WHERE c.singleton FOR UPDATE;
    IF v_told IS DISTINCT FROM v_level AND v_count >= 4 THEN
        v_message := format(
            'Complexity calibration: the last %s rated tickets are all complexity %s (%s). Is each really that? '
            'See ticket-board-read complexity.', v_count, v_level, v_tickets);
        PERFORM ticket_board.enqueue_notification(
            v_newest, 'ticket_update', 'director', v_message,
            jsonb_build_object('kind', 'complexity_streak', 'id', v_newest, 'level', v_level,
                               'target_role', 'director', 'message', v_message),
            format('complexity-streak:%s:%s', v_level, v_newest));
        UPDATE ticket_board.project_complexity_config SET streak_notice_level = v_level WHERE singleton;
    ELSIF v_told IS DISTINCT FROM v_level AND v_told IS NOT NULL THEN
        UPDATE ticket_board.project_complexity_config SET streak_notice_level = NULL WHERE singleton;
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_complexity_streak() FROM PUBLIC;
DROP TRIGGER IF EXISTS ticket_complexity_streak ON ticket_board.ticket_complexity;
CREATE TRIGGER ticket_complexity_streak AFTER INSERT OR UPDATE OF complexity ON ticket_board.ticket_complexity
    FOR EACH ROW EXECUTE FUNCTION ticket_board.note_complexity_streak();

CREATE OR REPLACE FUNCTION ticket_board.ticket_complexity_status(p_ticket text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_cur ticket_board.ticket_complexity%ROWTYPE;
    v_has_cur boolean := false;
    v_history jsonb;
    v_apps jsonb;
    v_latest_app jsonb := NULL;
    v_verdicts jsonb;
    v_usage jsonb;
    v_usage_summary jsonb;
    v_kickbacks integer := 0;
BEGIN
    SELECT * INTO v_cur FROM ticket_board.ticket_complexity c WHERE c.ticket_id = p_ticket;
    v_has_cur := FOUND;
    SELECT coalesce(r.audit_kickbacks, 0) INTO v_kickbacks
      FROM ticket_board.ticket_complexity_reworks r WHERE r.ticket_id = p_ticket;
    v_kickbacks := coalesce(v_kickbacks, 0);

    SELECT coalesce(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
        'id', h.id, 'complexity', h.complexity, 'previous_complexity', h.previous_complexity,
        'reason', nullif(h.reason, ''), 'actor', h.actor, 'source', h.source,
        'allow_fable', CASE WHEN h.allow_fable THEN true END,
        'is_correction', CASE WHEN h.is_correction THEN true END,
        'ts', ticket_board.utc_text(h.ts)
    )) ORDER BY h.id), '[]'::jsonb) INTO v_history
      FROM ticket_board.ticket_complexity_history h WHERE h.ticket_id = p_ticket;

    SELECT coalesce(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
        'id', a.id, 'role', a.role, 'runtime', nullif(a.runtime, ''), 'model', nullif(a.model, ''),
        'effort', nullif(a.effort, ''), 'complexity', a.complexity, 'applied', a.applied,
        'ignored_reason', nullif(a.ignored_reason, ''),
        'pane_relaunched', CASE WHEN a.pane_relaunched THEN true END,
        'recorded_at', ticket_board.utc_text(a.recorded_at)
    )) ORDER BY a.id), '[]'::jsonb) INTO v_apps
      FROM ticket_board.ticket_complexity_applications a WHERE a.ticket_id = p_ticket;

    IF jsonb_array_length(v_apps) > 0 THEN
        v_latest_app := v_apps -> (jsonb_array_length(v_apps) - 1);
    END IF;

    SELECT coalesce(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
        'id', v.id, 'actor', v.actor, 'action', v.action, 'rated_complexity', v.rated_complexity,
        'needed_complexity', v.needed_complexity, 'verdict', v.verdict, 'delta', v.delta,
        'raised_to', v.raised_to, 'raise_reason', nullif(v.raise_reason, ''),
        'verdict_reason', nullif(v.verdict_reason, ''),
        'ts', ticket_board.utc_text(v.ts)
    )) ORDER BY v.id), '[]'::jsonb) INTO v_verdicts
      FROM ticket_board.ticket_complexity_verdicts v WHERE v.ticket_id = p_ticket;

    SELECT coalesce(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
        'id', u.id, 'role', u.role, 'round', u.round, 'stage', nullif(u.stage, ''),
        'runtime', nullif(u.runtime, ''), 'model', nullif(u.model, ''), 'effort', nullif(u.effort, ''),
        'complexity', u.complexity, 'session_id', nullif(u.session_id, ''),
        'input_tokens', u.input_tokens, 'cached_input_tokens', u.cached_input_tokens,
        'cache_write_tokens', u.cache_write_tokens, 'output_tokens', u.output_tokens,
        'reasoning_tokens', u.reasoning_tokens, 'total_tokens', u.total_tokens,
        'allowance_bucket', nullif(u.allowance_bucket, ''), 'usage_source', u.usage_source, 'cost_usd', u.cost_usd,
        'updated_at', ticket_board.utc_text(u.updated_at)
    )) ORDER BY u.id), '[]'::jsonb) INTO v_usage
      FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = p_ticket;

    IF NOT v_has_cur AND jsonb_array_length(v_history) = 0 AND jsonb_array_length(v_apps) = 0
       AND jsonb_array_length(v_verdicts) = 0 AND jsonb_array_length(v_usage) = 0 AND v_kickbacks = 0 THEN
        RETURN NULL;
    END IF;

    SELECT jsonb_build_object(
        'sessions', count(*),
        'input_tokens', coalesce(sum(u.input_tokens), 0),
        'cached_input_tokens', coalesce(sum(u.cached_input_tokens), 0),
        'cache_write_tokens', coalesce(sum(u.cache_write_tokens), 0),
        'output_tokens', coalesce(sum(u.output_tokens), 0),
        'reasoning_tokens', coalesce(sum(u.reasoning_tokens), 0),
        'total_tokens', coalesce(sum(coalesce(u.total_tokens,
            coalesce(u.input_tokens, 0) + coalesce(u.output_tokens, 0))), 0),
        'implementer_sessions_with_tokens', count(*) FILTER (
            WHERE ticket_board.ticket_usage_is_implementer(u.role, u.stage)
              AND (u.total_tokens IS NOT NULL OR u.input_tokens IS NOT NULL OR u.output_tokens IS NOT NULL)
        ),
        'implementer_sessions_missing_tokens', count(*) FILTER (
            WHERE ticket_board.ticket_usage_is_implementer(u.role, u.stage)
              AND u.total_tokens IS NULL AND u.input_tokens IS NULL AND u.output_tokens IS NULL
        ),
        'implementer_tokens', coalesce(sum(coalesce(u.total_tokens,
            coalesce(u.input_tokens, 0) + coalesce(u.output_tokens, 0))) FILTER (
            WHERE ticket_board.ticket_usage_is_implementer(u.role, u.stage)
        ), 0),
        'cost_usd', sum(u.cost_usd),
        'implementer_tokens_unknown', EXISTS (SELECT FROM ticket_board.tickets d WHERE d.id = p_ticket AND d.state = 'done')
            AND ticket_board.ticket_had_implementation(p_ticket)
            AND NOT ticket_board.ticket_implementer_tokens_known(p_ticket),
        'allowance_buckets', coalesce((
            SELECT jsonb_object_agg(b.allowance_bucket, b.cnt)
              FROM (SELECT u2.allowance_bucket, count(*) AS cnt
                      FROM ticket_board.ticket_token_usage u2
                     WHERE u2.ticket_id = p_ticket AND u2.allowance_bucket <> ''
                     GROUP BY u2.allowance_bucket) b
        ), '{}'::jsonb)
    ) INTO v_usage_summary
      FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = p_ticket;

    RETURN jsonb_build_object(
        'level', CASE WHEN v_has_cur THEN v_cur.complexity ELSE NULL END,
        'reason', CASE WHEN v_has_cur THEN v_cur.reason ELSE '' END,
        'unrated_reason', CASE WHEN v_has_cur THEN v_cur.unrated_reason ELSE '' END,
        'set_by', CASE WHEN v_has_cur THEN v_cur.set_by ELSE '' END,
        'allow_fable', CASE WHEN v_has_cur THEN v_cur.allow_fable ELSE false END,
        'updated_at', CASE WHEN v_has_cur THEN ticket_board.utc_text(v_cur.updated_at) ELSE NULL END,
        'audit_kickbacks', v_kickbacks,
        'applied', v_latest_app,
        'applications', v_apps,
        'history', v_history,
        'verdicts', v_verdicts,
        'usage_summary', v_usage_summary,
        'usage', v_usage
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_complexity_status(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.complexity_report()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_cfg jsonb;
    v_tracking_since timestamptz := '-infinity'::timestamptz;
    v_recent jsonb := '[]'::jsonb;
    v_rec record;
    v_streak_level integer := NULL;
    v_streak_count integer := 0;
    v_warning text := '';
    v_by_level jsonb := '{}'::jsonb;
    v_bucket text;
    v_stats jsonb;
    v_totals jsonb;
    v_past_cases jsonb;
    v_catalog_summary jsonb;
BEGIN
    SELECT jsonb_build_object(
        'mappings', c.mappings, 'fable_enabled', c.fable_enabled,
        'past_cases_enabled', coalesce(c.past_cases_enabled, true),
        'tracking_since', ticket_board.utc_text(c.tracking_since),
        'updated_by', c.updated_by, 'updated_reason', c.updated_reason,
        'updated_at', ticket_board.utc_text(c.updated_at)
    ), c.tracking_since
      INTO v_cfg, v_tracking_since
      FROM ticket_board.project_complexity_config c WHERE c.singleton;
    IF v_cfg IS NULL THEN
        v_cfg := jsonb_build_object('mappings', '{}'::jsonb, 'fable_enabled', false,
                                    'past_cases_enabled', true, 'tracking_since', NULL,
                                    'updated_by', '', 'updated_reason', '', 'updated_at', NULL);
        v_tracking_since := '-infinity'::timestamptz;
    END IF;

    FOR v_rec IN
        SELECT c.ticket_id, c.complexity, c.set_by, c.reason, c.updated_at
          FROM ticket_board.ticket_complexity c
         WHERE c.complexity IS NOT NULL AND NOT ticket_board.ticket_cancelled_unworked(c.ticket_id)
         ORDER BY c.updated_at DESC, c.ticket_id DESC
         LIMIT 10
    LOOP
        v_recent := v_recent || jsonb_build_array(jsonb_build_object(
            'ticket_id', v_rec.ticket_id, 'level', v_rec.complexity,
            'set_by', v_rec.set_by, 'reason', v_rec.reason,
            'updated_at', ticket_board.utc_text(v_rec.updated_at)
        ));
        IF v_streak_level IS NULL THEN
            v_streak_level := v_rec.complexity;
            v_streak_count := 1;
        ELSIF v_streak_count > 0 AND v_rec.complexity = v_streak_level THEN
            v_streak_count := v_streak_count + 1;
        ELSIF v_streak_count > 0 THEN
            v_streak_count := -v_streak_count;
        END IF;
    END LOOP;
    v_streak_count := abs(v_streak_count);
    IF v_streak_count >= 4 AND v_streak_level IS NOT NULL THEN
        v_warning := format('The last %s rated tickets are all complexity %s: is each really that?',
                            v_streak_count, v_streak_level);
    END IF;

    FOREACH v_bucket IN ARRAY ARRAY['1', '2', '3', 'unrated'] LOOP
        WITH scoped AS (
            SELECT t.id, t.state, t.created_at, c.complexity,
                   coalesce(r.audit_kickbacks, 0) AS kickbacks
              FROM ticket_board.tickets t
              LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
              LEFT JOIN ticket_board.ticket_complexity_reworks r ON r.ticket_id = t.id
             WHERE ((v_bucket = 'unrated' AND c.complexity IS NULL)
                    OR (v_bucket <> 'unrated' AND c.complexity = v_bucket::integer))
               AND NOT ticket_board.ticket_cancelled_unworked(t.id)
               AND (t.created_at >= v_tracking_since
                    OR c.complexity IS NOT NULL
                    OR EXISTS (SELECT 1 FROM ticket_board.ticket_complexity_verdicts v0 WHERE v0.ticket_id = t.id)
                    OR EXISTS (SELECT 1 FROM ticket_board.ticket_token_usage u0 WHERE u0.ticket_id = t.id))
        ),
        verdict_agg AS (
            SELECT count(*) FILTER (WHERE v.verdict = 'fit') AS fit,
                   count(*) FILTER (WHERE v.verdict = 'too_high') AS too_high,
                   count(*) FILTER (WHERE v.verdict = 'too_low') AS too_low,
                   count(*) FILTER (WHERE v.verdict = 'unrated') AS unrated,
                   count(*) FILTER (WHERE v.raised_to IS NOT NULL) AS audit_raises
              FROM ticket_board.ticket_complexity_verdicts v
              JOIN scoped s ON s.id = v.ticket_id
        ),
        corr_agg AS (
            SELECT count(*) AS director_corrections
              FROM ticket_board.ticket_complexity_history h
              JOIN scoped s ON s.id = h.ticket_id
             WHERE h.is_correction
        ),
        usage_per_ticket AS (
            SELECT u.ticket_id,
                   coalesce(sum(u.input_tokens), 0) AS input_tokens,
                   coalesce(sum(u.cached_input_tokens), 0) AS cached_input_tokens,
                   coalesce(sum(u.cache_write_tokens), 0) AS cache_write_tokens,
                   coalesce(sum(u.output_tokens), 0) AS output_tokens,
                   coalesce(sum(u.reasoning_tokens), 0) AS reasoning_tokens,
                   coalesce(sum(coalesce(u.total_tokens,
                       coalesce(u.input_tokens, 0) + coalesce(u.output_tokens, 0))), 0) AS total_tokens,
                   ticket_board.ticket_implementer_tokens_known(u.ticket_id) AS has_tokens
              FROM ticket_board.ticket_token_usage u
              JOIN scoped s ON s.id = u.ticket_id
             GROUP BY u.ticket_id
        ),
        buckets_agg AS (
            SELECT coalesce(jsonb_object_agg(b.allowance_bucket, b.cnt), '{}'::jsonb) AS allowance_buckets
              FROM (SELECT u.allowance_bucket, count(*) AS cnt
                      FROM ticket_board.ticket_token_usage u
                      JOIN scoped s ON s.id = u.ticket_id
                     WHERE u.allowance_bucket <> ''
                     GROUP BY u.allowance_bucket) b
        )
        SELECT jsonb_build_object(
            'tickets', count(s.id),
            'completed', count(s.id) FILTER (WHERE s.state = 'done' AND s.created_at >= v_tracking_since),
            'first_pass_completed', count(s.id) FILTER (WHERE s.state = 'done' AND s.created_at >= v_tracking_since AND s.kickbacks = 0),
            'first_pass_rate', CASE WHEN count(s.id) FILTER (WHERE s.state = 'done' AND s.created_at >= v_tracking_since) > 0
                                    THEN round((count(s.id) FILTER (WHERE s.state = 'done' AND s.created_at >= v_tracking_since AND s.kickbacks = 0))::numeric
                                               / (count(s.id) FILTER (WHERE s.state = 'done' AND s.created_at >= v_tracking_since))::numeric, 3)
                                    ELSE NULL END,
            'audit_raises', coalesce(max(va.audit_raises), 0),
            'director_corrections', coalesce(max(ca.director_corrections), 0),
            'verdicts', jsonb_build_object(
                'fit', coalesce(max(va.fit), 0),
                'too_high', coalesce(max(va.too_high), 0),
                'too_low', coalesce(max(va.too_low), 0),
                'unrated', coalesce(max(va.unrated), 0)
            ),
            'tokens', jsonb_build_object(
                'tickets_with_tokens', count(u.ticket_id) FILTER (WHERE u.has_tokens),
                'unknown_ticket_ids', coalesce(jsonb_agg(s.id ORDER BY s.id) FILTER (WHERE s.state = 'done'
                    AND NOT coalesce(u.has_tokens, false) AND ticket_board.ticket_had_implementation(s.id)), '[]'::jsonb),
                'input_tokens', coalesce(sum(u.input_tokens), 0),
                'cached_input_tokens', coalesce(sum(u.cached_input_tokens), 0),
                'cache_write_tokens', coalesce(sum(u.cache_write_tokens), 0),
                'output_tokens', coalesce(sum(u.output_tokens), 0),
                'reasoning_tokens', coalesce(sum(u.reasoning_tokens), 0),
                'total_tokens', coalesce(sum(u.total_tokens), 0),
                'avg_total_tokens_per_ticket', CASE WHEN count(u.ticket_id) FILTER (WHERE u.has_tokens) > 0
                    THEN round((sum(u.total_tokens) FILTER (WHERE u.has_tokens))::numeric
                               / (count(u.ticket_id) FILTER (WHERE u.has_tokens))::numeric, 1)
                    ELSE NULL END,
                'allowance_buckets', coalesce((SELECT ba.allowance_buckets FROM buckets_agg ba), '{}'::jsonb)
            )
        ) INTO v_stats
          FROM scoped s
          LEFT JOIN usage_per_ticket u ON u.ticket_id = s.id
          CROSS JOIN verdict_agg va
          CROSS JOIN corr_agg ca;

        v_by_level := v_by_level || jsonb_build_object(v_bucket, v_stats);
    END LOOP;

    SELECT jsonb_build_object(
        'tickets', count(t.id),
        'rated_tickets', count(c.ticket_id) FILTER (WHERE c.complexity IS NOT NULL),
        'unrated_tickets', count(t.id) - count(c.ticket_id) FILTER (WHERE c.complexity IS NOT NULL),
        'total_tokens', coalesce((SELECT sum(coalesce(u.total_tokens,
            coalesce(u.input_tokens, 0) + coalesce(u.output_tokens, 0))) FROM ticket_board.ticket_token_usage u), 0),
        'audit_verdicts', coalesce((SELECT count(*) FROM ticket_board.ticket_complexity_verdicts), 0),
        'audit_raises', coalesce((SELECT count(*) FROM ticket_board.ticket_complexity_verdicts WHERE raised_to IS NOT NULL), 0),
        'director_corrections', coalesce((SELECT count(*) FROM ticket_board.ticket_complexity_history WHERE is_correction), 0)
    ) INTO v_totals
      FROM ticket_board.tickets t
      LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
     WHERE (t.created_at >= v_tracking_since
        OR c.complexity IS NOT NULL
        OR EXISTS (SELECT 1 FROM ticket_board.ticket_complexity_verdicts v0 WHERE v0.ticket_id = t.id)
        OR EXISTS (SELECT 1 FROM ticket_board.ticket_token_usage u0 WHERE u0.ticket_id = t.id))
       AND NOT ticket_board.ticket_cancelled_unworked(t.id);

    SELECT jsonb_build_object(
        'total', count(*),
        'surprises', count(*) FILTER (WHERE e.is_surprise),
        'too_low', count(*) FILTER (WHERE e.direction = 'too_low'),
        'too_high', count(*) FILTER (WHERE e.direction = 'too_high'),
        'fit', count(*) FILTER (WHERE e.direction = 'fit'),
        'unrated', count(*) FILTER (WHERE e.direction = 'unrated')
    ) INTO v_catalog_summary
      FROM ticket_board.complexity_catalog_entries() e;

    WITH first_dec AS (
        SELECT DISTINCT ON (d.ticket_id)
               d.ticket_id,
               CASE WHEN jsonb_typeof(d.shown_cases) = 'array' THEN jsonb_array_length(d.shown_cases) ELSE 0 END AS shown_count,
               coalesce(d.past_cases_enabled, false) AS past_enabled
          FROM ticket_board.router_decisions d
         WHERE d.decision = 'assign'
         ORDER BY d.ticket_id, d.decision_id ASC
    ),
    tok AS (
        SELECT u.ticket_id,
               coalesce(sum(coalesce(u.total_tokens,
                   coalesce(u.input_tokens, 0) + coalesce(u.output_tokens, 0))), 0) AS total_tokens,
               ticket_board.ticket_implementer_tokens_known(u.ticket_id) AS has_tokens
          FROM ticket_board.ticket_token_usage u
         WHERE ticket_board.ticket_usage_is_implementer(u.role, u.stage)
         GROUP BY u.ticket_id
    ),
    cohort AS (
        SELECT fd.ticket_id,
               CASE WHEN fd.shown_count > 0 THEN 'with_cases' ELSE 'without_cases' END AS grp,
               fd.shown_count,
               t.state,
               coalesce(rw.audit_kickbacks, 0) AS kickbacks,
               tok.total_tokens,
               coalesce(tok.has_tokens, false) AS has_tokens
          FROM first_dec fd
          JOIN ticket_board.tickets t ON t.id = fd.ticket_id
          LEFT JOIN ticket_board.ticket_complexity_reworks rw ON rw.ticket_id = fd.ticket_id
          LEFT JOIN tok ON tok.ticket_id = fd.ticket_id
         WHERE NOT ticket_board.ticket_cancelled_unworked(t.id)
    ),
    agg AS (
        SELECT g.grp,
               count(c.ticket_id) AS tickets,
               coalesce(sum(c.shown_count), 0) AS total_shown_cases,
               count(c.ticket_id) FILTER (WHERE c.state = 'done') AS completed,
               count(c.ticket_id) FILTER (WHERE c.state = 'done' AND c.kickbacks = 0) AS first_pass_completed,
               CASE WHEN count(c.ticket_id) FILTER (WHERE c.state = 'done') > 0
                    THEN round((count(c.ticket_id) FILTER (WHERE c.state = 'done' AND c.kickbacks = 0))::numeric
                               / (count(c.ticket_id) FILTER (WHERE c.state = 'done'))::numeric, 3)
                    ELSE NULL END AS first_pass_rate,
               count(c.ticket_id) FILTER (WHERE c.has_tokens) AS tickets_with_tokens,
               coalesce(sum(c.total_tokens) FILTER (WHERE c.has_tokens), 0) AS total_tokens,
               CASE WHEN count(c.ticket_id) FILTER (WHERE c.has_tokens) > 0
                    THEN round((sum(c.total_tokens) FILTER (WHERE c.has_tokens))::numeric
                               / (count(c.ticket_id) FILTER (WHERE c.has_tokens))::numeric, 1)
                    ELSE NULL END AS avg_total_tokens_per_ticket
          FROM (VALUES ('with_cases'), ('without_cases')) AS g(grp)
          LEFT JOIN cohort c ON c.grp = g.grp
         GROUP BY g.grp
    )
    SELECT jsonb_object_agg(a.grp, jsonb_build_object(
        'tickets', a.tickets,
        'total_shown_cases', a.total_shown_cases,
        'completed', a.completed,
        'first_pass_completed', a.first_pass_completed,
        'first_pass_rate', a.first_pass_rate,
        'tickets_with_tokens', a.tickets_with_tokens,
        'total_tokens', a.total_tokens,
        'avg_total_tokens_per_ticket', a.avg_total_tokens_per_ticket
    )) INTO v_past_cases
      FROM agg a;

    RETURN jsonb_build_object(
        'config', v_cfg,
        'recent_pattern', jsonb_build_object(
            'recent', v_recent,
            'streak_level', v_streak_level,
            'streak_count', v_streak_count,
            'anchoring_warning', v_warning
        ),
        'by_level', v_by_level,
        'totals', v_totals,
        'catalog', v_catalog_summary,
        'past_cases', v_past_cases
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.complexity_report() FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.record_ticket_token_cost(text, text, integer, numeric),
            ticket_board.rebind_ticket_role_session(bigint, text),
            ticket_board.record_ticket_usage_partial(text, text, integer, text, text, text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
