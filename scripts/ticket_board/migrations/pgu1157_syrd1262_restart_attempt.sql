-- SYRD-1262: an attempt that is not worth repairing is done again from main, by a stronger model.
--
--   * ticket_restarts keeps every such decision. restart_attempt takes it: Audit's instead of its kick-back, or the
--     Director's in Implementation or a review. The ticket goes back to its implementer with its conversation set
--     aside, so the listener starts a new session, on the stronger setting that it works out (attempt_restart.py);
--   * the second time, and where there is nothing stronger, the ticket goes to the Director instead;
--   * a pane that is still in the given-up attempt cannot submit it (refuse_ended_attempt);
--   * while the tries are on, the restart is at once a failure of the setting the ticket started with: the functions of
--     model-tries say so and count it. schema.sql carries the same.

BEGIN;

CREATE TABLE IF NOT EXISTS ticket_board.ticket_restarts (
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    number integer NOT NULL CHECK (number >= 1),
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    by_role text NOT NULL,
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    stage text NOT NULL,                       -- where the ticket was
    role text NOT NULL,                        -- whose attempt it was
    commit_hash text NOT NULL DEFAULT '',      -- what it had submitted
    kept_commit text NOT NULL DEFAULT '',      -- where the listener keeps the attempt reachable
    kept_ref text NOT NULL DEFAULT '',
    -- 'again': a new session of a stronger model; 'director': the ticket is the Director's to decide on.
    outcome text NOT NULL CHECK (outcome IN ('again', 'director')),
    outcome_why text NOT NULL DEFAULT '',
    -- Whether it is a failure of the setting the ticket started with (model_try_tickets), and when that was looked at.
    counts boolean NOT NULL DEFAULT false,
    counted_at timestamptz,
    PRIMARY KEY (ticket_id, number)
);
REVOKE ALL ON ticket_board.ticket_restarts FROM PUBLIC;

-- What a role's records of a ticket's conversation were, kept whole, so that its next hand-off of the ticket is a first
-- one: its pane is cleared at an idle boundary, as for any new ticket.
CREATE OR REPLACE FUNCTION ticket_board.set_aside_conversation(p_ticket text, p_role text, p_by text, p_reason text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE t ticket_board.tickets; set_aside jsonb;
BEGIN
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket;
    set_aside := jsonb_build_object(
        'contexts', (SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb) FROM ticket_board.ticket_role_contexts x
                      WHERE x.ticket_id = p_ticket AND x.role = p_role),
        'clears', (SELECT coalesce(jsonb_agg(to_jsonb(c)), '[]'::jsonb) FROM ticket_board.ticket_role_session_clears c
                    WHERE c.ticket_id = p_ticket AND c.role = p_role),
        'restores', (SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY r.id), '[]'::jsonb) FROM ticket_board.ticket_context_restores r
                      WHERE r.ticket_id = p_ticket AND r.role = p_role),
        'continuations', (SELECT coalesce(jsonb_agg(to_jsonb(k)), '[]'::jsonb) FROM ticket_board.ticket_context_continuations k
                           WHERE k.ticket_id = p_ticket AND k.role = p_role));
    INSERT INTO ticket_board.fresh_review_archive(ticket_id, role, stage, candidate, requested_by, reason, set_aside)
    VALUES (p_ticket, p_role, t.state, t.commit_hash, p_by, btrim(p_reason), set_aside);
    DELETE FROM ticket_board.ticket_context_restores WHERE ticket_id = p_ticket AND role = p_role;
    DELETE FROM ticket_board.ticket_role_contexts WHERE ticket_id = p_ticket AND role = p_role;
    DELETE FROM ticket_board.ticket_role_session_clears WHERE ticket_id = p_ticket AND role = p_role;
    DELETE FROM ticket_board.ticket_context_continuations WHERE ticket_id = p_ticket AND role = p_role;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.set_aside_conversation(text, text, text, text) FROM PUBLIC;

-- A ticket whose attempt was given up goes to the Director's stage, unowned work nobody is asked to go on with.
CREATE OR REPLACE FUNCTION ticket_board.restart_to_director(p_ticket text, p_why text)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    cfg jsonb := ticket_board.declared_workflow();
    t ticket_board.tickets;
    v_stage text;
    v_owner text;
