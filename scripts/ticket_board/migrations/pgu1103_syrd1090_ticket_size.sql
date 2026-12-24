-- SYRD-1090: a ticket's size beside its complexity, a size limit for a role or a fallback, and measured model calls.
--
-- Complexity says how much reasoning a ticket needs, not how many model calls: a provider with a small daily allowance
-- needs to know the second. Now:
--   * ticket_token_usage counts model calls, and ticket_sizes holds each ticket's size, estimate, measure and outcome;
--   * router_assign takes a size, ticket_routing says which owners it fits, and set_ticket_size is the Director's;
--   * a role, a fallback entry and a ranked provider may declare max_size, and a limited role pulls nothing above it;
--   * Router's similar cases and the complexity catalog show the estimated and the measured size.
-- Nothing is measured here: the listener fills in past tickets from the transcripts that are still there.
-- schema.sql carries the same.

BEGIN;

-- SYRD-1090 (pgu1103): a ticket's size, small, medium or large, is how many model calls it needs. Router estimates it
-- beside the complexity, a role or a fallback may take only tickets up to a size, and a done ticket's measured calls
-- say whether the estimate was right. Complexity says how hard a ticket is; neither is derived from the other.
ALTER TABLE ticket_board.ticket_token_usage
    ADD COLUMN IF NOT EXISTS model_calls bigint CHECK (model_calls IS NULL OR model_calls >= 0);

-- The listener asks where a role's next round in the same session begins, for every open round on every pass.
CREATE INDEX IF NOT EXISTS ticket_role_sessions_role_session_idx
    ON ticket_board.ticket_role_sessions (role, session_id, id);

ALTER TABLE ticket_board.router_decisions
    ADD COLUMN IF NOT EXISTS size text CHECK (size IS NULL OR size IN ('small', 'medium', 'large')),
    ADD COLUMN IF NOT EXISTS size_reason text;

