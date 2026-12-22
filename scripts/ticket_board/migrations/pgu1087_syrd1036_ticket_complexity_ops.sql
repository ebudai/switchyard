-- SYRD-1036 (pgu1087): Router complexity assignment, Audit verdicts/raises, project complexity
-- config, listener application & token-usage recording, complexity report, and RBAC grants.
BEGIN;

-- Router assigns Implementation owner and optionally rates complexity (1-3 with reason) in the same single write.
CREATE OR REPLACE FUNCTION ticket_board.router_assign(
    id text,
    assignee text,
    revision text,
    complexity integer,
    complexity_reason text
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
    message text;
BEGIN
    v_reason := ticket_board.validate_complexity_input(router_assign.complexity, router_assign.complexity_reason);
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
    PERFORM set_config('ticket_board.router_ticket', ticket_row.id, true);
    PERFORM set_config('ticket_board.router_action', 'assign', true);
    UPDATE ticket_board.tickets t SET assignee = target WHERE t.id = ticket_row.id;
    PERFORM set_config('ticket_board.router_ticket', '', true);
    PERFORM set_config('ticket_board.router_action', '', true);

    INSERT INTO ticket_board.router_decisions (
        ticket_id, router_role, decision, assignee, classified_revision, complexity, complexity_reason
    ) VALUES (
        ticket_row.id, actor, 'assign', target, classified, router_assign.complexity, nullif(v_reason, '')
    );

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
        -- Undefined ticket left unrated with Router's explanation: never applies a default.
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
REVOKE ALL ON FUNCTION ticket_board.router_assign(text, text, text, integer, text) FROM PUBLIC;

-- Keep 3-arg router_assign for backward compatibility with older callers.
CREATE OR REPLACE FUNCTION ticket_board.router_assign(id text, assignee text, revision text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.router_assign(id, assignee, revision, NULL, '');
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.router_assign(text, text, text) FROM PUBLIC;

-- Expose complexity + complexity_reason in ticket_routing's decision history.
CREATE OR REPLACE FUNCTION ticket_board.ticket_routing(p_ticket_id text)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH t AS (SELECT * FROM ticket_board.tickets WHERE id = p_ticket_id),
    history AS (
        SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
            'router', d.router_role, 'decision', d.decision, 'assignee', nullif(d.assignee, ''),
            'reason', nullif(d.reason, ''), 'revision', d.classified_revision,
            'complexity', d.complexity, 'complexity_reason', nullif(d.complexity_reason, ''),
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
                                                   WHERE ticket_board.router_scope_refusal(to_jsonb(t), a) IS NULL)) END,
            'scopes', CASE WHEN ticket_board.router_holds(t.state, t.assignee) THEN (
                SELECT jsonb_object_agg(r->>'name', jsonb_build_object('flag', r->'routing_scope'->>'flag',
                           'eligible', ticket_board.router_scope_refusal(to_jsonb(t), r->>'name') IS NULL))
                  FROM jsonb_array_elements(ticket_board.declared_workflow()->'roles') r
                 WHERE r ? 'routing_scope' AND r->>'name' = ANY(ticket_board.router_assignable_roles())) END,
            'decisions', history.decisions))
    END
    FROM t, history;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_routing(text) FROM PUBLIC;