BEGIN
    SELECT * INTO STRICT t FROM ticket_board.tickets WHERE id = p_ticket FOR UPDATE;
    -- The stage work is given out from: the control role's own, with a move to Implementation or to the ready queue.
    SELECT s->>'name', o INTO v_stage, v_owner
      FROM jsonb_array_elements(cfg->'stages') WITH ORDINALITY AS l(s, place), jsonb_array_elements_text(s->'owners') o
     WHERE s->>'kind' NOT IN ('review', 'implementation') AND NOT coalesce((s->>'terminal')::boolean, false)
       AND ticket_board.role_controls_project(o)
       AND EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') x
                    WHERE x->>'from' = s->>'name' AND x->>'primitive' = 'move' AND ticket_board.transition_allows_actor(cfg, x, o)
                      AND (ticket_board.declared_stage_kind(x->>'to') = 'implementation'
                           OR x->>'to' = ticket_board.declared_scheduling()->>'ready_stage'))
     ORDER BY place LIMIT 1;
    IF v_stage IS NULL THEN
        RAISE EXCEPTION 'this workflow has no stage in which the Director gives work out, so % cannot go there', p_ticket;
    END IF;
    PERFORM ticket_board.append_ticket_comment(t.id, 'ticket_board_service',
        format('Not handed out again: %s. It is with %s in %s, to change it, rate it higher or give it out again.', p_why, v_owner, v_stage));
    PERFORM set_config('ticket_board.suppress_transition_notify', 'on', true);  -- told below, with why
    PERFORM set_config('ticket_board.workflow_actor', 'board', true);
    PERFORM set_config('ticket_board.force_move', 'on', true);
    UPDATE ticket_board.tickets SET state = v_stage, assignee = v_owner, commit_hash = '', commit_exempt = false WHERE id = t.id;
    PERFORM set_config('ticket_board.force_move', '', true);
    PERFORM set_config('ticket_board.suppress_transition_notify', '', true);
    PERFORM ticket_board.touch_ticket(t.id);
    PERFORM set_config('ticket_board.workflow_actor', '', true);
    PERFORM ticket_board.enqueue_notification(t.id, 'transition', v_owner,
        left(format('Decide on %s: change it, rate it higher or give it out again. %s.', t.id, upper(left(p_why, 1)) || substr(p_why, 2)), 200),
        jsonb_build_object('kind', 'transition', 'id', t.id, 'title', t.title, 'old_state', t.state, 'new_state', v_stage,
                           'assignee', v_owner, 'ticket_number', t.ticket_number, 'target_role', v_owner),
        format('restart_to_director:%s:%s', t.id, (SELECT max(r.number) FROM ticket_board.ticket_restarts r WHERE r.ticket_id = t.id)));
    RETURN v_stage;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.restart_to_director(text, text) FROM PUBLIC;