-- set_source says whose the size is: Router may not replace one the Director or the User gave. estimated_size is the
-- first size the ticket had, which the outcome judges. The measured columns are filled only while the ticket is done.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_sizes (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    size text CHECK (size IS NULL OR size IN ('small', 'medium', 'large')),
    reason text NOT NULL DEFAULT '',
    unsized_reason text NOT NULL DEFAULT '',
    set_by text NOT NULL DEFAULT '',
    set_source text NOT NULL DEFAULT '' CHECK (set_source IN ('', 'router_assign', 'director', 'user')),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    estimated_size text CHECK (estimated_size IS NULL OR estimated_size IN ('small', 'medium', 'large')),
    measured_calls bigint CHECK (measured_calls IS NULL OR measured_calls >= 0),
    measured_size text CHECK (measured_size IS NULL OR measured_size IN ('small', 'medium', 'large')),
    outcome text CHECK (outcome IS NULL OR outcome IN ('too small', 'too large', 'right')),
    measured_at timestamptz,
    CHECK ((measured_calls IS NULL) = (measured_size IS NULL) AND (measured_calls IS NULL) = (measured_at IS NULL)),
    CHECK (outcome IS NULL OR (estimated_size IS NOT NULL AND measured_size IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS ticket_board.ticket_size_history (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    size text CHECK (size IS NULL OR size IN ('small', 'medium', 'large')),
    previous_size text CHECK (previous_size IS NULL OR previous_size IN ('small', 'medium', 'large')),
    reason text NOT NULL DEFAULT '',
    actor text NOT NULL,
    source text NOT NULL CHECK (source IN ('router_assign', 'director', 'user')),
    ts timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS ticket_size_history_ticket_idx ON ticket_board.ticket_size_history (ticket_id, id);

CREATE OR REPLACE FUNCTION ticket_board.size_rank(p_size text)
RETURNS integer LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE p_size WHEN 'small' THEN 1 WHEN 'medium' THEN 2 WHEN 'large' THEN 3 END;
$$;
REVOKE ALL ON FUNCTION ticket_board.size_rank(text) FROM PUBLIC;

-- The size of a number of implementer model calls: ticket_size.SIZE_MAX_CALLS. Measured on 21 tickets of 2026-12-22 to
-- 24, which took 22 to 301 calls: 50 and 120 lie in the gaps 49-55 and 119-146 and split them 8, 8 and 5.
CREATE OR REPLACE FUNCTION ticket_board.size_for_calls(p_calls bigint)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN p_calls IS NULL THEN NULL WHEN p_calls <= 50 THEN 'small' WHEN p_calls <= 120 THEN 'medium' ELSE 'large' END;
$$;
REVOKE ALL ON FUNCTION ticket_board.size_for_calls(bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.validate_size_input(p_size text, p_reason text)
RETURNS text LANGUAGE plpgsql IMMUTABLE SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_reason text := btrim(coalesce(p_reason, ''));
BEGIN
    IF p_size IS NOT NULL AND ticket_board.size_rank(p_size) IS NULL THEN
        RAISE EXCEPTION 'size must be small, medium, or large, not %', p_size;
    END IF;
    IF p_size IS NOT NULL AND v_reason = '' THEN
        RAISE EXCEPTION 'setting a size requires a non-empty one-line reason about the ticket';
    END IF;
    IF length(v_reason) > 300 OR v_reason ~ '[[:cntrl:]]' THEN
        RAISE EXCEPTION 'size reason must be one line of at most 300 characters';
    END IF;
    RETURN v_reason;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.validate_size_input(text, text) FROM PUBLIC;

-- Why a ticket of p_size (NULL: it has none) is not for p_role, whose max_size is below it, or NULL when it may have it.
CREATE OR REPLACE FUNCTION ticket_board.ticket_size_excess(p_ticket text, p_role text, p_size text)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT format('%s takes tickets up to %s, and %s %s', p_role, r->>'max_size', p_ticket,
                  CASE WHEN p_size IS NULL THEN 'has no size' ELSE 'is ' || p_size END)
      FROM jsonb_array_elements(ticket_board.declared_workflow()->'roles') r
     WHERE r->>'name' = p_role AND r ? 'max_size'
       AND (p_size IS NULL OR ticket_board.size_rank(p_size) > ticket_board.size_rank(r->>'max_size'));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_size_excess(text, text, text) FROM PUBLIC;

-- The same for the fallback provider a role runs on now, whose own max_size is in the role's fallbacks: on the entry it
-- came from, or, chosen from the ranking, under its provider's name there. NULL while the role is on its own provider.
CREATE OR REPLACE FUNCTION ticket_board.fallback_size_excess(p_ticket text, p_role text, p_size text)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    RETURN (SELECT format('%s is on its fallback %s / %s, which takes tickets up to %s, and %s %s', p_role, m.fallback_runtime,
                  m.fallback_model, m.max_size, p_ticket, CASE WHEN p_size IS NULL THEN 'has no size' ELSE 'is ' || p_size END)
      FROM (SELECT f.fallback_runtime, f.fallback_model, CASE
                WHEN f.fallback_level IS NOT NULL THEN r.definition->'fallbacks'->'max_size'->>(CASE f.fallback_runtime
                    WHEN 'agy' THEN CASE WHEN f.fallback_allowance = 'claude' THEN 'agy-claude' ELSE 'agy-gemini' END
                    ELSE f.fallback_runtime END)
                WHEN jsonb_typeof(r.definition->'fallbacks') = 'array' THEN r.definition->'fallbacks'->(f.fallback_index - 1)->>'max_size'
                ELSE r.definition->'fallbacks'->'entries'->(f.fallback_index - 1)->>'max_size' END AS max_size
              FROM ticket_board.role_provider_fallbacks f JOIN ticket_board.workflow_roles r ON r.name = f.role
             WHERE f.role = p_role AND f.ended_at IS NULL) m
     WHERE m.max_size IS NOT NULL
       AND (p_size IS NULL OR ticket_board.size_rank(p_size) > ticket_board.size_rank(m.max_size)));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.fallback_size_excess(text, text, text) FROM PUBLIC;

-- The implementers' model calls for a ticket over all its rounds, or NULL while any of them is not known: a session the
-- board could not name, or one on a runtime that leaves no transcript to count.
CREATE OR REPLACE FUNCTION ticket_board.ticket_implementer_calls(p_ticket text)
RETURNS bigint LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT sum(u.model_calls)::bigint
      FROM ticket_board.ticket_token_usage u
     WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, 'in_progress')
    HAVING count(*) > 0 AND count(*) = count(u.model_calls)
       AND NOT EXISTS (
           SELECT FROM (SELECT s.role, row_number() OVER (PARTITION BY s.role ORDER BY s.id) AS round
                          FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = p_ticket) s
            WHERE ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
              AND NOT EXISTS (SELECT FROM ticket_board.ticket_token_usage k
                               WHERE k.ticket_id = p_ticket AND k.role = s.role AND k.round = s.round));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_implementer_calls(text) FROM PUBLIC;

-- A done ticket's measured size, and whether its first estimate was right; nothing for a ticket that is not done.
CREATE OR REPLACE FUNCTION ticket_board.refresh_ticket_size_outcome(p_ticket text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_calls bigint;
    v_size text;
BEGIN
    IF EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = p_ticket AND t.state = 'done') THEN
        v_calls := ticket_board.ticket_implementer_calls(p_ticket);
        v_size := ticket_board.size_for_calls(v_calls);
    END IF;
    IF v_calls IS NOT NULL THEN
        INSERT INTO ticket_board.ticket_sizes (ticket_id) VALUES (p_ticket) ON CONFLICT (ticket_id) DO NOTHING;
    END IF;
    UPDATE ticket_board.ticket_sizes s
       SET measured_calls = v_calls,
           measured_size = v_size,
           measured_at = CASE WHEN v_calls IS NOT NULL THEN clock_timestamp() END,
           outcome = CASE WHEN v_size IS NULL OR s.estimated_size IS NULL THEN NULL
                          WHEN ticket_board.size_rank(s.estimated_size) < ticket_board.size_rank(v_size) THEN 'too small'
                          WHEN ticket_board.size_rank(s.estimated_size) > ticket_board.size_rank(v_size) THEN 'too large'
                          ELSE 'right' END
     WHERE s.ticket_id = p_ticket
       AND (s.measured_calls IS DISTINCT FROM v_calls OR (v_size IS NOT NULL AND s.outcome IS NULL));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.refresh_ticket_size_outcome(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.note_ticket_size_done()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.refresh_ticket_size_outcome(NEW.id);
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_ticket_size_done() FROM PUBLIC;
DROP TRIGGER IF EXISTS tickets_zz_size_outcome ON ticket_board.tickets;
CREATE TRIGGER tickets_zz_size_outcome AFTER UPDATE OF state ON ticket_board.tickets
    FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state AND 'done' IN (OLD.state, NEW.state))
    EXECUTE FUNCTION ticket_board.note_ticket_size_done();

-- What a past case shows Router of its size, and the words added to its line. NULL when nothing is known.
CREATE OR REPLACE FUNCTION ticket_board.ticket_size_case(p_ticket text)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT jsonb_strip_nulls(jsonb_build_object(
               'estimated_size', s.estimated_size, 'measured_size', s.measured_size,
               'measured_calls', s.measured_calls, 'size_outcome', s.outcome,
               'text', ' -- size: ' || coalesce('estimated ' || s.estimated_size, 'no estimate') || ', '
                       || coalesce(format('measured %s (%s calls)', s.measured_size, s.measured_calls), 'not measured')
                       || coalesce(': ' || s.outcome, '')))
      FROM ticket_board.ticket_sizes s
     WHERE s.ticket_id = p_ticket AND (s.estimated_size IS NOT NULL OR s.measured_size IS NOT NULL);
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_size_case(text) FROM PUBLIC;

-- The ticket's size, what was measured, and a warning while a role holds a ticket above its limit: only the Director's
-- own assignment does that. NULL when there is nothing to say.
CREATE OR REPLACE FUNCTION ticket_board.ticket_size_status(p_ticket text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_size ticket_board.ticket_sizes%ROWTYPE;
    v_history jsonb;
    v_rounds jsonb;
    v_calls bigint;
    v_role text;
    v_warning text;
BEGIN
    SELECT * INTO v_size FROM ticket_board.ticket_sizes s WHERE s.ticket_id = p_ticket;
    SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
               'size', h.size, 'previous_size', h.previous_size, 'reason', nullif(h.reason, ''), 'actor', h.actor,
               'source', h.source, 'ts', ticket_board.utc_text(h.ts))) ORDER BY h.id) INTO v_history
      FROM ticket_board.ticket_size_history h WHERE h.ticket_id = p_ticket;
    SELECT jsonb_agg(jsonb_build_object('role', u.role, 'round', u.round, 'runtime', u.runtime, 'model_calls', u.model_calls)
                     ORDER BY u.id) INTO v_rounds
      FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = p_ticket AND u.model_calls IS NOT NULL;
    -- Only a ticket still open is asked about: a board read asks this of every ticket, and most of them are closed.
    IF EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = p_ticket AND t.state <> ALL (ARRAY['done', 'cancelled'])) THEN
        SELECT CASE WHEN ticket_board.declared_stage_kind(t.state) = 'implementation' THEN t.assignee
                    ELSE nullif(btrim(t.queued_for_assignee), '') END INTO v_role
          FROM ticket_board.tickets t WHERE t.id = p_ticket;
        IF v_role IS NOT NULL THEN
            v_warning := coalesce(ticket_board.ticket_size_excess(p_ticket, v_role, v_size.size),
                                  ticket_board.fallback_size_excess(p_ticket, v_role, v_size.size));
        END IF;
        IF v_rounds IS NOT NULL THEN
            v_calls := ticket_board.ticket_implementer_calls(p_ticket);
        END IF;
    END IF;
    IF v_size.ticket_id IS NULL AND v_history IS NULL AND v_rounds IS NULL AND v_warning IS NULL THEN
        RETURN NULL;
    END IF;
    RETURN jsonb_strip_nulls(jsonb_build_object(
        'size', v_size.size, 'reason', nullif(v_size.reason, ''), 'unsized_reason', nullif(v_size.unsized_reason, ''),
        'set_by', nullif(v_size.set_by, ''), 'estimated_size', v_size.estimated_size,
        'updated_at', CASE WHEN v_size.set_by <> '' THEN ticket_board.utc_text(v_size.updated_at) END,
        'calls_so_far', v_calls,
        'measured_calls', v_size.measured_calls, 'measured_size', v_size.measured_size, 'outcome', v_size.outcome,
        'rounds', v_rounds, 'history', v_history, 'warning', v_warning));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_size_status(text) FROM PUBLIC;

-- One change of a ticket's size, by whoever may make it. A size with no estimate before it is the estimate, unless the
-- ticket is already done: by then it is no estimate.
CREATE OR REPLACE FUNCTION ticket_board.store_ticket_size(p_ticket text, p_size text, p_reason text, p_actor text, p_source text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_prev ticket_board.ticket_sizes%ROWTYPE;
    v_estimate text := CASE WHEN EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = p_ticket AND t.state = 'done')
                            THEN NULL ELSE p_size END;
BEGIN
    SELECT * INTO v_prev FROM ticket_board.ticket_sizes s WHERE s.ticket_id = p_ticket FOR UPDATE;
    INSERT INTO ticket_board.ticket_sizes (ticket_id, size, reason, unsized_reason, set_by, set_source, updated_at, estimated_size)
    VALUES (p_ticket, p_size, CASE WHEN p_size IS NULL THEN '' ELSE p_reason END, CASE WHEN p_size IS NULL THEN p_reason ELSE '' END,
            p_actor, p_source, clock_timestamp(), v_estimate)
    ON CONFLICT (ticket_id) DO UPDATE
       SET size = EXCLUDED.size, reason = EXCLUDED.reason, unsized_reason = EXCLUDED.unsized_reason, set_by = EXCLUDED.set_by,
           set_source = EXCLUDED.set_source, updated_at = EXCLUDED.updated_at,
           estimated_size = coalesce(ticket_board.ticket_sizes.estimated_size, EXCLUDED.estimated_size);
    INSERT INTO ticket_board.ticket_size_history (ticket_id, size, previous_size, reason, actor, source)
    VALUES (p_ticket, p_size, v_prev.size, p_reason, p_actor, p_source);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.store_ticket_size(text, text, text, text, text) FROM PUBLIC;

-- The Director's or the User's size for a ticket, or none (p_size NULL), with the reason on the ticket.
CREATE OR REPLACE FUNCTION ticket_board.set_ticket_size(p_ticket text, p_size text, p_reason text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text;
    v_reason text := ticket_board.validate_size_input(p_size, p_reason);
    v_old text;
BEGIN
    PERFORM 1 FROM ticket_board.tickets t WHERE t.id = p_ticket FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ticket % not found', p_ticket;
    END IF;
    BEGIN
        v_actor := ticket_board.complexity_actor(false);
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE EXCEPTION 'only the Director or the User may set a ticket''s size; Router gives it in router-assign (% was refused)',
            coalesce(nullif(ticket_board.current_app_actor(), ''), 'unknown') USING ERRCODE = '42501';
    END;
    IF v_reason = '' THEN
        RAISE EXCEPTION 'changing a size requires a non-empty one-line reason about the ticket';
    END IF;
    SELECT s.size INTO v_old FROM ticket_board.ticket_sizes s WHERE s.ticket_id = p_ticket;
    PERFORM ticket_board.store_ticket_size(p_ticket, p_size, v_reason, v_actor, CASE WHEN EXISTS (
        SELECT FROM ticket_board.workflow_roles r
         WHERE r.name = v_actor AND r.definition->>'kind' = 'user') OR v_actor = 'user' THEN 'user' ELSE 'director' END);
    INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value)
    VALUES (p_ticket, v_actor, v_reason, 'size', to_jsonb(v_old), coalesce(to_jsonb(p_size), 'null'::jsonb));
    PERFORM ticket_board.append_ticket_comment(p_ticket, v_actor,
        CASE WHEN p_size IS NULL THEN 'Cleared size' ELSE 'Set size to ' || p_size END
        || coalesce(' (was ' || v_old || ')', '') || ': ' || v_reason);
    RETURN ticket_board.ticket_size_status(p_ticket);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.set_ticket_size(text, text, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.record_ticket_token_usage(
    p_ticket text,
    p_role text,
    p_round integer,
    p_stage text,
    p_runtime text,
    p_model text,
    p_effort text,
    p_complexity integer,
    p_session_id text,
    p_input_tokens bigint,
    p_cached_input_tokens bigint,
    p_cache_write_tokens bigint,
    p_output_tokens bigint,
    p_reasoning_tokens bigint,
    p_total_tokens bigint,
    p_allowance_bucket text,
    p_usage_source text,
    p_model_calls bigint
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_role text := lower(btrim(coalesce(p_role, '')));
    v_session text := btrim(coalesce(p_session_id, ''));
    v_round integer := greatest(coalesce(p_round, 1), 1);
    v_id bigint;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_ticket_token_usage');
    IF NOT EXISTS (SELECT 1 FROM ticket_board.tickets t WHERE t.id = p_ticket) THEN
        RETURN jsonb_build_object('recorded', false, 'reason', 'ticket_not_found');
    END IF;
    INSERT INTO ticket_board.ticket_token_usage (
        ticket_id, role, round, stage, runtime, model, effort, complexity, session_id,
        input_tokens, cached_input_tokens, cache_write_tokens, output_tokens,
        reasoning_tokens, total_tokens, allowance_bucket, usage_source, model_calls, updated_at
    ) VALUES (
        p_ticket, v_role, v_round, btrim(coalesce(p_stage, '')),
        lower(btrim(coalesce(p_runtime, ''))), btrim(coalesce(p_model, '')),
        btrim(coalesce(p_effort, '')), p_complexity, v_session,
        p_input_tokens, p_cached_input_tokens, p_cache_write_tokens, p_output_tokens,
        p_reasoning_tokens, p_total_tokens, lower(btrim(coalesce(p_allowance_bucket, ''))),
        coalesce(nullif(btrim(p_usage_source), ''), CASE WHEN v_session <> '' THEN 'transcript' ELSE 'allowance' END),
        p_model_calls, clock_timestamp()
    )
    ON CONFLICT (ticket_id, role, round) DO UPDATE
       SET stage = CASE WHEN EXCLUDED.stage <> '' THEN EXCLUDED.stage ELSE ticket_board.ticket_token_usage.stage END,
           runtime = CASE WHEN EXCLUDED.runtime <> '' THEN EXCLUDED.runtime ELSE ticket_board.ticket_token_usage.runtime END,
           model = CASE WHEN EXCLUDED.model <> '' THEN EXCLUDED.model ELSE ticket_board.ticket_token_usage.model END,
           effort = CASE WHEN EXCLUDED.effort <> '' THEN EXCLUDED.effort ELSE ticket_board.ticket_token_usage.effort END,
           complexity = coalesce(EXCLUDED.complexity, ticket_board.ticket_token_usage.complexity),
           session_id = CASE WHEN EXCLUDED.session_id <> '' THEN EXCLUDED.session_id ELSE ticket_board.ticket_token_usage.session_id END,
           input_tokens = EXCLUDED.input_tokens,
           cached_input_tokens = EXCLUDED.cached_input_tokens,
           cache_write_tokens = EXCLUDED.cache_write_tokens,
           output_tokens = EXCLUDED.output_tokens,
           reasoning_tokens = EXCLUDED.reasoning_tokens,
           total_tokens = EXCLUDED.total_tokens,
           allowance_bucket = CASE WHEN EXCLUDED.allowance_bucket <> '' THEN EXCLUDED.allowance_bucket
                                   ELSE ticket_board.ticket_token_usage.allowance_bucket END,
           usage_source = EXCLUDED.usage_source,
           model_calls = coalesce(EXCLUDED.model_calls, ticket_board.ticket_token_usage.model_calls),
           updated_at = clock_timestamp()
    RETURNING id INTO v_id;
    PERFORM ticket_board.refresh_ticket_size_outcome(p_ticket);  -- SYRD-1090
    RETURN jsonb_build_object('recorded', true, 'id', v_id);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_token_usage(
    text, text, integer, text, text, text, text, integer, text,
    bigint, bigint, bigint, bigint, bigint, bigint, text, text, bigint) FROM PUBLIC;

-- Keep the 17-argument form for a listener that counts no model calls.
CREATE OR REPLACE FUNCTION ticket_board.record_ticket_token_usage(
    p_ticket text, p_role text, p_round integer, p_stage text, p_runtime text, p_model text, p_effort text,
    p_complexity integer, p_session_id text, p_input_tokens bigint, p_cached_input_tokens bigint,
    p_cache_write_tokens bigint, p_output_tokens bigint, p_reasoning_tokens bigint, p_total_tokens bigint,
    p_allowance_bucket text DEFAULT '', p_usage_source text DEFAULT 'transcript'
)
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.record_ticket_token_usage(
        p_ticket, p_role, p_round, p_stage, p_runtime, p_model, p_effort, p_complexity, p_session_id, p_input_tokens,
        p_cached_input_tokens, p_cache_write_tokens, p_output_tokens, p_reasoning_tokens, p_total_tokens,
        p_allowance_bucket, p_usage_source, NULL);
$$;

CREATE OR REPLACE FUNCTION ticket_board.router_assign(
    id text,
    assignee text,
    revision text,
    complexity integer,
    complexity_reason text,
    size text,
    size_reason text
)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.current_app_actor();
    target text := btrim(lower(coalesce(router_assign.assignee, '')));
    ticket_row ticket_board.tickets%ROWTYPE;
    classified text := btrim(coalesce(router_assign.revision, ''));
    v_reason text;
    v_prev ticket_board.ticket_complexity%ROWTYPE;
    v_has_prev boolean := false;
    v_handoff ticket_board.router_handoff_cases%ROWTYPE;
    v_past_enabled boolean := true;
    v_shown jsonb := '[]'::jsonb;
    v_size_reason text;
    v_size ticket_board.ticket_sizes%ROWTYPE;
    message text;
BEGIN
    v_reason := ticket_board.validate_complexity_input(router_assign.complexity, router_assign.complexity_reason);
    v_size_reason := ticket_board.validate_size_input(router_assign.size, router_assign.size_reason);  -- SYRD-1090
    SELECT * INTO ticket_row FROM ticket_board.tickets t WHERE t.id = router_assign.id FOR UPDATE;
    PERFORM ticket_board.require_router_ticket(ticket_row, actor, 'router_assign', classified);
    PERFORM ticket_board.require_actor(ARRAY[]::text[], 'router_assign');
    IF target = actor OR NOT target = ANY(ticket_board.router_assignable_roles()) THEN
        RAISE EXCEPTION 'router may assign only to an active owner of Implementation (%), not %',
            array_to_string(ticket_board.router_assignable_roles(), ', '), coalesce(nullif(target, ''), '<empty>')
            USING ERRCODE = '42501';
    END IF;
    message := ticket_board.router_scope_refusal(to_jsonb(ticket_row), target);  -- SYRD-678
    IF message IS NOT NULL THEN
        RAISE EXCEPTION '%', message USING ERRCODE = '42501';
    END IF;
    -- SYRD-1090: the size that counts is the Director's or the User's, else the one in this write, else the last one.
    SELECT * INTO v_size FROM ticket_board.ticket_sizes s WHERE s.ticket_id = ticket_row.id FOR UPDATE;
    IF v_size.size IS NOT NULL AND v_size.set_source IN ('director', 'user') AND router_assign.size <> v_size.size THEN
        RAISE EXCEPTION '% was sized % by the %; leave --size out, and choose an owner that takes it',
            ticket_row.id, v_size.size, initcap(v_size.set_source) USING ERRCODE = '42501';
    END IF;
    message := ticket_board.ticket_size_excess(ticket_row.id, target, coalesce(router_assign.size, v_size.size));
    IF message IS NOT NULL THEN
        RAISE EXCEPTION '%; %choose another owner, or return it to the Director, who may assign % directly', message,
            CASE WHEN coalesce(router_assign.size, v_size.size) IS NULL THEN 'give its size in the same write, ' ELSE '' END,
            target USING ERRCODE = '42501';
    END IF;

    SELECT * INTO v_handoff FROM ticket_board.router_handoff_cases hc
     WHERE hc.ticket_id = ticket_row.id AND hc.classified_revision = classified;
    IF FOUND THEN
        v_past_enabled := v_handoff.past_cases_enabled;
        v_shown := v_handoff.cases;
    ELSE
        SELECT coalesce(c.past_cases_enabled, true) INTO v_past_enabled
          FROM ticket_board.project_complexity_config c WHERE c.singleton;
        v_past_enabled := coalesce(v_past_enabled, true);
        IF v_past_enabled THEN
            v_shown := ticket_board.router_similar_cases(ticket_row.id, 5, false);
        END IF;
    END IF;

    PERFORM set_config('ticket_board.router_ticket', ticket_row.id, true);
    PERFORM set_config('ticket_board.router_action', 'assign', true);
    UPDATE ticket_board.tickets t SET assignee = target WHERE t.id = ticket_row.id;
    PERFORM set_config('ticket_board.router_ticket', '', true);
    PERFORM set_config('ticket_board.router_action', '', true);

    INSERT INTO ticket_board.router_decisions (
        ticket_id, router_role, decision, assignee, classified_revision,
        complexity, complexity_reason, shown_cases, past_cases_enabled, size, size_reason
    ) VALUES (
        ticket_row.id, actor, 'assign', target, classified,
        router_assign.complexity, nullif(v_reason, ''), v_shown, v_past_enabled,
        router_assign.size, nullif(v_size_reason, '')
    );
    IF (router_assign.size IS NOT NULL AND router_assign.size IS DISTINCT FROM v_size.size)
       OR (router_assign.size IS NULL AND v_size_reason <> '' AND v_size.size IS NULL) THEN
        PERFORM ticket_board.store_ticket_size(ticket_row.id, router_assign.size, v_size_reason, actor, 'router_assign');
    END IF;

    SELECT * INTO v_prev FROM ticket_board.ticket_complexity c WHERE c.ticket_id = ticket_row.id FOR UPDATE;
    v_has_prev := FOUND;
    IF router_assign.complexity IS NOT NULL THEN
        INSERT INTO ticket_board.ticket_complexity (
            ticket_id, complexity, reason, unrated_reason, set_by, allow_fable, updated_at
        ) VALUES (
            ticket_row.id, router_assign.complexity, v_reason, '', actor,
            CASE WHEN v_has_prev THEN v_prev.allow_fable ELSE false END, clock_timestamp()
        )
        ON CONFLICT (ticket_id) DO UPDATE
           SET complexity = EXCLUDED.complexity,
               reason = EXCLUDED.reason,
               unrated_reason = '',
               set_by = EXCLUDED.set_by,
               updated_at = EXCLUDED.updated_at;
        INSERT INTO ticket_board.ticket_complexity_history (
            ticket_id, complexity, previous_complexity, reason, actor, source, allow_fable, is_correction
        ) VALUES (
            ticket_row.id, router_assign.complexity,
            CASE WHEN v_has_prev THEN v_prev.complexity ELSE NULL END,
            v_reason, actor, 'router_assign',
            CASE WHEN v_has_prev THEN v_prev.allow_fable ELSE false END, false
        );
    ELSIF v_reason <> '' AND (NOT v_has_prev OR v_prev.complexity IS NULL) THEN
        INSERT INTO ticket_board.ticket_complexity (
            ticket_id, complexity, reason, unrated_reason, set_by, allow_fable, updated_at
        ) VALUES (
            ticket_row.id, NULL, '', v_reason, actor,
            CASE WHEN v_has_prev THEN v_prev.allow_fable ELSE false END, clock_timestamp()
        )
        ON CONFLICT (ticket_id) DO UPDATE
           SET unrated_reason = EXCLUDED.unrated_reason,
               set_by = EXCLUDED.set_by,
               updated_at = EXCLUDED.updated_at;
        INSERT INTO ticket_board.ticket_complexity_history (
            ticket_id, complexity, previous_complexity, reason, actor, source, allow_fable, is_correction
        ) VALUES (
            ticket_row.id, NULL, NULL, v_reason, actor, 'router_assign', false, false
        );
    END IF;

    SELECT * INTO ticket_row FROM ticket_board.tickets t WHERE t.id = router_assign.id;
    IF ticket_row.queued_for_assignee <> '' OR ticket_board.ticket_has_unresolved_blockers(ticket_row.id)
       OR ticket_board.ticket_serial_waiting(ticket_row.id) THEN
        RETURN;
    END IF;
    message := ticket_row.id || CASE WHEN ticket_row.title <> '' THEN ' -- ' || ticket_row.title ELSE '' END
        || ' is now assigned to you';
    PERFORM ticket_board.enqueue_transition_notification(ticket_row.id, ticket_row.title, ticket_row.state,
        ticket_row.state, ticket_row.assignee, ticket_row.updated_at, ticket_row.ticket_number, message);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.router_assign(text, text, text, integer, text, text, text) FROM PUBLIC;

-- Keep the SYRD-1036 5-argument form: Router's write without a size.
CREATE OR REPLACE FUNCTION ticket_board.router_assign(
    id text, assignee text, revision text, complexity integer, complexity_reason text)
RETURNS void LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.router_assign(id, assignee, revision, complexity, complexity_reason, NULL, '');
$$;

CREATE OR REPLACE FUNCTION ticket_board.ticket_routing(p_ticket_id text)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH t AS (SELECT * FROM ticket_board.tickets WHERE id = p_ticket_id),
    cfg AS (
        SELECT coalesce((SELECT c.past_cases_enabled FROM ticket_board.project_complexity_config c WHERE c.singleton), true) AS past_cases_enabled
    ),
    sized AS (SELECT s.size, s.set_source FROM ticket_board.ticket_sizes s WHERE s.ticket_id = p_ticket_id),  -- SYRD-1090
    history AS (
        SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
            'router', d.router_role, 'decision', d.decision, 'assignee', nullif(d.assignee, ''),
            'reason', nullif(d.reason, ''), 'revision', d.classified_revision,
            'complexity', d.complexity, 'complexity_reason', nullif(d.complexity_reason, ''),
            'size', d.size, 'size_reason', nullif(d.size_reason, ''),
            'past_cases_enabled', d.past_cases_enabled,
            'shown_cases', CASE WHEN jsonb_typeof(d.shown_cases) = 'array' AND jsonb_array_length(d.shown_cases) > 0
                                THEN d.shown_cases END,
            'decided_at', ticket_board.utc_text(d.decided_at), 'outcome', d.outcome,
            'outcome_role', d.outcome_role, 'outcome_reason', d.outcome_reason,
            'outcome_at', CASE WHEN d.outcome_at IS NOT NULL THEN ticket_board.utc_text(d.outcome_at) END))
            ORDER BY d.decision_id) AS decisions
        FROM ticket_board.router_decisions d WHERE d.ticket_id = p_ticket_id)
    SELECT CASE WHEN ticket_board.router_holds(t.state, t.assignee) OR history.decisions IS NOT NULL THEN
        jsonb_strip_nulls(jsonb_build_object(
            'holder', CASE WHEN ticket_board.router_holds(t.state, t.assignee) THEN t.assignee END,
            'revision', CASE WHEN ticket_board.router_holds(t.state, t.assignee)
                             THEN ticket_board.router_ticket_revision(t.id) END,
            'assignable', CASE WHEN ticket_board.router_holds(t.state, t.assignee)
                               THEN to_jsonb(ARRAY(SELECT a FROM unnest(ticket_board.router_assignable_roles()) a
                                                   WHERE ticket_board.router_scope_refusal(to_jsonb(t), a) IS NULL
                                                     AND ticket_board.ticket_size_excess(t.id, a, (SELECT size FROM sized)) IS NULL)) END,
            'scopes', CASE WHEN ticket_board.router_holds(t.state, t.assignee) THEN (
                SELECT jsonb_object_agg(r->>'name', jsonb_build_object('flag', r->'routing_scope'->>'flag',
                           'eligible', ticket_board.router_scope_refusal(to_jsonb(t), r->>'name') IS NULL))
                  FROM jsonb_array_elements(ticket_board.declared_workflow()->'roles') r
                 WHERE r ? 'routing_scope' AND r->>'name' = ANY(ticket_board.router_assignable_roles())) END,
            'size', CASE WHEN ticket_board.router_holds(t.state, t.assignee) THEN (SELECT size FROM sized) END,
            'size_fixed', CASE WHEN ticket_board.router_holds(t.state, t.assignee)
                                    AND EXISTS (SELECT FROM sized WHERE size IS NOT NULL AND set_source IN ('director', 'user'))
                               THEN true END,
            'size_limits', CASE WHEN ticket_board.router_holds(t.state, t.assignee) THEN (
                SELECT jsonb_object_agg(r->>'name', jsonb_build_object('max_size', r->>'max_size',
                           'eligible', ticket_board.ticket_size_excess(t.id, r->>'name', (SELECT size FROM sized)) IS NULL,
                           'needs_size', (SELECT size FROM sized) IS NULL))
                  FROM jsonb_array_elements(ticket_board.declared_workflow()->'roles') r
                 WHERE r ? 'max_size' AND r->>'name' = ANY(ticket_board.router_assignable_roles())
                   AND ticket_board.router_scope_refusal(to_jsonb(t), r->>'name') IS NULL) END,
            'past_cases_enabled', CASE WHEN ticket_board.router_holds(t.state, t.assignee)
                                       THEN cfg.past_cases_enabled END,
            'similar_cases', CASE WHEN ticket_board.router_holds(t.state, t.assignee)
                                  THEN ticket_board.router_similar_cases(t.id, 5, false) END,
            'decisions', history.decisions))
    END
    FROM t, cfg, history;
