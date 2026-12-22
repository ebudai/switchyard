-- SYRD-1032: Distinct Anthropic monthly API credits allowance, hold isolation,
-- refill resolution/deferral, validation parity, and status visibility.

-- Update model_family so future claude-sdk runtime maps to claude even with empty model.
CREATE OR REPLACE FUNCTION ticket_board.model_family(p_runtime text, p_model text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN lower(coalesce(p_model, '')) ~ '(claude|opus|sonnet|haiku)' THEN 'claude'
        WHEN lower(coalesce(p_model, '')) ~ '(gemini|orchestrator)' THEN 'gemini'
        WHEN lower(coalesce(p_model, '')) ~ '(^|[^a-z0-9])(gpt|codex|o1|o3|o4)([^a-z0-9]|$)' THEN 'openai'
        WHEN lower(coalesce(p_model, '')) LIKE '%qwen%' THEN 'qwen'
        WHEN lower(coalesce(p_model, '')) LIKE '%llama%' THEN 'llama'
        WHEN lower(coalesce(p_model, '')) LIKE '%deepseek%' THEN 'deepseek'
        WHEN lower(coalesce(p_model, '')) LIKE '%mistral%' THEN 'mistral'
        WHEN lower(coalesce(p_runtime, '')) IN ('claude', 'claude-sdk') THEN 'claude'
        WHEN lower(coalesce(p_runtime, '')) = 'codex' THEN 'openai'
        WHEN lower(coalesce(p_runtime, '')) = 'agy' THEN 'gemini'
        ELSE ''
    END;
$$;
REVOKE ALL ON FUNCTION ticket_board.model_family(text, text) FROM PUBLIC;

-- 3-arg provider_allowance(runtime, model, billing): separates Anthropic API credits
-- ('anthropic_api_credits') from Claude plan quota (claude CLI = '', agy Claude = 'claude').
-- Claude Code CLI ('claude') never maps to 'anthropic_api_credits'.
CREATE OR REPLACE FUNCTION ticket_board.provider_allowance(p_runtime text, p_model text, p_billing text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN lower(btrim(coalesce(p_runtime, ''))) = 'claude' THEN ''
        WHEN lower(btrim(coalesce(p_billing, ''))) = 'api_credits'
             OR lower(btrim(coalesce(p_runtime, ''))) = 'claude-sdk' THEN 'anthropic_api_credits'
        WHEN lower(btrim(coalesce(p_runtime, ''))) = 'agy' THEN
            CASE
                WHEN lower(coalesce(p_model, '')) LIKE '%claude%' THEN 'claude'
                WHEN lower(coalesce(p_model, '')) LIKE '%gemini%'
                     OR lower(coalesce(p_model, '')) LIKE '%orchestrator%' THEN 'gemini'
                ELSE ''
            END
        ELSE ''
    END;
$$;
REVOKE ALL ON FUNCTION ticket_board.provider_allowance(text, text, text) FROM PUBLIC;

-- 2-arg overload kept with identical signature for existing callers (no DEFAULT on 3-arg to avoid ambiguity).
CREATE OR REPLACE FUNCTION ticket_board.provider_allowance(p_runtime text, p_model text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT ticket_board.provider_allowance(p_runtime, p_model, '');
$$;
REVOKE ALL ON FUNCTION ticket_board.provider_allowance(text, text) FROM PUBLIC;

-- Validate optional role/fallback `billing` ('plan' | 'api_credits') identically to Python `validate_role_fallbacks`.
CREATE OR REPLACE FUNCTION ticket_board.validate_role_fallbacks(cfg jsonb)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    r jsonb;
    fb jsonb;
    bad_keys text[];
    seen text[];
    pair text;
    role_billing text;
    fb_billing text;
BEGIN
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
        IF NOT (r ? 'fallbacks') THEN
            CONTINUE;
        END IF;
        IF jsonb_typeof(r->'fallbacks') <> 'array' THEN
            RAISE EXCEPTION 'invalid fallbacks: must be an array of {runtime, model} entries: %', r->>'name';
        END IF;
        IF r->>'runtime' IS NULL OR NOT coalesce((r->>'ephemeral')::boolean, false) THEN
            RAISE EXCEPTION 'invalid fallbacks: only ephemeral roles with a declared runtime may declare provider fallbacks: %', r->>'name';
        END IF;
        IF jsonb_array_length(r->'fallbacks') > 8 THEN
            RAISE EXCEPTION 'invalid fallbacks: at most 8 fallback entries are allowed: %', r->>'name';
        END IF;
        seen := ARRAY[]::text[];
        FOR fb IN SELECT value FROM jsonb_array_elements(r->'fallbacks') LOOP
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
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.validate_role_fallbacks(jsonb) FROM PUBLIC;

-- Isolate `anthropic_api_credits` holds from Claude plan and agy allowances in both directions.
CREATE OR REPLACE FUNCTION ticket_board.provider_target_hold_until(
    p_runtime text, p_allowance text, p_now timestamptz)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_acct bigint;
    v_quota record;
    v_rt text := lower(btrim(coalesce(p_runtime, '')));
    v_al text := lower(btrim(coalesce(p_allowance, '')));
BEGIN
    IF v_rt <> '' THEN
        SELECT h.id INTO v_acct
          FROM ticket_board.provider_account_holds h
         WHERE h.cleared_at IS NULL AND h.runtime = v_rt
         ORDER BY h.id DESC LIMIT 1;
        IF v_acct IS NOT NULL THEN
            RETURN jsonb_build_object('held', true, 'kind', 'account', 'hold_id', v_acct, 'until', NULL);
        END IF;
    END IF;
    IF v_al = 'anthropic_api_credits' THEN
        SELECT h.id, h.deadline, h.reset_at, coalesce(h.evidence->>'message', '') AS message INTO v_quota
          FROM ticket_board.provider_quota_holds h
         WHERE h.deadline > p_now
           AND (
               h.state = 'held'
               OR (h.state = 'ended' AND h.end_reason = 'fallback_switched')
           )
           AND lower(coalesce(h.evidence->>'limit', '')) = 'anthropic_api_credits'
         ORDER BY h.deadline DESC, h.id DESC
         LIMIT 1;
    ELSE
        SELECT h.id, h.deadline, h.reset_at, coalesce(h.evidence->>'message', '') AS message INTO v_quota
          FROM ticket_board.provider_quota_holds h
         WHERE h.runtime = v_rt
           AND h.deadline > p_now
           AND (
               h.state = 'held'
               OR (h.state = 'ended' AND h.end_reason = 'fallback_switched')
           )
           AND lower(coalesce(h.evidence->>'limit', '')) <> 'anthropic_api_credits'
           AND (
               v_rt <> 'agy'
               OR v_al = ''
               OR lower(coalesce(h.evidence->>'limit', '')) = ''
               OR lower(coalesce(h.evidence->>'limit', '')) = v_al
           )
         ORDER BY h.deadline DESC, h.id DESC
         LIMIT 1;
    END IF;
    IF v_quota.id IS NOT NULL THEN
        RETURN jsonb_build_object('held', true, 'kind', 'quota', 'hold_id', v_quota.id,
                                  'until', v_quota.deadline, 'reset_at', v_quota.reset_at,
                                  'reason', nullif(v_quota.message, ''));
    END IF;
    RETURN jsonb_build_object('held', false);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.provider_target_hold_until(text, text, timestamptz) FROM PUBLIC;

-- Record fallback switch using the role/fallback declared billing so primary_allowance / fallback_allowance
-- preserve 'anthropic_api_credits'. Keeps the exact 12-arg signature.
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
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_role_fallback_switch');
    SELECT definition INTO v_role_def FROM ticket_board.workflow_roles WHERE name = p_role;
    IF v_role_def IS NULL OR NOT coalesce((v_role_def->>'ephemeral')::boolean, false) THEN
        RAISE EXCEPTION 'role % is not an ephemeral role', p_role;
    END IF;
    v_fb_def := CASE WHEN jsonb_typeof(v_role_def->'fallbacks') = 'array' AND p_fallback_index >= 1
                     THEN (v_role_def->'fallbacks')->(p_fallback_index - 1)
                     ELSE NULL END;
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
        fallback_allowance, reason, hold_id, primary_hold_until
    ) VALUES (
        p_role, p_fallback_index, p_primary_runtime, coalesce(p_primary_model, ''), v_primary_al,
        p_from_runtime, coalesce(p_from_model, ''), p_fallback_runtime, p_fallback_model,
        coalesce(p_fallback_effort, ''), v_fallback_al, coalesce(nullif(btrim(p_reason), ''), 'provider_quota_hold'),
        p_hold_id, v_until
    ) RETURNING id INTO v_id;

    UPDATE ticket_board.ticket_notification_queue q
       SET next_attempt_at = clock_timestamp()
     WHERE q.target_role = p_role
       AND q.dead_lettered_at IS NULL
       AND q.last_error LIKE 'provider_quota_hold%';

    v_anchor := coalesce(ticket_board.provider_hold_anchor(p_role), ticket_board.director_notice_anchor());
    IF v_anchor IS NOT NULL THEN
        v_msg := format(
            '%s switched from %s%s to fallback %s (%s / %s) on %s%s. Active work continues on the fallback; '
            'the next fresh session returns to primary once its hold clears.',
            p_role,
            p_from_runtime,
            CASE WHEN coalesce(p_from_model, '') <> '' THEN ' (' || p_from_model || ')' ELSE '' END,
            p_fallback_index,
            p_fallback_runtime,
            p_fallback_model,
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
                               'until', v_until, 'target_role', 'director', 'message', v_msg),
            format('provider-fallback:%s', v_id));
        UPDATE ticket_board.role_provider_fallbacks SET notified_director = true WHERE id = v_id;
    END IF;

    -- Continue any in-flight ticket owned by this role on the new fallback pane,
    -- clear any stale old-runtime context binding so SYRD-540 does not park it,
    -- record session provenance, and check cross-model review independence.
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
            v_in_flight.id, p_role, p_fallback_runtime, p_fallback_model, '', v_reg.generation, NULL);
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
                                   'fallback_model', p_fallback_model),
                format('provider-fallback-handoff:%s:%s', v_id, v_in_flight.id));
        END IF;
        v_handoff_tickets := v_handoff_tickets || v_in_flight.id;
    END LOOP;

    PERFORM pg_notify('ticket_board_events', jsonb_build_object('kind', 'provider_fallback', 'role', p_role)::text);
    RETURN jsonb_build_object('id', v_id, 'role', p_role, 'fallback_index', p_fallback_index,
                              'fallback_runtime', p_fallback_runtime, 'fallback_model', p_fallback_model,
                              'until', v_until, 'handoff_tickets', to_jsonb(v_handoff_tickets));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_role_fallback_switch(
    text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text) FROM PUBLIC;

