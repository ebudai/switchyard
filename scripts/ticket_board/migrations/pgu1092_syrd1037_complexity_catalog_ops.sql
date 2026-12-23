-- SYRD-1037 (pgu1092): Router assign/return provenance, Audit verdict_reason, past_cases_enabled config, and report metrics.
BEGIN;

-- Update router_assign (5-arg) to record the exact shown_cases & past_cases_enabled with each decision.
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
    v_handoff ticket_board.router_handoff_cases%ROWTYPE;
    v_past_enabled boolean := true;
    v_shown jsonb := '[]'::jsonb;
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
        complexity, complexity_reason, shown_cases, past_cases_enabled
    ) VALUES (
        ticket_row.id, actor, 'assign', target, classified,
        router_assign.complexity, nullif(v_reason, ''), v_shown, v_past_enabled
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

-- Update router_return to also record shown_cases & past_cases_enabled on router_decisions.
CREATE OR REPLACE FUNCTION ticket_board.router_return(id text, reason text, revision text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.current_app_actor();
    ticket_row ticket_board.tickets%ROWTYPE;
    classified text := btrim(coalesce(router_return.revision, ''));
    normalized_reason text := btrim(coalesce(router_return.reason, ''));
    v_handoff ticket_board.router_handoff_cases%ROWTYPE;
    v_past_enabled boolean := true;
    v_shown jsonb := '[]'::jsonb;
    tr jsonb;
BEGIN
    SELECT * INTO ticket_row FROM ticket_board.tickets t WHERE t.id = router_return.id FOR UPDATE;
    PERFORM ticket_board.require_router_ticket(ticket_row, actor, 'router_return', classified);
    IF normalized_reason = '' THEN
        RAISE EXCEPTION 'router_return requires a non-empty reason';
    END IF;
    IF length(normalized_reason) > 2000 THEN
        RAISE EXCEPTION 'router_return reason is limited to 2000 characters';
    END IF;
    SELECT x INTO tr FROM jsonb_array_elements(ticket_board.declared_workflow()->'transitions') x
    WHERE x->>'action' = 'router_return' AND x->>'from' = ticket_row.state AND x->'actors' ? actor;
    IF tr IS NULL THEN
        RAISE EXCEPTION 'this workflow declares no router_return for %', actor USING ERRCODE = '42501';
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

    PERFORM ticket_board.append_ticket_comment(ticket_row.id, actor,
        'Router returned this to the Director''s triage. Reason: ' || normalized_reason);
    PERFORM set_config('ticket_board.router_ticket', ticket_row.id, true);
    PERFORM set_config('ticket_board.router_action', 'return', true);
    PERFORM set_config('ticket_board.workflow_action', 'router_return', true);
    UPDATE ticket_board.tickets t SET state = tr->>'to', assignee = 'director' WHERE t.id = ticket_row.id;
    PERFORM set_config('ticket_board.workflow_action', '', true);
    PERFORM set_config('ticket_board.router_ticket', '', true);
    PERFORM set_config('ticket_board.router_action', '', true);
    INSERT INTO ticket_board.router_decisions (
        ticket_id, router_role, decision, reason, classified_revision, shown_cases, past_cases_enabled
    ) VALUES (
        ticket_row.id, actor, 'return', normalized_reason, classified, v_shown, v_past_enabled
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.router_return(text, text, text) FROM PUBLIC;

-- Expose similar_cases while Router holds the ticket and shown_cases on each recorded decision.
CREATE OR REPLACE FUNCTION ticket_board.ticket_routing(p_ticket_id text)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH t AS (SELECT * FROM ticket_board.tickets WHERE id = p_ticket_id),
    cfg AS (
        SELECT coalesce((SELECT c.past_cases_enabled FROM ticket_board.project_complexity_config c WHERE c.singleton), true) AS past_cases_enabled
    ),
    history AS (
        SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
            'router', d.router_role, 'decision', d.decision, 'assignee', nullif(d.assignee, ''),
            'reason', nullif(d.reason, ''), 'revision', d.classified_revision,
            'complexity', d.complexity, 'complexity_reason', nullif(d.complexity_reason, ''),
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
                                                   WHERE ticket_board.router_scope_refusal(to_jsonb(t), a) IS NULL)) END,
            'scopes', CASE WHEN ticket_board.router_holds(t.state, t.assignee) THEN (
                SELECT jsonb_object_agg(r->>'name', jsonb_build_object('flag', r->'routing_scope'->>'flag',
                           'eligible', ticket_board.router_scope_refusal(to_jsonb(t), r->>'name') IS NULL))
                  FROM jsonb_array_elements(ticket_board.declared_workflow()->'roles') r
                 WHERE r ? 'routing_scope' AND r->>'name' = ANY(ticket_board.router_assignable_roles())) END,
            'past_cases_enabled', CASE WHEN ticket_board.router_holds(t.state, t.assignee)
                                       THEN cfg.past_cases_enabled END,
            'similar_cases', CASE WHEN ticket_board.router_holds(t.state, t.assignee)
                                  THEN ticket_board.router_similar_cases(t.id, 5, false) END,
            'decisions', history.decisions))
    END
    FROM t, cfg, history;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_routing(text) FROM PUBLIC;

