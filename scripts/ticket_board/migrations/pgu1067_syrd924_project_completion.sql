-- SYRD-924 (pgu1067): a project's `completed` flag, and the Director told -- then the User -- when a project not marked
-- complete has no work set up.
--
-- The User (2026-11-29): "a boolean for a project that signals that the project has been completed. without that set
-- to true, if no tickets are on the board (backlog, done, cancelled excluded) then the director gets a notification
-- stating that the project is incomplete but no work has been set up"; "if that happens twice in a row, the second
-- notification goes to me via pushover"; "only the user can set the project to complete".
--
-- * project_completion: one row, false by default on every board. set_project_completed changes it, with a reason,
--   and project_completion_changes records each change: who, when, why, and how many tickets were in work. Only the
--   User -- the workflow's active user-kind role, through the board service, which is the board page -- marks a
--   project complete; every role is refused, the Director included. The User or the control role may reopen it.
-- * Work is a ticket in a declared stage that is neither terminal nor a parking stage (Backlog's shape), by the
--   declared shape and never a name; a board with no declared workflow falls back to backlog, done and cancelled.
-- * note_project_idle, run by the listener on every pass: while the project is not complete and no ticket is in work,
--   an empty spell runs. Once it has lasted the grace and no ticket has changed stage within it, one episode opens and
--   queues one Director notice. If the same still holds the escalation's time later, it records one board-wide
--   user_events row (project_incomplete) for the phone bridge, and nothing more in that spell. Work entering, or the
--   project marked complete, closes the episode: the notice then is stale, and the event no longer stands.
-- * board_diagnostics() gains `project`; user_events gains the kind, board-wide, standing while its episode is open.
--
-- schema.sql carries the same.

BEGIN;

CREATE TABLE IF NOT EXISTS ticket_board.project_completion (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    completed boolean NOT NULL DEFAULT false,
    changed_at timestamptz,
    changed_by text,
    reason text CHECK (reason IS NULL OR length(reason) <= 500)
);
INSERT INTO ticket_board.project_completion (id) VALUES (true) ON CONFLICT (id) DO NOTHING;

-- Every change of the flag, append-only.
CREATE TABLE IF NOT EXISTS ticket_board.project_completion_changes (
    id bigserial PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    changed_by text NOT NULL,
    completed boolean NOT NULL,
    reason text NOT NULL CHECK (btrim(reason) <> '' AND length(reason) <= 500),
    -- Tickets in work when it changed: a project may be marked complete with work still on its board, and is told so.
    active integer NOT NULL CHECK (active >= 0)
);

-- The evaluator's own state, one row: when the current empty spell began, and when it last looked.
CREATE TABLE IF NOT EXISTS ticket_board.project_idle_state (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    empty_since timestamptz,
    evaluated_at timestamptz
);
INSERT INTO ticket_board.project_idle_state (id) VALUES (true) ON CONFLICT (id) DO NOTHING;

-- One row per empty spell that reached its notice: the Director told once, the User once at most.
CREATE TABLE IF NOT EXISTS ticket_board.project_idle_episodes (
    id bigserial PRIMARY KEY,
    opened_at timestamptz NOT NULL,
    empty_since timestamptz NOT NULL,
    counts jsonb NOT NULL,
    anchor_ticket text REFERENCES ticket_board.tickets(id) ON DELETE SET NULL,
    notification_id bigint,
    -- A board with no ticket at all has nothing to hang a Director notice on: recorded, and the escalation stands.
    no_anchor boolean NOT NULL DEFAULT false,
    escalate_at timestamptz NOT NULL,
    escalated_at timestamptz,
    user_event_id bigint,
    closed_at timestamptz,
    close_reason text CHECK (close_reason IS NULL OR close_reason IN ('work', 'completed'))
);
CREATE UNIQUE INDEX IF NOT EXISTS project_idle_episodes_open
    ON ticket_board.project_idle_episodes ((true)) WHERE closed_at IS NULL;

-- Whether a ticket in `p_stage` is work: not terminal and not a parking stage, by the declared stage's shape. A stage
-- the workflow does not declare counts as work, so a ticket the board cannot place never reads as an empty board.
CREATE OR REPLACE FUNCTION ticket_board.project_stage_is_work(p_stage text)
RETURNS boolean LANGUAGE sql STABLE SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN ticket_board.declared_workflow() IS NULL THEN p_stage NOT IN ('backlog', 'done', 'cancelled')
                ELSE coalesce((SELECT NOT coalesce((s->>'terminal')::boolean, false)
                                 FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') s
                                WHERE s->>'name' = p_stage LIMIT 1), true)
                     AND NOT ticket_board.declared_parking_stage(p_stage) END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.project_stage_is_terminal(p_stage text)
RETURNS boolean LANGUAGE sql STABLE SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN ticket_board.declared_workflow() IS NULL THEN p_stage IN ('done', 'cancelled')
                ELSE coalesce((SELECT coalesce((s->>'terminal')::boolean, false)
                                 FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') s
                                WHERE s->>'name' = p_stage LIMIT 1), false) END;
$$;

-- {active, backlog, closed, stages: [[name, count]...]}: tickets in work; in parking stages; in terminal stages; and
-- each stage holding no work, by its own name, in the workflow's order.
CREATE OR REPLACE FUNCTION ticket_board.project_work_counts()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH c AS (SELECT t.state, ticket_board.project_stage_is_work(t.state) AS work,
                      ticket_board.project_stage_is_terminal(t.state) AS terminal
                 FROM ticket_board.tickets t),
         idle AS (SELECT c.state, count(*) AS n FROM c WHERE NOT c.work GROUP BY c.state),
         ordered AS (SELECT idle.state, idle.n,
                            coalesce((SELECT o.i FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages')
                                                 WITH ORDINALITY AS o(s, i) WHERE o.s->>'name' = idle.state), 1000) AS i
                       FROM idle)
    SELECT jsonb_build_object(
        'active', (SELECT count(*) FROM c WHERE c.work),
        'backlog', (SELECT count(*) FROM c WHERE NOT c.work AND NOT c.terminal),
        'closed', (SELECT count(*) FROM c WHERE c.terminal),
        'stages', coalesce((SELECT jsonb_agg(jsonb_build_array(o.state, o.n) ORDER BY o.i, o.state) FROM ordered o),
                           '[]'::jsonb));
$$;

-- Who may change the flag. True: only the User -- the active user-kind role, through the board service (the board
-- page). False (reopening): the User, or the control role. Returns the caller, which is recorded.
CREATE OR REPLACE FUNCTION ticket_board.project_completion_actor(p_completed boolean)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE actor text := ticket_board.current_app_actor();
BEGIN
    IF ticket_board.current_actor_role() = 'ticket_board_service' AND (
            (ticket_board.declared_workflow() IS NULL AND actor = 'user')
            OR EXISTS (SELECT FROM ticket_board.workflow_roles r
                        WHERE ticket_board.declared_workflow() IS NOT NULL AND r.name = actor
                          AND (r.definition->>'active')::boolean AND r.definition->>'kind' = 'user')) THEN
        RETURN actor;
    END IF;
    IF p_completed THEN
        RAISE EXCEPTION 'only the User marks a project complete, from its board page; % may reopen a project (clear '
                        'the flag) but never mark it complete', coalesce(nullif(actor, ''), 'this caller')
            USING ERRCODE = '42501';
    END IF;
    BEGIN
        PERFORM ticket_board.require_actor(ARRAY['director'], CASE WHEN ticket_board.declared_workflow() IS NULL
                                                                   THEN 'set_project_completed'
                                                                   ELSE 'set_manually_controlled' END);
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE EXCEPTION 'only the User or the Director may reopen a project (% was refused: %)', actor, SQLERRM
            USING ERRCODE = '42501';
    END;
    RETURN actor;
END;
$$;

-- Mark the project complete, or reopen it, with a reason. The same value again records nothing. Marking it complete
-- ends the empty spell: its pending notice goes stale and its phone event stands no longer.
CREATE OR REPLACE FUNCTION ticket_board.set_project_completed(p_completed boolean, p_reason text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE actor text; cur ticket_board.project_completion; v_active integer; now_at timestamptz := clock_timestamp();
BEGIN
    IF p_completed IS NULL THEN
        RAISE EXCEPTION 'a project is marked complete (true) or reopened (false)';
    END IF;
    actor := ticket_board.project_completion_actor(p_completed);
    IF btrim(coalesce(p_reason, '')) = '' THEN
        RAISE EXCEPTION '% needs a reason', CASE WHEN p_completed THEN 'marking a project complete' ELSE 'reopening a project' END;
    END IF;
    SELECT * INTO cur FROM ticket_board.project_completion WHERE id FOR UPDATE;
    v_active := (ticket_board.project_work_counts()->>'active')::integer;
    IF cur.completed = p_completed THEN
        RETURN jsonb_build_object('completed', cur.completed, 'changed', false, 'active', v_active, 'by', actor);
    END IF;
    UPDATE ticket_board.project_completion
       SET completed = p_completed, changed_at = now_at, changed_by = actor, reason = left(btrim(p_reason), 500)
     WHERE id;
    INSERT INTO ticket_board.project_completion_changes (at, changed_by, completed, reason, active)
    VALUES (now_at, actor, p_completed, left(btrim(p_reason), 500), v_active);
    IF p_completed THEN
        UPDATE ticket_board.project_idle_episodes SET closed_at = now_at, close_reason = 'completed'
         WHERE closed_at IS NULL;
        UPDATE ticket_board.project_idle_state SET empty_since = NULL WHERE id;
    END IF;
    RETURN jsonb_build_object('completed', p_completed, 'changed', true, 'active', v_active, 'by', actor, 'at', now_at);
END;
$$;

-- The evaluator, on every listener pass; restart-safe, its state these rows taken FOR UPDATE, the notice's dedupe key
-- the episode's. Never notifies anyone but the Director, then the User's phone bridge, once each per spell.
CREATE OR REPLACE FUNCTION ticket_board.note_project_idle(
    p_grace_seconds integer, p_escalate_seconds integer, p_now timestamptz DEFAULT clock_timestamp())
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE st ticket_board.project_idle_state; ep ticket_board.project_idle_episodes; done boolean;
    counts jsonb; v_active integer; v_last_move timestamptz; anchor text; queued bigint; v_event bigint; held text;
    grace interval := make_interval(secs => least(greatest(coalesce(p_grace_seconds, 60), 0), 3600));
    escalate interval := make_interval(secs => least(greatest(coalesce(p_escalate_seconds, 1800), 60), 86400));
    settled boolean;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_project_idle');
    SELECT * INTO st FROM ticket_board.project_idle_state WHERE id FOR UPDATE;
    SELECT c.completed INTO done FROM ticket_board.project_completion c WHERE c.id;
    counts := ticket_board.project_work_counts();
    v_active := (counts->>'active')::integer;
    SELECT * INTO ep FROM ticket_board.project_idle_episodes WHERE closed_at IS NULL FOR UPDATE;
    IF coalesce(done, false) OR v_active > 0 THEN
        IF ep.id IS NOT NULL THEN
            UPDATE ticket_board.project_idle_episodes
               SET closed_at = p_now, close_reason = CASE WHEN coalesce(done, false) THEN 'completed' ELSE 'work' END
             WHERE id = ep.id;
        END IF;
        UPDATE ticket_board.project_idle_state SET empty_since = NULL, evaluated_at = p_now WHERE id;
        RETURN jsonb_build_object('completed', coalesce(done, false), 'active', v_active, 'episode', NULL);
    END IF;
    UPDATE ticket_board.project_idle_state SET empty_since = coalesce(empty_since, p_now), evaluated_at = p_now
     WHERE id RETURNING * INTO st;
    -- The grace, re-checked before anything is sent: a ticket finishing and its successor filed a moment later is not
    -- an empty board, and a stage change within the grace starts it again.
    SELECT max(ns.entered_current_state_at) INTO v_last_move FROM ticket_board.ticket_notification_state ns;
    settled := p_now - st.empty_since >= grace AND (v_last_move IS NULL OR p_now - v_last_move >= grace);
    IF ep.id IS NULL AND settled THEN
        anchor := coalesce(ticket_board.provider_hold_anchor('director'),
                           (SELECT t.id FROM ticket_board.tickets t ORDER BY t.updated_at DESC NULLS LAST,
                                                                             t.ticket_number DESC LIMIT 1));
        SELECT string_agg(format('%s %s', x->>0, x->>1), ', ') INTO held FROM jsonb_array_elements(counts->'stages') x;
        INSERT INTO ticket_board.project_idle_episodes (opened_at, empty_since, counts, anchor_ticket, no_anchor,
                                                        escalate_at)
        VALUES (p_now, st.empty_since, counts, anchor, anchor IS NULL, p_now + escalate)
        RETURNING * INTO ep;
        IF anchor IS NOT NULL THEN
            queued := ticket_board.enqueue_notification(anchor, 'ticket_update', 'director',
                format('This project is not marked complete, but no work is set up: no ticket has been in an active '
                       'stage since %s (%s). Set up the next work. Only the User can mark the project complete, from '
                       'its board page; if nothing is set up within %s minutes, the User is told.',
                       to_char(st.empty_since AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI"Z"'),
                       coalesce(held, 'the board has no tickets'), floor(extract(epoch FROM escalate) / 60)::integer),
                jsonb_build_object('kind', 'project_incomplete', 'episode', ep.id, 'id', anchor,
                                   'target_role', 'director'),
                'project_incomplete:' || ep.id);
            UPDATE ticket_board.project_idle_episodes SET notification_id = queued WHERE id = ep.id RETURNING * INTO ep;
        END IF;
    ELSIF ep.id IS NOT NULL AND ep.escalated_at IS NULL AND settled AND p_now >= ep.escalate_at THEN
        INSERT INTO ticket_board.user_events (kind, ticket_id, detail)
        VALUES ('project_incomplete', NULL,
                format('since-%s-backlog-%s-closed-%s', floor(extract(epoch FROM st.empty_since))::bigint,
                       counts->>'backlog', counts->>'closed'))
        RETURNING id INTO v_event;
        UPDATE ticket_board.project_idle_episodes SET escalated_at = p_now, user_event_id = v_event
         WHERE id = ep.id RETURNING * INTO ep;
    END IF;
    RETURN jsonb_build_object('completed', false, 'active', 0, 'empty_since', st.empty_since, 'episode', ep.id,
                              'notification', ep.notification_id, 'no_anchor', ep.no_anchor,
                              'escalated', ep.escalated_at IS NOT NULL, 'user_event', ep.user_event_id);
END;
$$;

-- Whether the Director's notice may still be delivered: its spell is still on, and the project is not complete.
CREATE OR REPLACE FUNCTION ticket_board.project_incomplete_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.project_idle_episodes e
                    WHERE e.id = (p_payload->>'episode')::bigint AND e.closed_at IS NULL)
       AND NOT coalesce((SELECT c.completed FROM ticket_board.project_completion c WHERE c.id), false);
$$;

-- GET /api/project-completion: the flag, who set it and why, the counts, the empty spell. No ticket ids.
CREATE OR REPLACE FUNCTION ticket_board.project_completion_status()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT jsonb_build_object(
        'completed', c.completed, 'changed_at', c.changed_at, 'changed_by', c.changed_by, 'reason', c.reason,
        'active', (w.counts->>'active')::integer, 'backlog', (w.counts->>'backlog')::integer,
        'closed', (w.counts->>'closed')::integer,
        'idle', jsonb_build_object('since', s.empty_since, 'director_told_at', e.opened_at,
                                   'escalate_at', e.escalate_at, 'escalated_at', e.escalated_at,
                                   'no_anchor', e.no_anchor),
        'changes', coalesce((SELECT jsonb_agg(jsonb_build_object('at', h.at, 'by', h.changed_by, 'completed', h.completed,
                                                                 'reason', h.reason, 'active', h.active) ORDER BY h.id DESC)
                               FROM (SELECT * FROM ticket_board.project_completion_changes ORDER BY id DESC LIMIT 5) h),
                            '[]'::jsonb))
      FROM ticket_board.project_completion c
      CROSS JOIN (SELECT ticket_board.project_work_counts() AS counts) w
      LEFT JOIN ticket_board.project_idle_state s ON s.id
      LEFT JOIN ticket_board.project_idle_episodes e ON e.closed_at IS NULL
     WHERE c.id;
$$;

-- The phone bridge's events gain the kind, board-wide (SYRD-728's pattern).
DO $kinds$
DECLARE c record;
BEGIN
    FOR c IN SELECT conname FROM pg_constraint
              WHERE conrelid = 'ticket_board.user_events'::regclass AND contype = 'c'
                AND pg_get_constraintdef(oid) LIKE '%kind%' LOOP
        EXECUTE format('ALTER TABLE ticket_board.user_events DROP CONSTRAINT %I', c.conname);
    END LOOP;
END
$kinds$;
ALTER TABLE ticket_board.user_events
    ADD CONSTRAINT user_events_kind_known CHECK (kind = ANY (ARRAY['user_review', 'operator_blocker',
        'operation_failed', 'director_ad_hoc', 'director_capacity', 'provider_safety_hold', 'director_rebind',
        'project_incomplete'])),
    ADD CONSTRAINT user_events_notice_is_ad_hoc CHECK ((kind = 'director_ad_hoc') = (notice_id IS NOT NULL)),
    ADD CONSTRAINT user_events_ticket_unless_board_wide CHECK (
        kind = ANY (ARRAY['director_ad_hoc', 'director_capacity', 'provider_safety_hold', 'director_rebind',
                          'project_incomplete'])
        OR ticket_id IS NOT NULL);

-- The phone bridge's feed: a project_incomplete event stands while its spell is on.
CREATE OR REPLACE FUNCTION ticket_board.user_events_after(p_after bigint, p_limit integer)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT jsonb_build_object(
        'latest', (SELECT coalesce(max(id), 0) FROM ticket_board.user_events),
        'events', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                       'id', e.id,
                       'key', format('%s:%s:%s:%s', e.kind, coalesce(e.ticket_id, '-'), e.id,
                                     to_char(e.at AT TIME ZONE 'UTC', 'YYYYMMDD"T"HH24MISS.US')),
                       'kind', e.kind, 'ticket', coalesce(e.ticket_id, ''), 'detail', e.detail, 'at', e.at,
                       'title', coalesce(left(t.title, 120), ''),
                       'notice', CASE WHEN n.id IS NULL THEN NULL ELSE jsonb_build_object(
                           'title', n.title, 'message', n.message, 'urgent', n.urgent, 'reason', n.reason, 'requester_role',
                           n.requester_role, 'requester_pid', n.requester_pid, 'requester_generation',
                           n.requester_generation, 'digest', n.digest) END,
                       'standing', CASE e.kind
                           WHEN 'user_review' THEN t.state = e.detail
                                                   AND ticket_board.user_event_needs_user(t.state, t.assignee)
                           WHEN 'operator_blocker' THEN EXISTS (
                               SELECT FROM ticket_board.user_event_operator_waits w
                                WHERE w.ticket_id = e.ticket_id AND w.operator = e.detail)
                           -- SYRD-728: until a Director turn ends normally again.
                           WHEN 'director_capacity' THEN EXISTS (
                               SELECT FROM ticket_board.director_capacity_episodes d
                                WHERE d.user_event_id = e.id AND d.cleared_at IS NULL)
                           -- SYRD-672: until the provider account hold it began is cleared.
                           WHEN 'provider_safety_hold' THEN EXISTS (
                               SELECT FROM ticket_board.provider_account_holds h
                                WHERE h.user_event_id = e.id AND h.cleared_at IS NULL)
                           -- SYRD-738: a rebind that left no replacement, until one is applied or its hold is cleared.
                           WHEN 'director_rebind' THEN EXISTS (
                               SELECT FROM ticket_board.director_rebinds r
                                 JOIN ticket_board.provider_account_holds h ON h.id = r.hold_id
                                WHERE r.user_event_id = e.id AND r.state <> 'applied' AND h.cleared_at IS NULL
                                  AND NOT EXISTS (SELECT FROM ticket_board.director_rebinds later
                                                   WHERE later.hold_id = r.hold_id AND later.id > r.id
                                                     AND later.state = 'applied'))
                           -- SYRD-924: while its empty spell is on and the project is not marked complete.
                           WHEN 'project_incomplete' THEN EXISTS (
                               SELECT FROM ticket_board.project_idle_episodes p
                                WHERE p.user_event_id = e.id AND p.closed_at IS NULL)
                               AND NOT coalesce((SELECT c.completed FROM ticket_board.project_completion c WHERE c.id),
                                                false)
                           ELSE true END) ORDER BY e.id)
              FROM (SELECT * FROM ticket_board.user_events WHERE id > greatest(coalesce(p_after, 0), 0)
                     ORDER BY id LIMIT least(greatest(coalesce(p_limit, 20), 1), 50)) e
              LEFT JOIN ticket_board.tickets t ON t.id = e.ticket_id
              LEFT JOIN ticket_board.director_notices n ON n.id = e.notice_id), '[]'::jsonb));