$$;

CREATE OR REPLACE FUNCTION ticket_board.router_similar_cases(
    p_ticket_id text,
    p_limit integer DEFAULT 5,
    p_ignore_config boolean DEFAULT false
)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_enabled boolean := true;
    v_limit integer := greatest(1, least(coalesce(p_limit, 5), 5));
    v_min_sim double precision := 0.07;
    v_title text;
    v_body text;
    v_q tsquery;
    v_result jsonb := '[]'::jsonb;
BEGIN
    IF NOT coalesce(p_ignore_config, false) THEN
        SELECT coalesce(c.past_cases_enabled, true) INTO v_enabled
          FROM ticket_board.project_complexity_config c WHERE c.singleton;
        IF NOT coalesce(v_enabled, true) THEN
            RETURN '[]'::jsonb;
        END IF;
    END IF;

    SELECT t.title, t.body INTO v_title, v_body
      FROM ticket_board.tickets t WHERE t.id = p_ticket_id;
    IF NOT FOUND THEN
        RETURN '[]'::jsonb;
    END IF;

    v_q := ticket_board.complexity_fts_query(v_title, v_body);
    IF v_q IS NULL THEN
        RETURN '[]'::jsonb;
    END IF;

    WITH scored AS (
        SELECT e.ticket_id,
               e.title,
               e.needed_complexity,
               e.is_estimate,
               e.direction,
               e.is_surprise,
               e.reason,
               e.line,
               ts_rank_cd('{0.1, 0.2, 0.4, 1.0}'::real[], e.doc_tsv, v_q, 34)::double precision AS sim
          FROM ticket_board.complexity_catalog_entries() e
         WHERE e.ticket_id <> p_ticket_id
           AND e.doc_tsv @@ v_q
    ),
    filtered AS (
        SELECT * FROM scored WHERE sim >= v_min_sim
    ),
    bounds AS (
        SELECT max(sim) FILTER (WHERE is_surprise) AS max_surprise_sim,
               max(sim) FILTER (WHERE NOT is_surprise) AS max_fit_sim
          FROM filtered
    ),
    chosen AS (
        SELECT f.*
          FROM filtered f, bounds b
         WHERE CASE
                   WHEN b.max_surprise_sim IS NOT NULL
                        AND (b.max_fit_sim IS NULL OR b.max_surprise_sim >= 0.5 * b.max_fit_sim)
                       THEN f.is_surprise
                   ELSE NOT f.is_surprise
               END
         ORDER BY f.sim DESC, f.ticket_id ASC
         LIMIT v_limit
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'ticket_id', c.ticket_id,
        'title', c.title,
        'needed_complexity', c.needed_complexity,
        'is_estimate', c.is_estimate,
        'direction', c.direction,
        'is_surprise', c.is_surprise,
        'reason', c.reason,
        'line', c.line || coalesce(z.size_case->>'text', ''),
        'similarity', round(c.sim::numeric, 4)
    ) || coalesce(z.size_case - 'text', '{}'::jsonb) ORDER BY c.sim DESC, c.ticket_id ASC), '[]'::jsonb)
      INTO v_result
      FROM chosen c CROSS JOIN LATERAL (SELECT ticket_board.ticket_size_case(c.ticket_id) AS size_case) z;  -- SYRD-1090

    RETURN v_result;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.complexity_catalog(
    p_query text DEFAULT '',
    p_kind text DEFAULT 'all',
    p_limit integer DEFAULT 50
)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_query text := btrim(coalesce(p_query, ''));
    v_kind text := lower(btrim(coalesce(p_kind, 'all')));
    v_limit integer := greatest(1, least(coalesce(p_limit, 50), 200));
    v_q tsquery := NULL;
    v_counts jsonb;
    v_cases jsonb := '[]'::jsonb;
