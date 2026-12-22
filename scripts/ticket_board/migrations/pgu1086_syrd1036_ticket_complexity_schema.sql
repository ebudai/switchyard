-- SYRD-1036 (pgu1086): per-ticket complexity tables, validation/actor helpers, rework trigger,
-- review-independence check, status read, and set_ticket_complexity.
BEGIN;

-- Current complexity state per ticket (SYRD-1036). Kept in its own table so Router never touches
-- tickets columns other than assignee and Audit/User/Listener writes stay strictly scoped.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_complexity (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    complexity integer CHECK (complexity IS NULL OR complexity IN (1, 2, 3)),
    reason text NOT NULL DEFAULT '',
    unrated_reason text NOT NULL DEFAULT '',
    set_by text NOT NULL DEFAULT '',
    allow_fable boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS ticket_complexity_updated_idx
    ON ticket_board.ticket_complexity (updated_at DESC, ticket_id DESC)
    WHERE complexity IS NOT NULL;

-- Full audit trail of complexity assignments, Director/User overrides, and Audit raises.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_complexity_history (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    complexity integer CHECK (complexity IS NULL OR complexity IN (1, 2, 3)),
    previous_complexity integer CHECK (previous_complexity IS NULL OR previous_complexity IN (1, 2, 3)),
    reason text NOT NULL DEFAULT '',
    actor text NOT NULL,
    source text NOT NULL CHECK (source IN ('router_assign', 'director', 'user', 'audit_raise', 'create')),
    allow_fable boolean NOT NULL DEFAULT false,
    is_correction boolean NOT NULL DEFAULT false,
    ts timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS ticket_complexity_history_ticket_idx
    ON ticket_board.ticket_complexity_history (ticket_id, id);

-- Resolved runtime/model/effort applied (or explicitly ignored with reason) per ephemeral session round.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_complexity_applications (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (btrim(role) <> ''),
    runtime text NOT NULL DEFAULT '',
    model text NOT NULL DEFAULT '',
    effort text NOT NULL DEFAULT '',
    complexity integer CHECK (complexity IS NULL OR complexity IN (1, 2, 3)),
    applied boolean NOT NULL DEFAULT false,
    ignored_reason text NOT NULL DEFAULT '',
    pane_relaunched boolean NOT NULL DEFAULT false,
    switch_started_at timestamptz,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS ticket_complexity_applications_ticket_idx
    ON ticket_board.ticket_complexity_applications (ticket_id, id);

-- Audit calibration verdicts (fit / too_high / too_low / unrated) and optional +1 raises on kick-back.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_complexity_verdicts (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    actor text NOT NULL,
    action text NOT NULL CHECK (action IN ('audit_sign_off', 'audit_kick_back')),
    rated_complexity integer CHECK (rated_complexity IS NULL OR rated_complexity IN (1, 2, 3)),
    needed_complexity integer NOT NULL CHECK (needed_complexity IN (1, 2, 3)),
    verdict text NOT NULL CHECK (verdict IN ('fit', 'too_high', 'too_low', 'unrated')),
    delta integer,
    raised_to integer CHECK (raised_to IS NULL OR raised_to IN (1, 2, 3)),
    raise_reason text NOT NULL DEFAULT '',
    ts timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS ticket_complexity_verdicts_ticket_idx
    ON ticket_board.ticket_complexity_verdicts (ticket_id, id);

-- Per-ticket audit kick-back count for accurate first-pass rate across both rated and unrated baseline tickets.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_complexity_reworks (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    audit_kickbacks integer NOT NULL DEFAULT 0 CHECK (audit_kickbacks >= 0),
    last_kickback_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Per-ticket token usage across Router, implementer rounds, Audit rounds, and rework.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_token_usage (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (btrim(role) <> ''),
    round integer NOT NULL DEFAULT 1 CHECK (round >= 1),
    stage text NOT NULL DEFAULT '',
    runtime text NOT NULL DEFAULT '',
    model text NOT NULL DEFAULT '',
    effort text NOT NULL DEFAULT '',
    complexity integer CHECK (complexity IS NULL OR complexity IN (1, 2, 3)),
    session_id text NOT NULL DEFAULT '',
    input_tokens bigint CHECK (input_tokens IS NULL OR input_tokens >= 0),
    cached_input_tokens bigint CHECK (cached_input_tokens IS NULL OR cached_input_tokens >= 0),
    cache_write_tokens bigint CHECK (cache_write_tokens IS NULL OR cache_write_tokens >= 0),
    output_tokens bigint CHECK (output_tokens IS NULL OR output_tokens >= 0),
    reasoning_tokens bigint CHECK (reasoning_tokens IS NULL OR reasoning_tokens >= 0),
    total_tokens bigint CHECK (total_tokens IS NULL OR total_tokens >= 0),
    allowance_bucket text NOT NULL DEFAULT '',
    usage_source text NOT NULL DEFAULT 'transcript',
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX IF NOT EXISTS ticket_token_usage_round_uidx
    ON ticket_board.ticket_token_usage (ticket_id, role, round);
CREATE INDEX IF NOT EXISTS ticket_token_usage_ticket_idx
    ON ticket_board.ticket_token_usage (ticket_id, id);

-- Project-level complexity mapping overrides and User-only Fable opt-in.
-- tracking_since records when kick-back rework tracking started so pre-feature Done tickets
-- never distort the unrated baseline's first-pass rate.
CREATE TABLE IF NOT EXISTS ticket_board.project_complexity_config (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    mappings jsonb NOT NULL DEFAULT '{}'::jsonb,
    fable_enabled boolean NOT NULL DEFAULT false,
    tracking_since timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_by text NOT NULL DEFAULT '',
    updated_reason text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO ticket_board.project_complexity_config (singleton) VALUES (true) ON CONFLICT (singleton) DO NOTHING;

ALTER TABLE ticket_board.router_decisions
    ADD COLUMN IF NOT EXISTS complexity integer CHECK (complexity IS NULL OR complexity IN (1, 2, 3)),
    ADD COLUMN IF NOT EXISTS complexity_reason text;

ALTER TABLE ticket_board.ticket_role_sessions
    ADD COLUMN IF NOT EXISTS effort text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS complexity integer CHECK (complexity IS NULL OR complexity IN (1, 2, 3));

ALTER TABLE ticket_board.ticket_cross_model_flags
    ALTER COLUMN fallback_index DROP NOT NULL,
    ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'fallback'
        CHECK (source IN ('fallback', 'complexity', 'primary'));

-- Validate complexity (1..3 or NULL) and its required single-line reason when rated (Guard 2).
CREATE OR REPLACE FUNCTION ticket_board.validate_complexity_input(p_complexity integer, p_reason text)
RETURNS text LANGUAGE plpgsql IMMUTABLE SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_reason text := btrim(coalesce(p_reason, ''));
BEGIN
    IF p_complexity IS NOT NULL AND p_complexity NOT IN (1, 2, 3) THEN
        RAISE EXCEPTION 'complexity must be 1, 2, or 3, not %', p_complexity;
    END IF;
    IF p_complexity IS NOT NULL AND v_reason = '' THEN
        RAISE EXCEPTION 'setting complexity requires a non-empty one-line reason about the ticket';
    END IF;
    IF length(v_reason) > 300 OR v_reason ~ '[[:cntrl:]]' THEN
        RAISE EXCEPTION 'complexity reason must be one line of at most 300 characters';
    END IF;
    RETURN v_reason;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.validate_complexity_input(integer, text) FROM PUBLIC;

-- Who may set complexity or project complexity config. Fable opt-in is strictly User-only.
CREATE OR REPLACE FUNCTION ticket_board.complexity_actor(p_user_only boolean)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.current_app_actor();
    is_user boolean := false;
BEGIN
    IF ticket_board.current_actor_role() = 'ticket_board_service' AND (
        (ticket_board.declared_workflow() IS NULL AND actor = 'user')
        OR EXISTS (
            SELECT 1 FROM ticket_board.workflow_roles r
             WHERE ticket_board.declared_workflow() IS NOT NULL
               AND r.name = actor
               AND (r.definition->>'active')::boolean
               AND r.definition->>'kind' = 'user'
        )
    ) THEN
        is_user := true;
    END IF;
    IF is_user THEN
        RETURN actor;
    END IF;
    IF p_user_only THEN
        RAISE EXCEPTION 'only the User may enable Fable (caller % was refused)',
            coalesce(nullif(actor, ''), 'unknown')
            USING ERRCODE = '42501';
    END IF;
    BEGIN
        PERFORM ticket_board.require_actor(
            ARRAY['director'],
            CASE WHEN ticket_board.declared_workflow() IS NULL THEN 'set_complexity'
                 ELSE 'set_manually_controlled' END);
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE EXCEPTION 'only the Director or the User may set complexity (% was refused: %)', actor, SQLERRM
            USING ERRCODE = '42501';
    END;
    RETURN actor;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.complexity_actor(boolean) FROM PUBLIC;

-- Record audit kick-back transitions for first-pass rate tracking across rated and unrated tickets.
CREATE OR REPLACE FUNCTION ticket_board.track_complexity_rework()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    cfg jsonb := ticket_board.declared_workflow();
    was_review boolean;
    now_impl boolean;
BEGIN
    IF OLD.state IS NOT DISTINCT FROM NEW.state THEN
        RETURN NULL;
    END IF;
    IF cfg IS NOT NULL THEN
        was_review := ticket_board.declared_stage_kind(OLD.state) = 'review';
        now_impl := ticket_board.declared_stage_kind(NEW.state) = 'implementation';
    ELSE
        was_review := OLD.state = 'audit';
        now_impl := NEW.state = 'in_progress';
    END IF;
    IF was_review AND now_impl THEN
        INSERT INTO ticket_board.ticket_complexity_reworks (ticket_id, audit_kickbacks, last_kickback_at)
        VALUES (NEW.id, 1, clock_timestamp())
        ON CONFLICT (ticket_id) DO UPDATE
           SET audit_kickbacks = ticket_board.ticket_complexity_reworks.audit_kickbacks + 1,
               last_kickback_at = clock_timestamp();
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.track_complexity_rework() FROM PUBLIC;

DROP TRIGGER IF EXISTS trg_tickets_track_complexity_rework ON ticket_board.tickets;
CREATE TRIGGER trg_tickets_track_complexity_rework
AFTER UPDATE OF state ON ticket_board.tickets
FOR EACH ROW EXECUTE FUNCTION ticket_board.track_complexity_rework();

-- Unified review-independence check for both fallback-switched and complexity-selected models.
-- When p_source = 'complexity' and p_primary_family is supplied and equals v_family, complexity did not
-- change the implementer's model family from its configured primary, avoiding redundant per-ticket notices.
CREATE OR REPLACE FUNCTION ticket_board.check_ticket_review_independence(
    p_ticket text,
    p_role text,
    p_runtime text,
    p_model text,
    p_fallback_index integer DEFAULT NULL,
    p_source text DEFAULT 'complexity',
    p_primary_family text DEFAULT ''
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_source text := lower(btrim(coalesce(p_source, 'complexity')));
    v_family text := ticket_board.model_family(p_runtime, p_model);
    v_primary_family text := lower(btrim(coalesce(p_primary_family, '')));
    v_cfg jsonb;
    v_ticket ticket_board.tickets%ROWTYPE;
    v_ticket_doc jsonb;
    v_stage jsonb;
    v_owner text;
    v_rev_fb ticket_board.role_provider_fallbacks%ROWTYPE;
    v_rev_rt text;
    v_rev_model text;
    v_rev_family text;
    v_health jsonb;
    v_flag_id bigint;
    v_flagged jsonb := '[]'::jsonb;
    v_key text;
    v_msg text;
BEGIN
    IF v_source NOT IN ('fallback', 'complexity', 'primary') THEN
        v_source := 'complexity';
    END IF;
    IF v_family = '' THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    IF v_source = 'complexity' AND v_primary_family <> '' AND v_primary_family = v_family THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    IF v_source = 'fallback' AND (p_fallback_index IS NULL OR p_fallback_index < 1) THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    SELECT * INTO v_ticket FROM ticket_board.tickets t WHERE t.id = p_ticket;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    v_cfg := ticket_board.declared_workflow();
    IF v_cfg IS NULL THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    v_ticket_doc := to_jsonb(v_ticket);
    SELECT h.panes INTO v_health FROM ticket_board.listener_health h WHERE h.singleton;
    FOR v_stage IN SELECT value FROM jsonb_array_elements(coalesce(v_cfg->'stages', '[]'::jsonb)) LOOP
        IF v_stage->>'kind' <> 'review' THEN
            CONTINUE;
        END IF;
        IF v_stage->>'gate' IS NOT NULL
           AND NOT ticket_board.workflow_flag(v_ticket_doc, v_stage->>'gate', v_cfg) THEN
            CONTINUE;
        END IF;
        FOR v_owner IN SELECT value FROM jsonb_array_elements_text(coalesce(v_stage->'owners', '[]'::jsonb)) LOOP
            IF v_owner = p_role THEN
                CONTINUE;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM ticket_board.workflow_roles wr
                 WHERE wr.name = v_owner AND ticket_board.role_has_kind(wr.definition, 'reviewer')
            ) THEN
                CONTINUE;
            END IF;
            IF NOT ticket_board.review_role_accepts_ticket(v_cfg, v_stage->>'name', v_owner, v_ticket_doc) THEN
                CONTINUE;
            END IF;
            SELECT * INTO v_rev_fb FROM ticket_board.role_provider_fallbacks f
             WHERE f.role = v_owner AND f.ended_at IS NULL;
            IF FOUND THEN
                v_rev_rt := v_rev_fb.fallback_runtime;
                v_rev_model := v_rev_fb.fallback_model;
            ELSE
                SELECT coalesce(a.runtime, r.definition->>'runtime', '') INTO v_rev_rt
                  FROM ticket_board.workflow_roles r
                  LEFT JOIN ticket_board.role_runtime_assignments a ON a.role = r.name
                 WHERE r.name = v_owner;
                v_rev_model := coalesce(v_health -> v_owner ->> 'model', '');
            END IF;
            IF coalesce(v_rev_rt, '') = '' THEN
                CONTINUE;
            END IF;
            v_rev_family := ticket_board.model_family(v_rev_rt, v_rev_model);
            IF v_rev_family <> '' AND v_rev_family = v_family THEN
                v_flag_id := NULL;
                INSERT INTO ticket_board.ticket_cross_model_flags (
                    ticket_id, role, fallback_index, fallback_runtime, fallback_model, model_family,
                    review_stage, review_role, review_runtime, review_model, source
                ) VALUES (
                    p_ticket, p_role, p_fallback_index, p_runtime, coalesce(p_model, ''), v_family,
                    v_stage->>'name', v_owner, v_rev_rt, coalesce(v_rev_model, ''), v_source
                )
                ON CONFLICT DO NOTHING
                RETURNING id INTO v_flag_id;
                IF v_flag_id IS NOT NULL THEN
                    v_key := format('cross-model-%s:%s:%s:%s:%s', v_source, p_ticket, p_role, v_owner, v_family);
                    IF v_source = 'fallback' THEN
                        v_msg := format(
                            'Cross-model review flag on %s (%s): %s is running on fallback %s (%s / %s, family %s), '
                            'which matches review role %s (%s%s, stage %s). Reassign the review if cross-model '
                            'independence is needed.',
                            p_ticket, v_ticket.title, p_role, p_fallback_index, p_runtime, p_model,
                            v_family, v_owner, v_rev_rt,
                            CASE WHEN coalesce(v_rev_model, '') <> '' THEN ' / ' || v_rev_model ELSE '' END,
                            v_stage->>'name');
                    ELSE
                        v_msg := format(
                            'Cross-model review flag on %s (%s): %s is running on complexity-selected model (%s / %s, family %s), '
                            'which matches review role %s (%s%s, stage %s). Reassign the review if cross-model '
                            'independence is needed.',
                            p_ticket, v_ticket.title, p_role, p_runtime, p_model,
                            v_family, v_owner, v_rev_rt,
                            CASE WHEN coalesce(v_rev_model, '') <> '' THEN ' / ' || v_rev_model ELSE '' END,
                            v_stage->>'name');
                    END IF;
                    PERFORM ticket_board.enqueue_notification(
                        p_ticket, 'ticket_update', 'director', v_msg,
                        jsonb_build_object('kind', CASE WHEN v_source = 'fallback' THEN 'cross_model_fallback'
                                                        ELSE 'cross_model_complexity' END,
                                           'source', v_source, 'id', p_ticket, 'role', p_role,
                                           'fallback_index', p_fallback_index, 'fallback_runtime', p_runtime,
                                           'fallback_model', p_model, 'model_family', v_family,
                                           'review_stage', v_stage->>'name', 'review_role', v_owner,
                                           'review_runtime', v_rev_rt, 'review_model', coalesce(v_rev_model, ''),
                                           'target_role', 'director', 'message', v_msg),
                        v_key);
                    UPDATE ticket_board.ticket_cross_model_flags SET notified_director = true WHERE id = v_flag_id;
                    v_flagged := v_flagged || jsonb_build_array(jsonb_build_object(
                        'id', v_flag_id, 'source', v_source, 'review_stage', v_stage->>'name',
                        'review_role', v_owner, 'model_family', v_family));
                END IF;
            END IF;
        END LOOP;
    END LOOP;
    RETURN jsonb_build_object('flagged', jsonb_array_length(v_flagged) > 0, 'flags', v_flagged);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.check_ticket_review_independence(text, text, text, text, integer, text, text) FROM PUBLIC;

-- Keep SYRD-1025 signature intact, delegating to check_ticket_review_independence.
CREATE OR REPLACE FUNCTION ticket_board.check_ticket_cross_model_fallback(
    p_ticket text, p_role text, p_fallback_index integer, p_fallback_runtime text, p_fallback_model text)
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.check_ticket_review_independence(
        p_ticket, p_role, p_fallback_runtime, p_fallback_model, p_fallback_index, 'fallback', '');
$$;
REVOKE ALL ON FUNCTION ticket_board.check_ticket_cross_model_fallback(text, text, integer, text, text) FROM PUBLIC;

-- Include `source` on cross_model_flags in ticket_provider_record (backward-compatible extension).
CREATE OR REPLACE FUNCTION ticket_board.ticket_provider_record(p_ticket text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_sessions jsonb;
    v_flags jsonb;
    v_commit text;
    v_prov jsonb := NULL;
BEGIN
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'id', s.id, 'role', s.role, 'runtime', s.runtime, 'model', s.model,
        'effort', s.effort, 'complexity', s.complexity,
        'model_family', s.model_family, 'provider_mode', s.provider_mode,
        'fallback_index', s.fallback_index, 'fallback_reason', s.fallback_reason,
        'session_id', s.session_id, 'commit_hash', s.commit_hash,
        'recorded_at', s.recorded_at, 'updated_at', s.updated_at
    ) ORDER BY s.id), '[]'::jsonb) INTO v_sessions
      FROM ticket_board.ticket_role_sessions s
     WHERE s.ticket_id = p_ticket;

    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'id', f.id, 'role', f.role, 'source', f.source, 'fallback_index', f.fallback_index,
        'fallback_runtime', f.fallback_runtime, 'fallback_model', f.fallback_model,
        'model_family', f.model_family, 'review_stage', f.review_stage,
        'review_role', f.review_role, 'review_runtime', f.review_runtime,
        'review_model', f.review_model, 'flagged_at', f.flagged_at
    ) ORDER BY f.id), '[]'::jsonb) INTO v_flags
      FROM ticket_board.ticket_cross_model_flags f
     WHERE f.ticket_id = p_ticket AND f.resolved_at IS NULL;

    IF jsonb_array_length(v_sessions) = 0 AND jsonb_array_length(v_flags) = 0 THEN
        RETURN NULL;
    END IF;

    SELECT nullif(btrim(t.commit_hash), '') INTO v_commit FROM ticket_board.tickets t WHERE t.id = p_ticket;
    IF v_commit IS NOT NULL THEN
        SELECT jsonb_build_object(
            'commit_hash', s.commit_hash, 'role', s.role, 'runtime', s.runtime,
            'model', s.model, 'effort', s.effort, 'complexity', s.complexity,
            'model_family', s.model_family, 'provider_mode', s.provider_mode,
            'fallback_index', s.fallback_index, 'fallback_reason', s.fallback_reason,
            'recorded_at', s.updated_at
        ) INTO v_prov
          FROM ticket_board.ticket_role_sessions s
         WHERE s.ticket_id = p_ticket AND s.commit_hash = v_commit
         ORDER BY s.id DESC LIMIT 1;
    END IF;

    RETURN jsonb_build_object(
        'sessions', v_sessions,
        'commit_provenance', v_prov,
        'cross_model_flags', v_flags,
        'cross_model_fallback', jsonb_array_length(v_flags) > 0
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_provider_record(text) FROM PUBLIC;

-- Read one ticket's complete complexity record (rating, history, applied model/effort, Audit verdicts, token usage).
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
BEGIN
    SELECT * INTO v_cur FROM ticket_board.ticket_complexity c WHERE c.ticket_id = p_ticket;
    v_has_cur := FOUND;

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
        'allowance_bucket', nullif(u.allowance_bucket, ''), 'usage_source', u.usage_source,
        'updated_at', ticket_board.utc_text(u.updated_at)
    )) ORDER BY u.id), '[]'::jsonb) INTO v_usage
      FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = p_ticket;

    IF NOT v_has_cur AND jsonb_array_length(v_history) = 0 AND jsonb_array_length(v_apps) = 0
       AND jsonb_array_length(v_verdicts) = 0 AND jsonb_array_length(v_usage) = 0 THEN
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

