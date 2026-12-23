-- SYRD-1039 (pgu1093): Ranked provider fallbacks from SYRD-1036 levels, provider_ranking,
-- fallback_level validation parity, bidirectional review-independence flagging, and
-- level/source visibility in provider_fallback_status.
BEGIN;

ALTER TABLE ticket_board.role_provider_fallbacks
    ADD COLUMN IF NOT EXISTS fallback_level integer
        CHECK (fallback_level IS NULL OR fallback_level IN (1, 2, 3)),
    ADD COLUMN IF NOT EXISTS fallback_level_source text NOT NULL DEFAULT ''
        CHECK (fallback_level_source IN ('', 'ticket_complexity', 'role_level'));

-- Allow runtimes reachable by ranked fallbacks (minus role exclusions) and explicit entries.
CREATE OR REPLACE FUNCTION ticket_board.role_allows_runtime(p_definition jsonb, p_runtime text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT p_definition IS NOT NULL
       AND p_runtime IS NOT NULL
       AND (
           p_definition->>'runtime' = p_runtime
           OR (
               coalesce((p_definition->>'ephemeral')::boolean, false)
               AND (
                   (
                       jsonb_typeof(p_definition->'fallbacks') = 'array'
                       AND EXISTS (
                           SELECT 1 FROM jsonb_array_elements(p_definition->'fallbacks') fb
                            WHERE fb->>'runtime' = p_runtime
                       )
                   )
                   OR (
                       p_definition->'fallbacks' = '"ranked"'::jsonb
                       AND p_runtime IN ('claude', 'agy', 'codex')
                   )
                   OR (
                       jsonb_typeof(p_definition->'fallbacks') = 'object'
                       AND p_definition->'fallbacks'->>'mode' = 'ranked'
                       AND (
                           (
                               (p_runtime = 'claude'
                                AND NOT (coalesce(p_definition->'fallbacks'->'exclude', '[]'::jsonb) ? 'claude'))
                               OR (p_runtime = 'codex'
                                   AND NOT (coalesce(p_definition->'fallbacks'->'exclude', '[]'::jsonb) ? 'codex'))
                               OR (p_runtime = 'agy'
                                   AND (
                                       NOT (coalesce(p_definition->'fallbacks'->'exclude', '[]'::jsonb) ? 'agy-gemini')
                                       OR NOT (coalesce(p_definition->'fallbacks'->'exclude', '[]'::jsonb) ? 'agy-claude')
                                   ))
                           )
                           OR (
                               jsonb_typeof(p_definition->'fallbacks'->'entries') = 'array'
                               AND EXISTS (
                                   SELECT 1 FROM jsonb_array_elements(p_definition->'fallbacks'->'entries') fb
                                    WHERE fb->>'runtime' = p_runtime
                               )
                           )
                       )
                   )
               )
           )
       );
$$;
REVOKE ALL ON FUNCTION ticket_board.role_allows_runtime(jsonb, text) FROM PUBLIC;

-- Validate project `provider_ranking`, role `fallbacks` (array, "ranked", or {mode: "ranked", exclude?, entries?}),
-- role `fallback_level` (1-3 on ranked ephemeral roles), and `billing` identically to Python `validate_role_fallbacks`.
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
                 WHERE k NOT IN ('mode', 'exclude', 'entries');
                IF coalesce(cardinality(bad_keys), 0) > 0
                   OR jsonb_typeof(r->'fallbacks'->'mode') <> 'string'
                   OR r->'fallbacks'->>'mode' <> 'ranked' THEN
                    RAISE EXCEPTION 'invalid fallbacks: ranked object must have mode="ranked" and optional exclude/entries: %', r->>'name';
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
                     WHERE k NOT IN ('runtime', 'model', 'effort', 'billing');
                    IF NOT (fb ? 'runtime') OR NOT (fb ? 'model')
                       OR coalesce(cardinality(bad_keys), 0) > 0
                       OR jsonb_typeof(fb->'runtime') <> 'string'
                       OR fb->>'runtime' NOT IN ('claude', 'codex', 'agy', 'hermes', 'copilot')
                       OR jsonb_typeof(fb->'model') <> 'string'
                       OR fb->>'model' !~ '^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,79}$' THEN
                        RAISE EXCEPTION 'invalid fallbacks: each entry must name a valid runtime and model: %', r->>'name';
                    END IF;
                    IF fb ? 'effort' AND (jsonb_typeof(fb->'effort') <> 'string'
                                          OR fb->>'effort' !~ '^[A-Za-z0-9._-]{1,32}$') THEN
                        RAISE EXCEPTION 'invalid fallbacks: effort must be a non-empty identifier: %', r->>'name';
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
REVOKE ALL ON FUNCTION ticket_board.validate_role_fallbacks(jsonb) FROM PUBLIC;

-- Bidirectional review-independence check:
-- - Implementer -> checks applicable review roles (existing behavior).
-- - Reviewer (e.g. Audit) -> checks the ticket's implementer session family (SYRD-1039).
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
    v_is_reviewer boolean := false;
    v_stage jsonb;
    v_owner text;
    v_rev_fb ticket_board.role_provider_fallbacks%ROWTYPE;
    v_rev_rt text;
    v_rev_model text;
    v_rev_family text;
    v_impl record;
    v_impl_family text;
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

    SELECT EXISTS (
        SELECT 1 FROM ticket_board.workflow_roles wr
         WHERE wr.name = p_role AND ticket_board.role_has_kind(wr.definition, 'reviewer')
    ) INTO v_is_reviewer;

    IF v_is_reviewer THEN
        -- Reviewer fell back: check against the ticket's implementer session family.
        SELECT s.role, s.runtime, s.model, s.model_family INTO v_impl
          FROM ticket_board.ticket_role_sessions s
          JOIN ticket_board.workflow_roles wr ON wr.name = s.role
         WHERE s.ticket_id = p_ticket
           AND s.role <> p_role
           AND ticket_board.role_has_kind(wr.definition, 'implementer')
         ORDER BY (CASE WHEN nullif(btrim(coalesce(v_ticket.commit_hash, '')), '') IS NOT NULL
                             AND s.commit_hash = v_ticket.commit_hash THEN 0 ELSE 1 END),
                  s.id DESC
         LIMIT 1;
        IF FOUND THEN
            v_impl_family := coalesce(nullif(v_impl.model_family, ''),
                                      ticket_board.model_family(v_impl.runtime, v_impl.model));
            IF v_impl_family <> '' AND v_impl_family = v_family THEN
                v_flag_id := NULL;
                INSERT INTO ticket_board.ticket_cross_model_flags (
                    ticket_id, role, fallback_index, fallback_runtime, fallback_model, model_family,
                    review_stage, review_role, review_runtime, review_model, source
                ) VALUES (
                    p_ticket, p_role, p_fallback_index, p_runtime, coalesce(p_model, ''), v_family,
                    v_ticket.state, v_impl.role, v_impl.runtime, coalesce(v_impl.model, ''), v_source
                )
                ON CONFLICT DO NOTHING
                RETURNING id INTO v_flag_id;
                IF v_flag_id IS NOT NULL THEN
                    v_key := format('cross-model-%s:%s:%s:%s:%s', v_source, p_ticket, p_role, v_impl.role, v_family);
                    v_msg := format(
                        'Cross-model review flag on %s (%s): reviewer %s is running on fallback %s (%s / %s, family %s), '
                        'which matches implementer %s (%s%s, stage %s). Reassign the review if cross-model '
                        'independence is needed.',
                        p_ticket, v_ticket.title, p_role, p_fallback_index, p_runtime, p_model,
                        v_family, v_impl.role, v_impl.runtime,
                        CASE WHEN coalesce(v_impl.model, '') <> '' THEN ' / ' || v_impl.model ELSE '' END,
                        v_ticket.state);
                    PERFORM ticket_board.enqueue_notification(
                        p_ticket, 'ticket_update', 'director', v_msg,
                        jsonb_build_object('kind', CASE WHEN v_source = 'fallback' THEN 'cross_model_fallback'
                                                        ELSE 'cross_model_complexity' END,
                                           'source', v_source, 'id', p_ticket, 'role', p_role,
                                           'fallback_index', p_fallback_index, 'fallback_runtime', p_runtime,
                                           'fallback_model', p_model, 'model_family', v_family,
                                           'review_stage', v_ticket.state, 'review_role', v_impl.role,
                                           'review_runtime', v_impl.runtime, 'review_model', coalesce(v_impl.model, ''),
                                           'target_role', 'director', 'message', v_msg),
                        v_key);
                    UPDATE ticket_board.ticket_cross_model_flags SET notified_director = true WHERE id = v_flag_id;
                    v_flagged := v_flagged || jsonb_build_array(jsonb_build_object(
                        'id', v_flag_id, 'source', v_source, 'review_stage', v_ticket.state,
                        'review_role', v_impl.role, 'model_family', v_family));
                END IF;
            END IF;
        END IF;
        RETURN jsonb_build_object('flagged', jsonb_array_length(v_flagged) > 0, 'flags', v_flagged);
    END IF;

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

-- 14-arg record_role_fallback_switch recording optional fallback_level and fallback_level_source (SYRD-1039).
CREATE OR REPLACE FUNCTION ticket_board.record_role_fallback_switch(
    p_role text,
    p_fallback_index integer,
    p_primary_runtime text,
    p_primary_model text,
    p_from_runtime text,
    p_from_model text,
    p_fallback_runtime text,
    p_fallback_model text,
    p_fallback_effort text,
    p_hold_id bigint,
    p_until timestamptz,
    p_reason text,
    p_fallback_level integer,
    p_fallback_level_source text
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_role_def jsonb;
    v_fb_def jsonb;
    v_prev ticket_board.role_provider_fallbacks%ROWTYPE;
    v_id bigint;
    v_until timestamptz := p_until;
    v_hold ticket_board.provider_quota_holds%ROWTYPE;
    v_anchor text;
    v_msg text;
    v_in_flight record;
    v_handoff_tickets text[] := ARRAY[]::text[];
    v_reg ticket_board.role_runtime_assignments%ROWTYPE;
    v_primary_al text;
    v_fallback_al text;
    v_level integer := p_fallback_level;
    v_level_src text := btrim(coalesce(p_fallback_level_source, ''));
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_role_fallback_switch');
    SELECT definition INTO v_role_def FROM ticket_board.workflow_roles WHERE name = p_role;
    IF v_role_def IS NULL OR NOT coalesce((v_role_def->>'ephemeral')::boolean, false) THEN
        RAISE EXCEPTION 'role % is not an ephemeral role', p_role;
    END IF;
    IF v_level IS NOT NULL AND v_level NOT IN (1, 2, 3) THEN
        RAISE EXCEPTION 'invalid fallback_level: must be 1, 2, or 3, not %', v_level;
    END IF;
    IF v_level_src NOT IN ('', 'ticket_complexity', 'role_level') THEN
        RAISE EXCEPTION 'invalid fallback_level_source: %', v_level_src;
    END IF;
    v_fb_def := CASE
                    WHEN v_level IS NULL AND p_fallback_index >= 1 THEN
                        CASE
                            WHEN jsonb_typeof(v_role_def->'fallbacks') = 'array'
                                THEN (v_role_def->'fallbacks')->(p_fallback_index - 1)
                            WHEN jsonb_typeof(v_role_def->'fallbacks') = 'object'
                                 AND jsonb_typeof(v_role_def->'fallbacks'->'entries') = 'array'
                                THEN (v_role_def->'fallbacks'->'entries')->(p_fallback_index - 1)
                            ELSE NULL
                        END
                    ELSE NULL
                END;
    v_primary_al := ticket_board.provider_allowance(p_primary_runtime, p_primary_model, coalesce(v_role_def->>'billing', ''));
    v_fallback_al := ticket_board.provider_allowance(p_fallback_runtime, p_fallback_model, coalesce(v_fb_def->>'billing', ''));

    IF p_hold_id IS NOT NULL THEN
        SELECT * INTO v_hold FROM ticket_board.provider_quota_holds h WHERE h.id = p_hold_id FOR UPDATE;
        IF FOUND THEN
            IF v_until IS NULL THEN v_until := v_hold.deadline; END IF;
            IF v_hold.state IN ('held', 'released') THEN
                PERFORM ticket_board.end_provider_hold(v_hold.id, 'fallback_switched');
            END IF;
        END IF;
    END IF;
    FOR v_hold IN SELECT * FROM ticket_board.provider_quota_holds h
                   WHERE h.role = p_role AND h.state IN ('held', 'released') FOR UPDATE LOOP
        IF v_until IS NULL THEN v_until := v_hold.deadline; END IF;
        PERFORM ticket_board.end_provider_hold(v_hold.id, 'fallback_switched');
    END LOOP;
    SELECT * INTO v_prev FROM ticket_board.role_provider_fallbacks f
     WHERE f.role = p_role AND f.ended_at IS NULL FOR UPDATE;
    IF FOUND THEN
        IF v_until IS NULL THEN v_until := v_prev.primary_hold_until; END IF;
        UPDATE ticket_board.role_provider_fallbacks
           SET ended_at = clock_timestamp(), end_reason = 'switched_to_next_fallback'
         WHERE id = v_prev.id;
    END IF;
    INSERT INTO ticket_board.role_provider_fallbacks (
        role, fallback_index, primary_runtime, primary_model, primary_allowance,
        from_runtime, from_model, fallback_runtime, fallback_model, fallback_effort,
        fallback_allowance, reason, hold_id, primary_hold_until,
        fallback_level, fallback_level_source
    ) VALUES (
        p_role, p_fallback_index, p_primary_runtime, coalesce(p_primary_model, ''), v_primary_al,
        p_from_runtime, coalesce(p_from_model, ''), p_fallback_runtime, p_fallback_model,
        coalesce(p_fallback_effort, ''), v_fallback_al, coalesce(nullif(btrim(p_reason), ''), 'provider_quota_hold'),
        p_hold_id, v_until, v_level, v_level_src
    ) RETURNING id INTO v_id;

    UPDATE ticket_board.ticket_notification_queue q
       SET next_attempt_at = clock_timestamp()
     WHERE q.target_role = p_role
       AND q.dead_lettered_at IS NULL
       AND q.last_error LIKE 'provider_quota_hold%';

    v_anchor := coalesce(ticket_board.provider_hold_anchor(p_role), ticket_board.director_notice_anchor());
    IF v_anchor IS NOT NULL THEN
        v_msg := format(
            '%s switched from %s%s to fallback %s (%s / %s%s) on %s%s. Active work continues on the fallback; '
            'the next fresh session returns to primary once its hold clears.',
            p_role,
            p_from_runtime,
            CASE WHEN coalesce(p_from_model, '') <> '' THEN ' (' || p_from_model || ')' ELSE '' END,
            p_fallback_index,
            p_fallback_runtime,
            p_fallback_model,
            CASE WHEN v_level IS NOT NULL
                 THEN format(', level %s from %s', v_level,
                             CASE v_level_src WHEN 'ticket_complexity' THEN 'ticket complexity'
                                              WHEN 'role_level' THEN 'role level'
                                              ELSE 'level' END)
                 ELSE '' END,
            coalesce(nullif(btrim(p_reason), ''), 'provider_quota_hold'),
            CASE WHEN v_until IS NOT NULL
                 THEN ' until ' || to_char(v_until AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI "UTC"')
                 ELSE '' END);
        PERFORM ticket_board.enqueue_notification(
            v_anchor, 'ticket_update', 'director', v_msg,
            jsonb_build_object('kind', 'provider_fallback_switch', 'id', v_anchor, 'role', p_role,
                               'fallback_id', v_id, 'fallback_index', p_fallback_index,
                               'from_runtime', p_from_runtime, 'from_model', coalesce(p_from_model, ''),
                               'fallback_runtime', p_fallback_runtime, 'fallback_model', p_fallback_model,
                               'fallback_level', v_level, 'fallback_level_source', nullif(v_level_src, ''),
                               'until', v_until, 'target_role', 'director', 'message', v_msg),
            format('provider-fallback:%s', v_id));
        UPDATE ticket_board.role_provider_fallbacks SET notified_director = true WHERE id = v_id;
    END IF;

    SELECT * INTO v_reg FROM ticket_board.role_runtime_assignments a WHERE a.role = p_role;
    FOR v_in_flight IN
        SELECT t.id, t.title, t.state
          FROM ticket_board.tickets t
          JOIN ticket_board.workflow_stages s ON s.name = t.state
         WHERE NOT s.is_terminal
           AND t.assignee = p_role
           AND NOT t.manually_controlled
           AND coalesce(t.queued_for_assignee, '') = ''
           AND coalesce(t.queued_behind_ticket, '') = ''
           AND NOT EXISTS (SELECT 1 FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved)
         ORDER BY t.ticket_number
    LOOP
        DELETE FROM ticket_board.ticket_context_restores WHERE ticket_id = v_in_flight.id AND role = p_role;
        DELETE FROM ticket_board.ticket_role_contexts WHERE ticket_id = v_in_flight.id AND role = p_role;
        INSERT INTO ticket_board.ticket_role_session_clears (ticket_id, role)
        VALUES (v_in_flight.id, p_role)
        ON CONFLICT (ticket_id, role) DO UPDATE SET cleared_at = clock_timestamp();
        PERFORM ticket_board.note_ticket_role_session(
            v_in_flight.id, p_role, p_fallback_runtime, p_fallback_model, '', v_reg.generation, NULL,
            coalesce(p_fallback_effort, ''), v_level, false);
        IF NOT EXISTS (
            SELECT 1 FROM ticket_board.ticket_notification_queue q
             WHERE q.ticket_id = v_in_flight.id AND q.target_role = p_role AND q.dead_lettered_at IS NULL
        ) THEN
            PERFORM ticket_board.enqueue_notification(
                v_in_flight.id, 'transition', p_role,
                format('%s -- %s continues here on fallback %s (%s / %s) after %s%s hit a quota hold%s. '
                       'Check the current branch/worktree state and continue %s.',
                       v_in_flight.id, v_in_flight.title, p_fallback_index, p_fallback_runtime, p_fallback_model,
                       p_from_runtime,
                       CASE WHEN coalesce(p_from_model, '') <> '' THEN ' (' || p_from_model || ')' ELSE '' END,
                       CASE WHEN v_until IS NOT NULL
                            THEN ' until ' || to_char(v_until AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI "UTC"')
                            ELSE '' END,
                       v_in_flight.id),
                jsonb_build_object('kind', 'provider_fallback_handoff', 'id', v_in_flight.id,
                                   'new_state', v_in_flight.state, 'state', v_in_flight.state,
                                   'assignee', p_role, 'target_role', p_role, 'fallback_id', v_id,
                                   'fallback_index', p_fallback_index, 'fallback_runtime', p_fallback_runtime,
                                   'fallback_model', p_fallback_model,
                                   'fallback_level', v_level, 'fallback_level_source', nullif(v_level_src, '')),
                format('provider-fallback-handoff:%s:%s', v_id, v_in_flight.id));
        END IF;
        v_handoff_tickets := v_handoff_tickets || v_in_flight.id;
    END LOOP;

    PERFORM pg_notify('ticket_board_events', jsonb_build_object('kind', 'provider_fallback', 'role', p_role)::text);
    RETURN jsonb_build_object('id', v_id, 'role', p_role, 'fallback_index', p_fallback_index,
                              'fallback_runtime', p_fallback_runtime, 'fallback_model', p_fallback_model,
                              'fallback_level', v_level, 'fallback_level_source', nullif(v_level_src, ''),
                              'until', v_until, 'handoff_tickets', to_jsonb(v_handoff_tickets));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_role_fallback_switch(
    text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text, integer, text) FROM PUBLIC;

-- Keep 12-arg overload for backward compatibility with older listeners.
CREATE OR REPLACE FUNCTION ticket_board.record_role_fallback_switch(
    p_role text,
    p_fallback_index integer,
    p_primary_runtime text,
    p_primary_model text,
    p_from_runtime text,
    p_from_model text,
    p_fallback_runtime text,
    p_fallback_model text,
    p_fallback_effort text,
    p_hold_id bigint,
    p_until timestamptz,
    p_reason text DEFAULT 'provider_quota_hold'
)
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.record_role_fallback_switch(
        p_role, p_fallback_index, p_primary_runtime, p_primary_model,
        p_from_runtime, p_from_model, p_fallback_runtime, p_fallback_model,
        p_fallback_effort, p_hold_id, p_until, p_reason, NULL, '');
$$;
REVOKE ALL ON FUNCTION ticket_board.record_role_fallback_switch(
    text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text) FROM PUBLIC;

-- Read-only status with provider_ranking, fallback_level, and fallback_level_source (SYRD-1039).
CREATE OR REPLACE FUNCTION ticket_board.provider_fallback_status(p_now timestamptz)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_health jsonb;
    v_credits_hold jsonb;
    v_cfg jsonb;
    v_ranking jsonb;
BEGIN
    SELECT h.panes INTO v_health FROM ticket_board.listener_health h WHERE h.singleton;
    v_credits_hold := ticket_board.provider_target_hold_until('', 'anthropic_api_credits', p_now);
    v_cfg := ticket_board.declared_workflow();
    v_ranking := coalesce(v_cfg->'provider_ranking', '["claude","agy-gemini","codex","agy-claude"]'::jsonb);
    RETURN jsonb_build_object(
        'provider_ranking', v_ranking,
        'roles', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'role', r.name,
                'ephemeral', coalesce((r.definition->>'ephemeral')::boolean, false),
                'primary_runtime', coalesce(fb.primary_runtime, r.definition->>'runtime'),
                'primary_model', coalesce(nullif(fb.primary_model, ''), CASE WHEN fb.id IS NULL THEN coalesce(v_health -> r.name ->> 'model', '') ELSE '' END),
                'primary_billing', coalesce(nullif(r.definition->>'billing', ''),
                    CASE WHEN lower(coalesce(r.definition->>'runtime', '')) = 'claude-sdk' THEN 'api_credits' ELSE 'plan' END),
                'primary_allowance', coalesce(
                    nullif(fb.primary_allowance, ''),
                    ticket_board.provider_allowance(
                        coalesce(fb.primary_runtime, r.definition->>'runtime'),
                        coalesce(nullif(fb.primary_model, ''), CASE WHEN fb.id IS NULL THEN coalesce(v_health -> r.name ->> 'model', '') ELSE '' END),
                        coalesce(r.definition->>'billing', ''))),
                'active_runtime', coalesce(fb.fallback_runtime, a.runtime, r.definition->>'runtime'),
                'active_model', coalesce(fb.fallback_model, nullif(v_health -> r.name ->> 'model', ''), ''),
                'active_billing', CASE
                    WHEN fb.id IS NOT NULL THEN coalesce(
                        CASE
                            WHEN fb.fallback_level IS NULL AND jsonb_typeof(r.definition->'fallbacks') = 'array'
                                THEN nullif((r.definition->'fallbacks'->(fb.fallback_index - 1))->>'billing', '')
                            WHEN fb.fallback_level IS NULL AND jsonb_typeof(r.definition->'fallbacks') = 'object'
                                 AND jsonb_typeof(r.definition->'fallbacks'->'entries') = 'array'
                                THEN nullif((r.definition->'fallbacks'->'entries'->(fb.fallback_index - 1))->>'billing', '')
                            ELSE NULL
                        END,
                        CASE WHEN lower(coalesce(fb.fallback_runtime, '')) = 'claude-sdk' THEN 'api_credits' ELSE 'plan' END)
                    ELSE coalesce(nullif(r.definition->>'billing', ''),
                        CASE WHEN lower(coalesce(r.definition->>'runtime', '')) = 'claude-sdk' THEN 'api_credits' ELSE 'plan' END)
                END,
                'active_allowance', CASE
                    WHEN fb.id IS NOT NULL THEN coalesce(
                        nullif(fb.fallback_allowance, ''),
                        ticket_board.provider_allowance(
                            fb.fallback_runtime, fb.fallback_model,
                            CASE
                                WHEN fb.fallback_level IS NULL AND jsonb_typeof(r.definition->'fallbacks') = 'array'
                                    THEN coalesce((r.definition->'fallbacks'->(fb.fallback_index - 1))->>'billing', '')
                                WHEN fb.fallback_level IS NULL AND jsonb_typeof(r.definition->'fallbacks') = 'object'
                                     AND jsonb_typeof(r.definition->'fallbacks'->'entries') = 'array'
                                    THEN coalesce((r.definition->'fallbacks'->'entries'->(fb.fallback_index - 1))->>'billing', '')
                                ELSE ''
                            END))
                    ELSE ticket_board.provider_allowance(
                        coalesce(a.runtime, r.definition->>'runtime'),
                        coalesce(nullif(v_health -> r.name ->> 'model', ''), ''),
                        coalesce(r.definition->>'billing', ''))
                END,
                'credits_allowance', CASE
                    WHEN ticket_board.provider_allowance(
                             coalesce(fb.primary_runtime, r.definition->>'runtime'),
                             coalesce(nullif(fb.primary_model, ''), ''),
                             coalesce(r.definition->>'billing', '')) = 'anthropic_api_credits'
                         OR coalesce(fb.primary_allowance, '') = 'anthropic_api_credits' THEN
                        jsonb_build_object(
                            'allowance', 'anthropic_api_credits',
                            'position', 'primary',
                            'held', coalesce((v_credits_hold->>'held')::boolean, false),
                            'reason', CASE WHEN coalesce((v_credits_hold->>'held')::boolean, false)
                                           THEN coalesce(v_credits_hold->>'reason', 'api_credits_exhausted')
                                           ELSE NULL END,
                            'until', CASE WHEN coalesce((v_credits_hold->>'held')::boolean, false)
                                          THEN v_credits_hold->'until'
                                          ELSE 'null'::jsonb END
                        )
                    WHEN (
                             jsonb_typeof(r.definition->'fallbacks') = 'array' AND EXISTS (
                                 SELECT 1 FROM jsonb_array_elements(r.definition->'fallbacks') fbe
                                  WHERE ticket_board.provider_allowance(
                                            fbe->>'runtime', fbe->>'model', coalesce(fbe->>'billing', '')) = 'anthropic_api_credits'
                             )
                         ) OR (
                             jsonb_typeof(r.definition->'fallbacks') = 'object'
                             AND jsonb_typeof(r.definition->'fallbacks'->'entries') = 'array'
                             AND EXISTS (
                                 SELECT 1 FROM jsonb_array_elements(r.definition->'fallbacks'->'entries') fbe
                                  WHERE ticket_board.provider_allowance(
                                            fbe->>'runtime', fbe->>'model', coalesce(fbe->>'billing', '')) = 'anthropic_api_credits'
                             )
                         ) THEN
                        jsonb_build_object(
                            'allowance', 'anthropic_api_credits',
                            'position', 'fallback',
                            'held', coalesce((v_credits_hold->>'held')::boolean, false),
                            'reason', CASE WHEN coalesce((v_credits_hold->>'held')::boolean, false)
                                           THEN coalesce(v_credits_hold->>'reason', 'api_credits_exhausted')
                                           ELSE NULL END,
                            'until', CASE WHEN coalesce((v_credits_hold->>'held')::boolean, false)
                                          THEN v_credits_hold->'until'
                                          ELSE 'null'::jsonb END
                        )
                    ELSE NULL
                END,
                'mode', CASE WHEN fb.id IS NOT NULL THEN 'fallback' ELSE 'primary' END,
                'fallback_index', fb.fallback_index,
                'fallback_level', fb.fallback_level,
                'fallback_level_source', nullif(fb.fallback_level_source, ''),
                'configured_fallback_level', CASE WHEN r.definition ? 'fallback_level'
                                                  THEN (r.definition->>'fallback_level')::integer ELSE NULL END,
                'reason', fb.reason,
                'from_runtime', fb.from_runtime,
                'from_model', fb.from_model,
                'switched_at', fb.switched_at,
                'until', fb.primary_hold_until,
                'primary_hold_cleared', CASE WHEN fb.id IS NOT NULL THEN NOT coalesce(
                    (ticket_board.provider_target_hold_until(fb.primary_runtime, fb.primary_allowance, p_now)->>'held')::boolean, false)
                    ELSE NULL END,
                'declared_fallbacks', coalesce(r.definition->'fallbacks', '[]'::jsonb)
            ) ORDER BY r.name)
            FROM ticket_board.workflow_roles r
            LEFT JOIN ticket_board.role_runtime_assignments a ON a.role = r.name
            LEFT JOIN ticket_board.role_provider_fallbacks fb ON fb.role = r.name AND fb.ended_at IS NULL
            WHERE coalesce((r.definition->>'active')::boolean, false)
              AND coalesce(r.definition->>'runtime', '') <> ''
        ), '[]'::jsonb),
        'active', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'id', fb.id, 'role', fb.role, 'fallback_index', fb.fallback_index,
                'fallback_level', fb.fallback_level,
                'fallback_level_source', nullif(fb.fallback_level_source, ''),
                'primary_runtime', fb.primary_runtime, 'primary_model', fb.primary_model,
                'primary_allowance', fb.primary_allowance,
                'from_runtime', fb.from_runtime, 'from_model', fb.from_model,
                'fallback_runtime', fb.fallback_runtime, 'fallback_model', fb.fallback_model,
                'fallback_allowance', fb.fallback_allowance,
                'reason', fb.reason, 'switched_at', fb.switched_at, 'until', fb.primary_hold_until,
                'primary_hold_cleared', NOT coalesce(
                    (ticket_board.provider_target_hold_until(fb.primary_runtime, fb.primary_allowance, p_now)->>'held')::boolean, false)
            ) ORDER BY fb.switched_at DESC, fb.id DESC)
            FROM ticket_board.role_provider_fallbacks fb
            WHERE fb.ended_at IS NULL
        ), '[]'::jsonb),
        'history', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'id', fb.id, 'role', fb.role, 'fallback_index', fb.fallback_index,
                'fallback_level', fb.fallback_level,
                'fallback_level_source', nullif(fb.fallback_level_source, ''),
                'primary_runtime', fb.primary_runtime, 'primary_model', fb.primary_model,
                'fallback_runtime', fb.fallback_runtime, 'fallback_model', fb.fallback_model,
                'reason', fb.reason, 'switched_at', fb.switched_at, 'ended_at', fb.ended_at,
                'end_reason', fb.end_reason
            ) ORDER BY fb.id DESC)
            FROM (SELECT * FROM ticket_board.role_provider_fallbacks
                   WHERE ended_at IS NOT NULL AND ended_at > p_now - interval '1 day'
                   ORDER BY id DESC LIMIT 20) fb
        ), '[]'::jsonb)
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.provider_fallback_status(timestamptz) FROM PUBLIC;