-- "This attempt was not up to it": Audit instead of a kick-back, or the Director in Implementation or a review.
CREATE OR REPLACE FUNCTION ticket_board.restart_attempt(p_ticket text, p_reason text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    cfg jsonb := ticket_board.declared_workflow();
    who text := ticket_board.current_app_actor();
    reason text := btrim(coalesce(p_reason, ''));
    said text;
    t ticket_board.tickets;
    back jsonb;
    origin jsonb;
    v_director boolean;
    v_worker text;
    v_work text;
    v_number integer;
    v_level integer;
    v_counts boolean;
    v_outcome text := 'again';
    v_why text := '';
    v_flag text;
    v_changed ticket_board.tickets;
BEGIN
    IF cfg IS NULL THEN
        RAISE EXCEPTION 'having an attempt done again needs a declared workflow; this board has none';
    END IF;
    IF ticket_board.current_actor_role() <> 'ticket_board_service' OR who IS NULL THEN
        RAISE EXCEPTION 'having an attempt done again requires a registered service actor' USING ERRCODE = '42501';
    END IF;
    IF reason = '' THEN
        RAISE EXCEPTION 'having an attempt done again requires a reason: what is wrong with it as a whole';
    END IF;
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ticket % not found', p_ticket;
    END IF;
    v_director := coalesce(ticket_board.role_controls_project(who), false);
    SELECT x INTO back FROM jsonb_array_elements(cfg->'transitions') x
     WHERE x->>'from' = t.state AND ticket_board.audit_return_transition(x) AND ticket_board.transition_allows_actor(cfg, x, who)
       AND t.assignee = who LIMIT 1;
    IF NOT v_director AND back IS NULL THEN
        RAISE EXCEPTION '% cannot have % done again: that is for the reviewer who holds it in Audit, and for the Director', who, t.id
            USING ERRCODE = '42501';
    END IF;
    IF coalesce(ticket_board.declared_stage_kind(t.state), '') NOT IN ('implementation', 'review') THEN
        RAISE EXCEPTION '% is in %: only work in Implementation or in a review can be done again', t.id, t.state;
    END IF;

    -- Whose attempt, and the stage it goes back to.
    IF ticket_board.declared_stage_kind(t.state) = 'implementation' THEN
        v_work := t.state; v_worker := t.assignee;
    ELSE
        origin := ticket_board.audit_return_status(t.id);
        IF coalesce((origin->>'valid')::boolean, false) THEN
            v_work := origin->>'stage'; v_worker := origin->>'assignee';
        ELSE
            SELECT nullif(ns.last_implementer_assignee, '') INTO v_worker FROM ticket_board.ticket_notification_state ns WHERE ns.ticket_id = t.id;
            SELECT s->>'name' INTO v_work FROM jsonb_array_elements(cfg->'stages') WITH ORDINALITY AS l(s, place)
             WHERE s->>'kind' = 'implementation' AND s->'owners' ? v_worker ORDER BY place LIMIT 1;
        END IF;
    END IF;
    IF v_worker IS NULL OR v_work IS NULL OR ticket_board.declared_stage_kind(v_work) IS DISTINCT FROM 'implementation'
       OR NOT ticket_board.producing_holder(v_work, v_worker) OR NOT ticket_board.ticket_usage_is_implementer(v_worker, 'in_progress') THEN
        RAISE EXCEPTION 'the board knows no implementer whose attempt at % this is; send it back in the ordinary way', t.id;
    END IF;
    IF t.state = v_work AND NOT EXISTS (
        SELECT FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = t.id AND s.role = v_worker AND ticket_board.role_session_given(s.handed_at)
           AND ticket_board.role_session_began(s.handed_at, s.recorded_at) > coalesce(
               (SELECT max(r.at) FROM ticket_board.ticket_restarts r WHERE r.ticket_id = t.id), '-infinity')) THEN
        RAISE EXCEPTION '% has not begun %, so there is no attempt to do again', v_worker, t.id;
    END IF;

    SELECT coalesce(max(r.number), 0) + 1 INTO v_number FROM ticket_board.ticket_restarts r WHERE r.ticket_id = t.id;
    SELECT c.complexity INTO v_level FROM ticket_board.ticket_complexity c WHERE c.ticket_id = t.id;
    -- A failure of the setting the ticket started with, while the tries are on and nothing else worked on it.
    v_counts := v_number = 1 AND EXISTS (SELECT FROM ticket_board.model_try_settings s WHERE s.enabled)
        AND EXISTS (SELECT FROM ticket_board.model_try_tickets y WHERE y.ticket_id = t.id AND y.ended_why = '' AND y.role = v_worker
                       AND y.level = v_level)
        AND NOT EXISTS (SELECT FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = t.id AND s.provider_mode = 'fallback'
                           AND ticket_board.ticket_usage_is_implementer(s.role, 'in_progress') AND ticket_board.role_session_given(s.handed_at));
    IF v_number > 1 THEN
        v_outcome := 'director';
        v_why := 'its work was found not worth repairing a second time';
    ELSIF NOT coalesce((SELECT (r.definition->>'ephemeral')::boolean FROM ticket_board.workflow_roles r WHERE r.name = v_worker), false) THEN
        v_outcome := 'director';
        v_why := format('%s keeps one session and one model for all its tickets, so it cannot begin this one anew', v_worker);
    END IF;
    INSERT INTO ticket_board.ticket_restarts (ticket_id, number, by_role, reason, stage, role, commit_hash, outcome, outcome_why, counts)
    VALUES (t.id, v_number, who, reason, t.state, v_worker, coalesce(t.commit_hash, ''), v_outcome, v_why, v_counts);
    said := format(E'This attempt is not worth repairing and is given up%s.\n\n%s',
                   CASE WHEN v_outcome = 'again' THEN '; the ticket is done again from main, in a new session' ELSE '' END, reason);

    -- Back to its implementer, in the way the workflow declares where it declares one for this caller.
    IF t.state <> v_work AND back IS NULL THEN
        SELECT x INTO back FROM jsonb_array_elements(cfg->'transitions') x
         WHERE x->>'from' = t.state AND x->>'to' = v_work AND x->>'primitive' = 'return' AND x->>'relays_decision_of' IS NULL
           AND ticket_board.transition_allows_actor(cfg, x, who) AND (t.assignee = who OR NOT coalesce((x->>'owner_scoped')::boolean, false))
         ORDER BY x->>'action' LIMIT 1;
    END IF;
    IF t.state <> v_work AND back IS NOT NULL THEN
        PERFORM ticket_board.perform_workflow_action_as(who, NULL, t.id, back->>'action', jsonb_build_object('reason', said, 'target', back->>'to'));
    ELSE
        PERFORM ticket_board.append_ticket_comment(t.id, who, said);
        IF t.state <> v_work THEN
            PERFORM set_config('ticket_board.force_move', 'on', true);
            UPDATE ticket_board.tickets SET state = v_work, assignee = v_worker, commit_hash = '', commit_exempt = false WHERE id = t.id;
            PERFORM set_config('ticket_board.force_move', '', true);
            -- What was approved is the work that is given up.
            FOR v_flag IN SELECT f.key FROM jsonb_each(cfg->'flags') f WHERE f.value->>'kind' = 'signoff' LOOP
                SELECT * INTO v_changed FROM ticket_board.tickets WHERE id = t.id;
                IF ticket_board.workflow_flag(to_jsonb(v_changed), v_flag, cfg) THEN
                    v_changed := jsonb_populate_record(v_changed, ticket_board.set_workflow_flag(to_jsonb(v_changed), v_flag, false));
                    PERFORM set_config('ticket_board.signoff_withdrawal', t.id || ':' || v_flag, true);
                    UPDATE ticket_board.tickets SET inspector_signoff = v_changed.inspector_signoff, audit_signoff = v_changed.audit_signoff,
                           user_signoff = v_changed.user_signoff, workflow_flags = v_changed.workflow_flags WHERE id = t.id;
                    PERFORM set_config('ticket_board.signoff_withdrawal', '', true);
                END IF;
            END LOOP;
        END IF;
        PERFORM ticket_board.touch_ticket(t.id);
    END IF;
    PERFORM ticket_board.set_aside_conversation(t.id, v_worker, who, reason);
    SELECT * INTO v_changed FROM ticket_board.tickets WHERE id = t.id;
    IF v_outcome = 'director' THEN
        v_work := ticket_board.restart_to_director(t.id, v_why);
    ELSE
        IF v_changed.assignee <> v_worker THEN
            RAISE EXCEPTION 'the board would give % to %, not to %, whose attempt it was', t.id, v_changed.assignee, v_worker;
        END IF;
        IF t.state = v_work AND NOT ticket_board.ticket_serial_waiting(t.id) THEN  -- it moved nowhere, so nothing has said yet that it is to be handed over
            UPDATE ticket_board.ticket_notification_state SET awaiting_role = '', awaiting_since_at = NULL, last_activity_at = clock_timestamp(),
                   nudge_count = 0 WHERE ticket_id = t.id;
            PERFORM ticket_board.enqueue_transition_notification(t.id, t.title, t.state, t.state, v_worker, v_changed.updated_at, t.ticket_number,
                t.id || CASE WHEN t.title <> '' THEN ' -- ' || t.title ELSE '' END || ' is assigned to you, to be done again from main');
        END IF;
        IF NOT v_director THEN
            PERFORM ticket_board.enqueue_notification(t.id, 'ticket_update', 'director',
                left(format('Nothing to do: %s had %s done again from main, in a new session of %s. Why: %s', who, t.id, v_worker,
                            regexp_replace(reason, '\s+', ' ', 'g')), 200),
                jsonb_build_object('kind', 'attempt_restart', 'id', t.id, 'target_role', 'director'),
                format('attempt_restart:%s:%s', t.id, v_number));
        END IF;
    END IF;
    RETURN jsonb_build_object('ticket', t.id, 'restart', v_number, 'outcome', v_outcome, 'stage', v_work, 'role', v_worker);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.restart_attempt(text, text) FROM PUBLIC;

-- The pane may still be in the turn in which the attempt was given up. What it then submits is not what the ticket waits
-- for: only a session that was cleared or given the ticket after that may submit it.
CREATE OR REPLACE FUNCTION ticket_board.refuse_ended_attempt()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE r ticket_board.ticket_restarts;
BEGIN
    IF nullif(current_setting('ticket_board.workflow_action', true), '') IS NULL
       OR nullif(current_setting('ticket_board.workflow_actor', true), '') IS DISTINCT FROM OLD.assignee
       OR ticket_board.declared_stage_kind(OLD.state) IS DISTINCT FROM 'implementation' THEN
        RETURN NEW;
    END IF;
    SELECT * INTO r FROM ticket_board.ticket_restarts x WHERE x.ticket_id = NEW.id ORDER BY x.number DESC LIMIT 1;
    -- Whatever became of the ticket since: the Director may have given it out again while that turn goes on.
    IF r.role = OLD.assignee
       AND NOT EXISTS (SELECT FROM ticket_board.ticket_role_session_clears c
                        WHERE c.ticket_id = NEW.id AND c.role = r.role AND c.cleared_at > r.at)
       AND NOT EXISTS (SELECT FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = NEW.id AND s.role = r.role
                          AND s.handed_at < 'infinity'::timestamptz AND s.handed_at > r.at) THEN
        RAISE EXCEPTION 'this attempt at % was given up, so nothing of it is submitted. Stop working on it; '
            'the board hands the ticket over anew when this turn has ended', NEW.id USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.refuse_ended_attempt() FROM PUBLIC;
DROP TRIGGER IF EXISTS tickets_a_ended_attempt ON ticket_board.tickets;
CREATE TRIGGER tickets_a_ended_attempt BEFORE UPDATE OF state ON ticket_board.tickets
    FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state) EXECUTE FUNCTION ticket_board.refuse_ended_attempt();