-- Audit calibration verdict with optional one-line verdict_reason (6-arg); 5-arg wrapper kept below.
CREATE OR REPLACE FUNCTION ticket_board.record_audit_complexity(
    p_ticket text,
    p_action text,
    p_needed_complexity integer,
    p_raise boolean,
    p_raise_reason text,
    p_verdict_reason text
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.current_app_actor();
    v_action text := lower(btrim(coalesce(p_action, '')));
    v_raise boolean := coalesce(p_raise, false);
    v_raise_reason text := btrim(coalesce(p_raise_reason, ''));
    v_verdict_reason text := left(btrim(regexp_replace(coalesce(p_verdict_reason, ''), '[[:cntrl:]\s]+', ' ', 'g')), 300);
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
        IF v_verdict_reason = '' THEN
            v_verdict_reason := v_raise_reason;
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
        ticket_id, actor, action, rated_complexity, needed_complexity,
        verdict, delta, raised_to, raise_reason, verdict_reason
    ) VALUES (
        p_ticket, v_actor, v_action, v_rated, v_needed,
        v_verdict, v_delta, v_raised_to,
        CASE WHEN v_raise THEN v_raise_reason ELSE '' END,
        v_verdict_reason
    );

    RETURN ticket_board.ticket_complexity_status(p_ticket);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_audit_complexity(text, text, integer, boolean, text, text) FROM PUBLIC;

-- Keep SYRD-1036 5-arg signature intact for older callers.
CREATE OR REPLACE FUNCTION ticket_board.record_audit_complexity(
    p_ticket text,
    p_action text,
    p_needed_complexity integer,
    p_raise boolean DEFAULT false,
    p_raise_reason text DEFAULT ''
)
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.record_audit_complexity(
        p_ticket, p_action, p_needed_complexity, p_raise, p_raise_reason, '');
$$;
REVOKE ALL ON FUNCTION ticket_board.record_audit_complexity(text, text, integer, boolean, text) FROM PUBLIC;

-- Include verdict_reason on ticket_complexity_status verdicts.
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
        'allowance_bucket', nullif(u.allowance_bucket, ''), 'usage_source', u.usage_source,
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

-- Project-level complexity config with past_cases_enabled toggle (4-arg); 3-arg wrapper kept below.
CREATE OR REPLACE FUNCTION ticket_board.set_project_complexity_config(
    p_mappings jsonb,
    p_fable_enabled boolean,
    p_reason text,
    p_past_cases_enabled boolean
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_cur ticket_board.project_complexity_config%ROWTYPE;
    v_has_cur boolean := false;
    v_actor text;
    v_is_user boolean;
    v_mappings jsonb;
    v_fable boolean;
    v_past_cases boolean;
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
    v_past_cases := coalesce(p_past_cases_enabled, CASE WHEN v_has_cur THEN v_cur.past_cases_enabled ELSE true END);
    IF lower(v_mappings::text) LIKE '%fable%' AND (NOT v_fable OR NOT v_is_user) THEN
        RAISE EXCEPTION 'only the User may map Fable models, and fable_enabled must be true'
            USING ERRCODE = '42501';
    END IF;

    INSERT INTO ticket_board.project_complexity_config (
        singleton, mappings, fable_enabled, past_cases_enabled, updated_by, updated_reason, updated_at
    ) VALUES (
        true, v_mappings, v_fable, v_past_cases, v_actor, v_reason, clock_timestamp()
    )
    ON CONFLICT (singleton) DO UPDATE
       SET mappings = EXCLUDED.mappings,
           fable_enabled = EXCLUDED.fable_enabled,
           past_cases_enabled = EXCLUDED.past_cases_enabled,
           updated_by = EXCLUDED.updated_by,
           updated_reason = EXCLUDED.updated_reason,
           updated_at = EXCLUDED.updated_at;

    RETURN jsonb_build_object(
        'mappings', v_mappings,
        'fable_enabled', v_fable,
        'past_cases_enabled', v_past_cases,
        'updated_by', v_actor,
        'updated_reason', v_reason
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.set_project_complexity_config(jsonb, boolean, text, boolean) FROM PUBLIC;

-- Keep SYRD-1036 3-arg signature intact for older callers.
CREATE OR REPLACE FUNCTION ticket_board.set_project_complexity_config(
    p_mappings jsonb DEFAULT NULL,
    p_fable_enabled boolean DEFAULT NULL,
    p_reason text DEFAULT ''
)
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.set_project_complexity_config(p_mappings, p_fable_enabled, p_reason, NULL);
$$;
REVOKE ALL ON FUNCTION ticket_board.set_project_complexity_config(jsonb, boolean, text) FROM PUBLIC;

-- Extend complexity_report() with past_cases_enabled in config, catalog summary, and
-- with-cases vs without-cases first-pass rate and token usage comparison.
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
               bool_and(u.total_tokens IS NOT NULL OR u.input_tokens IS NOT NULL OR u.output_tokens IS NOT NULL) AS has_tokens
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

-- Least-privilege table/function grants.
REVOKE ALL ON ticket_board.router_handoff_cases FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT SELECT ON ticket_board.router_handoff_cases TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION
            ticket_board.complexity_catalog(text, text, integer),
            ticket_board.router_similar_cases(text, integer, boolean),
            ticket_board.router_assign(text, text, text, integer, text),
            ticket_board.router_return(text, text, text),
            ticket_board.ticket_routing(text),
            ticket_board.record_audit_complexity(text, text, integer, boolean, text, text),
            ticket_board.record_audit_complexity(text, text, integer, boolean, text),
            ticket_board.set_project_complexity_config(jsonb, boolean, text, boolean),
            ticket_board.set_project_complexity_config(jsonb, boolean, text),
            ticket_board.ticket_complexity_status(text),
            ticket_board.complexity_report() TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT SELECT ON ticket_board.router_handoff_cases TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION
            ticket_board.record_router_handoff_cases(text),
            ticket_board.router_similar_cases(text, integer, boolean),
            ticket_board.complexity_catalog(text, text, integer),
            ticket_board.ticket_complexity_status(text),
            ticket_board.complexity_report() TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