-- Audit calibration verdict on sign-off or kick-back, and optional +1 raise (max 3) on kick-back (Guard 4).
CREATE OR REPLACE FUNCTION ticket_board.record_audit_complexity(
    p_ticket text,
    p_action text,
    p_needed_complexity integer,
    p_raise boolean DEFAULT false,
    p_raise_reason text DEFAULT ''
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.current_app_actor();
    v_action text := lower(btrim(coalesce(p_action, '')));
    v_raise boolean := coalesce(p_raise, false);
    v_raise_reason text := btrim(coalesce(p_raise_reason, ''));
    v_prev ticket_board.ticket_complexity%ROWTYPE;
    v_has_prev boolean := false;
    v_rated integer := NULL;
    v_raised_to integer := NULL;
    v_needed integer := p_needed_complexity;
    v_verdict text;
    v_delta integer;
BEGIN
    IF ticket_board.current_actor_role() <> 'ticket_board_service' THEN
        RAISE EXCEPTION 'record_audit_complexity requires ticket_board_service' USING ERRCODE = '42501';
    END IF;
    IF NOT (
        (ticket_board.declared_workflow() IS NULL AND v_actor = 'audit')
        OR EXISTS (
            SELECT 1 FROM ticket_board.workflow_roles r
             WHERE ticket_board.declared_workflow() IS NOT NULL
               AND r.name = v_actor
               AND (r.definition->>'active')::boolean
               AND ticket_board.role_has_kind(r.definition, 'reviewer')
        )
    ) THEN
        RAISE EXCEPTION 'only an active reviewer (Audit) may record complexity verdicts (% was refused)',
            coalesce(nullif(v_actor, ''), 'unknown')
            USING ERRCODE = '42501';
    END IF;
    IF v_action NOT IN ('audit_sign_off', 'audit_kick_back') THEN
        RAISE EXCEPTION 'audit complexity verdict applies to audit_sign_off or audit_kick_back, not %', v_action;
    END IF;
    IF p_needed_complexity IS NOT NULL AND p_needed_complexity NOT IN (1, 2, 3) THEN
        RAISE EXCEPTION 'needed_complexity must be 1, 2, or 3, not %', p_needed_complexity;
    END IF;
    IF v_raise AND v_action <> 'audit_kick_back' THEN
        RAISE EXCEPTION 'Audit may raise complexity only on audit_kick_back, not %', v_action;
    END IF;

    PERFORM 1 FROM ticket_board.tickets t WHERE t.id = p_ticket FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ticket % not found', p_ticket;
    END IF;
    SELECT * INTO v_prev FROM ticket_board.ticket_complexity c WHERE c.ticket_id = p_ticket FOR UPDATE;
    v_has_prev := FOUND;
    IF v_has_prev THEN
        v_rated := v_prev.complexity;
    END IF;

    IF v_raise THEN
        IF v_raise_reason = '' THEN
            RAISE EXCEPTION 'raising complexity on kick-back requires a non-empty one-line reason';
        END IF;
        IF length(v_raise_reason) > 300 OR v_raise_reason ~ '[[:cntrl:]]' THEN
            RAISE EXCEPTION 'complexity raise reason must be one line of at most 300 characters';
        END IF;
        IF v_rated = 3 THEN
            RAISE EXCEPTION 'complexity is already at maximum level 3; cannot raise further';
        END IF;
        IF v_rated IS NULL THEN
            v_raised_to := least(3, coalesce(p_needed_complexity, 2));
        ELSE
            v_raised_to := least(3, v_rated + 1);
        END IF;
        INSERT INTO ticket_board.ticket_complexity (
            ticket_id, complexity, reason, unrated_reason, set_by, allow_fable, updated_at
        ) VALUES (
            p_ticket, v_raised_to, v_raise_reason, '', v_actor,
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
            p_ticket, v_raised_to, v_rated, v_raise_reason, v_actor, 'audit_raise',
            CASE WHEN v_has_prev THEN v_prev.allow_fable ELSE false END, false
        );
        PERFORM ticket_board.append_ticket_comment(
            p_ticket, v_actor,
            'Audit raised complexity to ' || v_raised_to::text
            || ' (was ' || coalesce(v_rated::text, 'unrated') || '): ' || v_raise_reason);
        IF v_needed IS NULL THEN
            v_needed := v_raised_to;
        END IF;
    END IF;

    IF v_needed IS NULL THEN
        RAISE EXCEPTION 'needed_complexity (1-3) or raise_complexity=true is required';
    END IF;

    IF v_rated IS NULL THEN
        v_verdict := 'unrated';
        v_delta := NULL;
    ELSIF v_needed = v_rated THEN
        v_verdict := 'fit';
        v_delta := 0;
    ELSIF v_needed < v_rated THEN
        v_verdict := 'too_high';
        v_delta := v_needed - v_rated;
    ELSE
        v_verdict := 'too_low';
        v_delta := v_needed - v_rated;
    END IF;

    INSERT INTO ticket_board.ticket_complexity_verdicts (
        ticket_id, actor, action, rated_complexity, needed_complexity, verdict, delta, raised_to, raise_reason
    ) VALUES (
        p_ticket, v_actor, v_action, v_rated, v_needed, v_verdict, v_delta, v_raised_to,
        CASE WHEN v_raise THEN v_raise_reason ELSE '' END
    );

    RETURN ticket_board.ticket_complexity_status(p_ticket);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_audit_complexity(text, text, integer, boolean, text) FROM PUBLIC;

-- Project-level complexity mapping overrides and User-only Fable toggle.
CREATE OR REPLACE FUNCTION ticket_board.set_project_complexity_config(
    p_mappings jsonb DEFAULT NULL,
    p_fable_enabled boolean DEFAULT NULL,
    p_reason text DEFAULT ''
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_cur ticket_board.project_complexity_config%ROWTYPE;
    v_has_cur boolean := false;
    v_actor text;
    v_is_user boolean;
    v_mappings jsonb;
    v_fable boolean;
    v_reason text := btrim(coalesce(p_reason, ''));
BEGIN
    SELECT * INTO v_cur FROM ticket_board.project_complexity_config WHERE singleton FOR UPDATE;
    v_has_cur := FOUND;

    v_actor := ticket_board.complexity_actor(coalesce(p_fable_enabled, false));
    v_is_user := (
        (ticket_board.declared_workflow() IS NULL AND v_actor = 'user')
        OR EXISTS (
            SELECT 1 FROM ticket_board.workflow_roles r
             WHERE ticket_board.declared_workflow() IS NOT NULL AND r.name = v_actor
               AND (r.definition->>'active')::boolean AND r.definition->>'kind' = 'user'
        )
    );
    IF length(v_reason) > 300 OR v_reason ~ '[[:cntrl:]]' THEN
        RAISE EXCEPTION 'complexity config reason must be one line of at most 300 characters';
    END IF;

    v_mappings := coalesce(p_mappings, CASE WHEN v_has_cur THEN v_cur.mappings ELSE '{}'::jsonb END);
    IF jsonb_typeof(v_mappings) <> 'object' THEN
        RAISE EXCEPTION 'complexity mappings must be a JSON object';
    END IF;
    v_fable := coalesce(p_fable_enabled, CASE WHEN v_has_cur THEN v_cur.fable_enabled ELSE false END);
    IF lower(v_mappings::text) LIKE '%fable%' AND (NOT v_fable OR NOT v_is_user) THEN
        RAISE EXCEPTION 'only the User may map Fable models, and fable_enabled must be true'
            USING ERRCODE = '42501';
    END IF;

    INSERT INTO ticket_board.project_complexity_config (
        singleton, mappings, fable_enabled, updated_by, updated_reason, updated_at
    ) VALUES (
        true, v_mappings, v_fable, v_actor, v_reason, clock_timestamp()
    )
    ON CONFLICT (singleton) DO UPDATE
       SET mappings = EXCLUDED.mappings,
           fable_enabled = EXCLUDED.fable_enabled,
           updated_by = EXCLUDED.updated_by,
           updated_reason = EXCLUDED.updated_reason,
           updated_at = EXCLUDED.updated_at;

    RETURN jsonb_build_object(
        'mappings', v_mappings,
        'fable_enabled', v_fable,
        'updated_by', v_actor,
        'updated_reason', v_reason
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.set_project_complexity_config(jsonb, boolean, text) FROM PUBLIC;

-- Listener records a role session with effort, complexity, and optional explicit new round (SYRD-1036).
CREATE OR REPLACE FUNCTION ticket_board.note_ticket_role_session(
    p_ticket text, p_role text, p_runtime text, p_model text, p_session_id text,
    p_generation bigint, p_commit_hash text, p_effort text, p_complexity integer, p_new_round boolean)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_fb ticket_board.role_provider_fallbacks%ROWTYPE;
    v_mode text := 'primary';
    v_fb_idx integer := NULL;
    v_fb_reason text := '';
    v_rt text := lower(btrim(coalesce(p_runtime, '')));
    v_model text := btrim(coalesce(p_model, ''));
    v_effort text := btrim(coalesce(p_effort, ''));
    v_session text := btrim(coalesce(p_session_id, ''));
    v_commit text := nullif(btrim(coalesce(p_commit_hash, '')), '');
    v_family text;
    v_last ticket_board.ticket_role_sessions%ROWTYPE;
    v_id bigint;
    v_cross jsonb := jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_ticket_role_session');
    IF NOT EXISTS (SELECT FROM ticket_board.tickets WHERE id = p_ticket) THEN
        RETURN jsonb_build_object('recorded', false, 'reason', 'ticket not found');
    END IF;
    SELECT * INTO v_fb FROM ticket_board.role_provider_fallbacks f
     WHERE f.role = p_role AND f.ended_at IS NULL;
    IF FOUND AND (v_rt = '' OR v_rt = v_fb.fallback_runtime) THEN
        v_mode := 'fallback';
        v_fb_idx := v_fb.fallback_index;
        v_fb_reason := v_fb.reason;
        IF v_rt = '' THEN v_rt := v_fb.fallback_runtime; END IF;
        IF v_model = '' THEN v_model := v_fb.fallback_model; END IF;
        IF v_effort = '' THEN v_effort := coalesce(v_fb.fallback_effort, ''); END IF;
    END IF;
    IF v_rt = '' THEN
        SELECT coalesce(a.runtime, r.definition->>'runtime', '') INTO v_rt
          FROM ticket_board.workflow_roles r
          LEFT JOIN ticket_board.role_runtime_assignments a ON a.role = r.name
         WHERE r.name = p_role;
    END IF;
    v_family := ticket_board.model_family(v_rt, v_model);
    SELECT * INTO v_last FROM ticket_board.ticket_role_sessions s
     WHERE s.ticket_id = p_ticket AND s.role = p_role
     ORDER BY s.id DESC LIMIT 1;
    IF FOUND AND NOT coalesce(p_new_round, false)
       AND v_last.runtime = v_rt
       AND v_last.model = v_model
       AND v_last.provider_mode = v_mode
       AND v_last.fallback_index IS NOT DISTINCT FROM v_fb_idx
       AND (v_session = '' OR v_last.session_id = '' OR v_last.session_id = v_session) THEN
        UPDATE ticket_board.ticket_role_sessions
           SET session_id = CASE WHEN v_session <> '' THEN v_session ELSE session_id END,
               effort = CASE WHEN v_effort <> '' THEN v_effort ELSE effort END,
               complexity = coalesce(p_complexity, complexity),
               generation = coalesce(p_generation, generation),
               commit_hash = coalesce(v_commit, commit_hash),
               updated_at = clock_timestamp()
         WHERE id = v_last.id;
        v_id := v_last.id;
    ELSE
        INSERT INTO ticket_board.ticket_role_sessions (
            ticket_id, role, runtime, model, effort, complexity, model_family, provider_mode,
            fallback_index, fallback_reason, session_id, generation, commit_hash
        ) VALUES (
            p_ticket, p_role, v_rt, v_model, v_effort, p_complexity, v_family, v_mode,
            v_fb_idx, v_fb_reason, v_session, p_generation, v_commit
        ) RETURNING id INTO v_id;
    END IF;
    IF v_mode = 'fallback' THEN
        v_cross := ticket_board.check_ticket_cross_model_fallback(p_ticket, p_role, v_fb_idx, v_rt, v_model);
    END IF;
    RETURN jsonb_build_object('recorded', true, 'id', v_id, 'provider_mode', v_mode,
                              'fallback_index', v_fb_idx, 'runtime', v_rt, 'model', v_model,
                              'effort', v_effort, 'complexity', p_complexity,
                              'model_family', v_family, 'cross_model', v_cross);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text, text, integer, boolean) FROM PUBLIC;

-- Keep SYRD-1025 7-arg signature intact, delegating to the 10-arg form.
CREATE OR REPLACE FUNCTION ticket_board.note_ticket_role_session(
    p_ticket text, p_role text, p_runtime text, p_model text, p_session_id text,
    p_generation bigint, p_commit_hash text DEFAULT NULL)
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.note_ticket_role_session(
        p_ticket, p_role, p_runtime, p_model, p_session_id, p_generation, p_commit_hash, '', NULL, false);
$$;
REVOKE ALL ON FUNCTION ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text) FROM PUBLIC;

-- Listener records resolved model/effort applied to an ephemeral implementer (or ignored reason for non-ephemeral).
CREATE OR REPLACE FUNCTION ticket_board.note_ticket_complexity_applied(
    p_ticket text,
    p_role text,
    p_runtime text,
    p_model text,
    p_effort text,
    p_complexity integer,
    p_applied boolean,
    p_ignored_reason text DEFAULT '',
    p_pane_relaunched boolean DEFAULT false,
    p_switch_started_at timestamptz DEFAULT NULL,
    p_primary_family text DEFAULT ''
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_role text := lower(btrim(coalesce(p_role, '')));
    v_rt text := lower(btrim(coalesce(p_runtime, '')));
    v_model text := btrim(coalesce(p_model, ''));
    v_effort text := btrim(coalesce(p_effort, ''));
    v_ignored text := left(btrim(coalesce(p_ignored_reason, '')), 500);
    v_relaunched boolean := coalesce(p_pane_relaunched, false);
    v_last ticket_board.ticket_complexity_applications%ROWTYPE;
    v_id bigint;
    v_cross jsonb := jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_ticket_complexity_applied');
    IF NOT EXISTS (SELECT 1 FROM ticket_board.tickets t WHERE t.id = p_ticket) THEN
        RETURN jsonb_build_object('recorded', false, 'reason', 'ticket_not_found');
    END IF;
    SELECT * INTO v_last
      FROM ticket_board.ticket_complexity_applications a
     WHERE a.ticket_id = p_ticket AND a.role = v_role
     ORDER BY a.id DESC LIMIT 1;
    IF FOUND AND NOT v_relaunched AND v_last.runtime = v_rt AND v_last.model = v_model AND v_last.effort = v_effort
       AND v_last.complexity IS NOT DISTINCT FROM p_complexity
       AND v_last.applied = coalesce(p_applied, false)
       AND v_last.ignored_reason = v_ignored THEN
        v_id := v_last.id;
    ELSE
        INSERT INTO ticket_board.ticket_complexity_applications (
            ticket_id, role, runtime, model, effort, complexity, applied, ignored_reason,
            pane_relaunched, switch_started_at
        ) VALUES (
            p_ticket, v_role, v_rt, v_model, v_effort, p_complexity, coalesce(p_applied, false), v_ignored,
            v_relaunched, p_switch_started_at
        )
        RETURNING id INTO v_id;
    END IF;

    IF v_model <> '' AND (coalesce(p_applied, false) OR v_ignored <> '') THEN
        v_cross := ticket_board.check_ticket_review_independence(
            p_ticket, v_role, v_rt, v_model, NULL, 'complexity', p_primary_family);
    END IF;
    RETURN jsonb_build_object('recorded', true, 'id', v_id, 'cross_model', v_cross);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_ticket_complexity_applied(text, text, text, text, text, integer, boolean, text, boolean, timestamptz, text) FROM PUBLIC;

-- Listener records per-ticket token usage (or provider-allowance bucket when token counts are absent).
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
    p_allowance_bucket text DEFAULT '',
    p_usage_source text DEFAULT 'transcript'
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
        reasoning_tokens, total_tokens, allowance_bucket, usage_source, updated_at
    ) VALUES (
        p_ticket, v_role, v_round, btrim(coalesce(p_stage, '')),
        lower(btrim(coalesce(p_runtime, ''))), btrim(coalesce(p_model, '')),
        btrim(coalesce(p_effort, '')), p_complexity, v_session,
        p_input_tokens, p_cached_input_tokens, p_cache_write_tokens, p_output_tokens,
        p_reasoning_tokens, p_total_tokens, lower(btrim(coalesce(p_allowance_bucket, ''))),
        coalesce(nullif(btrim(p_usage_source), ''), CASE WHEN v_session <> '' THEN 'transcript' ELSE 'allowance' END),
        clock_timestamp()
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
           updated_at = clock_timestamp()
    RETURNING id INTO v_id;
    RETURN jsonb_build_object('recorded', true, 'id', v_id);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_token_usage(
    text, text, integer, text, text, text, text, integer, text,
    bigint, bigint, bigint, bigint, bigint, bigint, text, text) FROM PUBLIC;

-- Project-wide complexity report: config, anchoring pattern/warning, per-level outcomes & token usage vs unrated baseline.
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
BEGIN
    SELECT jsonb_build_object(
        'mappings', c.mappings, 'fable_enabled', c.fable_enabled,
        'tracking_since', ticket_board.utc_text(c.tracking_since),
        'updated_by', c.updated_by, 'updated_reason', c.updated_reason,
        'updated_at', ticket_board.utc_text(c.updated_at)
    ), c.tracking_since
      INTO v_cfg, v_tracking_since
      FROM ticket_board.project_complexity_config c WHERE c.singleton;
    IF v_cfg IS NULL THEN
        v_cfg := jsonb_build_object('mappings', '{}'::jsonb, 'fable_enabled', false, 'tracking_since', NULL,
                                    'updated_by', '', 'updated_reason', '', 'updated_at', NULL);
        v_tracking_since := '-infinity'::timestamptz;
    END IF;

    FOR v_rec IN
        SELECT c.ticket_id, c.complexity, c.set_by, c.reason, c.updated_at
          FROM ticket_board.ticket_complexity c
         WHERE c.complexity IS NOT NULL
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
            v_streak_count := -v_streak_count; -- stop counting once streak breaks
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
                   bool_or(u.total_tokens IS NOT NULL OR u.input_tokens IS NOT NULL OR u.output_tokens IS NOT NULL) AS has_tokens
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
     WHERE t.created_at >= v_tracking_since
        OR c.complexity IS NOT NULL
        OR EXISTS (SELECT 1 FROM ticket_board.ticket_complexity_verdicts v0 WHERE v0.ticket_id = t.id)
        OR EXISTS (SELECT 1 FROM ticket_board.ticket_token_usage u0 WHERE u0.ticket_id = t.id);

    RETURN jsonb_build_object(
        'config', v_cfg,
        'recent_pattern', jsonb_build_object(
            'recent', v_recent,
            'streak_level', v_streak_level,
            'streak_count', v_streak_count,
            'anchoring_warning', v_warning
        ),
        'by_level', v_by_level,
        'totals', v_totals
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.complexity_report() FROM PUBLIC;

-- Least-privilege table/sequence/function grants.
REVOKE ALL ON ticket_board.ticket_complexity FROM PUBLIC;
REVOKE ALL ON ticket_board.ticket_complexity_history FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_complexity_history_id_seq FROM PUBLIC;
REVOKE ALL ON ticket_board.ticket_complexity_applications FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_complexity_applications_id_seq FROM PUBLIC;
REVOKE ALL ON ticket_board.ticket_complexity_verdicts FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_complexity_verdicts_id_seq FROM PUBLIC;
REVOKE ALL ON ticket_board.ticket_complexity_reworks FROM PUBLIC;
REVOKE ALL ON ticket_board.ticket_token_usage FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_token_usage_id_seq FROM PUBLIC;
REVOKE ALL ON ticket_board.project_complexity_config FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT SELECT ON ticket_board.ticket_complexity, ticket_board.ticket_complexity_history,
            ticket_board.ticket_complexity_applications, ticket_board.ticket_complexity_verdicts,
            ticket_board.ticket_complexity_reworks, ticket_board.ticket_token_usage,
            ticket_board.project_complexity_config TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION ticket_board.set_ticket_complexity(text, integer, text, boolean, boolean),
            ticket_board.router_assign(text, text, text, integer, text),
            ticket_board.router_assign(text, text, text),
            ticket_board.ticket_routing(text),
            ticket_board.record_audit_complexity(text, text, integer, boolean, text),
            ticket_board.set_project_complexity_config(jsonb, boolean, text),
            ticket_board.ticket_complexity_status(text),
            ticket_board.complexity_report(),
            ticket_board.ticket_provider_record(text) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT SELECT ON ticket_board.ticket_complexity, ticket_board.ticket_complexity_history,
            ticket_board.ticket_complexity_applications, ticket_board.ticket_complexity_verdicts,
            ticket_board.ticket_complexity_reworks, ticket_board.ticket_token_usage,
            ticket_board.project_complexity_config TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION ticket_board.check_ticket_review_independence(text, text, text, text, integer, text, text),
            ticket_board.check_ticket_cross_model_fallback(text, text, integer, text, text),
            ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text, text, integer, boolean),
            ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text),
            ticket_board.note_ticket_complexity_applied(text, text, text, text, text, integer, boolean, text, boolean, timestamptz, text),
            ticket_board.record_ticket_token_usage(text, text, integer, text, text, text, text, integer, text,
                bigint, bigint, bigint, bigint, bigint, bigint, text, text),
            ticket_board.ticket_complexity_status(text),
            ticket_board.complexity_report(),
            ticket_board.ticket_provider_record(text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