-- Listener clears active/fallback-switched API credits holds once the bounded refill probe succeeds.
CREATE OR REPLACE FUNCTION ticket_board.resolve_api_credits_hold(p_reason text)
RETURNS integer LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_reason text := coalesce(nullif(btrim(p_reason), ''), 'credits_refilled');
    v_now timestamptz := clock_timestamp();
    v_count integer := 0;
    v_row ticket_board.provider_quota_holds%ROWTYPE;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('resolve_api_credits_hold');
    FOR v_row IN
        SELECT * FROM ticket_board.provider_quota_holds h
         WHERE lower(coalesce(h.evidence->>'limit', '')) = 'anthropic_api_credits'
           AND (
               h.state IN ('held', 'released')
               OR (h.state = 'ended' AND h.end_reason = 'fallback_switched' AND h.deadline > v_now)
           )
         ORDER BY h.id
         FOR UPDATE
    LOOP
        IF v_row.state IN ('held', 'released') THEN
            PERFORM ticket_board.end_provider_hold(v_row.id, v_reason, 'listener');
        END IF;
        UPDATE ticket_board.provider_quota_holds h
           SET deadline = least(h.deadline, v_now),
               end_reason = CASE WHEN h.end_reason = 'fallback_switched' THEN v_reason ELSE h.end_reason END,
               history = h.history || jsonb_build_array(jsonb_build_object(
                   'at', v_now, 'event', 'credits_refilled', 'reason', v_reason))
         WHERE h.id = v_row.id;
        v_count := v_count + 1;
    END LOOP;
    RETURN v_count;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.resolve_api_credits_hold(text) FROM PUBLIC;

