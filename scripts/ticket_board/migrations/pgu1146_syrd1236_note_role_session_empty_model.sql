-- SYRD-1236: when a fallback pane is noted before the switch is recorded (so
-- its model is still empty), filling in the model on the follow-up call updates
-- that same hand-over row instead of inserting a duplicate round.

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
    -- A fallback pane can be given its ticket before the switch to it is recorded. The row then says it ran on the primary,
    -- though that is another CLI: it is the same hand-over, not one more round (SYRD-1161).
    IF FOUND AND v_mode = 'fallback' AND v_last.provider_mode = 'primary' AND v_last.runtime = v_rt
       AND v_fb.primary_runtime <> v_rt AND v_last.recorded_at > v_fb.switched_at - interval '1 minute' THEN
        UPDATE ticket_board.ticket_role_sessions
           SET provider_mode = v_mode, fallback_index = v_fb_idx, fallback_reason = v_fb_reason,
               model = CASE WHEN model = '' AND v_model <> '' THEN v_model ELSE model END,
               model_family = CASE WHEN model = '' AND v_model <> '' THEN v_family ELSE model_family END
         WHERE id = v_last.id RETURNING * INTO v_last;
    END IF;
    IF v_last.id IS NOT NULL AND NOT coalesce(p_new_round, false)
       AND v_last.runtime = v_rt
       AND (v_last.model = v_model OR v_last.model = '' OR v_model = '')
       AND v_last.provider_mode = v_mode
       AND v_last.fallback_index IS NOT DISTINCT FROM v_fb_idx
       AND (v_session = '' OR v_last.session_id = '' OR v_last.session_id = v_session) THEN
        UPDATE ticket_board.ticket_role_sessions
           SET model = CASE WHEN model = '' AND v_model <> '' THEN v_model ELSE model END,
               model_family = CASE WHEN model = '' AND v_model <> '' THEN v_family ELSE model_family END,
               session_id = CASE WHEN v_session <> '' THEN v_session ELSE session_id END,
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
            fallback_index, fallback_reason, session_id, generation, commit_hash, handed_at
        ) VALUES (
            p_ticket, p_role, v_rt, v_model, v_effort, p_complexity, v_family, v_mode,
            v_fb_idx, v_fb_reason, v_session, p_generation, v_commit,
            'infinity'  -- not given to the pane yet: record_role_session_handed says when it is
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