BEGIN
    IF v_kind NOT IN ('all', 'surprises', 'too_low', 'too_high', 'fit', 'unrated') THEN
        RAISE EXCEPTION 'complexity_catalog kind must be all, surprises, too_low, too_high, fit, or unrated, not %', v_kind;
    END IF;
    IF v_query <> '' THEN
        v_q := ticket_board.complexity_fts_query(v_query, '');
    END IF;

    SELECT jsonb_build_object(
        'total', count(*),
        'surprises', count(*) FILTER (WHERE e.is_surprise),
        'too_low', count(*) FILTER (WHERE e.direction = 'too_low'),
        'too_high', count(*) FILTER (WHERE e.direction = 'too_high'),
        'fit', count(*) FILTER (WHERE e.direction = 'fit'),
        'unrated', count(*) FILTER (WHERE e.direction = 'unrated')
    ) INTO v_counts
      FROM ticket_board.complexity_catalog_entries() e;

    IF v_query <> '' AND v_q IS NULL THEN
        RETURN v_counts || jsonb_build_object('query', v_query, 'kind', v_kind, 'cases', '[]'::jsonb);
    END IF;

    WITH matched AS (
        SELECT e.*,
               CASE WHEN v_q IS NULL THEN NULL::double precision
                    ELSE ts_rank_cd('{0.1, 0.2, 0.4, 1.0}'::real[], e.doc_tsv, v_q, 34)::double precision
               END AS sim
          FROM ticket_board.complexity_catalog_entries() e
         WHERE (v_q IS NULL OR e.doc_tsv @@ v_q)
           AND (
               v_kind = 'all'
               OR (v_kind = 'surprises' AND e.is_surprise)
               OR (v_kind = 'too_low' AND e.direction = 'too_low')
               OR (v_kind = 'too_high' AND e.direction = 'too_high')
               OR (v_kind = 'fit' AND e.direction = 'fit')
               OR (v_kind = 'unrated' AND e.direction = 'unrated')
           )
    ),
    ordered AS (
        SELECT *
          FROM matched
         WHERE v_q IS NULL OR sim > 0
         ORDER BY
             CASE WHEN v_q IS NOT NULL THEN sim END DESC NULLS LAST,
             is_surprise DESC,
             shown_count DESC,
             ticket_id ASC
         LIMIT v_limit
    )
    SELECT coalesce(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
        'ticket_id', o.ticket_id,
        'title', o.title,
        'rated_complexity', o.rated_complexity,
        'needed_complexity', o.needed_complexity,
        'is_estimate', o.is_estimate,
        'direction', o.direction,
        'is_surprise', o.is_surprise,
        'surprise_source', o.surprise_source,
        'reason', nullif(o.reason, ''),
        'line', o.line || coalesce(z.size_case->>'text', ''),
        'total_tokens', CASE WHEN o.total_tokens > 0 THEN o.total_tokens END,
        'level_typical_tokens', CASE WHEN o.level_typical_tokens IS NOT NULL THEN round(o.level_typical_tokens, 1) END,
        'shown_count', o.shown_count,
        'similarity', CASE WHEN o.sim IS NOT NULL THEN round(o.sim::numeric, 4) END
    ) || coalesce(z.size_case - 'text', '{}'::jsonb))), '[]'::jsonb)
      INTO v_cases
      FROM ordered o CROSS JOIN LATERAL (SELECT ticket_board.ticket_size_case(o.ticket_id) AS size_case) z;  -- SYRD-1090

    RETURN v_counts || jsonb_build_object('query', v_query, 'kind', v_kind, 'cases', v_cases);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.ticket_ready_for_pull(p_ticket text, p_role text)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    RETURN EXISTS (
        SELECT FROM ticket_board.tickets t JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id=t.id
        WHERE t.id=p_ticket
          AND t.state=ticket_board.declared_scheduling()->>'ready_stage'
          AND NOT t.parked AND NOT t.manually_controlled
          AND NOT ticket_board.ticket_has_unresolved_blockers(t.id)
          AND coalesce(btrim(ns.awaiting_role),'')=''
          AND (coalesce(btrim(t.queued_for_assignee),'')='' OR btrim(t.queued_for_assignee)=p_role)
          -- SYRD-1090: a role with a size limit claims nothing above it, unless the Director pinned the ticket to it.
          -- What runs on a limited fallback claims nothing above that limit either way: it can go to another provider.
          AND (btrim(t.queued_for_assignee)=p_role OR ticket_board.ticket_size_excess(t.id, p_role,
               (SELECT s.size FROM ticket_board.ticket_sizes s WHERE s.ticket_id=t.id)) IS NULL)
          AND ticket_board.fallback_size_excess(t.id, p_role,
               (SELECT s.size FROM ticket_board.ticket_sizes s WHERE s.ticket_id=t.id)) IS NULL);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.validate_role_fallbacks(cfg jsonb)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    r jsonb;
    fb jsonb;
    entries_arr jsonb;
    is_ranked boolean;
    bad_keys text[];
    seen text[];
    seen_prov text[];
    prov jsonb;
    prov_name text;
    pair text;
    role_billing text;
    fb_billing text;
    prov_size jsonb;
