-- SYRD-1148: a role moved to its fallback keeps the hold on the provider it left.
--
-- A switch starts the new pane first and is recorded a few seconds later. In between, a listener pass saw the role on
-- another CLI and ended its hold as `reassigned`, so nothing knew any more that the provider was out of quota, and the
-- role went back to it at its next ticket. Now:
--   * reconcile_provider_quota_holds leaves alone the hold of a role the listener says it is moving;
--   * record_role_fallback_switch corrects a hold that was ended that way first, by an older listener for one;
--   * hold_outlives_switch is the one rule for what such a hold still holds. The API credits stay held until the refill
--     probe has had an answer, also when the role has since moved on to a further fallback;
--   * holds already lost this way are put right below.
-- schema.sql carries the same functions.

BEGIN;

-- SYRD-1148: whether an ended hold still keeps its role off the provider that refused it: a fallback switch ended it, and
-- its deadline is ahead. For the API credits a deadline is only the next check, so while the role is on a fallback from
-- them such a hold counts until the refill probe has had an answer (resolve_api_credits_hold).
CREATE OR REPLACE FUNCTION ticket_board.hold_outlives_switch(p_hold ticket_board.provider_quota_holds, p_now timestamptz)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT p_hold.state = 'ended' AND p_hold.end_reason = 'fallback_switched' AND (
        p_hold.deadline > p_now
        OR (lower(coalesce(p_hold.evidence->>'limit', '')) = 'anthropic_api_credits'
            AND EXISTS (SELECT FROM ticket_board.role_provider_fallbacks fb
                         WHERE fb.role = p_hold.role AND fb.ended_at IS NULL
                           AND fb.primary_allowance = 'anthropic_api_credits')));
$$;
REVOKE ALL ON FUNCTION ticket_board.hold_outlives_switch(ticket_board.provider_quota_holds, timestamptz) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.reconcile_provider_quota_holds(p_facts jsonb, p_now timestamptz)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    hold ticket_board.provider_quota_holds;
    reg ticket_board.role_runtime_assignments;
    facts jsonb;
    normal_end timestamptz;
    anchor text;
    ended integer := 0;
    released integer := 0;
    rechecks integer := 0;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('reconcile_provider_quota_holds');
    FOR hold IN SELECT * FROM ticket_board.provider_quota_holds h WHERE h.state IN ('held', 'released') ORDER BY h.id FOR UPDATE LOOP
        SELECT * INTO reg FROM ticket_board.role_runtime_assignments a WHERE a.role = hold.role;
        facts := coalesce(p_facts -> hold.role, '{}'::jsonb);
        normal_end := nullif(facts->>'normal_end_at', '')::timestamptz;
        -- SYRD-1148: a role the board is moving to or from a fallback, or starting again after such a move, already has
        -- another pane. Its hold stands until that is recorded, which ends it as `fallback_switched`. Nothing waits for its
        -- release: past its deadline it holds nothing, and the next pass after the move settles it.
        IF coalesce((facts->>'moving')::boolean, false) THEN CONTINUE; END IF;
        IF reg.role IS NULL OR reg.runtime IS DISTINCT FROM hold.runtime THEN
            PERFORM ticket_board.end_provider_hold(hold.id, 'reassigned'); ended := ended + 1; CONTINUE;
        END IF;
        IF reg.generation <> hold.generation OR reg.process_pid IS DISTINCT FROM hold.pid
           OR reg.process_start_time IS DISTINCT FROM hold.process_start THEN
            PERFORM ticket_board.end_provider_hold(hold.id, 'replaced'); ended := ended + 1; CONTINUE;
        END IF;
        IF coalesce(facts->>'session', '') <> '' AND hold.provider_session <> '' AND facts->>'session' <> hold.provider_session THEN
            PERFORM ticket_board.end_provider_hold(hold.id, 'new_session'); ended := ended + 1; CONTINUE;
        END IF;
        IF normal_end IS NOT NULL AND normal_end > greatest(hold.evidence_at, coalesce(hold.released_at, hold.evidence_at)) THEN
            PERFORM ticket_board.end_provider_hold(hold.id, 'recovered'); ended := ended + 1; CONTINUE;
        END IF;
        IF hold.state = 'held' AND hold.deadline <= p_now THEN
            released := released + 1;
            rechecks := rechecks + CASE WHEN ticket_board.release_provider_hold(hold.id, clock_timestamp()) THEN 1 ELSE 0 END;
            CONTINUE;
        END IF;
        -- A release nobody answered is history after a day.
        IF hold.state = 'released' AND hold.released_at < p_now - interval '1 day' THEN
            PERFORM ticket_board.end_provider_hold(hold.id, 'lapsed'); ended := ended + 1;
        END IF;
    END LOOP;
    RETURN jsonb_build_object('ended', ended, 'released', released, 'rechecks', rechecks);
