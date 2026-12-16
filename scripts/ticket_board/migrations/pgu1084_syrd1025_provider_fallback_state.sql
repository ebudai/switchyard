-- SYRD-1025 (pgu1084): ephemeral role provider fallback state, switching, cross-model flags, and commit provenance.
BEGIN;

-- Active and historical fallback state per role (SYRD-1025).
CREATE TABLE IF NOT EXISTS ticket_board.role_provider_fallbacks (
    id bigserial PRIMARY KEY,
    role text NOT NULL CHECK (btrim(role) <> ''),
    fallback_index integer NOT NULL CHECK (fallback_index >= 1),
    primary_runtime text NOT NULL,
    primary_model text NOT NULL DEFAULT '',
    primary_allowance text NOT NULL DEFAULT '',
    from_runtime text NOT NULL,
    from_model text NOT NULL DEFAULT '',
    fallback_runtime text NOT NULL,
    fallback_model text NOT NULL,
    fallback_effort text NOT NULL DEFAULT '',
    fallback_allowance text NOT NULL DEFAULT '',
    reason text NOT NULL DEFAULT 'provider_quota_hold',
    hold_id bigint REFERENCES ticket_board.provider_quota_holds(id) ON DELETE SET NULL,
    primary_hold_until timestamptz,
    switched_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    notified_director boolean NOT NULL DEFAULT false,
    ended_at timestamptz,
    end_reason text
);
CREATE UNIQUE INDEX IF NOT EXISTS role_provider_fallbacks_active_idx
    ON ticket_board.role_provider_fallbacks (role) WHERE ended_at IS NULL;

-- Per-ticket session and commit provenance (SYRD-1025 Ask 5).
CREATE TABLE IF NOT EXISTS ticket_board.ticket_role_sessions (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (btrim(role) <> ''),
    runtime text NOT NULL,
    model text NOT NULL DEFAULT '',
    model_family text NOT NULL DEFAULT '',
    provider_mode text NOT NULL DEFAULT 'primary' CHECK (provider_mode IN ('primary', 'fallback')),
    fallback_index integer,
    fallback_reason text NOT NULL DEFAULT '',
    session_id text NOT NULL DEFAULT '',
    generation bigint,
    commit_hash text,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((provider_mode = 'primary' AND fallback_index IS NULL)
           OR (provider_mode = 'fallback' AND fallback_index >= 1))
);
CREATE INDEX IF NOT EXISTS ticket_role_sessions_ticket_idx
    ON ticket_board.ticket_role_sessions (ticket_id, id);

-- Visible cross-model review independence flag (SYRD-1025 Decision 1).
CREATE TABLE IF NOT EXISTS ticket_board.ticket_cross_model_flags (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (btrim(role) <> ''),
    fallback_index integer NOT NULL CHECK (fallback_index >= 1),
    fallback_runtime text NOT NULL,
    fallback_model text NOT NULL,
    model_family text NOT NULL,
    review_stage text NOT NULL,
    review_role text NOT NULL,
    review_runtime text NOT NULL,
    review_model text NOT NULL DEFAULT '',
    flagged_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    notified_director boolean NOT NULL DEFAULT false,
    resolved_at timestamptz,
    resolved_reason text
);
CREATE UNIQUE INDEX IF NOT EXISTS ticket_cross_model_flags_open_idx
    ON ticket_board.ticket_cross_model_flags (ticket_id, role, review_role, model_family)
    WHERE resolved_at IS NULL;

-- Whether a candidate (runtime, allowance) is currently held by a safety account hold
-- or an active / fallback-switched provider quota hold window.
CREATE OR REPLACE FUNCTION ticket_board.provider_target_hold_until(
    p_runtime text, p_allowance text, p_now timestamptz)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_acct bigint;
    v_quota record;
    v_rt text := lower(btrim(coalesce(p_runtime, '')));
    v_al text := lower(btrim(coalesce(p_allowance, '')));
