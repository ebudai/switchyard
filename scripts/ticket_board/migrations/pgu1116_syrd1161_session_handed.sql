-- SYRD-1161: a ticket's use is counted from when its role was given it, and a commit names the model that made it.
--
-- A session row was written when a pane was cleared, relaunched or moved to a fallback, and a fallback switch wrote one for
-- every ticket the role held, queued ones too. Each looked like a round: it ended the round of the ticket really under way and
-- took its use. Now a row says when its ticket was given to the pane, and until then it is no round.
-- Older rows have no such time. The listener looks for it in the transcripts, a few rows a pass.
-- schema.sql carries the same.

BEGIN;

-- SYRD-1161: when the role's pane was given the ticket. A row can be written before that: the pane is cleared, relaunched or
-- moved to a fallback for a ticket that then waits, or goes to another role. Such a row says 'infinity' until the hand-over
-- is delivered. NULL is a row from before this was recorded, or one the commit record added.
ALTER TABLE ticket_board.ticket_role_sessions
    ADD COLUMN IF NOT EXISTS handed_at timestamptz;

-- Whether the row is a round: not when its ticket was never given to the pane.
CREATE OR REPLACE FUNCTION ticket_board.role_session_given(p_handed_at timestamptz)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT p_handed_at IS DISTINCT FROM 'infinity'::timestamptz;
$$;
REVOKE ALL ON FUNCTION ticket_board.role_session_given(timestamptz) FROM PUBLIC;

-- When its work began.
CREATE OR REPLACE FUNCTION ticket_board.role_session_began(p_handed_at timestamptz, p_recorded_at timestamptz)
RETURNS timestamptz LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN p_handed_at < 'infinity'::timestamptz THEN p_handed_at ELSE p_recorded_at END;
$$;
REVOKE ALL ON FUNCTION ticket_board.role_session_began(timestamptz, timestamptz) FROM PUBLIC;