BEGIN
    IF cfg ? 'provider_ranking' THEN
        IF jsonb_typeof(cfg->'provider_ranking') <> 'array'
           OR jsonb_array_length(cfg->'provider_ranking') = 0 THEN
            RAISE EXCEPTION 'invalid provider_ranking: must be a non-empty array of known providers';
        END IF;
        seen_prov := ARRAY[]::text[];
        FOR prov IN SELECT value FROM jsonb_array_elements(cfg->'provider_ranking') LOOP
            IF jsonb_typeof(prov) <> 'string'
               OR (prov #>> '{}') NOT IN ('claude', 'agy-gemini', 'codex', 'agy-claude') THEN
                RAISE EXCEPTION 'invalid provider_ranking: unknown provider: %', coalesce(prov #>> '{}', '<null>');
            END IF;
            prov_name := prov #>> '{}';
            IF prov_name = ANY(seen_prov) THEN
                RAISE EXCEPTION 'invalid provider_ranking: duplicate provider: %', prov_name;
            END IF;
            seen_prov := seen_prov || prov_name;
        END LOOP;
    END IF;

    FOR r IN SELECT value FROM jsonb_array_elements(coalesce(cfg->'roles', '[]'::jsonb)) LOOP
        IF r ? 'api_key' OR r ? 'anthropic_api_key' THEN
            RAISE EXCEPTION 'invalid role billing: API keys must never be stored in the workflow document: %', r->>'name';
        END IF;
        IF r ? 'billing' THEN
            IF jsonb_typeof(r->'billing') <> 'string'
               OR r->>'billing' NOT IN ('plan', 'api_credits') THEN
                RAISE EXCEPTION 'invalid role billing: must be plan or api_credits: %', r->>'name';
            END IF;
            role_billing := r->>'billing';
            IF role_billing = 'api_credits' THEN
                IF r->>'runtime' IS NULL OR NOT coalesce((r->>'ephemeral')::boolean, false) THEN
                    RAISE EXCEPTION 'invalid role billing: api_credits requires an ephemeral role with a declared runtime: %', r->>'name';
                END IF;
                IF lower(btrim(coalesce(r->>'runtime', ''))) = 'claude' THEN
                    RAISE EXCEPTION 'invalid role billing: claude CLI cannot use api_credits (monthly API credits do not cover Claude Code): %', r->>'name';
                END IF;
            END IF;
        END IF;

        -- SYRD-1081: identically to Python `zai_plan.validate_role_endpoint`.
        IF r ? 'endpoint' THEN
            IF jsonb_typeof(r->'endpoint') <> 'string'
               OR r->>'endpoint' !~ '^https://[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]{0,200})?$' THEN
                RAISE EXCEPTION 'invalid endpoint: must be an https URL with no credentials, query or fragment: %', r->>'name';
            END IF;
            IF r->>'endpoint' ~ '^https://([a-z0-9.-]+\.)?anthropic\.com([:/]|$)' THEN
                RAISE EXCEPTION 'invalid endpoint: a GLM role never sends its key to Anthropic: %', r->>'name';
            END IF;
        ELSIF r->>'runtime' = 'claude-glm' THEN
            RAISE EXCEPTION 'invalid endpoint: the claude-glm runtime needs the endpoint its key is for: %', r->>'name';
        END IF;

        -- SYRD-1090: identically to Python `ticket_size.validate_role_sizes`.
        IF r ? 'max_size' AND (jsonb_typeof(r->'max_size') <> 'string' OR ticket_board.size_rank(r->>'max_size') IS NULL) THEN
            RAISE EXCEPTION 'invalid max_size: must be small, medium, or large: %', r->>'name';
        END IF;
        IF NOT ticket_board.role_has_kind(r, 'implementer') AND (
               r ? 'max_size'
               OR (jsonb_typeof(r->'fallbacks') = 'object' AND r->'fallbacks' ? 'max_size')
               OR EXISTS (SELECT FROM jsonb_array_elements(
                              CASE WHEN jsonb_typeof(r->'fallbacks') = 'array' THEN r->'fallbacks'
                                   WHEN jsonb_typeof(r->'fallbacks') = 'object' AND jsonb_typeof(r->'fallbacks'->'entries') = 'array'
                                        THEN r->'fallbacks'->'entries' ELSE '[]'::jsonb END) e
                           WHERE jsonb_typeof(e) = 'object' AND e ? 'max_size')) THEN
            RAISE EXCEPTION 'invalid max_size: a ticket''s size is its implementer''s model calls, so only a role that implements may set it: %', r->>'name';
        END IF;

        is_ranked := false;
        entries_arr := NULL;
        IF r ? 'fallbacks' THEN
            IF r->>'runtime' IS NULL OR NOT coalesce((r->>'ephemeral')::boolean, false) THEN
                RAISE EXCEPTION 'invalid fallbacks: only ephemeral roles with a declared runtime may declare provider fallbacks: %', r->>'name';
            END IF;
            IF jsonb_typeof(r->'fallbacks') = 'array' THEN
                entries_arr := r->'fallbacks';
            ELSIF r->'fallbacks' = '"ranked"'::jsonb THEN
                is_ranked := true;
            ELSIF jsonb_typeof(r->'fallbacks') = 'object' THEN
                SELECT array_agg(k) INTO bad_keys
                  FROM jsonb_object_keys(r->'fallbacks') k
                 WHERE k NOT IN ('mode', 'exclude', 'entries', 'max_size');
                IF coalesce(cardinality(bad_keys), 0) > 0
                   OR jsonb_typeof(r->'fallbacks'->'mode') <> 'string'
                   OR r->'fallbacks'->>'mode' <> 'ranked' THEN
                    RAISE EXCEPTION 'invalid fallbacks: ranked object must have mode="ranked" and optional exclude/entries/max_size: %', r->>'name';
                END IF;
                is_ranked := true;
                IF (r->'fallbacks') ? 'exclude' THEN
                    IF jsonb_typeof(r->'fallbacks'->'exclude') <> 'array' THEN
                        RAISE EXCEPTION 'invalid fallbacks: exclude must be an array of known providers: %', r->>'name';
                    END IF;
                    seen_prov := ARRAY[]::text[];
                    FOR prov IN SELECT value FROM jsonb_array_elements(r->'fallbacks'->'exclude') LOOP
                        IF jsonb_typeof(prov) <> 'string'
                           OR (prov #>> '{}') NOT IN ('claude', 'agy-gemini', 'codex', 'agy-claude') THEN
                            RAISE EXCEPTION 'invalid fallbacks: unknown excluded provider %: %',
                                coalesce(prov #>> '{}', '<null>'), r->>'name';
                        END IF;
                        prov_name := prov #>> '{}';
                        IF prov_name = ANY(seen_prov) THEN
                            RAISE EXCEPTION 'invalid fallbacks: duplicate excluded provider %: %', prov_name, r->>'name';
                        END IF;
                        seen_prov := seen_prov || prov_name;
                    END LOOP;
                END IF;
                IF (r->'fallbacks') ? 'max_size' THEN
                    IF jsonb_typeof(r->'fallbacks'->'max_size') <> 'object' THEN
                        RAISE EXCEPTION 'invalid fallbacks: max_size must map known providers to small, medium, or large: %', r->>'name';
                    END IF;
                    FOR prov_name, prov_size IN SELECT key, value FROM jsonb_each(r->'fallbacks'->'max_size') LOOP
                        IF prov_name NOT IN ('claude', 'agy-gemini', 'codex', 'agy-claude')
                           OR jsonb_typeof(prov_size) <> 'string' OR ticket_board.size_rank(prov_size #>> '{}') IS NULL THEN
                            RAISE EXCEPTION 'invalid fallbacks: max_size must map known providers to small, medium, or large: %', r->>'name';
                        END IF;
                    END LOOP;
                END IF;
                IF (r->'fallbacks') ? 'entries' THEN
                    IF jsonb_typeof(r->'fallbacks'->'entries') <> 'array' THEN
                        RAISE EXCEPTION 'invalid fallbacks: entries must be an array of {runtime, model} entries: %', r->>'name';
                    END IF;
                    entries_arr := r->'fallbacks'->'entries';
                END IF;
            ELSE
                RAISE EXCEPTION 'invalid fallbacks: must be an array of {runtime, model} entries, "ranked", or {mode: "ranked"}: %', r->>'name';
            END IF;

            IF entries_arr IS NOT NULL THEN
                IF jsonb_array_length(entries_arr) > 8 THEN
                    RAISE EXCEPTION 'invalid fallbacks: at most 8 fallback entries are allowed: %', r->>'name';
                END IF;
                seen := ARRAY[]::text[];
                FOR fb IN SELECT value FROM jsonb_array_elements(entries_arr) LOOP
                    IF jsonb_typeof(fb) <> 'object' THEN
                        RAISE EXCEPTION 'invalid fallbacks: each entry must be an object with runtime and model: %', r->>'name';
                    END IF;
                    IF fb ? 'api_key' OR fb ? 'anthropic_api_key' THEN
                        RAISE EXCEPTION 'invalid fallbacks: API keys must never be stored in the workflow document: %', r->>'name';
                    END IF;
                    SELECT array_agg(k) INTO bad_keys
                      FROM jsonb_object_keys(fb) k
                     WHERE k NOT IN ('runtime', 'model', 'effort', 'billing', 'max_size');
                    IF NOT (fb ? 'runtime') OR NOT (fb ? 'model')
                       OR coalesce(cardinality(bad_keys), 0) > 0
                       OR jsonb_typeof(fb->'runtime') <> 'string'
                       OR fb->>'runtime' NOT IN ('claude', 'claude-sdk', 'codex', 'agy', 'hermes', 'copilot')
                       OR jsonb_typeof(fb->'model') <> 'string'
                       OR fb->>'model' !~ '^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,79}$' THEN
                        RAISE EXCEPTION 'invalid fallbacks: each entry must name a valid runtime and model: %', r->>'name';
                    END IF;
                    IF fb ? 'effort' AND (jsonb_typeof(fb->'effort') <> 'string'
                                          OR fb->>'effort' !~ '^[A-Za-z0-9._-]{1,32}$') THEN
                        RAISE EXCEPTION 'invalid fallbacks: effort must be a non-empty identifier: %', r->>'name';
                    END IF;
                    IF fb ? 'max_size' AND (jsonb_typeof(fb->'max_size') <> 'string'
                                            OR ticket_board.size_rank(fb->>'max_size') IS NULL) THEN
                        RAISE EXCEPTION 'invalid fallbacks: max_size must be small, medium, or large: %', r->>'name';
                    END IF;
                    fb_billing := 'plan';
                    IF fb ? 'billing' THEN
                        IF jsonb_typeof(fb->'billing') <> 'string'
                           OR fb->>'billing' NOT IN ('plan', 'api_credits') THEN
                            RAISE EXCEPTION 'invalid fallbacks: billing must be plan or api_credits: %', r->>'name';
                        END IF;
                        fb_billing := fb->>'billing';
                        IF fb_billing = 'api_credits' AND lower(btrim(coalesce(fb->>'runtime', ''))) = 'claude' THEN
                            RAISE EXCEPTION 'invalid fallbacks: claude CLI cannot use api_credits (monthly API credits do not cover Claude Code): %', r->>'name';
                        END IF;
                    END IF;
                    pair := (fb->>'runtime') || E'\t' || (fb->>'model') || E'\t' || fb_billing;
                    IF pair = ANY(seen) THEN
                        RAISE EXCEPTION 'invalid fallbacks: duplicate runtime/model entry % / %: %',
                            fb->>'runtime', fb->>'model', r->>'name';
                    END IF;
                    seen := seen || pair;
                END LOOP;
            END IF;
        END IF;

        IF r ? 'fallback_level' THEN
            IF jsonb_typeof(r->'fallback_level') <> 'number'
               OR (r->>'fallback_level') NOT IN ('1', '2', '3') THEN
                RAISE EXCEPTION 'invalid fallback_level: must be an integer 1, 2, or 3: %', r->>'name';
            END IF;
            IF r->>'runtime' IS NULL OR NOT coalesce((r->>'ephemeral')::boolean, false) OR NOT is_ranked THEN
                RAISE EXCEPTION 'invalid fallback_level: only ephemeral roles with ranked fallbacks may set fallback_level: %', r->>'name';
            END IF;
        END IF;
    END LOOP;
END;
$$;

REVOKE ALL ON ticket_board.ticket_sizes, ticket_board.ticket_size_history FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_size_history_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.router_assign(text, text, text, integer, text),
    ticket_board.record_ticket_token_usage(
        text, text, integer, text, text, text, text, integer, text,
        bigint, bigint, bigint, bigint, bigint, bigint, text, text) FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT SELECT ON ticket_board.ticket_sizes, ticket_board.ticket_size_history TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION
            ticket_board.router_assign(text, text, text, integer, text, text, text),
            ticket_board.set_ticket_size(text, text, text),
            ticket_board.ticket_size_status(text) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT SELECT ON ticket_board.ticket_sizes, ticket_board.ticket_size_history TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION
            ticket_board.record_ticket_token_usage(
                text, text, integer, text, text, text, text, integer, text,
                bigint, bigint, bigint, bigint, bigint, bigint, text, text, bigint),
            ticket_board.fallback_size_excess(text, text, text),
            ticket_board.ticket_size_status(text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