-- Listener extends active/fallback-switched API credits hold deadlines when the bounded probe
-- confirms credits are still exhausted, preventing premature expiry/flapping.
CREATE OR REPLACE FUNCTION ticket_board.defer_api_credits_hold(p_next_check timestamptz, p_detail text)
RETURNS integer LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_now timestamptz := clock_timestamp();
    v_next timestamptz := greatest(coalesce(p_next_check, v_now + interval '4 hours'), v_now + interval '1 minute');
    v_detail text := left(btrim(coalesce(p_detail, '')), 240);
    v_count integer := 0;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('defer_api_credits_hold');
    UPDATE ticket_board.provider_quota_holds h
       SET deadline = greatest(h.deadline, v_next),
           history = h.history || jsonb_build_array(jsonb_build_object(
               'at', v_now, 'event', 'credits_probe_exhausted', 'next_check', v_next, 'detail', v_detail))
     WHERE lower(coalesce(h.evidence->>'limit', '')) = 'anthropic_api_credits'
       AND (
           h.state IN ('held', 'released')
           OR (h.state = 'ended' AND h.end_reason = 'fallback_switched' AND h.deadline > v_now - interval '1 day')
       );
    GET DIAGNOSTICS v_count = ROW_COUNT;
    UPDATE ticket_board.role_provider_fallbacks fb
       SET primary_hold_until = greatest(coalesce(fb.primary_hold_until, v_next), v_next)
     WHERE fb.ended_at IS NULL
       AND fb.primary_allowance = 'anthropic_api_credits';
    RETURN v_count;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.defer_api_credits_hold(timestamptz, text) FROM PUBLIC;