-- The listener says when it delivered a row's ticket, or what it found of an older row in the pane's transcripts: when the
-- ticket was given, and in which conversation; or, with no time, that it never was. A delivery already recorded stands.
-- What was counted for the row before was another round's too: it is read again, and is not the ticket's at all where the
-- ticket was never given.
CREATE OR REPLACE FUNCTION ticket_board.record_role_session_handed(p_id bigint, p_at timestamptz, p_session_id text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_row ticket_board.ticket_role_sessions%ROWTYPE;
    v_round integer;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_role_session_handed');
    UPDATE ticket_board.ticket_role_sessions
       SET handed_at = coalesce(p_at, 'infinity'::timestamptz),
           session_id = coalesce(nullif(btrim(coalesce(p_session_id, '')), ''), session_id)
     WHERE id = p_id AND (handed_at IS NULL OR handed_at = 'infinity'::timestamptz)
     RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    SELECT count(*) INTO v_round FROM ticket_board.ticket_role_sessions s
     WHERE s.ticket_id = v_row.ticket_id AND s.role = v_row.role AND s.id <= v_row.id;
    IF p_at IS NULL THEN
        DELETE FROM ticket_board.ticket_token_usage u
         WHERE u.ticket_id = v_row.ticket_id AND u.role = v_row.role AND u.round = v_round;
    ELSE
        UPDATE ticket_board.ticket_token_usage u
           SET input_tokens = NULL, cached_input_tokens = NULL, cache_write_tokens = NULL, output_tokens = NULL,
               reasoning_tokens = NULL, total_tokens = NULL, model_calls = NULL, models = NULL, usage_source = 'unknown',
               updated_at = clock_timestamp()
         WHERE u.ticket_id = v_row.ticket_id AND u.role = v_row.role AND u.round = v_round AND u.usage_source <> 'allowance';
    END IF;
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_role_session_handed(bigint, timestamptz, text) FROM PUBLIC;

-- The model and effort a commit was made with, where its row named another or no effort: the transcript says.
CREATE OR REPLACE FUNCTION ticket_board.record_role_session_model(p_id bigint, p_model text, p_effort text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_role_session_model');
    UPDATE ticket_board.ticket_role_sessions
       SET model = btrim(p_model), effort = btrim(coalesce(p_effort, '')),
           model_family = ticket_board.model_family(runtime, btrim(p_model))
     WHERE id = p_id AND commit_hash IS NOT NULL AND effort = '' AND btrim(coalesce(p_model, '')) <> '';
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_role_session_model(bigint, text, text) FROM PUBLIC;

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
           SET provider_mode = v_mode, fallback_index = v_fb_idx, fallback_reason = v_fb_reason
         WHERE id = v_last.id RETURNING * INTO v_last;
    END IF;
    IF v_last.id IS NOT NULL AND NOT coalesce(p_new_round, false)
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

CREATE OR REPLACE FUNCTION ticket_board.record_ticket_commit_provenance()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := coalesce(nullif(current_setting('ticket_board.workflow_actor', true), ''),
                             ticket_board.current_app_actor());
    v_role text;
    v_fb ticket_board.role_provider_fallbacks%ROWTYPE;
    v_reg ticket_board.role_runtime_assignments%ROWTYPE;
    v_rt text := '';
    v_model text := '';
    v_effort text := '';
    v_live jsonb;
    v_same boolean;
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
    IF v_fb.id IS NOT NULL AND (v_reg.runtime IS NULL OR v_reg.runtime = v_fb.fallback_runtime) THEN
        v_mode := 'fallback';
        v_fb_idx := v_fb.fallback_index;
        v_fb_reason := v_fb.reason;
        v_rt := v_fb.fallback_runtime;
    ELSE
        SELECT coalesce(v_reg.runtime, r.definition->>'runtime', '') INTO v_rt
          FROM ticket_board.workflow_roles r WHERE r.name = v_role;
    END IF;
    SELECT * INTO v_last FROM ticket_board.ticket_role_sessions s
     WHERE s.ticket_id = NEW.id AND s.role = v_role
     ORDER BY s.id DESC LIMIT 1;
    v_same := FOUND;
    -- What the listener saw in the pane, unless the role was moved or handed the ticket after that. Recorded by somebody else,
    -- the commit may be older than what the pane does now.
    SELECT CASE WHEN h.panes -> v_role ->> 'process_live' = 'true' THEN h.panes -> v_role END INTO v_live
      FROM ticket_board.listener_health h
     WHERE h.singleton AND v_role = v_actor AND h.published_at > greatest(clock_timestamp() - interval '2 minutes', v_last.recorded_at, v_fb.switched_at);
    v_same := v_same AND v_last.runtime = v_rt AND v_last.provider_mode = v_mode
              AND v_last.fallback_index IS NOT DISTINCT FROM v_fb_idx;
    -- What made the commit (SYRD-1161): what the listener sees running in the pane, else what the role was handed the ticket
    -- with. The fallback's own entry comes last: a ticket's level can start the fallback on another model.
    v_model := coalesce(nullif(v_live ->> 'model', ''), CASE WHEN v_same THEN nullif(v_last.model, '') END,
                        v_fb.fallback_model, '');
    IF v_mode = 'primary' AND NOT v_same THEN v_model := coalesce(v_live ->> 'model', ''); END IF;
    v_effort := coalesce(nullif(v_live ->> 'effort', ''),
                         CASE WHEN v_same AND v_last.model IN ('', v_model) THEN nullif(v_last.effort, '') END,
                         CASE WHEN v_mode = 'fallback' AND v_model = v_fb.fallback_model THEN v_fb.fallback_effort END, '');
    v_family := ticket_board.model_family(v_rt, v_model);
    -- A row whose ticket the pane was never seen to be given is not what the commit was made in.
    IF v_same AND ticket_board.role_session_given(v_last.handed_at)
       AND (v_model = '' OR v_last.model IN ('', v_model)) AND (v_effort = '' OR v_last.effort IN ('', v_effort)) THEN
        UPDATE ticket_board.ticket_role_sessions
           SET commit_hash = NEW.commit_hash, updated_at = clock_timestamp(),
               model = coalesce(nullif(model, ''), v_model), effort = coalesce(nullif(effort, ''), v_effort),
               model_family = coalesce(nullif(model_family, ''), v_family)
         WHERE id = v_last.id;
    ELSE
        INSERT INTO ticket_board.ticket_role_sessions (
            ticket_id, role, runtime, model, effort, model_family, provider_mode, fallback_index,
            fallback_reason, generation, commit_hash
        ) VALUES (
            NEW.id, v_role, v_rt, v_model, v_effort, v_family, v_mode, v_fb_idx,
            v_fb_reason, v_reg.generation, NEW.commit_hash
        );
    END IF;
    IF v_mode = 'fallback' THEN
        PERFORM ticket_board.check_ticket_cross_model_fallback(NEW.id, v_role, v_fb_idx, v_rt, v_model);
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.note_listener_health(p_pid integer, p_process_started_at timestamptz,
                                                             p_connected_at timestamptz, p_build_id text,
                                                             p_panes jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_panes jsonb := '{}'::jsonb;
    item record;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_listener_health');
    IF jsonb_typeof(p_panes) = 'object' THEN
        FOR item IN SELECT r.name, p_panes -> r.name AS seen FROM ticket_board.workflow_roles r
                     WHERE jsonb_typeof(p_panes -> r.name) = 'object' LOOP
            v_panes := v_panes || jsonb_build_object(item.name, jsonb_build_object(
                'pane_up', CASE WHEN jsonb_typeof(item.seen -> 'pane_up') = 'boolean' THEN item.seen -> 'pane_up' END,
                'process_live', CASE WHEN jsonb_typeof(item.seen -> 'process_live') = 'boolean'
                                     THEN item.seen -> 'process_live' END,
                'model', CASE WHEN item.seen ->> 'model' ~ '^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,79}$'
                              THEN item.seen ->> 'model' END,
                'effort', CASE WHEN item.seen ->> 'effort' ~ '^[A-Za-z][A-Za-z0-9_-]{0,19}$' THEN item.seen ->> 'effort' END));
        END LOOP;
    END IF;
    INSERT INTO ticket_board.listener_health AS h (singleton, pid, process_started_at, connected_at, build_id, panes,
                                                   published_at)
    VALUES (true, p_pid, p_process_started_at, p_connected_at,
            CASE WHEN p_build_id ~ '^[A-Za-z0-9._:+-]{1,80}$' THEN p_build_id ELSE '' END, v_panes, clock_timestamp())
    ON CONFLICT (singleton) DO UPDATE
       SET pid = EXCLUDED.pid, process_started_at = EXCLUDED.process_started_at,
           connected_at = EXCLUDED.connected_at, build_id = EXCLUDED.build_id, panes = EXCLUDED.panes,
           published_at = EXCLUDED.published_at;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.review_trial_facts()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_auditors text[];
    v_tokens_since timestamptz;
    v_trials jsonb;
    v_tickets jsonb;
BEGIN
    PERFORM ticket_board.require_review_trial_actor();
    SELECT coalesce(array_agg(DISTINCT o.name), ARRAY['audit']) INTO v_auditors
      FROM jsonb_array_elements(coalesce(ticket_board.declared_workflow()->'stages', '[]'::jsonb)) s,
           jsonb_array_elements_text(coalesce(s->'owners', '[]'::jsonb)) o(name)
     WHERE ticket_board.review_measure_stage(s->>'name') = 'review';
    SELECT c.tracking_since INTO v_tokens_since FROM ticket_board.project_complexity_config c;
    SELECT coalesce(jsonb_agg(to_jsonb(r) || jsonb_build_object('family', ticket_board.model_family(r.runtime, r.model),
                                                               'started_at', extract(epoch FROM r.started_at),
                                                               'stopped_at', extract(epoch FROM r.stopped_at))
                              ORDER BY r.id), '[]'::jsonb)
      INTO v_trials FROM ticket_board.review_trials r;
    WITH marks AS (
        SELECT m.ticket_id, jsonb_object_agg(m.trial_id::text, m.by_hand) AS trials
          FROM ticket_board.review_trial_tickets m WHERE m.removed_at IS NULL GROUP BY m.ticket_id
    ), sessions AS (
        SELECT s.* FROM (
            SELECT x.*, row_number() OVER (PARTITION BY x.ticket_id, x.role ORDER BY x.id) AS round_no,
                   ticket_board.ticket_usage_is_implementer(x.role, 'in_progress') AS implements
              FROM ticket_board.ticket_role_sessions x) s
         WHERE ticket_board.role_session_given(s.handed_at)
    ), tokens AS (
        -- Known only when every session of that side has a number: a part of a ticket's tokens is not its tokens.
        SELECT s.ticket_id, s.implements,
               CASE WHEN bool_and(u.total_tokens IS NOT NULL) THEN sum(u.total_tokens) END AS total
          FROM sessions s
          LEFT JOIN ticket_board.ticket_token_usage u
                 ON u.ticket_id = s.ticket_id AND u.role = s.role AND u.round = s.round_no
         WHERE s.implements OR s.role = ANY (v_auditors)
         GROUP BY s.ticket_id, s.implements
    ), work AS (
        SELECT s.ticket_id, min(ticket_board.role_session_began(s.handed_at, s.recorded_at)) AS first_at,
               jsonb_agg(jsonb_build_object('role', s.role, 'runtime', s.runtime, 'model', s.model,
                                            'family', s.model_family, 'fallback', s.provider_mode = 'fallback')
                         ORDER BY s.id) AS sessions
          FROM sessions s WHERE s.implements GROUP BY s.ticket_id
    ), periods AS (
        -- A stay that ended with another owner before this one was handed the ticket was only waiting. One that was
        -- worked, and has no hand-over recorded, has no known length, and neither has the ticket.
        SELECT p.ticket_id, p.kind, min(p.handed_at) AS first_at,
               CASE WHEN bool_and(p.handed_at IS NOT NULL OR p.left_to = p.stage)
                    THEN sum(extract(epoch FROM p.left_at - p.handed_at)) END AS seconds,
               count(*) FILTER (WHERE ticket_board.review_measure_stage(p.left_to) = 'implementation') AS returned
          FROM ticket_board.ticket_stage_periods p WHERE p.left_at IS NOT NULL GROUP BY p.ticket_id, p.kind
    ), verdicts AS (
        -- SYRD-1137: whether what ended a verdict's stay was a return for main having moved alone, before the next one.
        SELECT a.*, a.problems IS NOT NULL AND EXISTS (
                   SELECT FROM ticket_board.ticket_parent_returns p
                    WHERE p.ticket_id = a.ticket_id AND p.returned_at >= a.recorded_at
                      AND (a.next_at IS NULL OR p.returned_at < a.next_at)) AS parent_return
          FROM (SELECT x.*, lead(x.recorded_at) OVER (PARTITION BY x.ticket_id, x.problems IS NULL ORDER BY x.id) AS next_at
                  FROM ticket_board.ticket_review_answers x) a
    ), answers AS (
        SELECT a.ticket_id,
               jsonb_agg(jsonb_build_object('action', a.action, 'problems', a.problems, 'effort', a.effort,
                                            'base', a.base_commit, 'parent_return', a.parent_return) ORDER BY a.id)
                   FILTER (WHERE a.problems IS NOT NULL) AS reviews,
               count(*) FILTER (WHERE a.missed IS NOT NULL) AS missed_answers, sum(a.missed) AS missed
          FROM verdicts a GROUP BY a.ticket_id
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object(
               'id', t.id, 'done', t.state = 'done', 'closed', t.state IN ('done', 'cancelled'),
               'commit', btrim(t.commit_hash) <> '', 'done_at', extract(epoch FROM n.entered_current_state_at),
               'level', c.complexity, 'level_verdict', v.verdict,
               'role', coalesce(CASE WHEN ticket_board.ticket_usage_is_implementer(ar.producer_assignee, 'in_progress')
                                     THEN ar.producer_assignee END, nullif(n.last_implementer_assignee, '')),
               'trials', coalesce(m.trials, '{}'::jsonb), 'sessions', coalesce(w.sessions, '[]'::jsonb),
               'first_work_at', extract(epoch FROM least(w.first_at, pi.first_at)),
               'past', CASE WHEN h.ticket_id IS NOT NULL THEN jsonb_build_object(
                   'reviews', h.reviews, 'implementation_seconds', h.implementation_seconds) END,
               'reviews', coalesce(a.reviews, '[]'::jsonb),
               'final_returns', coalesce(pf.returned, 0), 'missed_answers', coalesce(a.missed_answers, 0),
               'missed', coalesce(a.missed, 0),
               'implementation_seconds', pi.seconds, 'implementation_periods', pi.ticket_id IS NOT NULL,
               'review_seconds', pr.seconds,
               'implementer_tokens', CASE WHEN h.ticket_id IS NULL OR t.created_at >= v_tokens_since THEN ti.total END,
               'audit_tokens', CASE WHEN h.ticket_id IS NULL OR t.created_at >= v_tokens_since THEN ta.total END)
               ORDER BY t.ticket_number), '[]'::jsonb)
      INTO v_tickets
      FROM ticket_board.tickets t
      LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
      LEFT JOIN ticket_board.ticket_audit_returns ar ON ar.ticket_id = t.id
      LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
      LEFT JOIN LATERAL (SELECT cv.verdict FROM ticket_board.ticket_complexity_verdicts cv
                          WHERE cv.ticket_id = t.id ORDER BY cv.id DESC LIMIT 1) v ON true
      LEFT JOIN ticket_board.ticket_measure_past h ON h.ticket_id = t.id
      LEFT JOIN marks m ON m.ticket_id = t.id
      LEFT JOIN work w ON w.ticket_id = t.id
      LEFT JOIN answers a ON a.ticket_id = t.id
      LEFT JOIN periods pi ON pi.ticket_id = t.id AND pi.kind = 'implementation'
      LEFT JOIN periods pr ON pr.ticket_id = t.id AND pr.kind = 'review'
      LEFT JOIN periods pf ON pf.ticket_id = t.id AND pf.kind = 'final'
      LEFT JOIN tokens ti ON ti.ticket_id = t.id AND ti.implements
      LEFT JOIN tokens ta ON ta.ticket_id = t.id AND NOT ta.implements
     WHERE t.state = 'done' OR m.ticket_id IS NOT NULL;
    RETURN jsonb_build_object('trials', v_trials, 'tickets', v_tickets,
                              'since', (SELECT extract(epoch FROM m.started_at) FROM ticket_board.review_measure_start m));
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.ticket_implementer_calls(p_ticket text)
RETURNS bigint LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT sum(u.model_calls)::bigint
      FROM ticket_board.ticket_token_usage u
     WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, 'in_progress')
    HAVING count(*) > 0 AND count(*) = count(u.model_calls)
       AND NOT EXISTS (
           SELECT FROM (SELECT s.role, s.handed_at, row_number() OVER (PARTITION BY s.role ORDER BY s.id) AS round
                          FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = p_ticket) s
            WHERE ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
              AND ticket_board.role_session_given(s.handed_at)  -- else no round (SYRD-1161)
              AND NOT EXISTS (SELECT FROM ticket_board.ticket_token_usage k
                               WHERE k.ticket_id = p_ticket AND k.role = s.role AND k.round = s.round));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_implementer_calls(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.ticket_had_implementation(p_ticket text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.tickets t
                    WHERE t.id = p_ticket AND coalesce(btrim(t.commit_hash), '') <> '')
        OR EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                    WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, u.stage))
        OR EXISTS (SELECT FROM ticket_board.ticket_role_sessions s
                    WHERE s.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
                      AND ticket_board.role_session_given(s.handed_at));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_had_implementation(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.ticket_implementer_tokens_known(p_ticket text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                    WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, u.stage)
                      AND coalesce(u.total_tokens, u.input_tokens, u.output_tokens) IS NOT NULL)
       AND NOT EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                        WHERE u.ticket_id = p_ticket AND ticket_board.ticket_usage_is_implementer(u.role, u.stage)
                          AND coalesce(u.total_tokens, u.input_tokens, u.output_tokens) IS NULL
                          AND NOT EXISTS (  -- a row whose ticket the pane was never given is no round (SYRD-1161)
                              SELECT FROM (SELECT x.*, row_number() OVER (PARTITION BY x.role ORDER BY x.id) AS round_no
                                             FROM ticket_board.ticket_role_sessions x WHERE x.ticket_id = p_ticket) g
                               WHERE g.role = u.role AND g.round_no = u.round
                                 AND NOT ticket_board.role_session_given(g.handed_at)))
       AND NOT EXISTS (
               SELECT FROM (SELECT x.*, row_number() OVER (PARTITION BY x.role ORDER BY x.id) AS round_no
                              FROM ticket_board.ticket_role_sessions x WHERE x.ticket_id = p_ticket) s
                WHERE ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
                  AND ticket_board.role_session_given(s.handed_at)
                  -- a row the commit record added after an earlier one is part of that round
                  AND NOT (s.session_id = '' AND s.commit_hash IS NOT NULL
                           AND s.updated_at < s.recorded_at + interval '1 second'
                           AND EXISTS (SELECT FROM ticket_board.ticket_role_sessions e
                                        WHERE e.ticket_id = p_ticket AND e.role = s.role AND e.id < s.id
                                          AND ticket_board.role_session_given(e.handed_at)
                                          -- unless one was written ahead since for what the commit was made on (SYRD-1161)
                                          AND NOT EXISTS (
                                              SELECT FROM ticket_board.ticket_role_sessions w
                                               WHERE w.ticket_id = p_ticket AND w.role = s.role AND w.id > e.id AND w.id < s.id
                                                 AND w.runtime = s.runtime AND w.provider_mode = s.provider_mode
                                                 AND w.fallback_index IS NOT DISTINCT FROM s.fallback_index
                                                 AND NOT ticket_board.role_session_given(w.handed_at))))
                  AND NOT EXISTS (SELECT FROM ticket_board.ticket_token_usage u
                                   WHERE u.ticket_id = p_ticket AND u.role = s.role AND u.round = s.round_no));