BEGIN
    SELECT h.id INTO v_acct
      FROM ticket_board.provider_account_holds h
     WHERE h.cleared_at IS NULL AND h.runtime = v_rt
     ORDER BY h.id DESC LIMIT 1;
    IF v_acct IS NOT NULL THEN
        RETURN jsonb_build_object('held', true, 'kind', 'account', 'hold_id', v_acct, 'until', NULL);
    END IF;
    SELECT h.id, h.deadline, h.reset_at INTO v_quota
      FROM ticket_board.provider_quota_holds h
     WHERE h.runtime = v_rt
       AND h.deadline > p_now
       AND (
           h.state = 'held'
           OR (h.state = 'ended' AND h.end_reason = 'fallback_switched')
       )
       AND (
           v_rt <> 'agy'
           OR v_al = ''
           OR lower(coalesce(h.evidence->>'limit', '')) = ''
           OR lower(coalesce(h.evidence->>'limit', '')) = v_al
       )
     ORDER BY h.deadline DESC, h.id DESC
     LIMIT 1;
    IF v_quota.id IS NOT NULL THEN
        RETURN jsonb_build_object('held', true, 'kind', 'quota', 'hold_id', v_quota.id,
                                  'until', v_quota.deadline, 'reset_at', v_quota.reset_at);
    END IF;
    RETURN jsonb_build_object('held', false);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.provider_target_hold_until(text, text, timestamptz) FROM PUBLIC;

-- Flag a ticket and notify the Director once when a fallback's model family matches
-- any applicable review role's model family (SYRD-1025 Decision 1).
CREATE OR REPLACE FUNCTION ticket_board.check_ticket_cross_model_fallback(
    p_ticket text, p_role text, p_fallback_index integer, p_fallback_runtime text, p_fallback_model text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_family text := ticket_board.model_family(p_fallback_runtime, p_fallback_model);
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
    IF v_family = '' OR p_fallback_index IS NULL OR p_fallback_index < 1 THEN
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
                    review_stage, review_role, review_runtime, review_model
                ) VALUES (
                    p_ticket, p_role, p_fallback_index, p_fallback_runtime, p_fallback_model, v_family,
                    v_stage->>'name', v_owner, v_rev_rt, coalesce(v_rev_model, '')
                )
                ON CONFLICT DO NOTHING
                RETURNING id INTO v_flag_id;
                IF v_flag_id IS NOT NULL THEN
                    v_key := format('cross-model-fallback:%s:%s:%s:%s', p_ticket, p_role, v_owner, v_family);
                    v_msg := format(
                        'Cross-model review flag on %s (%s): %s is running on fallback %s (%s / %s, family %s), '
                        'which matches review role %s (%s%s, stage %s). Reassign the review if cross-model '
                        'independence is needed.',
                        p_ticket, v_ticket.title, p_role, p_fallback_index, p_fallback_runtime, p_fallback_model,
                        v_family, v_owner, v_rev_rt,
                        CASE WHEN coalesce(v_rev_model, '') <> '' THEN ' / ' || v_rev_model ELSE '' END,
                        v_stage->>'name');
                    PERFORM ticket_board.enqueue_notification(
                        p_ticket, 'ticket_update', 'director', v_msg,
                        jsonb_build_object('kind', 'cross_model_fallback', 'id', p_ticket, 'role', p_role,
                                           'fallback_index', p_fallback_index, 'fallback_runtime', p_fallback_runtime,
                                           'fallback_model', p_fallback_model, 'model_family', v_family,
                                           'review_stage', v_stage->>'name', 'review_role', v_owner,
                                           'review_runtime', v_rev_rt, 'review_model', coalesce(v_rev_model, ''),
                                           'target_role', 'director', 'message', v_msg),
                        v_key);
                    UPDATE ticket_board.ticket_cross_model_flags SET notified_director = true WHERE id = v_flag_id;
                    v_flagged := v_flagged || jsonb_build_array(jsonb_build_object(
                        'id', v_flag_id, 'review_stage', v_stage->>'name', 'review_role', v_owner,
                        'model_family', v_family));
                END IF;
            END IF;
        END LOOP;
    END LOOP;
    RETURN jsonb_build_object('flagged', jsonb_array_length(v_flagged) > 0, 'flags', v_flagged);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.check_ticket_cross_model_fallback(text, text, integer, text, text) FROM PUBLIC;