END;
$$;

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
         WHERE ((h.state = 'held' AND h.deadline > p_now) OR ticket_board.hold_outlives_switch(h, p_now))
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
           -- SYRD-1091: spent free OpenRouter requests hold neither a local nor a paid Hermes model.
           AND (v_rt <> 'hermes' OR lower(coalesce(h.evidence->>'limit', '')) = v_al)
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
         WHERE h.role = p_role AND ticket_board.hold_outlives_switch(h, clock_timestamp());
        SELECT * INTO cur FROM ticket_board.provider_quota_holds h WHERE h.id = cur.id;
        RETURN to_jsonb(cur);
    END IF;
    SELECT * INTO cur FROM ticket_board.provider_quota_holds h
     WHERE h.role = p_role AND ticket_board.hold_outlives_switch(h, clock_timestamp())
     ORDER BY h.id DESC LIMIT 1 FOR UPDATE;
    IF cur.id IS NULL THEN
        RAISE EXCEPTION 'role % has no provider quota hold', p_role;
    END IF;
    UPDATE ticket_board.provider_quota_holds h
       SET end_reason = 'cleared: ' || btrim(p_reason),
           history = h.history || jsonb_build_array(jsonb_build_object(
               'at', clock_timestamp(), 'event', 'cleared', 'reason', 'cleared: ' || btrim(p_reason), 'by', actor))
     WHERE h.role = p_role AND ticket_board.hold_outlives_switch(h, clock_timestamp());
    SELECT * INTO cur FROM ticket_board.provider_quota_holds h WHERE h.id = cur.id;
    RETURN to_jsonb(cur);
END;
$$;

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
               OR ticket_board.hold_outlives_switch(h, v_now)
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
           OR ticket_board.hold_outlives_switch(h, v_now - interval '1 day')
       );
    GET DIAGNOSTICS v_count = ROW_COUNT;
    UPDATE ticket_board.role_provider_fallbacks fb
       SET primary_hold_until = greatest(coalesce(fb.primary_hold_until, v_next), v_next)
     WHERE fb.ended_at IS NULL
       AND fb.primary_allowance = 'anthropic_api_credits';
    RETURN v_count;
END;
$$;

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
            ELSIF v_hold.end_reason IN ('reassigned', 'replaced', 'new_session') THEN
                -- SYRD-1148: ended on seeing the new pane, before this was recorded. It was this switch.
                UPDATE ticket_board.provider_quota_holds h
                   SET end_reason = 'fallback_switched',
                       history = h.history || jsonb_build_array(jsonb_build_object(
                           'at', clock_timestamp(), 'event', 'corrected', 'reason', 'fallback_switched', 'was', h.end_reason))
                 WHERE h.id = v_hold.id;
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

-- The holds behind each fallback a role is on now: of its active switch, and of those before it since the role was last on
-- its primary. One that is over stays as it is, except for the API credits, which only the refill probe can clear.
UPDATE ticket_board.provider_quota_holds h
   SET end_reason = 'fallback_switched',
       history = h.history || jsonb_build_array(jsonb_build_object(
           'at', clock_timestamp(), 'event', 'corrected', 'reason', 'fallback_switched', 'was', h.end_reason, 'by', 'pgu1112'))
 WHERE h.state = 'ended' AND h.end_reason IN ('reassigned', 'replaced', 'new_session')
   AND EXISTS (
       SELECT FROM ticket_board.role_provider_fallbacks f
         JOIN ticket_board.role_provider_fallbacks now_on ON now_on.role = f.role AND now_on.ended_at IS NULL
        WHERE f.hold_id = h.id AND f.role = h.role
          AND NOT EXISTS (SELECT FROM ticket_board.role_provider_fallbacks back
                           WHERE back.role = f.role AND back.id >= f.id AND back.ended_at IS NOT NULL
                             AND back.end_reason IS DISTINCT FROM 'switched_to_next_fallback')
          AND (h.deadline > clock_timestamp()
               OR (now_on.primary_allowance = 'anthropic_api_credits'
                   AND lower(coalesce(h.evidence->>'limit', '')) = 'anthropic_api_credits')));

COMMIT;
