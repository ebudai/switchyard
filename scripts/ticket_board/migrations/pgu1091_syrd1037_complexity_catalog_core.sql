-- SYRD-1037 (pgu1091): Router complexity catalog, PostgreSQL FTS similar-case retrieval
-- (surprises first, label not choice, never by recency), hand-off snapshot & decision provenance,
-- Audit verdict_reason, past_cases_enabled toggle, and with/without past-cases report metrics.
BEGIN;

ALTER TABLE ticket_board.ticket_complexity_verdicts
    ADD COLUMN IF NOT EXISTS verdict_reason text NOT NULL DEFAULT '';

ALTER TABLE ticket_board.project_complexity_config
    ADD COLUMN IF NOT EXISTS past_cases_enabled boolean NOT NULL DEFAULT true;

ALTER TABLE ticket_board.router_decisions
    ADD COLUMN IF NOT EXISTS shown_cases jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS past_cases_enabled boolean;

-- Exact snapshot of the similar cases shown in Router's hand-off for (ticket_id, classified_revision),
-- so router_decisions.shown_cases records what Router actually saw.
CREATE TABLE IF NOT EXISTS ticket_board.router_handoff_cases (
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    classified_revision text NOT NULL,
    past_cases_enabled boolean NOT NULL DEFAULT true,
    cases jsonb NOT NULL DEFAULT '[]'::jsonb,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ticket_id, classified_revision)
);

-- Whether a ticket_token_usage row belongs to an implementation role (excludes Router, Audit, Director, etc.).
CREATE OR REPLACE FUNCTION ticket_board.ticket_usage_is_implementer(p_role text, p_stage text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE
        WHEN lower(btrim(coalesce(p_role, ''))) IN (
            'director', 'router', 'audit', 'inspector', 'librarian', 'research', 'planner', 'user', ''
        ) THEN false
        WHEN ticket_board.declared_workflow() IS NOT NULL THEN
            EXISTS (
                SELECT 1
                  FROM jsonb_array_elements(coalesce(ticket_board.declared_workflow()->'stages', '[]'::jsonb)) s
                 WHERE s->>'kind' = 'implementation'
                   AND EXISTS (
                       SELECT 1
                         FROM jsonb_array_elements_text(coalesce(s->'owners', '[]'::jsonb)) o(owner_name)
                        WHERE lower(btrim(o.owner_name)) = lower(btrim(coalesce(p_role, '')))
                   )
            )
        ELSE
            (btrim(coalesce(p_stage, '')) = '' OR lower(btrim(p_stage)) = 'in_progress')
    END;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_usage_is_implementer(text, text) FROM PUBLIC;

-- Build a safe, deterministic OR tsquery from a ticket's title and body (stemmed English lexemes,
-- matched with 'simple' so already-stemmed lexemes are never double-stemmed).
CREATE OR REPLACE FUNCTION ticket_board.complexity_fts_query(p_title text, p_body text)
RETURNS tsquery LANGUAGE plpgsql IMMUTABLE SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_query text;
BEGIN
    WITH title_lex AS (
        SELECT lex, ord, 1 AS src
          FROM unnest(tsvector_to_array(to_tsvector('english', coalesce(p_title, '')))) WITH ORDINALITY AS t(lex, ord)
    ),
    body_lex AS (
        SELECT lex, ord, 2 AS src
          FROM unnest(tsvector_to_array(to_tsvector('english', coalesce(p_body, '')))) WITH ORDINALITY AS b(lex, ord)
    ),
    combined AS (
        SELECT DISTINCT ON (lex) lex, src, ord
          FROM (SELECT * FROM title_lex UNION ALL SELECT * FROM body_lex) all_lex
         WHERE length(lex) >= 2
         ORDER BY lex, src, ord
    ),
    top_lex AS (
        SELECT lex
          FROM combined
         ORDER BY src, ord, lex
         LIMIT 48
    )
    SELECT string_agg(quote_literal(lex), ' | ') INTO v_query FROM top_lex;

    IF v_query IS NULL OR v_query = '' THEN
        RETURN NULL;
    END IF;
    RETURN to_tsquery('simple', v_query);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.complexity_fts_query(text, text) FROM PUBLIC;