-- Record a role's session/model entry on a ticket (and commit provenance if given).
CREATE OR REPLACE FUNCTION ticket_board.note_ticket_role_session(
    p_ticket text, p_role text, p_runtime text, p_model text, p_session_id text,
    p_generation bigint, p_commit_hash text DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_fb ticket_board.role_provider_fallbacks%ROWTYPE;
    v_mode text := 'primary';
    v_fb_idx integer := NULL;
    v_fb_reason text := '';
    v_rt text := lower(btrim(coalesce(p_runtime, '')));
    v_model text := btrim(coalesce(p_model, ''));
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
    IF FOUND
       AND v_last.runtime = v_rt
       AND v_last.model = v_model
       AND v_last.provider_mode = v_mode
       AND v_last.fallback_index IS NOT DISTINCT FROM v_fb_idx
       AND (v_session = '' OR v_last.session_id = '' OR v_last.session_id = v_session) THEN
        UPDATE ticket_board.ticket_role_sessions
           SET session_id = CASE WHEN v_session <> '' THEN v_session ELSE session_id END,
               generation = coalesce(p_generation, generation),
               commit_hash = coalesce(v_commit, commit_hash),
               updated_at = clock_timestamp()
         WHERE id = v_last.id;
        v_id := v_last.id;
    ELSE
        INSERT INTO ticket_board.ticket_role_sessions (
            ticket_id, role, runtime, model, model_family, provider_mode, fallback_index,
            fallback_reason, session_id, generation, commit_hash
        ) VALUES (
            p_ticket, p_role, v_rt, v_model, v_family, v_mode, v_fb_idx,
            v_fb_reason, v_session, p_generation, v_commit
        ) RETURNING id INTO v_id;
    END IF;
    IF v_mode = 'fallback' THEN
        v_cross := ticket_board.check_ticket_cross_model_fallback(p_ticket, p_role, v_fb_idx, v_rt, v_model);
    END IF;
    RETURN jsonb_build_object('recorded', true, 'id', v_id, 'provider_mode', v_mode,
                              'fallback_index', v_fb_idx, 'runtime', v_rt, 'model', v_model,
                              'model_family', v_family, 'cross_model', v_cross);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text) FROM PUBLIC;

-- Capture commit provenance automatically whenever commit_hash is written on a ticket.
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
       AND v_last.model = v_model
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

DROP TRIGGER IF EXISTS tickets_record_commit_provenance ON ticket_board.tickets;
CREATE TRIGGER tickets_record_commit_provenance
    AFTER UPDATE OF commit_hash ON ticket_board.tickets
    FOR EACH ROW
    EXECUTE FUNCTION ticket_board.record_ticket_commit_provenance();

-- Record a completed switch of an ephemeral role onto a declared fallback (SYRD-1025 Ask 3).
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
    v_prev ticket_board.role_provider_fallbacks%ROWTYPE;
    v_id bigint;
    v_until timestamptz := p_until;
    v_hold ticket_board.provider_quota_holds%ROWTYPE;
    v_anchor text;
    v_msg text;
    v_in_flight record;
    v_handoff_tickets text[] := ARRAY[]::text[];
    v_reg ticket_board.role_runtime_assignments%ROWTYPE;
    v_primary_al text := ticket_board.provider_allowance(p_primary_runtime, p_primary_model);
    v_fallback_al text := ticket_board.provider_allowance(p_fallback_runtime, p_fallback_model);
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_role_fallback_switch');
    SELECT definition INTO v_role_def FROM ticket_board.workflow_roles WHERE name = p_role;
    IF v_role_def IS NULL OR NOT coalesce((v_role_def->>'ephemeral')::boolean, false) THEN
        RAISE EXCEPTION 'role % is not an ephemeral role', p_role;
    END IF;
    IF p_hold_id IS NOT NULL THEN
        SELECT * INTO v_hold FROM ticket_board.provider_quota_holds h WHERE h.id = p_hold_id FOR UPDATE;
        IF FOUND THEN
            IF v_until IS NULL THEN v_until := v_hold.deadline; END IF;
            IF v_hold.state IN ('held', 'released') THEN
                PERFORM ticket_board.end_provider_hold(v_hold.id, 'fallback_switched');
            END IF;
        END IF;
    END IF;
    -- End any other held/released quota hold for this role as fallback_switched so deliveries
    -- to the fresh fallback pane are not blocked while keeping the deadline window intact.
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

    -- Wake any notifications that were delayed by provider_quota_hold for this role.
    UPDATE ticket_board.ticket_notification_queue q
       SET next_attempt_at = clock_timestamp()
     WHERE q.target_role = p_role
       AND q.dead_lettered_at IS NULL
       AND q.last_error LIKE 'provider_quota_hold%';

    -- Notify the Director once: which role, from what to what, and until when.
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
REVOKE ALL ON FUNCTION ticket_board.record_role_fallback_switch(text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text) FROM PUBLIC;