-- Read-only status with per-role credits allowance visibility (primary or fallback, held or not, reason).
CREATE OR REPLACE FUNCTION ticket_board.provider_fallback_status(p_now timestamptz)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_health jsonb;
    v_credits_hold jsonb;
BEGIN
    SELECT h.panes INTO v_health FROM ticket_board.listener_health h WHERE h.singleton;
    v_credits_hold := ticket_board.provider_target_hold_until('', 'anthropic_api_credits', p_now);
    RETURN jsonb_build_object(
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
                        nullif((r.definition->'fallbacks'->(fb.fallback_index - 1))->>'billing', ''),
                        CASE WHEN lower(coalesce(fb.fallback_runtime, '')) = 'claude-sdk' THEN 'api_credits' ELSE 'plan' END)
                    ELSE coalesce(nullif(r.definition->>'billing', ''),
                        CASE WHEN lower(coalesce(r.definition->>'runtime', '')) = 'claude-sdk' THEN 'api_credits' ELSE 'plan' END)
                END,
                'active_allowance', CASE
                    WHEN fb.id IS NOT NULL THEN coalesce(
                        nullif(fb.fallback_allowance, ''),
                        ticket_board.provider_allowance(
                            fb.fallback_runtime, fb.fallback_model,
                            coalesce((r.definition->'fallbacks'->(fb.fallback_index - 1))->>'billing', '')))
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
                    WHEN jsonb_typeof(r.definition->'fallbacks') = 'array' AND EXISTS (
                             SELECT 1 FROM jsonb_array_elements(r.definition->'fallbacks') fbe
                              WHERE ticket_board.provider_allowance(
                                        fbe->>'runtime', fbe->>'model', coalesce(fbe->>'billing', '')) = 'anthropic_api_credits'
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

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.provider_allowance(text, text, text),
            ticket_board.provider_allowance(text, text),
            ticket_board.model_family(text, text),
            ticket_board.provider_target_hold_until(text, text, timestamptz),
            ticket_board.provider_fallback_status(timestamptz)
            TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.provider_allowance(text, text, text),
            ticket_board.provider_allowance(text, text),
            ticket_board.model_family(text, text),
            ticket_board.provider_target_hold_until(text, text, timestamptz),
            ticket_board.provider_fallback_status(timestamptz),
            ticket_board.record_role_fallback_switch(
                text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text),
            ticket_board.resolve_api_credits_hold(text),
            ticket_board.defer_api_credits_hold(timestamptz, text)
            TO ticket_board_listener;
    END IF;
END;
$$;