-- Format a single past case as one clean line using the outcome label (NEVER the Router's original pick).
CREATE OR REPLACE FUNCTION ticket_board.complexity_case_line(
    p_title text,
    p_needed integer,
    p_direction text,
    p_is_estimate boolean,
    p_reason text
)
RETURNS text LANGUAGE plpgsql IMMUTABLE SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_title text := left(btrim(regexp_replace(replace(coalesce(p_title, ''), '"', ''''), '[[:cntrl:]\s]+', ' ', 'g')), 120);
    v_reason text := left(btrim(regexp_replace(coalesce(p_reason, ''), '[[:cntrl:]\s]+', ' ', 'g')), 180);
    v_tag text;
BEGIN
    IF v_title = '' THEN
        v_title := '(untitled)';
    END IF;
    v_tag := CASE
        WHEN p_direction = 'too_low' THEN 'set too low'
        WHEN p_direction = 'too_high' AND coalesce(p_is_estimate, false) THEN 'set too high, estimate from low token use'
        WHEN p_direction = 'too_high' THEN 'set too high'
        WHEN p_direction = 'unrated' THEN 'was unrated'
        ELSE 'confirmed fit'
    END;
    RETURN format('"%s" -- needed %s (%s)%s',
        v_title,
        p_needed,
        v_tag,
        CASE WHEN v_reason <> '' THEN ' -- ' || v_reason ELSE '' END);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.complexity_case_line(text, integer, text, boolean, text) FROM PUBLIC;

-- Core outcome catalog: every non-cancelled ticket with an Audit complexity verdict or a first-pass
-- low-token "too high" estimate. Preserves original surprise even after subsequent rework + sign-off.
CREATE OR REPLACE FUNCTION ticket_board.complexity_catalog_entries()
RETURNS TABLE (
    ticket_id text,
    title text,
    doc_tsv tsvector,
    rated_complexity integer,
    needed_complexity integer,
    is_estimate boolean,
    direction text,
    is_surprise boolean,
    surprise_source text,
    reason text,
    line text,
    total_tokens bigint,
    level_typical_tokens numeric,
    shown_count bigint
) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH ticket_tokens AS (
        SELECT u.ticket_id,
               coalesce(sum(coalesce(u.total_tokens,
                   coalesce(u.input_tokens, 0) + coalesce(u.output_tokens, 0))), 0)::bigint AS total_tokens,
               bool_and(u.total_tokens IS NOT NULL OR u.input_tokens IS NOT NULL OR u.output_tokens IS NOT NULL) AS has_tokens
          FROM ticket_board.ticket_token_usage u
         WHERE ticket_board.ticket_usage_is_implementer(u.role, u.stage)
         GROUP BY u.ticket_id
    ),
    initial_rating AS (
        SELECT t.id AS ticket_id,
               coalesce(
                   (SELECT d.complexity FROM ticket_board.router_decisions d
                     WHERE d.ticket_id = t.id AND d.complexity IS NOT NULL
                     ORDER BY d.decision_id ASC LIMIT 1),
                   (SELECT h.complexity FROM ticket_board.ticket_complexity_history h
                     WHERE h.ticket_id = t.id AND h.complexity IS NOT NULL
                       AND h.source IN ('router_assign', 'create', 'director', 'user')
                     ORDER BY h.id ASC LIMIT 1),
                   (SELECT v.rated_complexity FROM ticket_board.ticket_complexity_verdicts v
                     WHERE v.ticket_id = t.id AND v.rated_complexity IS NOT NULL
                     ORDER BY v.id ASC LIMIT 1),
                   c.complexity
               ) AS initial_rated
          FROM ticket_board.tickets t
          LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
    ),
    level_medians AS (
        SELECT ir.initial_rated AS level,
               count(*) AS sample_count,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY tt.total_tokens)::numeric AS typical_tokens
          FROM ticket_board.tickets t
          JOIN initial_rating ir ON ir.ticket_id = t.id
          JOIN ticket_tokens tt ON tt.ticket_id = t.id AND tt.has_tokens AND tt.total_tokens > 0
         WHERE t.state = 'done'
           AND ir.initial_rated IN (2, 3)
         GROUP BY ir.initial_rated
        HAVING count(*) >= 3
    ),
    verdict_rollup AS (
        SELECT v.ticket_id,
               true AS has_verdict,
               bool_or(v.raised_to IS NOT NULL) AS had_raise,
               bool_or(v.verdict = 'too_low') AS had_too_low,
               bool_or(v.verdict = 'too_high') AS had_too_high,
               (array_agg(v.needed_complexity ORDER BY v.id DESC))[1] AS final_needed,
               coalesce(
                   (array_agg(nullif(btrim(v.raise_reason), '') ORDER BY v.id DESC)
                    FILTER (WHERE v.raised_to IS NOT NULL AND nullif(btrim(v.raise_reason), '') IS NOT NULL))[1],
                   (array_agg(nullif(btrim(v.verdict_reason), '') ORDER BY v.id DESC)
                    FILTER (WHERE v.verdict = 'too_low' AND nullif(btrim(v.verdict_reason), '') IS NOT NULL))[1],
                   (array_agg(nullif(btrim(v.verdict_reason), '') ORDER BY v.id DESC)
                    FILTER (WHERE v.verdict = 'too_high' AND nullif(btrim(v.verdict_reason), '') IS NOT NULL))[1],
                   (array_agg(nullif(btrim(coalesce(nullif(v.verdict_reason, ''), v.raise_reason)), '') ORDER BY v.id DESC))[1],
                   ''
               ) AS best_reason
          FROM ticket_board.ticket_complexity_verdicts v
         GROUP BY v.ticket_id
    ),
    shown_counts AS (
        SELECT elem->>'ticket_id' AS ticket_id, count(*)::bigint AS shown_count
          FROM ticket_board.router_decisions d,
               LATERAL jsonb_array_elements(
                   CASE WHEN jsonb_typeof(d.shown_cases) = 'array' THEN d.shown_cases ELSE '[]'::jsonb END
               ) AS elem
         WHERE elem ? 'ticket_id'
         GROUP BY elem->>'ticket_id'
    ),
    classified AS (
        SELECT t.id AS ticket_id,
               t.title,
               setweight(to_tsvector('english', coalesce(t.title, '')), 'A')
                   || setweight(to_tsvector('english', coalesce(t.body, '')), 'B') AS doc_tsv,
               ir.initial_rated AS rated_complexity,
               CASE
                   WHEN vr.has_verdict AND (vr.had_raise OR vr.had_too_low
                        OR (ir.initial_rated IS NOT NULL AND vr.final_needed > ir.initial_rated))
                       THEN vr.final_needed
                   WHEN vr.has_verdict AND (vr.had_too_high
                        OR (ir.initial_rated IS NOT NULL AND vr.final_needed < ir.initial_rated))
                       THEN vr.final_needed
                   WHEN vr.has_verdict THEN vr.final_needed
                   WHEN t.state = 'done' AND coalesce(rw.audit_kickbacks, 0) = 0
                        AND ir.initial_rated IN (2, 3)
                        AND tt.has_tokens AND tt.total_tokens > 0
                        AND lm.typical_tokens IS NOT NULL AND lm.typical_tokens > 0
                        AND tt.total_tokens <= (0.5 * lm.typical_tokens)
                       THEN ir.initial_rated - 1
                   ELSE NULL
               END AS needed_complexity,
               CASE
                   WHEN vr.has_verdict THEN false
                   ELSE true
               END AS is_estimate,
               CASE
                   WHEN vr.has_verdict AND (vr.had_raise OR vr.had_too_low
                        OR (ir.initial_rated IS NOT NULL AND vr.final_needed > ir.initial_rated))
                       THEN 'too_low'
                   WHEN vr.has_verdict AND (vr.had_too_high
                        OR (ir.initial_rated IS NOT NULL AND vr.final_needed < ir.initial_rated))
                       THEN 'too_high'
                   WHEN vr.has_verdict AND ir.initial_rated IS NULL THEN 'unrated'
                   WHEN vr.has_verdict THEN 'fit'
                   ELSE 'too_high'
               END AS direction,
               CASE
                   WHEN vr.has_verdict AND (vr.had_raise OR vr.had_too_low
                        OR (ir.initial_rated IS NOT NULL AND vr.final_needed > ir.initial_rated))
                       THEN true
                   WHEN vr.has_verdict AND (vr.had_too_high
                        OR (ir.initial_rated IS NOT NULL AND vr.final_needed < ir.initial_rated))
                       THEN true
                   WHEN vr.has_verdict THEN false
                   ELSE true
               END AS is_surprise,
               CASE
                   WHEN vr.has_verdict AND vr.had_raise THEN 'audit_raise'
                   WHEN vr.has_verdict AND (vr.had_too_low
                        OR (ir.initial_rated IS NOT NULL AND vr.final_needed > ir.initial_rated))
                       THEN 'audit_too_low'
                   WHEN vr.has_verdict AND (vr.had_too_high
                        OR (ir.initial_rated IS NOT NULL AND vr.final_needed < ir.initial_rated))
                       THEN 'audit_too_high'
                   WHEN vr.has_verdict AND ir.initial_rated IS NULL THEN 'audit_unrated'
                   WHEN vr.has_verdict THEN 'audit_fit'
                   ELSE 'low_tokens_estimate'
               END AS surprise_source,
               CASE
                   WHEN vr.has_verdict THEN coalesce(vr.best_reason, '')
                   ELSE format('passed first time with %s tokens vs typical %s',
                               coalesce(tt.total_tokens, 0),
                               coalesce(round(lm.typical_tokens), 0))
               END AS reason,
               coalesce(tt.total_tokens, 0)::bigint AS total_tokens,
               lm.typical_tokens AS level_typical_tokens,
               coalesce(sc.shown_count, 0)::bigint AS shown_count
          FROM ticket_board.tickets t
          LEFT JOIN initial_rating ir ON ir.ticket_id = t.id
          LEFT JOIN verdict_rollup vr ON vr.ticket_id = t.id
          LEFT JOIN ticket_board.ticket_complexity_reworks rw ON rw.ticket_id = t.id
          LEFT JOIN ticket_tokens tt ON tt.ticket_id = t.id
          LEFT JOIN level_medians lm ON lm.level = ir.initial_rated
          LEFT JOIN shown_counts sc ON sc.ticket_id = t.id
         WHERE t.state <> 'cancelled'
    )
    SELECT c.ticket_id,
           c.title,
           c.doc_tsv,
           c.rated_complexity,
           c.needed_complexity,
           c.is_estimate,
           c.direction,
           c.is_surprise,
           c.surprise_source,
           c.reason,
           ticket_board.complexity_case_line(c.title, c.needed_complexity, c.direction, c.is_estimate, c.reason) AS line,
           c.total_tokens,
           c.level_typical_tokens,
           c.shown_count
      FROM classified c
     WHERE c.needed_complexity IS NOT NULL;
$$;
REVOKE ALL ON FUNCTION ticket_board.complexity_catalog_entries() FROM PUBLIC;

-- Pick at most 5 similar past cases for Router (NEVER by recency, surprises first, confirmed fit
-- only when no surprise is similar enough, label-only with no Router original pick).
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
        'line', c.line,
        'similarity', round(c.sim::numeric, 4)
    ) ORDER BY c.sim DESC, c.ticket_id ASC), '[]'::jsonb)
      INTO v_result
      FROM chosen c;

    RETURN v_result;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.router_similar_cases(text, integer, boolean) FROM PUBLIC;

-- Listener records the exact similar cases attached to Router's hand-off for this ticket revision.
CREATE OR REPLACE FUNCTION ticket_board.record_router_handoff_cases(p_ticket_id text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_enabled boolean := true;
    v_rev text;
    v_cases jsonb := '[]'::jsonb;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_router_handoff_cases');
    IF NOT EXISTS (SELECT 1 FROM ticket_board.tickets t WHERE t.id = p_ticket_id) THEN
        RETURN jsonb_build_object('enabled', false, 'revision', NULL, 'cases', '[]'::jsonb);
    END IF;
    SELECT coalesce(c.past_cases_enabled, true) INTO v_enabled
      FROM ticket_board.project_complexity_config c WHERE c.singleton;
    v_enabled := coalesce(v_enabled, true);
    v_rev := ticket_board.router_ticket_revision(p_ticket_id);
    IF v_enabled THEN
        v_cases := ticket_board.router_similar_cases(p_ticket_id, 5, false);
    END IF;
    INSERT INTO ticket_board.router_handoff_cases (
        ticket_id, classified_revision, past_cases_enabled, cases, recorded_at
    ) VALUES (
        p_ticket_id, coalesce(v_rev, ''), v_enabled, v_cases, clock_timestamp()
    )
    ON CONFLICT (ticket_id, classified_revision) DO UPDATE
       SET past_cases_enabled = EXCLUDED.past_cases_enabled,
           cases = EXCLUDED.cases,
           recorded_at = EXCLUDED.recorded_at;
    RETURN jsonb_build_object('enabled', v_enabled, 'revision', v_rev, 'cases', v_cases);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_router_handoff_cases(text) FROM PUBLIC;

-- Searchable catalog read for Director / User / CLI (GET /api/complexity-catalog).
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
        'line', o.line,
        'total_tokens', CASE WHEN o.total_tokens > 0 THEN o.total_tokens END,
        'level_typical_tokens', CASE WHEN o.level_typical_tokens IS NOT NULL THEN round(o.level_typical_tokens, 1) END,
        'shown_count', o.shown_count,
        'similarity', CASE WHEN o.sim IS NOT NULL THEN round(o.sim::numeric, 4) END
    ))), '[]'::jsonb)
      INTO v_cases
      FROM ordered o;

    RETURN v_counts || jsonb_build_object('query', v_query, 'kind', v_kind, 'cases', v_cases);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.complexity_catalog(text, text, integer) FROM PUBLIC;

COMMIT;