-- Single SECURITY DEFINER helper for listener review-independence demotion lookups (SYRD-1039).
-- Avoids widening grants on workflow_flag, review_role_accepts_ticket, or role_has_kind.
CREATE OR REPLACE FUNCTION ticket_board.review_independence_context(p_role text, p_tickets text[])
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_cfg jsonb;
    v_role_def jsonb;
    v_tickets text[] := coalesce(p_tickets, ARRAY[]::text[]);
    v_target_tickets text[];
    v_active_tid text;
    v_tid text;
    v_ticket_doc jsonb := NULL;
    v_stage jsonb;
    v_owner text;
    v_owner_def jsonb;
    v_reviewers text[] := ARRAY[]::text[];
    v_families text[] := ARRAY[]::text[];
    v_impl record;
    v_fam text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('review_independence_context');
    v_cfg := ticket_board.declared_workflow();
    IF v_cfg IS NULL THEN
        RETURN jsonb_build_object('kind', 'other');
    END IF;
    SELECT definition INTO v_role_def FROM ticket_board.workflow_roles WHERE name = p_role;
    IF v_role_def IS NULL THEN
        RETURN jsonb_build_object('kind', 'other');
    END IF;

    IF ticket_board.role_has_kind(v_role_def, 'reviewer') THEN
        IF cardinality(v_tickets) = 1 THEN
            v_target_tickets := v_tickets;
        ELSIF cardinality(v_tickets) > 1 THEN
            SELECT s.ticket_id INTO v_active_tid
              FROM ticket_board.ticket_role_sessions s
             WHERE s.role = p_role AND s.ticket_id = ANY(v_tickets)
             ORDER BY s.updated_at DESC, s.id DESC
             LIMIT 1;
            IF v_active_tid IS NOT NULL THEN
                v_target_tickets := ARRAY[v_active_tid];
            ELSE
                v_target_tickets := v_tickets;
            END IF;
        ELSE
            v_target_tickets := ARRAY[]::text[];
        END IF;
        FOREACH v_tid IN ARRAY v_target_tickets LOOP
            SELECT s.runtime, s.model, s.model_family INTO v_impl
              FROM ticket_board.ticket_role_sessions s
              JOIN ticket_board.workflow_roles wr ON wr.name = s.role
              JOIN ticket_board.tickets t ON t.id = s.ticket_id
             WHERE s.ticket_id = v_tid
               AND s.role <> p_role
               AND ticket_board.role_has_kind(wr.definition, 'implementer')
             ORDER BY (CASE WHEN nullif(btrim(coalesce(t.commit_hash, '')), '') IS NOT NULL
                                 AND s.commit_hash = t.commit_hash THEN 0 ELSE 1 END),
                      s.id DESC
             LIMIT 1;
            IF FOUND THEN
                v_fam := coalesce(nullif(v_impl.model_family, ''),
                                  ticket_board.model_family(v_impl.runtime, v_impl.model));
                IF v_fam <> '' AND NOT (v_fam = ANY(v_families)) THEN
                    v_families := v_families || v_fam;
                END IF;
            END IF;
        END LOOP;
        RETURN jsonb_build_object('kind', 'reviewer', 'families', to_jsonb(v_families));
    END IF;

    IF coalesce(v_role_def->>'kind', '') NOT IN ('router', 'reviewer', 'director', 'user', 'research')
       AND ticket_board.role_has_kind(v_role_def, 'implementer') THEN
        IF cardinality(v_tickets) >= 1 THEN
            SELECT to_jsonb(t) INTO v_ticket_doc FROM ticket_board.tickets t WHERE t.id = v_tickets[1];
        END IF;
        FOR v_stage IN SELECT value FROM jsonb_array_elements(coalesce(v_cfg->'stages', '[]'::jsonb)) LOOP
            IF v_stage->>'kind' <> 'review' THEN
                CONTINUE;
            END IF;
            IF v_ticket_doc IS NOT NULL AND v_stage->>'gate' IS NOT NULL
               AND NOT ticket_board.workflow_flag(v_ticket_doc, v_stage->>'gate', v_cfg) THEN
                CONTINUE;
            END IF;
            FOR v_owner IN SELECT value FROM jsonb_array_elements_text(coalesce(v_stage->'owners', '[]'::jsonb)) LOOP
                IF v_owner = p_role THEN
                    CONTINUE;
                END IF;
                SELECT definition INTO v_owner_def FROM ticket_board.workflow_roles WHERE name = v_owner;
                IF v_owner_def IS NULL
                   OR NOT coalesce((v_owner_def->>'active')::boolean, false)
                   OR NOT ticket_board.role_has_kind(v_owner_def, 'reviewer') THEN
                    CONTINUE;
                END IF;
                IF v_ticket_doc IS NOT NULL
                   AND NOT ticket_board.review_role_accepts_ticket(v_cfg, v_stage->>'name', v_owner, v_ticket_doc) THEN
                    CONTINUE;
                END IF;
                IF NOT (v_owner = ANY(v_reviewers)) THEN
                    v_reviewers := v_reviewers || v_owner;
                END IF;
            END LOOP;
        END LOOP;
        RETURN jsonb_build_object('kind', 'implementer', 'reviewers', to_jsonb(v_reviewers));
    END IF;

    RETURN jsonb_build_object('kind', 'other');
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.review_independence_context(text, text[]) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.role_allows_runtime(jsonb, text),
            ticket_board.provider_fallback_status(timestamptz)
            TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.role_allows_runtime(jsonb, text),
            ticket_board.review_independence_context(text, text[]),
            ticket_board.check_ticket_review_independence(text, text, text, text, integer, text, text),
            ticket_board.provider_fallback_status(timestamptz),
            ticket_board.record_role_fallback_switch(
                text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text),
            ticket_board.record_role_fallback_switch(
                text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text, integer, text)
            TO ticket_board_listener;
    END IF;
END;
$$;

COMMIT;