-- For the listener: a ticket's last restart, and every model that had worked on it by then. NULL where there was none.
CREATE OR REPLACE FUNCTION ticket_board.attempt_restart_status(p_ticket text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE r ticket_board.ticket_restarts;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('attempt_restart_status');
    SELECT * INTO r FROM ticket_board.ticket_restarts x WHERE x.ticket_id = p_ticket ORDER BY x.number DESC LIMIT 1;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    RETURN to_jsonb(r) - 'counts' - 'counted_at' || jsonb_build_object(
        'holder', (SELECT t.assignee FROM ticket_board.tickets t
                    WHERE t.id = p_ticket AND ticket_board.declared_stage_kind(t.state) = 'implementation'),
        'had', (SELECT coalesce(jsonb_agg(DISTINCT jsonb_build_object('runtime', m.runtime, 'model', m.model, 'effort', m.effort)), '[]'::jsonb) FROM (
            SELECT s.runtime, s.model, s.effort FROM ticket_board.ticket_role_sessions s
             WHERE s.ticket_id = p_ticket AND s.model <> '' AND s.handed_at <= r.at  -- not a row a commit added: it names what the pane is registered with
               AND ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
            UNION
            SELECT a.runtime, a.model, a.effort FROM ticket_board.ticket_complexity_applications a
             WHERE a.ticket_id = p_ticket AND a.model <> '' AND a.recorded_at <= r.at) m),
        'given', EXISTS (SELECT FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = p_ticket
                            AND s.handed_at < 'infinity'::timestamptz AND s.handed_at > r.at AND ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')),
        'submitted', EXISTS (SELECT FROM ticket_board.ticket_stage_periods p WHERE p.ticket_id = p_ticket AND p.kind = 'implementation'
                               AND p.left_at > r.at AND ticket_board.declared_stage_kind(p.left_to) = 'review'));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.attempt_restart_status(text) FROM PUBLIC;

-- Where the listener keeps the old attempt, so that it stays reachable.
CREATE OR REPLACE FUNCTION ticket_board.note_restart_kept(p_ticket text, p_number integer, p_commit text, p_ref text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_restart_kept');
    UPDATE ticket_board.ticket_restarts SET kept_commit = p_commit, kept_ref = p_ref WHERE ticket_id = p_ticket AND number = p_number;
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_restart_kept(text, integer, text, text) FROM PUBLIC;

-- The listener found no stronger model, or could not start it: the same model is not given the ticket again.
CREATE OR REPLACE FUNCTION ticket_board.restart_needs_director(p_ticket text, p_number integer, p_why text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE t ticket_board.tickets; r ticket_board.ticket_restarts;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('restart_needs_director');
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket FOR UPDATE;
    UPDATE ticket_board.ticket_restarts SET outcome = 'director', outcome_why = left(btrim(p_why), 500)
     WHERE ticket_id = p_ticket AND number = p_number AND outcome = 'again' RETURNING * INTO r;
    IF r.ticket_id IS NULL OR ticket_board.declared_stage_kind(t.state) IS DISTINCT FROM 'implementation' THEN
        RETURN false;
    END IF;
    PERFORM ticket_board.restart_to_director(p_ticket, r.outcome_why);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.restart_needs_director(text, integer, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.set_aside_review_conversation(p_ticket text, p_role text, p_by text, p_reason text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE t ticket_board.tickets;
BEGIN
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket;
    PERFORM ticket_board.set_aside_conversation(p_ticket, p_role, p_by, p_reason);
    PERFORM ticket_board.enqueue_transition_notification(
        t.id, t.title, t.state, t.state, p_role, t.updated_at, t.ticket_number,
        t.id || CASE WHEN t.title <> '' THEN ' -- ' || t.title ELSE '' END || ' is now assigned to you for a fresh '
        'review of the exact candidate ' || coalesce(nullif(t.commit_hash, ''), '(none recorded)')
        || '; the earlier findings are in its comments');
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.model_try_facts()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    IF ticket_board.current_actor_role() = 'ticket_board_service' THEN
        IF NOT ticket_board.actor_is_director(ticket_board.current_app_actor()) THEN
            RAISE EXCEPTION '% cannot call model_tries', ticket_board.current_app_actor() USING ERRCODE = '42501';
        END IF;
    ELSE
        PERFORM ticket_board.require_ticket_board_listener('model_try_facts');
    END IF;
    RETURN jsonb_build_object(
        'settings', coalesce((SELECT to_jsonb(s) - 'singleton' FROM ticket_board.model_try_settings s),
                             '{"enabled": false, "one_in": 5, "pinned": []}'::jsonb),
        'mappings', coalesce((SELECT m.mappings FROM ticket_board.project_complexity_config m WHERE m.singleton), '{}'::jsonb),
        'levels', (SELECT coalesce(jsonb_object_agg(l.level, to_jsonb(l) - 'level'), '{}'::jsonb) FROM ticket_board.model_try_levels l),
        'decisions', (SELECT coalesce(jsonb_agg(to_jsonb(y) || jsonb_build_object(
                          'decided_at', extract(epoch FROM y.decided_at), 'counted_at', extract(epoch FROM y.counted_at), 'state', t.state)
                          ORDER BY y.decided_at, y.ticket_id), '[]'::jsonb)
                        FROM ticket_board.model_try_tickets y JOIN ticket_board.tickets t ON t.id = y.ticket_id),
        'tickets', ticket_board.model_results_tickets(ARRAY(
            SELECT y.ticket_id FROM ticket_board.model_try_tickets y WHERE y.decided_at > clock_timestamp() - interval '180 days')),
        'restarts', (SELECT coalesce(jsonb_agg(to_jsonb(r) || jsonb_build_object('at', extract(epoch FROM r.at),
                            'in_review', ticket_board.declared_stage_kind(r.stage) = 'review',
                            'level', (SELECT c.complexity FROM ticket_board.ticket_complexity c WHERE c.ticket_id = r.ticket_id),
                            'ran', (SELECT jsonb_build_array(s.runtime, s.model, s.effort) FROM ticket_board.ticket_role_sessions s
                                     WHERE s.ticket_id = r.ticket_id AND s.role = r.role AND s.handed_at <= r.at ORDER BY s.id DESC LIMIT 1),
                            'became', (SELECT jsonb_build_array(a.runtime, a.model, a.effort) FROM ticket_board.ticket_complexity_applications a
                                        WHERE a.ticket_id = r.ticket_id AND a.recorded_at > r.at AND (a.applied OR a.pane_relaunched) ORDER BY a.id LIMIT 1))
                            ORDER BY r.at, r.ticket_id), '[]'::jsonb)
                       FROM ticket_board.ticket_restarts r WHERE r.at > clock_timestamp() - interval '180 days'),
        'causes', ticket_board.repair_causes(),
        'repairs', ticket_board.model_results_tickets(ARRAY(
            SELECT c.ticket_id FROM ticket_board.ticket_causes c
             WHERE ticket_board.ticket_first_cause(c.ticket_id) IN (
                   SELECT y.ticket_id FROM ticket_board.model_try_tickets y
                    WHERE y.decided_at > clock_timestamp() - interval '180 days'))));
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.model_tries_to_count()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('model_tries_to_count');
    IF NOT EXISTS (SELECT FROM ticket_board.model_try_settings s WHERE s.enabled) THEN
        RETURN NULL;
    END IF;
    RETURN (SELECT coalesce(jsonb_object_agg(x.level, x.tickets), '{}'::jsonb) FROM (
        SELECT y.level, jsonb_agg(y.ticket_id) AS tickets
          FROM ticket_board.model_try_tickets y
          JOIN ticket_board.tickets t ON t.id = y.ticket_id AND t.state = 'done'
          LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
         WHERE y.counted_at IS NULL
           AND coalesce(n.entered_current_state_at, t.updated_at) < clock_timestamp() - CASE WHEN EXISTS (
               SELECT FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = t.id AND u.allowance_bucket LIKE 'agy:%' AND u.allowance_points IS NULL)
               THEN interval '20 minutes' ELSE interval '2 minutes' END
         GROUP BY y.level) x)
        -- A restart counts at once, before its ticket is finished. It is named apart from the ticket, which still has to count.
        || (SELECT coalesce(jsonb_object_agg(z.level, coalesce(z.tickets, '[]'::jsonb) || z.restarts), '{}'::jsonb) FROM (
            SELECT y.level, jsonb_agg('restart:' || r.ticket_id) AS restarts, (
                   SELECT jsonb_agg(d.ticket_id) FROM ticket_board.model_try_tickets d
                     JOIN ticket_board.tickets t ON t.id = d.ticket_id AND t.state = 'done'
                     LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
                    WHERE d.level = y.level AND d.counted_at IS NULL
                      AND coalesce(n.entered_current_state_at, t.updated_at) < clock_timestamp() - interval '20 minutes') AS tickets
              FROM ticket_board.ticket_restarts r JOIN ticket_board.model_try_tickets y ON y.ticket_id = r.ticket_id
             WHERE r.counts AND r.counted_at IS NULL
             GROUP BY y.level) z);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.save_model_try_level(
    p_level integer, p_state jsonb, p_changes jsonb, p_tickets text[], p_message text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_changes jsonb := coalesce(p_changes, '[]'::jsonb);
    v_anchor text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('save_model_try_level');
    INSERT INTO ticket_board.model_try_levels AS l (level, state, changes) VALUES (p_level, p_state, v_changes)
    ON CONFLICT (level) DO UPDATE SET state = EXCLUDED.state, changes = l.changes || EXCLUDED.changes,
        changed_at = CASE WHEN l.state = EXCLUDED.state THEN l.changed_at ELSE clock_timestamp() END;
    UPDATE ticket_board.model_try_tickets SET counted_at = clock_timestamp() WHERE ticket_id = ANY (p_tickets) AND counted_at IS NULL;
    UPDATE ticket_board.ticket_restarts SET counted_at = clock_timestamp()
     WHERE counts AND counted_at IS NULL AND 'restart:' || ticket_id = ANY (p_tickets);
    v_anchor := ticket_board.director_notice_anchor();
    IF jsonb_array_length(v_changes) > 0 AND btrim(coalesce(p_message, '')) <> '' AND v_anchor IS NOT NULL THEN
        PERFORM ticket_board.enqueue_notification(v_anchor, 'ticket_update', 'director', p_message,
            jsonb_build_object('kind', 'model_choice', 'id', v_anchor, 'target_role', 'director', 'message', p_message),
            'model_choice:' || p_level || ':' || (SELECT jsonb_array_length(l.changes) FROM ticket_board.model_try_levels l WHERE l.level = p_level));
    END IF;
END;
$$;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.restart_attempt(text, text) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.attempt_restart_status(text), ticket_board.note_restart_kept(text, integer, text, text),
            ticket_board.restart_needs_director(text, integer, text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