$$;

-- The answer GET /api/diagnostics serves, with the project's completion (SYRD-924).
CREATE OR REPLACE FUNCTION ticket_board.board_diagnostics()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    now_at timestamptz := clock_timestamp();
    health ticket_board.listener_health;
    v_running boolean;
BEGIN
    SELECT * INTO health FROM ticket_board.listener_health WHERE singleton;
    v_running := health.published_at IS NOT NULL AND health.published_at >= now_at - interval '60 seconds';
    RETURN jsonb_build_object(
        'generated_at', now_at,
        'roles', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                       'role', r.name,
                       'active', r.active,
                       'runtime', r.runtime,
                       'target', r.target,
                       'state', CASE
                           WHEN NOT r.active OR r.runtime IS NULL THEN 'inactive'
                           WHEN a.role IS NOT NULL AND r.live IS TRUE THEN 'registered'
                           WHEN a.role IS NOT NULL AND r.live IS FALSE THEN 'registered, process gone'
                           WHEN a.role IS NOT NULL THEN 'registered, process unknown'
                           WHEN r.pane_up IS TRUE THEN 'pane up, not registered'
                           WHEN r.pane_up IS FALSE THEN 'no pane, not registered'
                           ELSE 'not registered, pane unknown' END,
                       'pane', jsonb_build_object('up', r.pane_up, 'process_live', r.live,
                                                  'seen_at', CASE WHEN r.seen THEN health.published_at END),
                       'registration', CASE WHEN a.role IS NULL THEN NULL ELSE jsonb_build_object(
                           'runtime', a.runtime, 'target', a.actual_target, 'registered_at', a.registered_at,
                           'generation', a.generation,
                           'matches_declaration', a.runtime IS NOT DISTINCT FROM r.runtime
                                                  AND a.actual_target IS NOT DISTINCT FROM r.target) END,
                       'model', r.model) ORDER BY r.name)
              FROM (SELECT w.name,
                           CASE WHEN jsonb_typeof(w.definition -> 'active') = 'boolean'
                                THEN (w.definition ->> 'active')::boolean ELSE false END AS active,
                           nullif(w.definition ->> 'runtime', '') AS runtime,
                           nullif(w.definition ->> 'target', '') AS target,
                           v_running AND health.panes ? w.name AS seen,
                           CASE WHEN v_running THEN (health.panes -> w.name ->> 'pane_up')::boolean END AS pane_up,
                           CASE WHEN v_running THEN (health.panes -> w.name ->> 'process_live')::boolean END AS live,
                           CASE WHEN v_running THEN health.panes -> w.name ->> 'model' END AS model
                      FROM ticket_board.workflow_roles w) r
              LEFT JOIN ticket_board.role_runtime_assignments a ON a.role = r.name), '[]'::jsonb),
        'listener', jsonb_build_object(
            'running', v_running,
            'pid', health.pid,
            'process_started_at', health.process_started_at,
            'connected_at', health.connected_at,
            'published_at', health.published_at,
            'seconds_since_published', floor(extract(epoch FROM now_at - health.published_at))::integer,
            'build_id', nullif(health.build_id, ''),
            'last_delivery', (SELECT jsonb_build_object('at', t.ts, 'role', t.target_role, 'kind', t.kind)
                                FROM ticket_board.notification_trace t
                               WHERE t.event IN ('send', 'send_unconfirmed')
                               ORDER BY t.ts DESC, t.id DESC LIMIT 1)),
        'deliveries', jsonb_build_object(
            'pending', coalesce((
                SELECT jsonb_agg(jsonb_build_object(
                           'reason', p.reason, 'count', p.n,
                           'oldest_age_seconds', floor(extract(epoch FROM now_at - p.oldest))::integer,
                           'next_attempt_at', p.next_at,
                           'next_attempt_in_seconds', floor(extract(epoch FROM p.next_at - now_at))::integer,
                           'roles', p.roles) ORDER BY p.n DESC, p.reason)
                  FROM (SELECT g.reason, sum(g.n)::integer AS n, min(g.oldest) AS oldest, min(g.next_at) AS next_at,
                               jsonb_object_agg(g.target_role, g.n) AS roles
                          FROM (SELECT ticket_board.notification_wait_reason(q.last_error) AS reason, q.target_role,
                                       count(*) AS n, min(q.created_at) AS oldest, min(q.next_attempt_at) AS next_at
                                  FROM ticket_board.ticket_notification_queue q
                                 WHERE q.claimed_at IS NULL AND q.dead_lettered_at IS NULL
                                 GROUP BY 1, 2) g
                         GROUP BY g.reason) p), '[]'::jsonb),
            'in_flight', (SELECT count(*) FROM ticket_board.ticket_notification_queue q
                           WHERE q.claimed_at IS NOT NULL AND q.dead_lettered_at IS NULL),
            'dead_lettered_last_day', (SELECT count(*) FROM ticket_board.ticket_notification_queue q
                                        WHERE q.dead_lettered_at >= now_at - interval '1 day'),
            -- SYRD-920: notices held behind a role's unsent draft, one entry per hold, with how long that draft has
            -- sat unchanged. Lengths and counts only: no draft text, no ticket (the alert names those).
            'unsent_drafts', coalesce((
                SELECT jsonb_agg(jsonb_build_object(
                           'reason', CASE WHEN e.draft_sha256 IS NULL THEN 'unreadable composer' ELSE 'unsent draft' END,
                           'role', e.target_role, 'target', e.target,
                           'draft_age_seconds', floor(extract(epoch FROM now_at - e.held_since))::integer,
                           'draft_length', e.draft_length,
                           'notices', (SELECT count(*) FROM ticket_board.ticket_notification_queue h
                                        WHERE h.id = ANY(e.notification_ids) AND h.dead_lettered_at IS NULL),
                           'director_told', e.alerted_at IS NOT NULL) ORDER BY e.held_since)
                  FROM ticket_board.composer_hold_episodes e WHERE e.cleared_at IS NULL), '[]'::jsonb)),
        -- SYRD-924: the completed flag, how much is in work, and the empty spell: times, counts, yes or no.
        'project', (SELECT jsonb_build_object('completed', c.completed, 'changed_at', c.changed_at,
                                              'changed_by', c.changed_by,
                                              'active', (ticket_board.project_work_counts()->>'active')::integer,
                                              'idle_since', s.empty_since,
                                              'director_told', e.notification_id IS NOT NULL,
                                              'escalated', e.escalated_at IS NOT NULL)
                      FROM ticket_board.project_completion c
                      LEFT JOIN ticket_board.project_idle_state s ON s.id
                      LEFT JOIN ticket_board.project_idle_episodes e ON e.closed_at IS NULL
                     WHERE c.id),
        'work_pause', (SELECT jsonb_build_object('mode', p.mode, 'began_at', p.began_at, 'began_by', p.began_by,
                                                 'reason', p.reason, 'stop_since', p.stop_since)
                         FROM ticket_board.work_pauses p WHERE p.ended_at IS NULL),
        'schema', (SELECT m.name FROM ticket_board.schema_migrations m ORDER BY m.seq DESC LIMIT 1));
END;
$$;

REVOKE ALL ON ticket_board.project_completion, ticket_board.project_completion_changes, ticket_board.project_idle_state,
    ticket_board.project_idle_episodes FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.project_completion_changes_id_seq, ticket_board.project_idle_episodes_id_seq
    FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.project_stage_is_work(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.project_stage_is_terminal(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.project_work_counts() FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.project_completion_actor(boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.set_project_completed(boolean, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_project_idle(integer, integer, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.project_incomplete_notice_is_current(jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.project_completion_status() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.set_project_completed(boolean, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.project_completion_status() TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_project_idle(integer, integer, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.project_incomplete_notice_is_current(jsonb) TO ticket_board_listener;

COMMIT;