$$;

CREATE OR REPLACE FUNCTION ticket_board.model_results_tickets(p_tickets text[])
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_auditors text[];
    v_tickets jsonb;
BEGIN
    SELECT coalesce(array_agg(DISTINCT o.name), ARRAY['audit']) INTO v_auditors
      FROM jsonb_array_elements(coalesce(ticket_board.declared_workflow()->'stages', '[]'::jsonb)) s,
           jsonb_array_elements_text(coalesce(s->'owners', '[]'::jsonb)) o(name)
     WHERE ticket_board.review_measure_stage(s->>'name') = 'review';
    WITH numbered AS (
        SELECT n.* FROM (
            SELECT s.*, row_number() OVER (PARTITION BY s.ticket_id, s.role ORDER BY s.id) AS round_no
              FROM ticket_board.ticket_role_sessions s
              JOIN ticket_board.tickets t ON t.id = s.ticket_id AND t.state = 'done'
             WHERE p_tickets IS NULL OR s.ticket_id = ANY (p_tickets)) n
         WHERE ticket_board.role_session_given(n.handed_at)  -- else no round of its own (SYRD-1161)
    ), rounds AS (
        SELECT s.ticket_id, bool_or(ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')) AS built,
               jsonb_agg(jsonb_build_object(
                   'role', s.role, 'audits', s.role = ANY (v_auditors), 'runtime', s.runtime, 'model', s.model,
                   'effort', s.effort, 'family', s.model_family, 'fallback', s.provider_mode = 'fallback',
                   'at', extract(epoch FROM ticket_board.role_session_began(s.handed_at, s.recorded_at)),
                   -- A row the commit record added by itself (complexity_usage.COMMIT_ONLY).
                   'commit_only', s.session_id = '' AND s.commit_hash IS NOT NULL
                                  AND s.updated_at < s.recorded_at + interval '1 second',
                   'partial', u.usage_source IS NOT DISTINCT FROM 'partial',  -- in a second conversation too: no count
                   'models', u.models, 'calls', u.model_calls, 'counted_model', u.model, 'counted_effort', u.effort,
                   'tokens', u.total_tokens, 'cost_usd', u.cost_usd,
                   'input_tokens', u.input_tokens, 'cached_tokens', u.cached_input_tokens,
                   'cache_write_tokens', u.cache_write_tokens, 'output_tokens', u.output_tokens,
                   'rated_usd', u.rated_usd, 'allowance_points', u.allowance_points, 'waited_seconds', u.waited_seconds)
                   ORDER BY s.id) AS list
          FROM numbered s
          LEFT JOIN ticket_board.ticket_token_usage u
                 ON u.ticket_id = s.ticket_id AND u.role = s.role AND u.round = s.round_no
         WHERE s.role = ANY (v_auditors) OR ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
         GROUP BY s.ticket_id
    ), stays AS (
        SELECT p.ticket_id, jsonb_agg(jsonb_build_object(
                   'kind', p.kind, 'role', p.role, 'handed', extract(epoch FROM p.handed_at),
                   'left', extract(epoch FROM p.left_at),
                   'to', ticket_board.model_results_stage(p.left_to))
                   ORDER BY p.id) AS list
          FROM ticket_board.ticket_stage_periods p WHERE p.left_at IS NOT NULL GROUP BY p.ticket_id
    ), answers AS (
        SELECT a.ticket_id, jsonb_agg(jsonb_build_object(
                   'action', a.action, 'at', extract(epoch FROM a.recorded_at),
                   'problems', a.problems, 'missed', a.missed, 'base', a.base_commit) ORDER BY a.id) AS list
          FROM ticket_board.ticket_review_answers a GROUP BY a.ticket_id
    ), published AS (
        SELECT p.ticket_id, jsonb_agg(extract(epoch FROM p.finished_at) ORDER BY p.id) AS returns
          FROM ticket_board.publication_attempts p WHERE p.state = 'returned' GROUP BY p.ticket_id
    ), moves AS (
        SELECT n.ticket_id, min(n.id) AS id, min(n.ts) AS at,
               min(n.detail->'payload'->>'old_state') AS was, min(n.detail->'payload'->>'new_state') AS now
          FROM ticket_board.notification_trace n
          JOIN ticket_board.ticket_measure_past h ON h.ticket_id = n.ticket_id AND h.reviews IS NOT NULL
         WHERE n.event = 'enqueue' AND n.kind = 'transition' AND (p_tickets IS NULL OR n.ticket_id = ANY (p_tickets))
           AND n.detail->'payload'->>'old_state' <> n.detail->'payload'->>'new_state'
         GROUP BY n.ticket_id, n.detail->>'dedupe_key'
    ), moved AS (
        SELECT m.ticket_id, jsonb_agg(jsonb_build_object(
                   'at', extract(epoch FROM m.at),
                   'from', ticket_board.model_results_stage(m.was),
                   'to', ticket_board.model_results_stage(m.now))
                   ORDER BY m.id) AS list
          FROM moves m GROUP BY m.ticket_id
    ), handed AS (
        SELECT n.ticket_id, jsonb_agg(jsonb_build_object('at', extract(epoch FROM n.ts), 'role', n.target_role) ORDER BY n.id) AS list
          FROM ticket_board.notification_trace n
          JOIN ticket_board.ticket_measure_past h ON h.ticket_id = n.ticket_id AND h.reviews IS NOT NULL
         WHERE n.event = 'send' AND n.kind = 'transition' AND (p_tickets IS NULL OR n.ticket_id = ANY (p_tickets))
           AND n.target_role = n.ticket_assignee_at_event
           AND ticket_board.review_measure_stage(n.ticket_state_at_event) = 'implementation'
         GROUP BY n.ticket_id
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object(
               'id', t.id, 'commit', btrim(coalesce(t.commit_hash, '')) <> '',
               'done_at', extract(epoch FROM n.entered_current_state_at),
               -- As it was first rated or corrected: what Audit raised after a kick-back is not the level it was built at.
               'level', CASE WHEN lv.found THEN lv.complexity ELSE c.complexity END,
               'ratings', coalesce(rt.list, '[]'::jsonb),
               'rounds', r.list, 'stays', coalesce(s.list, '[]'::jsonb), 'answers', coalesce(a.list, '[]'::jsonb),
               'measured', h.ticket_id IS NULL OR (h.reviews = 0 AND h.implementation_seconds = 0),
               'publisher_returns', coalesce(p.returns, '[]'::jsonb),
               'history', CASE WHEN h.reviews IS NOT NULL THEN jsonb_build_object(
                   'moves', coalesce(m.list, '[]'::jsonb), 'handed', coalesce(d.list, '[]'::jsonb)) END)
               ORDER BY t.ticket_number), '[]'::jsonb)
      INTO v_tickets
      FROM ticket_board.tickets t
      JOIN rounds r ON r.ticket_id = t.id AND r.built
      LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
      LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
      LEFT JOIN LATERAL (SELECT true AS found, y.complexity FROM ticket_board.ticket_complexity_history y
                          WHERE y.ticket_id = t.id AND y.source <> 'audit_raise' ORDER BY y.id DESC LIMIT 1) lv ON true
      LEFT JOIN LATERAL (SELECT jsonb_agg(jsonb_build_object(
                             'rated', v.rated_complexity, 'verdict', v.verdict, 'action', v.action,
                             'at', extract(epoch FROM v.ts)) ORDER BY v.id) AS list
                           FROM ticket_board.ticket_complexity_verdicts v WHERE v.ticket_id = t.id) rt ON true
      LEFT JOIN ticket_board.ticket_measure_past h ON h.ticket_id = t.id
      LEFT JOIN published p ON p.ticket_id = t.id
      LEFT JOIN stays s ON s.ticket_id = t.id
      LEFT JOIN answers a ON a.ticket_id = t.id
      LEFT JOIN moved m ON m.ticket_id = t.id
      LEFT JOIN handed d ON d.ticket_id = t.id
     WHERE t.state = 'done';
    RETURN v_tickets;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.role_round_end(p_session bigint)