-- Director or User sets/clears complexity (and User alone may enable Fable for a ticket).
CREATE OR REPLACE FUNCTION ticket_board.set_ticket_complexity(
    p_ticket text,
    p_complexity integer,
    p_reason text,
    p_allow_fable boolean DEFAULT NULL,
    p_clear boolean DEFAULT false
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text;
    v_is_user boolean;
    v_ticket ticket_board.tickets%ROWTYPE;
    v_prev ticket_board.ticket_complexity%ROWTYPE;
    v_has_prev boolean := false;
    v_reason text;
    v_new_level integer;
    v_new_reason text;
    v_new_unrated text;
    v_new_fable boolean;
    v_source text;
    v_is_correction boolean := false;
    v_comment text;
BEGIN
    SELECT * INTO STRICT v_ticket FROM ticket_board.tickets t WHERE t.id = p_ticket FOR UPDATE;
    SELECT * INTO v_prev FROM ticket_board.ticket_complexity c WHERE c.ticket_id = p_ticket FOR UPDATE;
    v_has_prev := FOUND;

    v_actor := ticket_board.complexity_actor(coalesce(p_allow_fable, false));
    v_is_user := (
        (ticket_board.declared_workflow() IS NULL AND v_actor = 'user')
        OR EXISTS (
            SELECT 1 FROM ticket_board.workflow_roles r
             WHERE ticket_board.declared_workflow() IS NOT NULL AND r.name = v_actor
               AND (r.definition->>'active')::boolean AND r.definition->>'kind' = 'user'
        )
    );
    v_source := CASE WHEN v_is_user THEN 'user' ELSE 'director' END;

    IF p_clear THEN
        v_reason := ticket_board.validate_complexity_input(NULL, p_reason);
        v_new_level := NULL;
        v_new_reason := '';
        v_new_unrated := v_reason;
        v_new_fable := coalesce(p_allow_fable, false);
    ELSIF p_complexity IS NOT NULL THEN
        v_reason := ticket_board.validate_complexity_input(p_complexity, p_reason);
        v_new_level := p_complexity;
        v_new_reason := v_reason;
        v_new_unrated := '';
        v_new_fable := coalesce(p_allow_fable, CASE WHEN v_has_prev THEN v_prev.allow_fable ELSE false END);
    ELSIF p_allow_fable IS NOT NULL THEN
        v_reason := ticket_board.validate_complexity_input(NULL, p_reason);
        IF v_reason = '' THEN
            RAISE EXCEPTION 'changing Fable permission requires a one-line reason';
        END IF;
        v_new_level := CASE WHEN v_has_prev THEN v_prev.complexity ELSE NULL END;
        v_new_reason := CASE WHEN v_has_prev THEN v_prev.reason ELSE '' END;
        v_new_unrated := CASE WHEN v_has_prev THEN v_prev.unrated_reason ELSE '' END;
        v_new_fable := p_allow_fable;
    ELSE
        RAISE EXCEPTION 'set_ticket_complexity requires complexity (1-3) with a reason, clear=true, or allow_fable';
    END IF;

    IF v_has_prev AND v_prev.complexity IS NOT NULL
       AND v_new_level IS DISTINCT FROM v_prev.complexity
       AND v_prev.set_by IN ('router', 'audit') THEN
        v_is_correction := true;
    END IF;

    INSERT INTO ticket_board.ticket_complexity (
        ticket_id, complexity, reason, unrated_reason, set_by, allow_fable, updated_at
    ) VALUES (
        p_ticket, v_new_level, v_new_reason, v_new_unrated, v_actor, v_new_fable, clock_timestamp()
    )
    ON CONFLICT (ticket_id) DO UPDATE
       SET complexity = EXCLUDED.complexity,
           reason = EXCLUDED.reason,
           unrated_reason = EXCLUDED.unrated_reason,
           set_by = EXCLUDED.set_by,
           allow_fable = EXCLUDED.allow_fable,
           updated_at = EXCLUDED.updated_at;

    INSERT INTO ticket_board.ticket_complexity_history (
        ticket_id, complexity, previous_complexity, reason, actor, source, allow_fable, is_correction
    ) VALUES (
        p_ticket, v_new_level,
        CASE WHEN v_has_prev THEN v_prev.complexity ELSE NULL END,
        v_reason, v_actor, v_source, v_new_fable, v_is_correction
    );

    INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value)
    VALUES (
        p_ticket, v_actor, coalesce(nullif(v_reason, ''), 'complexity updated'), 'complexity',
        CASE WHEN v_has_prev THEN jsonb_build_object(
            'level', v_prev.complexity, 'reason', v_prev.reason, 'allow_fable', v_prev.allow_fable) END,
        jsonb_build_object('level', v_new_level, 'reason', v_new_reason, 'allow_fable', v_new_fable)
    );

    IF p_clear THEN
        v_comment := 'Cleared complexity'
            || coalesce(' (was ' || v_prev.complexity::text || ')', '')
            || CASE WHEN v_reason <> '' THEN ': ' || v_reason ELSE '' END;
    ELSIF p_complexity IS NOT NULL THEN
        v_comment := 'Set complexity to ' || v_new_level::text
            || CASE WHEN v_has_prev AND v_prev.complexity IS NOT NULL
                    THEN ' (was ' || v_prev.complexity::text || ')' ELSE '' END
            || CASE WHEN v_new_fable THEN ' [Fable enabled by User]' ELSE '' END
            || ': ' || v_reason;
    ELSE
        v_comment := CASE WHEN v_new_fable THEN 'Enabled Fable for this ticket: '
                          ELSE 'Disabled Fable for this ticket: ' END || v_reason;
    END IF;
    PERFORM ticket_board.append_ticket_comment(p_ticket, v_actor, v_comment);
    RETURN ticket_board.ticket_complexity_status(p_ticket);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.set_ticket_complexity(text, integer, text, boolean, boolean) FROM PUBLIC;

COMMIT;