-- End an active fallback when the role returns to primary (SYRD-1025 Ask 4).
CREATE OR REPLACE FUNCTION ticket_board.end_role_fallback(
    p_role text, p_reason text DEFAULT 'primary_hold_cleared', p_notify boolean DEFAULT true)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_cur ticket_board.role_provider_fallbacks%ROWTYPE;
    v_anchor text;
    v_msg text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('end_role_fallback');
    SELECT * INTO v_cur FROM ticket_board.role_provider_fallbacks f
     WHERE f.role = p_role AND f.ended_at IS NULL FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ended', false, 'role', p_role);
    END IF;
    UPDATE ticket_board.role_provider_fallbacks
       SET ended_at = clock_timestamp(),
           end_reason = coalesce(nullif(btrim(p_reason), ''), 'primary_hold_cleared')
     WHERE id = v_cur.id;
    IF p_notify THEN
        v_anchor := coalesce(ticket_board.provider_hold_anchor(p_role), ticket_board.director_notice_anchor());
        IF v_anchor IS NOT NULL THEN
            v_msg := format('%s returned from fallback %s (%s / %s) to primary (%s%s): %s.',
                            p_role, v_cur.fallback_index, v_cur.fallback_runtime, v_cur.fallback_model,
                            v_cur.primary_runtime,
                            CASE WHEN v_cur.primary_model <> '' THEN ' / ' || v_cur.primary_model ELSE '' END,
                            coalesce(nullif(btrim(p_reason), ''), 'primary_hold_cleared'));
            PERFORM ticket_board.enqueue_notification(
                v_anchor, 'ticket_update', 'director', v_msg,
                jsonb_build_object('kind', 'provider_fallback_return', 'id', v_anchor, 'role', p_role,
                                   'fallback_id', v_cur.id, 'primary_runtime', v_cur.primary_runtime,
                                   'primary_model', v_cur.primary_model, 'target_role', 'director',
                                   'message', v_msg),
                format('provider-fallback-return:%s', v_cur.id));
        END IF;
    END IF;
    RETURN jsonb_build_object('ended', true, 'id', v_cur.id, 'role', p_role,
                              'end_reason', coalesce(nullif(btrim(p_reason), ''), 'primary_hold_cleared'));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.end_role_fallback(text, text, boolean) FROM PUBLIC;