RETURNS timestamptz LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT least(
        (SELECT min(p.left_at) FROM ticket_board.ticket_stage_periods p
          WHERE p.ticket_id = s.ticket_id AND p.role = s.role
            AND p.left_at > ticket_board.role_session_began(s.handed_at, s.recorded_at)),
        (SELECT min(ticket_board.role_session_began(n.handed_at, n.recorded_at)) FROM ticket_board.ticket_role_sessions n
          WHERE n.role = s.role AND n.id <> s.id AND ticket_board.role_session_given(n.handed_at)
            AND (ticket_board.role_session_began(n.handed_at, n.recorded_at), n.id)
                > (ticket_board.role_session_began(s.handed_at, s.recorded_at), s.id)))
      FROM ticket_board.ticket_role_sessions s WHERE s.id = p_session;
$$;

CREATE OR REPLACE FUNCTION ticket_board.settle_allowance_points()
RETURNS integer LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_done integer;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('settle_allowance_points');
    WITH numbered AS (
        SELECT s.id, s.ticket_id, s.role, s.handed_at, s.commit_hash,
               ticket_board.role_session_began(s.handed_at, s.recorded_at) AS began,
               row_number() OVER (PARTITION BY s.ticket_id, s.role ORDER BY s.id) AS round_no
          FROM ticket_board.ticket_role_sessions s
         WHERE s.ticket_id IN (SELECT y.ticket_id FROM ticket_board.model_try_tickets y JOIN ticket_board.tickets t ON t.id = y.ticket_id
                                WHERE t.state <> 'done' OR t.updated_at > clock_timestamp() - interval '1 day')
    ), rounds AS (
        SELECT n.*, u.id AS usage_id, u.allowance_bucket, ticket_board.role_round_end(n.id) AS ended
          FROM numbered n JOIN ticket_board.ticket_token_usage u
            ON u.ticket_id = n.ticket_id AND u.role = n.role AND u.round = n.round_no
         WHERE u.allowance_bucket LIKE 'agy:%' AND u.allowance_points IS NULL AND u.usage_source <> 'partial'
           AND ticket_board.role_session_given(n.handed_at)
    ), measured AS (
        SELECT r.usage_id, (b.remaining - a.remaining) * 100 AS points
          FROM rounds r
          JOIN LATERAL (SELECT * FROM ticket_board.allowance_readings x WHERE x.allowance = r.allowance_bucket AND x.read_at <= r.began
                           AND x.read_at > r.began - interval '15 minutes' ORDER BY x.read_at DESC LIMIT 1) b ON true
          JOIN LATERAL (SELECT * FROM ticket_board.allowance_readings x WHERE x.allowance = r.allowance_bucket AND x.read_at >= r.ended
                           AND x.read_at < r.ended + interval '15 minutes' ORDER BY x.read_at LIMIT 1) a ON true
         WHERE a.remaining > 0 AND a.remaining <= b.remaining
           AND a.reset_at BETWEEN b.reset_at - interval '1 hour' AND b.reset_at + interval '1 hour'
           AND NOT EXISTS (
               SELECT FROM ticket_board.ticket_role_sessions o
                WHERE o.runtime = 'agy' AND o.id <> r.id AND ticket_board.role_session_given(o.handed_at)
                  AND ticket_board.role_session_began(o.handed_at, o.recorded_at) < a.read_at
                  AND ticket_board.role_session_began(o.handed_at, o.recorded_at) > b.read_at - interval '2 days'
                  AND 'agy:' || CASE ticket_board.model_family('agy', o.model) WHEN 'claude' THEN 'claude' ELSE 'gemini' END = r.allowance_bucket
                  AND coalesce(ticket_board.role_round_end(o.id), a.read_at) > b.read_at)
    )
    UPDATE ticket_board.ticket_token_usage u SET allowance_points = m.points FROM measured m WHERE u.id = m.usage_id;
    GET DIAGNOSTICS v_done = ROW_COUNT;
    RETURN v_done;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.note_stage_handed()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_kind text;
BEGIN
    IF ticket_board.current_actor_role() IS DISTINCT FROM 'ticket_board_listener'
       OR NOT coalesce(NEW.handed_at < 'infinity'::timestamptz, false) THEN  -- written before the ticket is given (SYRD-1161)
        RETURN NULL;
    END IF;
    UPDATE ticket_board.ticket_stage_periods SET handed_at = NEW.handed_at
     WHERE ticket_id = NEW.ticket_id AND role = NEW.role AND left_at IS NULL AND handed_at IS NULL
       AND entered_at <= NEW.handed_at
    RETURNING kind INTO v_kind;
    IF v_kind = 'implementation' THEN
        PERFORM ticket_board.mark_given_ticket(NEW.ticket_id, NEW.role);  -- one that was already in its queue
    END IF;
    RETURN NULL;
END;
$$;

-- A commit on a fallback was recorded under the fallback entry's model, whatever model the ticket had been started on. The round
-- it belongs to says which. On the normal provider the record named the pane's own model, and stands.
UPDATE ticket_board.ticket_role_sessions c
   SET model = e.model, effort = e.effort, model_family = e.model_family
  FROM ticket_board.ticket_role_sessions e
 WHERE c.provider_mode = 'fallback' AND c.session_id = '' AND c.commit_hash IS NOT NULL AND c.effort = ''
   AND c.updated_at < c.recorded_at + interval '1 second' AND e.model <> ''
   AND e.id = (SELECT max(x.id) FROM ticket_board.ticket_role_sessions x
                WHERE x.ticket_id = c.ticket_id AND x.role = c.role AND x.id < c.id
                  AND NOT (x.session_id = '' AND x.commit_hash IS NOT NULL AND x.updated_at < x.recorded_at + interval '1 second'))
   AND e.runtime = c.runtime AND e.provider_mode = c.provider_mode AND e.fallback_index IS NOT DISTINCT FROM c.fallback_index;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.role_session_given(timestamptz),
            ticket_board.role_session_began(timestamptz, timestamptz),
            ticket_board.record_role_session_handed(bigint, timestamptz, text),
            ticket_board.record_role_session_model(bigint, text, text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