-- Clearing a provider hold also clears a fallback_switched primary hold window so
-- the role can return to primary on its next fresh session.
CREATE OR REPLACE FUNCTION ticket_board.clear_provider_hold(p_role text, p_reason text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE actor text; cur ticket_board.provider_quota_holds;
BEGIN
    PERFORM ticket_board.require_actor(ARRAY['director'], 'set_manually_controlled');
    actor := ticket_board.current_app_actor();
    IF btrim(coalesce(p_reason, '')) = '' THEN RAISE EXCEPTION 'clearing a provider hold needs a reason'; END IF;
    SELECT * INTO cur FROM ticket_board.provider_quota_holds h
     WHERE h.role = p_role AND h.state IN ('held', 'released') FOR UPDATE;
    IF cur.id IS NOT NULL THEN
        PERFORM ticket_board.end_provider_hold(cur.id, 'cleared: ' || btrim(p_reason), actor);
        UPDATE ticket_board.provider_quota_holds h
           SET end_reason = 'cleared: ' || btrim(p_reason),
               history = h.history || jsonb_build_array(jsonb_build_object(
                   'at', clock_timestamp(), 'event', 'cleared', 'reason', 'cleared: ' || btrim(p_reason), 'by', actor))
         WHERE h.role = p_role AND h.state = 'ended' AND h.end_reason = 'fallback_switched'
           AND h.deadline > clock_timestamp();
        SELECT * INTO cur FROM ticket_board.provider_quota_holds h WHERE h.id = cur.id;
        RETURN to_jsonb(cur);
    END IF;
    SELECT * INTO cur FROM ticket_board.provider_quota_holds h
     WHERE h.role = p_role AND h.state = 'ended' AND h.end_reason = 'fallback_switched'
       AND h.deadline > clock_timestamp()
     ORDER BY h.id DESC LIMIT 1 FOR UPDATE;
    IF cur.id IS NULL THEN
        RAISE EXCEPTION 'role % has no provider quota hold', p_role;
    END IF;
    UPDATE ticket_board.provider_quota_holds h
       SET end_reason = 'cleared: ' || btrim(p_reason),
           history = h.history || jsonb_build_array(jsonb_build_object(
               'at', clock_timestamp(), 'event', 'cleared', 'reason', 'cleared: ' || btrim(p_reason), 'by', actor))
     WHERE h.role = p_role AND h.state = 'ended' AND h.end_reason = 'fallback_switched'
       AND h.deadline > clock_timestamp();
    SELECT * INTO cur FROM ticket_board.provider_quota_holds h WHERE h.id = cur.id;
    RETURN to_jsonb(cur);
END;
$$;

-- Read-only status of every active runtime role's actual provider/model and active fallbacks (SYRD-1025 Ask 5).
CREATE OR REPLACE FUNCTION ticket_board.provider_fallback_status(p_now timestamptz)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_health jsonb;
BEGIN
    SELECT h.panes INTO v_health FROM ticket_board.listener_health h WHERE h.singleton;
    RETURN jsonb_build_object(
        'roles', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'role', r.name,
                'ephemeral', coalesce((r.definition->>'ephemeral')::boolean, false),
                'primary_runtime', coalesce(fb.primary_runtime, r.definition->>'runtime'),
                'primary_model', coalesce(nullif(fb.primary_model, ''), CASE WHEN fb.id IS NULL THEN coalesce(v_health -> r.name ->> 'model', '') ELSE '' END),
                'active_runtime', coalesce(fb.fallback_runtime, a.runtime, r.definition->>'runtime'),
                'active_model', coalesce(fb.fallback_model, nullif(v_health -> r.name ->> 'model', ''), ''),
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
                'from_runtime', fb.from_runtime, 'from_model', fb.from_model,
                'fallback_runtime', fb.fallback_runtime, 'fallback_model', fb.fallback_model,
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

-- Read-only per-ticket session record, commit provenance, and cross-model review flags (SYRD-1025).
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
        'model_family', s.model_family, 'provider_mode', s.provider_mode,
        'fallback_index', s.fallback_index, 'fallback_reason', s.fallback_reason,
        'session_id', s.session_id, 'commit_hash', s.commit_hash,
        'recorded_at', s.recorded_at, 'updated_at', s.updated_at
    ) ORDER BY s.id), '[]'::jsonb) INTO v_sessions
      FROM ticket_board.ticket_role_sessions s
     WHERE s.ticket_id = p_ticket;

    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'id', f.id, 'role', f.role, 'fallback_index', f.fallback_index,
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
            'model', s.model, 'model_family', s.model_family, 'provider_mode', s.provider_mode,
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

REVOKE ALL ON ticket_board.role_provider_fallbacks FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.role_provider_fallbacks_id_seq FROM PUBLIC;
REVOKE ALL ON ticket_board.ticket_role_sessions FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_role_sessions_id_seq FROM PUBLIC;
REVOKE ALL ON ticket_board.ticket_cross_model_flags FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_cross_model_flags_id_seq FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT SELECT ON ticket_board.role_provider_fallbacks, ticket_board.ticket_role_sessions,
            ticket_board.ticket_cross_model_flags TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION ticket_board.model_family(text, text),
            ticket_board.provider_allowance(text, text),
            ticket_board.role_allows_runtime(jsonb, text),
            ticket_board.provider_target_hold_until(text, text, timestamptz),
            ticket_board.provider_fallback_status(timestamptz),
            ticket_board.ticket_provider_record(text) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT SELECT ON ticket_board.role_provider_fallbacks, ticket_board.ticket_role_sessions,
            ticket_board.ticket_cross_model_flags TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION ticket_board.model_family(text, text),
            ticket_board.provider_allowance(text, text),
            ticket_board.role_allows_runtime(jsonb, text),
            ticket_board.provider_target_hold_until(text, text, timestamptz),
            ticket_board.check_ticket_cross_model_fallback(text, text, integer, text, text),
            ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text),
            ticket_board.record_role_fallback_switch(text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text),
            ticket_board.end_role_fallback(text, text, boolean),
            ticket_board.provider_fallback_status(timestamptz),
            ticket_board.ticket_provider_record(text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
