-- SYRD-1038 (pgu1088): autonomous mode -- release implementers' serial hold in
-- Director-owned final sign-off stages while the Director is out of quota.
--
-- * One per-board switch (`autonomous_mode_sessions`), off by default. Only
--   the User (active user-kind role via ticket_board_service) or the Director
--   (control role) may change it; every change is recorded in
--   `autonomous_mode_audit` with who, when, reason and trigger.
-- * While on (and the board is not paused: drain wins), any non-manual ticket
--   in a Director-owned review stage (found from the workflow document:
--   kind = 'review' and owners = ['director'], never hardcoded by name) is
--   stamped in `autonomous_mode_releases` and stops holding its implementer's
--   serial slot, so `settle_serial_focus` wakes the next queued ticket.
-- * Each release is sticky per ticket until its pass ends -- rework re-entering
--   implementation, deferring into draft, or reaching a terminal stage -- as
--   user_review_releases and blocked_slot_releases do, so neither turning the
--   switch off nor moving the released ticket to another review stage can
--   re-hold an implementer who has started other work, and a kick-back to a
--   busy implementer queues behind their active ticket.
-- * Automatic off: turns off on the Director's first board write after it was
--   turned on, or when a Director provider quota hold clears (not on lapse or
--   on replacement during a new quota failure).
-- * Return summary: while autonomous mode is on, individual Director transition
--   notices for released tickets are folded (suppressed/removed), and turning
--   the switch off enqueues one `autonomous_mode_summary` notice to the
--   Director listing each ticket released under that session with its stage,
--   candidate commit and base commit.
-- * Drain wins: a paused board starts nothing while autonomous mode is on;
--   resuming a pause while autonomous mode is still on applies pending
--   releases once the pause ends.
--
-- schema.sql carries the same objects; rbac.sql the same grants.

BEGIN;

CREATE TABLE IF NOT EXISTS ticket_board.autonomous_mode_sessions (
    id bigserial PRIMARY KEY,
    began_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    began_by text NOT NULL,
    reason text NOT NULL CHECK (btrim(reason) <> '' AND length(reason) <= 500),
    ended_at timestamptz,
    ended_by text,
    end_reason text CHECK (end_reason IS NULL OR length(end_reason) <= 500),
    end_trigger text CHECK (end_trigger IS NULL OR end_trigger IN ('manual', 'director_write', 'quota_hold_cleared')),
    summary_notice_id bigint,
    CHECK ((ended_at IS NULL) = (ended_by IS NULL)),
    CHECK ((ended_at IS NULL) = (end_trigger IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS autonomous_mode_sessions_current
    ON ticket_board.autonomous_mode_sessions ((true)) WHERE ended_at IS NULL;

CREATE TABLE IF NOT EXISTS ticket_board.autonomous_mode_audit (
    id bigserial PRIMARY KEY,
    session_id bigint REFERENCES ticket_board.autonomous_mode_sessions(id) ON DELETE SET NULL,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor text NOT NULL,
    enabled boolean NOT NULL,
    reason text NOT NULL DEFAULT '' CHECK (length(reason) <= 500),
    trigger text NOT NULL CHECK (trigger IN ('manual', 'director_write', 'quota_hold_cleared'))
);
CREATE INDEX IF NOT EXISTS autonomous_mode_audit_at_idx
    ON ticket_board.autonomous_mode_audit (at DESC, id DESC);

CREATE TABLE IF NOT EXISTS ticket_board.autonomous_mode_releases (
    id bigserial PRIMARY KEY,
    session_id bigint NOT NULL REFERENCES ticket_board.autonomous_mode_sessions(id) ON DELETE CASCADE,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    stage text NOT NULL,
    implementer text NOT NULL DEFAULT '',
    candidate text NOT NULL DEFAULT '',
    base_commit text NOT NULL DEFAULT '',
    released_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    left_stage_at timestamptz,
    suppressed_notice_count integer NOT NULL DEFAULT 0 CHECK (suppressed_notice_count >= 0)
);
CREATE UNIQUE INDEX IF NOT EXISTS autonomous_mode_releases_active
    ON ticket_board.autonomous_mode_releases (ticket_id) WHERE left_stage_at IS NULL;
CREATE INDEX IF NOT EXISTS autonomous_mode_releases_session
    ON ticket_board.autonomous_mode_releases (session_id, id);

-- True while autonomous mode is currently on AND p_ticket_id has an active release
-- under the open session matching its current stage (used to fold Director notices
-- and keep reminders quiet until the return summary).
CREATE OR REPLACE FUNCTION ticket_board.ticket_autonomous_mode_held(p_ticket_id text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM ticket_board.autonomous_mode_sessions s
        JOIN ticket_board.autonomous_mode_releases r ON r.session_id = s.id
        JOIN ticket_board.tickets t ON t.id = r.ticket_id
        WHERE s.ended_at IS NULL
          AND r.ticket_id = p_ticket_id
          AND r.left_stage_at IS NULL
          AND r.stage = t.state);
$$;

-- Director-owned review stages discovered solely from the declared workflow document.
CREATE OR REPLACE FUNCTION ticket_board.stage_is_director_review(p_stage text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.declared_workflow() IS NOT NULL
       AND EXISTS (
           SELECT FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') x
            WHERE x->>'name' = p_stage
              AND x->>'kind' = 'review'
              AND coalesce(x->'owners', '[]'::jsonb) = '["director"]'::jsonb);
$$;

-- Who may toggle autonomous mode: only the Director (control role) or the User.
CREATE OR REPLACE FUNCTION ticket_board.autonomous_mode_actor(p_action text)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    RETURN ticket_board.provider_account_hold_actor(p_action);
EXCEPTION WHEN insufficient_privilege THEN
    RAISE EXCEPTION 'only the Director or the User may change autonomous mode (% was refused: %)', p_action, SQLERRM
        USING ERRCODE = '42501';
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.actor_is_director(p_actor text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce(p_actor, '') <> ''
       AND ticket_board.current_actor_role() = 'ticket_board_service'
       AND CASE WHEN ticket_board.declared_workflow() IS NULL THEN p_actor = 'director'
                ELSE EXISTS (SELECT FROM ticket_board.workflow_roles r
                              WHERE r.name = p_actor
                                AND (r.definition->>'active')::boolean
                                AND r.definition->'capabilities' ? 'set_manually_controlled') END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.current_autonomous_mode()
RETURNS ticket_board.autonomous_mode_sessions LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT * FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL;
$$;

-- Best base commit known to PostgreSQL for a ticket's candidate (from size_scans).
CREATE OR REPLACE FUNCTION ticket_board.resolve_ticket_base_commit(p_ticket_id text, p_candidate text)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce((
        SELECT s.base
          FROM ticket_board.size_scans s
         WHERE s.ticket_id = p_ticket_id
           AND nullif(btrim(coalesce(s.base, '')), '') IS NOT NULL
         ORDER BY (s.candidate = coalesce(p_candidate, '')) DESC, s.scanned_at DESC
         LIMIT 1), '');
$$;

-- Record an externally resolved git merge-base for an open-session release row.
CREATE OR REPLACE FUNCTION ticket_board.record_autonomous_mode_release_base(p_ticket_id text, p_base_commit text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE v_base text := left(btrim(coalesce(p_base_commit, '')), 64);
BEGIN
    IF v_base = '' THEN RETURN; END IF;
    UPDATE ticket_board.autonomous_mode_releases r
       SET base_commit = v_base
      FROM ticket_board.autonomous_mode_sessions s
     WHERE r.session_id = s.id
       AND s.ended_at IS NULL
       AND r.ticket_id = p_ticket_id
       AND btrim(coalesce(r.base_commit, '')) = '';
END;
$$;

-- Stamp one eligible ticket as released under an open autonomous mode session, and
-- fold any undelivered Director transition notice already queued for this stage.
CREATE OR REPLACE FUNCTION ticket_board.stamp_autonomous_mode_release(p_session_id bigint, p_ticket_id text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_ticket ticket_board.tickets%ROWTYPE;
    v_impl text := '';
    v_base text := '';
    v_folded integer := 0;
BEGIN
    SELECT * INTO v_ticket FROM ticket_board.tickets t WHERE t.id = p_ticket_id;
    IF v_ticket.id IS NULL OR v_ticket.manually_controlled
       OR NOT ticket_board.stage_is_director_review(v_ticket.state) THEN
        RETURN false;
    END IF;
    IF EXISTS (SELECT FROM ticket_board.autonomous_mode_releases r
                WHERE r.ticket_id = p_ticket_id AND r.left_stage_at IS NULL) THEN
        RETURN false;
    END IF;
    SELECT coalesce(ns.last_implementer_assignee, '') INTO v_impl
      FROM ticket_board.ticket_notification_state ns WHERE ns.ticket_id = p_ticket_id;
    v_base := ticket_board.resolve_ticket_base_commit(p_ticket_id, v_ticket.commit_hash);
    WITH dropped AS (
        DELETE FROM ticket_board.ticket_notification_queue q
         WHERE q.ticket_id = p_ticket_id
           AND q.target_role = 'director'
           AND q.kind = 'transition'
           AND coalesce(q.payload->>'new_state', q.payload->>'state') = v_ticket.state
           AND q.claimed_at IS NULL
           AND q.dead_lettered_at IS NULL
        RETURNING q.id, q.kind)
    SELECT count(*) INTO v_folded FROM dropped;
    INSERT INTO ticket_board.autonomous_mode_releases
        (session_id, ticket_id, stage, implementer, candidate, base_commit, suppressed_notice_count)
    VALUES
        (p_session_id, p_ticket_id, v_ticket.state, coalesce(v_impl, ''),
         coalesce(v_ticket.commit_hash, ''), coalesce(v_base, ''), v_folded);
    RETURN true;
END;
$$;

-- Apply autonomous mode releases to all eligible tickets currently in Director-owned
-- review stages and settle serial focus so queued work wakes. Drain wins: does
-- nothing while any work pause stands.
CREATE OR REPLACE FUNCTION ticket_board.apply_autonomous_mode_releases()
RETURNS integer LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    cur ticket_board.autonomous_mode_sessions;
    v_tid text;
    v_role text;
    v_count integer := 0;
BEGIN
    IF ticket_board.declared_workflow() IS NULL THEN RETURN 0; END IF;
    SELECT * INTO cur FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL;
    IF cur.id IS NULL THEN RETURN 0; END IF;
    IF EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL) THEN
        RETURN 0;
    END IF;
    FOR v_tid IN
        SELECT t.id
          FROM ticket_board.tickets t
         WHERE NOT t.manually_controlled
           AND ticket_board.stage_is_director_review(t.state)
           AND NOT EXISTS (SELECT FROM ticket_board.autonomous_mode_releases r
                            WHERE r.ticket_id = t.id AND r.left_stage_at IS NULL AND r.session_id = cur.id)
         ORDER BY t.ticket_number, t.id
    LOOP
        -- SYRD-1038: if a ticket still in Director review was released under an earlier
        -- session, supersede that stamp under cur.id in the same transaction so it stays
        -- continuously released, reminders stay suppressed, and this session's summary lists it.
        UPDATE ticket_board.autonomous_mode_releases
           SET left_stage_at = clock_timestamp()
         WHERE ticket_id = v_tid AND left_stage_at IS NULL AND session_id IS DISTINCT FROM cur.id;
        IF ticket_board.stamp_autonomous_mode_release(cur.id, v_tid) THEN
            v_count := v_count + 1;
        END IF;
    END LOOP;
    IF v_count > 0 THEN
        FOR v_role IN
            SELECT DISTINCT btrim(lower(owner)) AS name
              FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') x,
                   jsonb_array_elements_text(x->'owners') AS owner
             WHERE x->>'kind' = 'implementation'
             ORDER BY 1
        LOOP
            PERFORM ticket_board.settle_serial_focus(v_role, true);
        END LOOP;
    END IF;
    RETURN v_count;
END;
$$;

-- Close the open autonomous mode session, record the audit entry, and enqueue ONE
-- return summary notice to the Director listing every ticket released under it
-- (stage, candidate, base). Releases nothing and re-holds nothing (sticky releases).
CREATE OR REPLACE FUNCTION ticket_board.end_autonomous_mode(
    p_trigger text, p_actor text, p_reason text DEFAULT '')
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    cur ticket_board.autonomous_mode_sessions;
    now_at timestamptz := clock_timestamp();
    v_reason text := left(btrim(coalesce(p_reason, '')), 500);
    v_actor text := coalesce(nullif(btrim(coalesce(p_actor, '')), ''), 'director');
    v_tickets jsonb := '[]'::jsonb;
    v_lines text := '';
    v_count integer := 0;
    v_folded integer := 0;
    v_first_ticket text;
    v_anchor text;
    v_notice_id bigint;
    v_msg text;
    r record;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('ticket_board.autonomous_mode_sessions'));
    SELECT * INTO cur FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL FOR UPDATE;
    IF cur.id IS NULL THEN
        RETURN jsonb_build_object('enabled', false, 'changed', false);
    END IF;
    UPDATE ticket_board.autonomous_mode_sessions
       SET ended_at = now_at,
           ended_by = v_actor,
           end_reason = nullif(v_reason, ''),
           end_trigger = p_trigger
     WHERE id = cur.id
     RETURNING * INTO cur;
    INSERT INTO ticket_board.autonomous_mode_audit (session_id, at, actor, enabled, reason, trigger)
    VALUES (cur.id, now_at, v_actor, false, v_reason, p_trigger);

    FOR r IN
        SELECT rel.id, rel.ticket_id, rel.stage,
               t.state AS current_stage,
               rel.implementer,
               coalesce(nullif(t.commit_hash, ''), rel.candidate, '') AS candidate,
               coalesce(nullif(rel.base_commit, ''),
                        ticket_board.resolve_ticket_base_commit(
                            rel.ticket_id, coalesce(nullif(t.commit_hash, ''), rel.candidate, '')),
                        '') AS base_commit,
               rel.released_at, rel.left_stage_at, rel.suppressed_notice_count
          FROM ticket_board.autonomous_mode_releases rel
          LEFT JOIN ticket_board.tickets t ON t.id = rel.ticket_id
         WHERE rel.session_id = cur.id
         ORDER BY rel.id
    LOOP
        v_count := v_count + 1;
        v_folded := v_folded + coalesce(r.suppressed_notice_count, 0);
        IF v_first_ticket IS NULL THEN v_first_ticket := r.ticket_id; END IF;
        v_tickets := v_tickets || jsonb_build_array(jsonb_build_object(
            'ticket_id', r.ticket_id,
            'stage', r.stage,
            'current_stage', coalesce(r.current_stage, r.stage),
            'implementer', r.implementer,
            'candidate', r.candidate,
            'base', r.base_commit,
            'released_at', r.released_at,
            'left_stage_at', r.left_stage_at,
            'suppressed_notices', r.suppressed_notice_count));
        v_lines := v_lines || format(
            E'\n- %s: stage=%s, candidate=%s, base=%s',
            r.ticket_id,
            r.stage,
            coalesce(nullif(r.candidate, ''), '(none)'),
            CASE WHEN coalesce(nullif(r.candidate, ''), '') = '' THEN '(none)'
                 ELSE coalesce(nullif(r.base_commit, ''), '(unknown)') END);
    END LOOP;

    v_anchor := coalesce(v_first_ticket, ticket_board.director_notice_anchor());
    IF v_anchor IS NOT NULL THEN
        IF v_count > 0 THEN
            v_msg := format(
                'Autonomous mode ended (session %s, %s by %s%s). %s ticket(s) released while on:%s%s',
                cur.id, p_trigger, v_actor,
                CASE WHEN v_reason <> '' THEN ': ' || left(v_reason, 200) ELSE '' END,
                v_count,
                v_lines,
                CASE WHEN v_folded > 0
                     THEN format(E'\n(%s individual Director transition notice(s) folded into this summary. '
                                 'Released tickets stay released until they return to implementation, are deferred, or finish.)', v_folded)
                     ELSE E'\n(Released tickets stay released until they return to implementation, are deferred, or finish.)' END);
        ELSE
            v_msg := format(
                'Autonomous mode ended (session %s, %s by %s%s). No tickets were released while it was on.',
                cur.id, p_trigger, v_actor,
                CASE WHEN v_reason <> '' THEN ': ' || left(v_reason, 200) ELSE '' END);
        END IF;
        v_notice_id := ticket_board.enqueue_notification(
            v_anchor, 'ticket_update', 'director', v_msg,
            jsonb_build_object(
                'kind', 'autonomous_mode_summary',
                'reason', 'autonomous_mode_summary',
                'id', v_anchor,
                'target_role', 'director',
                'session', cur.id,
                'trigger', p_trigger,
                'ended_by', v_actor,
                'end_reason', v_reason,
                'released_count', v_count,
                'folded_notices', v_folded,
                'tickets', v_tickets),
            format('autonomous-mode-summary:%s', cur.id));
        UPDATE ticket_board.autonomous_mode_sessions
           SET summary_notice_id = v_notice_id
         WHERE id = cur.id;
    END IF;

    PERFORM pg_notify('ticket_board_state_transition',
                      jsonb_build_object('kind', 'autonomous_mode', 'enabled', false,
                                         'session', cur.id, 'trigger', p_trigger)::text);
    RETURN jsonb_build_object(
        'enabled', false, 'changed', true, 'session', cur.id, 'by', v_actor,
        'trigger', p_trigger, 'reason', v_reason,
        'released_count', v_count, 'folded_notices', v_folded,
        'summary_notice_id', v_notice_id, 'tickets', v_tickets);
END;
$$;

-- Set autonomous mode on or off (User or Director only).
CREATE OR REPLACE FUNCTION ticket_board.set_autonomous_mode(p_enabled boolean, p_reason text DEFAULT '')
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text;
    cur ticket_board.autonomous_mode_sessions;
    v_reason text := left(btrim(coalesce(p_reason, '')), 500);
    now_at timestamptz := clock_timestamp();
    v_paused boolean;
    v_released integer := 0;
BEGIN
    IF p_enabled IS NULL THEN RAISE EXCEPTION 'autonomous mode needs enabled: true or false'; END IF;
    PERFORM set_config('ticket_board.in_set_autonomous_mode', 'on', true);
    actor := ticket_board.autonomous_mode_actor('set_autonomous_mode');
    PERFORM pg_advisory_xact_lock(hashtext('ticket_board.autonomous_mode_sessions'));
    SELECT * INTO cur FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL FOR UPDATE;
    IF p_enabled THEN
        IF v_reason = '' THEN RAISE EXCEPTION 'turning autonomous mode on needs a reason'; END IF;
        IF cur.id IS NOT NULL THEN
            RETURN jsonb_build_object(
                'enabled', true, 'changed', false, 'session', cur.id, 'by', cur.began_by,
                'paused', EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL),
                'released', 0);
        END IF;
        INSERT INTO ticket_board.autonomous_mode_sessions (began_at, began_by, reason)
        VALUES (now_at, actor, v_reason)
        RETURNING * INTO cur;
        INSERT INTO ticket_board.autonomous_mode_audit (session_id, at, actor, enabled, reason, trigger)
        VALUES (cur.id, now_at, actor, true, v_reason, 'manual');
        v_paused := EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL);
        IF NOT v_paused THEN
            v_released := ticket_board.apply_autonomous_mode_releases();
        END IF;
        PERFORM pg_notify('ticket_board_state_transition',
                          jsonb_build_object('kind', 'autonomous_mode', 'enabled', true,
                                             'session', cur.id, 'paused', v_paused)::text);
        RETURN jsonb_build_object(
            'enabled', true, 'changed', true, 'session', cur.id, 'by', actor,
            'reason', v_reason, 'paused', v_paused, 'released', v_released);
    END IF;
    IF cur.id IS NULL THEN
        RETURN jsonb_build_object('enabled', false, 'changed', false);
    END IF;
    RETURN ticket_board.end_autonomous_mode('manual', actor, v_reason);
END;
$$;

-- Automatic off on the Director's first board write after autonomous mode was turned on.
CREATE OR REPLACE FUNCTION ticket_board.auto_disable_autonomous_mode_if_director()
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE actor text;
BEGIN
    IF current_setting('ticket_board.in_set_autonomous_mode', true) = 'on' THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (SELECT FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL) THEN
        RETURN NULL;
    END IF;
    actor := ticket_board.current_app_actor();
    IF NOT ticket_board.actor_is_director(actor) THEN
        RETURN NULL;
    END IF;
    RETURN ticket_board.end_autonomous_mode('director_write', actor, 'Director board write');
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.trigger_autonomous_mode_director_write()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.auto_disable_autonomous_mode_if_director();
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.record_autonomous_mode_release()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    cur ticket_board.autonomous_mode_sessions;
    v_kind text;
    v_terminal boolean;
BEGIN
    IF ticket_board.declared_workflow() IS NULL THEN RETURN NULL; END IF;
    IF TG_OP = 'UPDATE'
       AND OLD.state IS NOT DISTINCT FROM NEW.state
       AND OLD.manually_controlled IS NOT DISTINCT FROM NEW.manually_controlled THEN
        RETURN NULL;
    END IF;
    v_kind := ticket_board.declared_stage_kind(NEW.state);
    SELECT coalesce((x->>'terminal')::boolean, false) INTO v_terminal
      FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') x
     WHERE x->>'name' = NEW.state;
    -- SYRD-1038: keep the sticky release until the pass ends (rework re-entering
    -- implementation, deferring into draft, or reaching a terminal stage), as
    -- user_review_releases and blocked_slot_releases do, so moving a released
    -- ticket to another review stage never re-holds an implementer who started
    -- other work.
    IF v_kind IN ('implementation', 'draft') OR coalesce(v_terminal, false) THEN
        UPDATE ticket_board.autonomous_mode_releases
           SET left_stage_at = clock_timestamp()
         WHERE ticket_id = NEW.id AND left_stage_at IS NULL;
        RETURN NULL;
    END IF;
    IF NOT NEW.manually_controlled AND ticket_board.stage_is_director_review(NEW.state) THEN
        -- Serialize against concurrent set_autonomous_mode(true) so a ticket entering
        -- Director review while the switch is turning on is never missed.
        PERFORM pg_advisory_xact_lock(hashtext('ticket_board.autonomous_mode_sessions'));
        SELECT * INTO cur FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL;
        IF cur.id IS NOT NULL
           AND NOT EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL) THEN
            UPDATE ticket_board.autonomous_mode_releases
               SET left_stage_at = clock_timestamp()
             WHERE ticket_id = NEW.id AND left_stage_at IS NULL
               AND (session_id IS DISTINCT FROM cur.id OR stage IS DISTINCT FROM NEW.state);
            PERFORM ticket_board.stamp_autonomous_mode_release(cur.id, NEW.id);
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

-- Trigger ordering on tickets:
--   1. tickets_z_0_autonomous_mode_director_write (auto-off on direct SQL Director write)
--   2. tickets_za_autonomous_mode_release (stamp/clear sticky release BEFORE notify & settle_serial_focus)
DROP TRIGGER IF EXISTS tickets_z_0_autonomous_mode_director_write ON ticket_board.tickets;
CREATE TRIGGER tickets_z_0_autonomous_mode_director_write
AFTER INSERT OR UPDATE ON ticket_board.tickets
FOR EACH ROW EXECUTE FUNCTION ticket_board.trigger_autonomous_mode_director_write();

DROP TRIGGER IF EXISTS ticket_comments_z_autonomous_mode_director_write ON ticket_board.ticket_comments;
CREATE TRIGGER ticket_comments_z_autonomous_mode_director_write
AFTER INSERT ON ticket_board.ticket_comments
FOR EACH ROW EXECUTE FUNCTION ticket_board.trigger_autonomous_mode_director_write();

DROP TRIGGER IF EXISTS ticket_blockers_z_0_autonomous_mode_director_write ON ticket_board.ticket_blockers;
CREATE TRIGGER ticket_blockers_z_0_autonomous_mode_director_write
AFTER INSERT OR UPDATE OR DELETE ON ticket_board.ticket_blockers
FOR EACH ROW EXECUTE FUNCTION ticket_board.trigger_autonomous_mode_director_write();

DROP TRIGGER IF EXISTS tickets_za_autonomous_mode_release ON ticket_board.tickets;
CREATE TRIGGER tickets_za_autonomous_mode_release
AFTER INSERT OR UPDATE ON ticket_board.tickets
FOR EACH ROW EXECUTE FUNCTION ticket_board.record_autonomous_mode_release();

-- Read-only status for GET /api/autonomous-mode and ticket-board-read autonomous.
CREATE OR REPLACE FUNCTION ticket_board.autonomous_mode_status()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT jsonb_build_object(
        'enabled', EXISTS (SELECT FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL),
        'paused', EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL),
        'director_review_stages', coalesce((
            SELECT jsonb_agg(x->>'name' ORDER BY o.i)
              FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') WITH ORDINALITY AS o(x, i)
             WHERE x->>'kind' = 'review'
               AND coalesce(x->'owners', '[]'::jsonb) = '["director"]'::jsonb), '[]'::jsonb),
        'session', (
            SELECT jsonb_build_object(
                'id', s.id, 'began_at', s.began_at, 'began_by', s.began_by, 'reason', s.reason,
                'released', coalesce((
                    SELECT jsonb_agg(jsonb_build_object(
                        'ticket_id', r.ticket_id, 'stage', r.stage, 'implementer', r.implementer,
                        'candidate', coalesce(nullif(t.commit_hash, ''), r.candidate, ''),
                        'base', coalesce(nullif(r.base_commit, ''),
                                         ticket_board.resolve_ticket_base_commit(
                                             r.ticket_id, coalesce(nullif(t.commit_hash, ''), r.candidate, '')),
                                         ''),
                        'released_at', r.released_at, 'left_stage_at', r.left_stage_at,
                        'suppressed_notices', r.suppressed_notice_count) ORDER BY r.id)
                      FROM ticket_board.autonomous_mode_releases r
                      LEFT JOIN ticket_board.tickets t ON t.id = r.ticket_id
                     WHERE r.session_id = s.id), '[]'::jsonb))
              FROM ticket_board.autonomous_mode_sessions s WHERE s.ended_at IS NULL),
        'active_releases', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'ticket_id', r.ticket_id, 'stage', r.stage, 'session_id', r.session_id,
                'implementer', r.implementer, 'released_at', r.released_at) ORDER BY r.id)
              FROM ticket_board.autonomous_mode_releases r WHERE r.left_stage_at IS NULL), '[]'::jsonb),
        'recent', coalesce((
            SELECT jsonb_agg(row_data ORDER BY (row_data->>'id')::bigint DESC) FROM (
                SELECT jsonb_build_object(
                    'id', s.id, 'began_at', s.began_at, 'began_by', s.began_by, 'reason', s.reason,
                    'ended_at', s.ended_at, 'ended_by', s.ended_by, 'end_reason', s.end_reason,
                    'end_trigger', s.end_trigger, 'summary_notice_id', s.summary_notice_id,
                    'released_count', (SELECT count(*) FROM ticket_board.autonomous_mode_releases r
                                        WHERE r.session_id = s.id)) AS row_data
                  FROM ticket_board.autonomous_mode_sessions s
                 WHERE s.ended_at IS NOT NULL
                 ORDER BY s.id DESC LIMIT 5) sub), '[]'::jsonb),
        'audit', coalesce((
            SELECT jsonb_agg(row_data ORDER BY (row_data->>'id')::bigint DESC) FROM (
                SELECT jsonb_build_object(
                    'id', a.id, 'session_id', a.session_id, 'at', a.at, 'actor', a.actor,
                    'enabled', a.enabled, 'reason', a.reason, 'trigger', a.trigger) AS row_data
                  FROM ticket_board.autonomous_mode_audit a
                 ORDER BY a.id DESC LIMIT 20) sub), '[]'::jsonb));
$$;

CREATE OR REPLACE FUNCTION ticket_board.ticket_current_reserved_ticket(p_implementer text,p_excluding_ticket_id text DEFAULT NULL)
RETURNS text LANGUAGE sql STABLE AS $$
 -- Which ticket holds an implementer's one serial slot. Under the default
 -- 'review' policy: its own implementation ticket, or one of its tickets in a
 -- review stage. Under a tenant's 'lifecycle' policy (SYRD-276) a ticket also
 -- keeps holding its implementer wherever else it goes before it is finished --
 -- analysis after a User reopen, most importantly -- so a kickback can never
 -- leave that implementer free to take a second ticket and then hand the first
 -- one back to them. Terminal stages, parked tickets, draft stages and manual
 -- control never hold.
 --
 -- Under a pull policy (SYRD-539) a review stage holds only until the ticket's
 -- declared approval out of `release_after` is recorded; rework re-entering
 -- implementation clears that record, so it holds its author again.
 --
 -- SYRD-582: under the default 'review' policy on a Director-dispatched board,
 -- a ticket that has reached a human's review (user_review_releases) holds
 -- nothing: its author is free for the next ticket while the User reviews,
 -- and stays free through the stages after it. Rework re-entering
 -- implementation clears that record and queues behind the author's new
 -- active ticket. Every other review stage still holds, the lifecycle policy
 -- still holds through User review, and a pull board keeps its own release.
 --
 -- SYRD-1038: a ticket stamped in autonomous_mode_releases while in a
 -- Director-owned review stage holds nothing until its pass ends (rework
 -- re-entering implementation, deferring into draft, or reaching a terminal
 -- stage), even after autonomous mode turns off or the ticket advances to a
 -- later review stage, so an implementer who has started other work is never
 -- re-reserved mid-flight.
 --
 -- SYRD-568: an implementer may have several tickets assigned in its
 -- implementation stage, and only one of them holds the slot.
 --
 -- A ticket with an unresolved blocker holds nothing. SYRD-772: past
 -- implementation too -- a ticket behind another ticket, another board or a
 -- person is recorded as released when its blocker is (blocked_slot_releases),
 -- and stays released once unblocked, until rework re-enters implementation, so
 -- it never takes the slot back from the work handed over. Work past
 -- implementation that holds its author comes first, as it always did; among
 -- implementation work the ticket already active (ticket_board.serial_focus)
 -- keeps the slot while it still qualifies, so work routed later, or unblocked
 -- later, never takes it from work under way; otherwise the lowest ticket
 -- number, which is the queue's stated order.
 SELECT CASE WHEN ticket_board.declared_workflow() IS NULL THEN ticket_board.legacy_current_reserved_ticket(p_implementer,p_excluding_ticket_id)
 --
 -- The document is read once and its stages joined, and only tickets that
 -- name the implementer are considered: the waiting check asks this for every
 -- queued ticket, and reading the document again for every ticket on the
 -- board made that seconds (SYRD-568). The conditions are the same.
 ELSE (
 WITH doc AS MATERIALIZED (SELECT ticket_board.declared_workflow() AS cfg),
 stages AS MATERIALIZED (
   SELECT x->>'name' AS name, x->>'kind' AS kind, coalesce((x->>'terminal')::boolean, false) AS terminal
   FROM doc, jsonb_array_elements(doc.cfg->'stages') x)
 SELECT t.id FROM ticket_board.tickets t
 JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id=t.id
 JOIN stages s ON s.name=t.state
 LEFT JOIN ticket_board.serial_focus f ON f.implementer=p_implementer AND f.ticket_id=t.id
 WHERE (p_excluding_ticket_id IS NULL OR t.id<>p_excluding_ticket_id) AND NOT t.manually_controlled
 AND (t.assignee=p_implementer OR ns.last_implementer_assignee=p_implementer)
 AND (
   (s.kind IN ('implementation','review')
    AND (CASE WHEN s.kind='implementation' THEN t.assignee ELSE ns.last_implementer_assignee END)=p_implementer
    AND NOT (s.kind='review' AND ticket_board.declared_scheduling() IS NOT NULL
             AND EXISTS (SELECT FROM ticket_board.pull_releases r WHERE r.ticket_id=t.id))
    AND NOT (s.kind='review' AND ticket_board.declared_scheduling() IS NULL
             AND coalesce((SELECT d.cfg->>'reservation' FROM doc d),'review')='review'
             AND EXISTS (SELECT FROM ticket_board.user_review_releases u WHERE u.ticket_id=t.id))
    AND NOT (s.kind='implementation' AND ticket_board.ticket_has_unresolved_blockers(t.id)))
   OR (coalesce((SELECT d.cfg->>'reservation' FROM doc d),'review')='lifecycle'
    AND s.kind='system' AND NOT s.terminal AND NOT t.parked
    AND ns.last_implementer_assignee=p_implementer)
 )
 AND NOT (s.kind<>'implementation' AND EXISTS (SELECT FROM ticket_board.blocked_slot_releases b WHERE b.ticket_id=t.id))
 AND NOT (s.kind<>'implementation' AND EXISTS (SELECT FROM ticket_board.autonomous_mode_releases a WHERE a.ticket_id=t.id AND a.left_stage_at IS NULL))
 ORDER BY s.kind='implementation', f.ticket_id IS NULL, t.ticket_number LIMIT 1) END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.notify_ticket_state_transition()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    current_state text;
    current_assignee text;
    message text;
    recommendation text;
    note text;
BEGIN
    IF current_setting('ticket_board.suppress_create_notify', true) = 'on' THEN
        RETURN NULL;
    END IF;
    IF current_setting('ticket_board.suppress_transition_notify', true) = 'on' THEN
        RETURN NULL;
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF OLD.state IS NOT DISTINCT FROM NEW.state THEN
            RETURN NULL;
        END IF;
        -- Manual control is a deliberate silence: no nudges, no reminders, no
        -- announcement of every edit while the Director steers a ticket by
        -- hand. It was also silencing the one message that is not a reminder.
        -- An actionable transition that moves work to a DIFFERENT owner is a
        -- handoff, and the new owner is the one person who cannot be expected
        -- to find out any other way -- on the live case, Audit sat idle while
        -- the work waited for it, and a Director had to hand-deliver a comment
        -- (SYRD-107).
        --
        -- Narrow on purpose, and every clause is a case that must stay silent:
        -- a destination nobody owns or that notifies nobody has no target at
        -- all, and a move that keeps the same owner is not a handoff.
        IF coalesce(OLD.manually_controlled, false) OR coalesce(NEW.manually_controlled, false) THEN
            IF ticket_board.transition_target_role(NEW.state, NEW.assignee) IS NULL
               OR ticket_board.transition_target_role(NEW.state, NEW.assignee)
                  IS NOT DISTINCT FROM ticket_board.transition_target_role(OLD.state, OLD.assignee) THEN
                RETURN NULL;
            END IF;
        END IF;
        IF ticket_board.ticket_has_unresolved_blockers(NEW.id) THEN
            RETURN NULL;
        END IF;
        -- SYRD-568: a ticket waiting in its implementer's queue is handed over
        -- when it becomes that implementer's active ticket, by
        -- settle_serial_focus, and not before.
        IF ticket_board.ticket_serial_waiting(NEW.id) THEN
            RETURN NULL;
        END IF;
        -- SYRD-1038: while autonomous mode is on, Director transition notices for
        -- released tickets are folded into the single return summary notice.
        IF ticket_board.transition_target_role(NEW.state, NEW.assignee) = 'director'
           AND ticket_board.ticket_autonomous_mode_held(NEW.id) THEN
            UPDATE ticket_board.autonomous_mode_releases
               SET suppressed_notice_count = suppressed_notice_count + 1
             WHERE ticket_id = NEW.id AND left_stage_at IS NULL AND stage = NEW.state;
            RETURN NULL;
        END IF;
        message := ticket_board.transition_message(
            NEW.id,
            NEW.title,
            OLD.state,
            NEW.state,
            ticket_board.ticket_state_already_announced(
                NEW.id,
                ticket_board.transition_target_role(NEW.state, NEW.assignee),
                NEW.state
            )
        );
        IF OLD.state = 'inspection' AND NEW.state = 'in_progress' THEN
            SELECT c.text
            INTO recommendation
            FROM ticket_board.ticket_comments AS c
            WHERE c.ticket_id = NEW.id
              AND btrim(c.text) <> ''
              AND c.xmin = pg_current_xact_id()::xid
            ORDER BY c.position DESC
            LIMIT 1;
            IF recommendation IS NOT NULL THEN
                message := message || ': ' || recommendation;
            END IF;
        END IF;
        -- SYRD-838: a note the User typed with an acceptance is for the Director, who acts on it while closing
        -- the ticket, so it rides in the notice that hands the ticket over. It is the User's comment written by
        -- this same acceptance -- Accept carries it as the action's own text -- and only an approval out of the
        -- User's review counts, so a message sent back with the ticket, or a comment from before, is never one.
        -- A long note is cut in the notice; the comment keeps all of it.
        IF (ticket_board.declared_workflow() IS NULL AND OLD.state = 'user_review' AND NEW.user_signoff)
           OR EXISTS (
               SELECT FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') AS s,
                           jsonb_array_elements(ticket_board.declared_workflow()->'transitions') AS x
               WHERE s->>'name' = OLD.state AND s->>'kind' = 'review' AND s->'owners' ? 'user'
                 AND x->>'from' = OLD.state AND x->>'to' = NEW.state AND x->>'primitive' = 'approve'
                 AND x->>'action' = current_setting('ticket_board.workflow_action', true)) THEN
            SELECT btrim(c.text)
            INTO note
            FROM ticket_board.ticket_comments AS c
            WHERE c.ticket_id = NEW.id
              AND c.who = 'user'
              AND btrim(c.text) <> ''
              AND c.xmin = pg_current_xact_id()::xid
            ORDER BY c.position DESC
            LIMIT 1;
            IF note IS NOT NULL THEN
                message := message || ': the User accepted it, with a note: '
                    || CASE WHEN char_length(note) <= 4000 THEN note
                            ELSE left(note, 4000) || ' ... (the whole note is the User''s comment on the ticket)' END;
            END IF;
        -- SYRD-1023: a message the User sent to the Director from User Review (user_send_to_director into
        -- user_feedback, or user_reopen into analysis, on declared and legacy boards alike) rides in the
        -- transition notice handed to the Director's pane. Only the User's comment written in this same
        -- transaction counts, so an earlier comment or a Director-initiated move never re-sends old text.
        ELSIF (ticket_board.declared_workflow() IS NULL
               AND OLD.state = 'user_review' AND NOT NEW.user_signoff AND NEW.state = 'analysis')
           OR EXISTS (
               SELECT FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') AS s,
                           jsonb_array_elements(ticket_board.declared_workflow()->'stages') AS d,
                           jsonb_array_elements(ticket_board.declared_workflow()->'transitions') AS x
               WHERE s->>'name' = OLD.state AND s->>'kind' = 'review' AND s->'owners' ? 'user'
                 AND d->>'name' = NEW.state AND d->>'kind' <> 'review' AND d->'owners' = '["director"]'::jsonb
                 AND x->>'from' = OLD.state AND x->>'to' = NEW.state AND x->>'primitive' <> 'approve'
                 AND x->>'action' = current_setting('ticket_board.workflow_action', true)) THEN
            SELECT btrim(c.text)
            INTO note
            FROM ticket_board.ticket_comments AS c
            WHERE c.ticket_id = NEW.id
              AND c.who = 'user'
              AND btrim(c.text) <> ''
              AND c.xmin = pg_current_xact_id()::xid
            ORDER BY c.position DESC
            LIMIT 1;
            IF note IS NOT NULL THEN
                message := message || ': the User sent a message: '
                    || CASE WHEN char_length(note) <= 4000 THEN note
                            ELSE left(note, 4000) || ' ... (the whole message is the User''s comment on the ticket)' END;
            END IF;
        END IF;

        PERFORM ticket_board.enqueue_transition_notification(
            NEW.id,
            NEW.title,
            OLD.state,
            NEW.state,
            NEW.assignee,
            NEW.updated_at,
            NEW.ticket_number,
            message
        );
        RETURN NULL;
    END IF;

    IF TG_OP = 'INSERT' THEN
        IF coalesce(NEW.manually_controlled, false) THEN
            RETURN NULL;
        END IF;

        SELECT state, assignee
        INTO current_state, current_assignee
        FROM ticket_board.tickets
        WHERE id = NEW.id;
        IF current_state IS DISTINCT FROM NEW.state OR current_assignee IS DISTINCT FROM NEW.assignee THEN
            RETURN NULL;
        END IF;
        IF ticket_board.ticket_has_unresolved_blockers(NEW.id) THEN
            RETURN NULL;
        END IF;
        IF ticket_board.ticket_serial_waiting(NEW.id) THEN  -- SYRD-568, as above
            RETURN NULL;
        END IF;
        -- SYRD-1038: fold Director transition notices for tickets released under autonomous mode.
        IF ticket_board.transition_target_role(NEW.state, NEW.assignee) = 'director'
           AND ticket_board.ticket_autonomous_mode_held(NEW.id) THEN
            UPDATE ticket_board.autonomous_mode_releases
               SET suppressed_notice_count = suppressed_notice_count + 1
             WHERE ticket_id = NEW.id AND left_stage_at IS NULL AND stage = NEW.state;
            RETURN NULL;
        END IF;

        IF ticket_board.transition_target_role(NEW.state, NEW.assignee) IS NOT NULL THEN
            PERFORM ticket_board.enqueue_transition_notification(
                NEW.id,
                NEW.title,
                NULL,
                NEW.state,
                NEW.assignee,
                NEW.updated_at,
                NEW.ticket_number,
                ticket_board.transition_message(NEW.id, NEW.title, NULL, NEW.state, false)
            );
        END IF;
        RETURN NULL;
    END IF;

    RAISE EXCEPTION 'unsupported trigger operation for notify_ticket_state_transition: %', TG_OP;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.ticket_turn_is_resolved(
    p_ticket text,
    p_now timestamptz
)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
    SELECT
        t.manually_controlled
        OR t.state IS NULL
        OR ticket_board.transition_target_role(t.state, t.assignee) IS NULL
        OR (CASE WHEN ticket_board.declared_workflow() IS NULL
                 THEN t.state IN ('done', 'cancelled')
                 ELSE coalesce((SELECT is_terminal FROM ticket_board.workflow_stages WHERE name = t.state), false)
            END)
        OR ticket_board.ticket_awaiting_role_is_active(ns.awaiting_role, ns.awaiting_since_at, p_now)
        -- SYRD-537: the Director snoozed this ticket's optional reminders, and it is
        -- still the ticket that was snoozed. Neither the prompt nor its escalation.
        OR ticket_board.ticket_reminders_snoozed(t.id, p_now)
        -- SYRD-644: its owner's provider is held for quota. Nothing about this
        -- turn is news until the hold ends, then one fresh attempt decides.
        OR ticket_board.role_provider_hold_is_current(ticket_board.transition_target_role(t.state, t.assignee), p_now)
        -- SYRD-1038: its Director notice is folded into the autonomous mode return
        -- summary while the switch is on, so reminders stay quiet until return.
        OR ticket_board.ticket_autonomous_mode_held(t.id)
        OR ticket_board.ticket_serial_focus_reservation_is_current(
               t.id, t.queued_for_assignee, t.queued_behind_ticket)
        -- SYRD-513: not yet handed to its owner. While the owner's transition
        -- notice for this stage is still queued -- held by serial review
        -- admission behind the ticket the owner is working on, or waiting for
        -- a busy pane -- the owner has never been told about this ticket, so
        -- no turn they end is about it. A dead-lettered notice is the failure
        -- path's to report, not this one's.
        OR EXISTS (
            SELECT 1
            FROM ticket_board.ticket_notification_queue q
            WHERE q.ticket_id = t.id
              AND q.kind = 'transition'
              AND q.target_role = ticket_board.transition_target_role(t.state, t.assignee)
              AND q.payload ->> 'new_state' = t.state
              AND q.dead_lettered_at IS NULL
        )
        OR EXISTS (
            SELECT 1
            FROM ticket_board.ticket_blockers tb
            LEFT JOIN ticket_board.tickets blocker ON blocker.id = tb.blocker_ticket_id
            WHERE tb.ticket_id = t.id
              AND (blocker.id IS NULL OR blocker.state NOT IN ('done', 'cancelled'))
        )
    FROM ticket_board.tickets t
    JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
    WHERE t.id = p_ticket;
$$;

-- What a hold that stops applying leaves behind: its waiting notices due now,
-- and its row ended with the reason, kept for the record. SYRD-1038: clearing
-- a Director quota hold (except lapse or replacement during a new quota
-- failure) also turns autonomous mode off and sends the single return summary.
CREATE OR REPLACE FUNCTION ticket_board.end_provider_hold(p_id bigint, p_reason text, p_actor text DEFAULT 'listener')
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE hold ticket_board.provider_quota_holds;
BEGIN
    UPDATE ticket_board.provider_quota_holds h
    SET state = 'ended', ended_at = clock_timestamp(), end_reason = p_reason,
        history = h.history || jsonb_build_array(jsonb_build_object('at', clock_timestamp(), 'event', 'ended',
                                                                    'reason', p_reason, 'by', p_actor))
    WHERE h.id = p_id AND h.state IN ('held', 'released')
    RETURNING * INTO hold;
    IF hold.id IS NOT NULL THEN
        UPDATE ticket_board.ticket_notification_queue q SET next_attempt_at = clock_timestamp()
        WHERE q.target_role = hold.role AND q.last_error LIKE 'provider_quota_hold%' AND q.claimed_at IS NULL;
        IF hold.role = 'director'
           AND coalesce(p_reason, '') <> 'lapsed'
           AND current_setting('ticket_board.in_note_provider_quota', true) IS DISTINCT FROM 'on'
           AND EXISTS (SELECT FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL) THEN
            PERFORM ticket_board.end_autonomous_mode(
                'quota_hold_cleared',
                coalesce(nullif(btrim(coalesce(p_actor, '')), ''), 'listener'),
                left('Director quota hold cleared (' || coalesce(p_reason, '') || ')', 500));
        END IF;
    END IF;
END;
$$;

-- The listener's evidence that a role's provider refused it for quota. Begins,
-- repeats or renews the role's hold; ignores evidence that is not from the
-- registered process (its pid and start time: a reused pid is another
-- process), or not newer than what the hold already used: a quota
-- message already there before the last attempt cannot renew it.
CREATE OR REPLACE FUNCTION ticket_board.note_provider_quota(p_role text, p_evidence jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    reg ticket_board.role_runtime_assignments;
    cur ticket_board.provider_quota_holds;
    last_end timestamptz;
    v_observed timestamptz := (p_evidence->>'observed_at')::timestamptz;
    v_turn text := coalesce(p_evidence->>'turn', '');
    v_reset timestamptz := nullif(p_evidence->>'reset_at', '')::timestamptz;
    grace interval := make_interval(secs => least(greatest(coalesce((p_evidence->>'grace_seconds')::numeric, 120), 0), 3600));
    recheck interval := make_interval(secs => least(greatest(coalesce((p_evidence->>'recheck_seconds')::numeric, 1800), 1), 86400));
    v_deadline timestamptz;
    v_evidence jsonb;
    sibling ticket_board.provider_quota_holds;
    anchor text;
    new_id bigint;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_provider_quota');
    IF v_observed IS NULL THEN RAISE EXCEPTION 'quota evidence needs the time it was observed'; END IF;
    SELECT * INTO reg FROM ticket_board.role_runtime_assignments a WHERE a.role = p_role;
    IF reg.role IS NULL OR reg.runtime IS DISTINCT FROM p_evidence->>'runtime'
       OR reg.generation IS DISTINCT FROM (p_evidence->>'generation')::bigint
       OR reg.process_pid IS DISTINCT FROM (p_evidence->>'pid')::integer
       OR reg.process_start_time IS DISTINCT FROM (p_evidence->>'start_time')::bigint THEN
        RETURN jsonb_build_object('ignored', 'not from the registered provider process');
    END IF;
    -- A reset already past is no reset: the deadline is a recheck from now.
    v_deadline := CASE WHEN v_reset IS NOT NULL AND v_reset + grace > clock_timestamp() THEN v_reset + grace
                     ELSE greatest(v_observed, clock_timestamp()) + recheck END;
    v_evidence := jsonb_build_object('source', p_evidence->>'source', 'observed_at', v_observed, 'turn', v_turn,
                                   'limit', coalesce(p_evidence->>'limit', ''),
                                   'message', left(coalesce(p_evidence->>'message', ''), 240),
                                   'reset_given', v_reset IS NOT NULL)
                  || CASE WHEN p_evidence ? 'count' THEN jsonb_build_object('count', (p_evidence->>'count')::int)
                          ELSE '{}'::jsonb END;
    SELECT * INTO cur FROM ticket_board.provider_quota_holds h
    WHERE h.role = p_role AND h.state IN ('held', 'released') FOR UPDATE;
    IF cur.id IS NOT NULL AND (cur.generation <> reg.generation OR cur.pid IS DISTINCT FROM reg.process_pid
                               OR cur.process_start IS DISTINCT FROM reg.process_start_time) THEN
        -- SYRD-1038: mark replacement of a stale hold before recording a new quota failure
        -- so end_provider_hold does not treat it as quota recovery.
        PERFORM set_config('ticket_board.in_note_provider_quota', 'on', true);
        PERFORM ticket_board.end_provider_hold(cur.id, 'replaced');
        PERFORM set_config('ticket_board.in_note_provider_quota', '', true);
        cur := NULL;
    END IF;
    -- Past its deadline it is released, whether or not a pass has said so yet:
    -- the attempt that follows may already have gone, and its answer is new.
    IF cur.id IS NOT NULL AND cur.state = 'held' AND cur.deadline <= clock_timestamp() THEN
        PERFORM ticket_board.release_provider_hold(cur.id, cur.deadline);
        cur.state := 'released';
        cur.released_at := cur.deadline;
    END IF;
    IF cur.id IS NOT NULL THEN
        -- Each turn is named by its evidence time, so newer is a new turn. A
        -- screen's evidence must also have grown: one more quota line than the
        -- hold last saw, since a turn id can move before the screen is redrawn.
        IF v_observed <= cur.evidence_at
           OR (p_evidence ? 'count' AND cur.evidence ? 'count'
               AND (p_evidence->>'count')::int <= (cur.evidence->>'count')::int)
           OR (cur.state = 'released' AND v_observed <= cur.released_at) THEN
            RETURN jsonb_build_object('hold', cur.id, 'stale', true);
        END IF;
        UPDATE ticket_board.provider_quota_holds h
        SET state = 'held', evidence = v_evidence, evidence_at = v_observed, evidence_turn = v_turn,
            reset_at = v_reset, deadline = v_deadline,
            provider_session = coalesce(nullif(p_evidence->>'session', ''), h.provider_session),
            renewals = h.renewals + CASE WHEN cur.state = 'released' THEN 1 ELSE 0 END,
            history = h.history || jsonb_build_array(jsonb_build_object(
                'at', clock_timestamp(), 'event', CASE WHEN cur.state = 'released' THEN 'renewed' ELSE 'repeated' END,
                'observed_at', v_observed, 'turn', v_turn, 'deadline', v_deadline))
        WHERE h.id = cur.id;
        RETURN jsonb_build_object('hold', cur.id, CASE WHEN cur.state = 'released' THEN 'renewed' ELSE 'repeated' END, true);
    END IF;
    -- Nothing older than the role's last ended hold: evidence from before an
    -- invalidation or a clear is what that ending already answered.
    SELECT max(h.ended_at) INTO last_end FROM ticket_board.provider_quota_holds h WHERE h.role = p_role;
    IF last_end IS NOT NULL AND v_observed <= last_end THEN
        RETURN jsonb_build_object('stale', true, 'reason', 'older than the role''s last ended hold');
    END IF;
    -- Siblings on one account: a hold on the same runtime and reset window is
    -- already the Director's news.
    SELECT * INTO sibling FROM ticket_board.provider_quota_holds h
    WHERE h.state = 'held' AND h.runtime = reg.runtime AND h.role <> p_role AND h.notified
      AND coalesce(h.evidence->>'limit', '') = coalesce(p_evidence->>'limit', '')
      AND (
          (h.reset_at IS NOT NULL AND v_reset IS NOT NULL AND abs(extract(epoch FROM h.reset_at - v_reset)) < 60)
          OR (h.reset_at IS NULL AND v_reset IS NULL AND abs(extract(epoch FROM h.deadline - v_deadline)) < 600)
      )
    ORDER BY h.id LIMIT 1;
    INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, pid, process_start, provider_session, target,
                                                   state, evidence, evidence_at, evidence_turn, reset_at, deadline,
                                                   joined_hold, history)
    VALUES (p_role, reg.runtime, reg.generation, reg.process_pid, reg.process_start_time,
            coalesce(p_evidence->>'session', ''), coalesce(p_evidence->>'target', reg.actual_target, ''), 'held',
            v_evidence, v_observed, v_turn, v_reset, v_deadline, sibling.id,
            jsonb_build_array(jsonb_build_object('at', clock_timestamp(), 'event', 'began', 'observed_at', v_observed,
                                                 'turn', v_turn, 'deadline', v_deadline)))
    RETURNING id INTO new_id;
    anchor := ticket_board.provider_hold_anchor(p_role);
    IF sibling.id IS NULL AND anchor IS NOT NULL THEN
        PERFORM ticket_board.enqueue_notification(
            anchor, 'escalation', 'director',
            format('%s''s %s account is out of quota%s: "%s". Its deliveries and nudges, and alerts about it, wait '
                   'until %s%s; then it gets one fresh try. Its tickets, reservations and context are untouched. '
                   'Clear early with: ticket-board-write clear-provider-hold %s --reason-file PATH',
                   p_role, reg.runtime, CASE WHEN p_evidence->>'limit' <> '' THEN ' (' || (p_evidence->>'limit') || ')' ELSE '' END,
                   left(coalesce(p_evidence->>'message', ''), 240), to_char(v_deadline AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI "UTC"'),
                   CASE WHEN v_reset IS NULL THEN ' (the provider gave no reset time; this is a recheck)' ELSE ' (its reset, plus a grace)' END,
                   p_role),
            -- Its own kind, as the Director's other alerts: an open stall episode
            -- lets only its own escalation through (SYRD-595), and this is news
            -- of a different kind about the same role.
            jsonb_build_object('kind', 'provider_quota_hold', 'reason', 'provider_quota_hold', 'id', anchor, 'role', p_role,
                               'owner_role', p_role, 'runtime', reg.runtime, 'hold', new_id, 'deadline', v_deadline,
                               'reset_at', v_reset, 'target_role', 'director'),
            format('provider-quota-hold:%s', new_id));
        UPDATE ticket_board.provider_quota_holds SET notified = true WHERE id = new_id;
    END IF;
    RETURN jsonb_build_object('hold', new_id, 'began', true, 'joined', sibling.id, 'notified', sibling.id IS NULL AND anchor IS NOT NULL);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.resume_work(p_reason text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text;
    cur ticket_board.work_pauses;
    r record;
    anchor text;
    told text[] := '{}';
    released integer := 0;
    now_at timestamptz := clock_timestamp();
BEGIN
    actor := ticket_board.work_pause_actor('resume_work');
    PERFORM pg_advisory_xact_lock(hashtext('ticket_board.work_pauses'));
    SELECT * INTO cur FROM ticket_board.work_pauses WHERE ended_at IS NULL FOR UPDATE;
    IF cur.id IS NULL THEN RAISE EXCEPTION 'work is not paused'; END IF;
    UPDATE ticket_board.work_pauses SET ended_at = now_at, ended_by = actor,
           end_reason = nullif(left(btrim(coalesce(p_reason, '')), 500), '')
     WHERE id = cur.id RETURNING * INTO cur;
    UPDATE ticket_board.ticket_notification_queue q SET next_attempt_at = now_at
     WHERE q.last_error LIKE 'work_paused%' AND q.claimed_at IS NULL AND q.dead_lettered_at IS NULL;
    GET DIAGNOSTICS released = ROW_COUNT;
    FOR r IN SELECT * FROM ticket_board.work_pause_roles
              WHERE pause_id = cur.id AND (interrupted_at IS NOT NULL OR noticed_at IS NOT NULL)
                AND resumed_notice_at IS NULL
              ORDER BY role LOOP
        -- One interrupted but never told -- its prompt came back to its composer, say -- is told all the same.
        anchor := coalesce(r.notice_ticket, ticket_board.provider_hold_anchor(r.role));
        CONTINUE WHEN anchor IS NULL;
        PERFORM ticket_board.enqueue_notification(
            anchor, 'ticket_update', r.role, ticket_board.work_pause_notice_text('work_resumed', cur, anchor),
            jsonb_build_object('kind', 'work_resumed', 'reason', 'work_resumed', 'pause', cur.id, 'role', r.role,
                               'id', anchor, 'target_role', r.role),
            format('work-resumed:%s:%s', cur.id, r.role));
        UPDATE ticket_board.work_pause_roles SET resumed_notice_at = now_at WHERE pause_id = cur.id AND role = r.role;
        told := told || r.role;
    END LOOP;
    -- SYRD-951: every other role holding active, runnable work, whatever the pause's mode: told once, on that ticket.
    FOR r IN
        SELECT DISTINCT ON (w.role) w.role, w.id
          FROM (SELECT ticket_board.transition_target_role(t.state, t.assignee) AS role, t.id, t.updated_at,
                       t.ticket_number
                  FROM ticket_board.tickets t
                  JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
                 WHERE NOT ticket_board.ticket_turn_terminal(t.id)
                   AND NOT t.manually_controlled
                   AND NOT EXISTS (SELECT 1 FROM ticket_board.ticket_blockers tb
                                     LEFT JOIN ticket_board.tickets blocker ON blocker.id = tb.blocker_ticket_id
                                    WHERE tb.ticket_id = t.id
                                      AND (blocker.id IS NULL OR blocker.state NOT IN ('done', 'cancelled')))
                   AND NOT (ticket_board.ticket_awaiting_role_is_active(ns.awaiting_role, ns.awaiting_since_at, now_at)
                            AND ns.awaiting_role IS DISTINCT FROM
                                ticket_board.transition_target_role(t.state, t.assignee))
                   AND NOT ticket_board.ticket_serial_focus_reservation_is_current(
                           t.id, t.queued_for_assignee, t.queued_behind_ticket)
                   AND NOT ticket_board.ticket_serial_waiting(t.id)) w
         WHERE w.role IS NOT NULL AND w.role <> 'director' AND NOT (w.role = ANY(told))
         ORDER BY w.role, (w.id = ticket_board.ticket_current_reserved_ticket(w.role)) DESC NULLS LAST,
                  w.updated_at DESC NULLS LAST, w.ticket_number DESC
    LOOP
        PERFORM ticket_board.enqueue_notification(
            r.id, 'ticket_update', r.role, ticket_board.work_pause_notice_text('work_resumed', cur, r.id),
            jsonb_build_object('kind', 'work_resumed', 'reason', 'work_resumed', 'pause', cur.id, 'role', r.role,
                               'id', r.id, 'target_role', r.role),
            format('work-resumed:%s:%s', cur.id, r.role));
        INSERT INTO ticket_board.work_pause_roles (pause_id, role, notice_ticket, resumed_notice_at)
        VALUES (cur.id, r.role, r.id, now_at)
        ON CONFLICT (pause_id, role) DO UPDATE SET resumed_notice_at = now_at;
        told := told || r.role;
    END LOOP;
    -- SYRD-1038: if autonomous mode was turned on during the pause and is still on,
    -- now that the pause has ended release Director-review tickets and wake queued work.
    PERFORM ticket_board.apply_autonomous_mode_releases();
    PERFORM pg_notify('ticket_board_state_transition',
                      jsonb_build_object('kind', 'work_resumed', 'pause', cur.id)::text);
    RETURN jsonb_build_object('pause', cur.id, 'resumed', true, 'by', actor, 'mode', cur.mode,
                              'released_notices', released, 'told', to_jsonb(told));
END;
$$;

REVOKE ALL ON ticket_board.autonomous_mode_sessions, ticket_board.autonomous_mode_audit,
    ticket_board.autonomous_mode_releases FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.autonomous_mode_sessions_id_seq,
    ticket_board.autonomous_mode_audit_id_seq,
    ticket_board.autonomous_mode_releases_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.stage_is_director_review(text),
    ticket_board.autonomous_mode_actor(text),
    ticket_board.actor_is_director(text),
    ticket_board.current_autonomous_mode(),
    ticket_board.ticket_autonomous_mode_held(text),
    ticket_board.resolve_ticket_base_commit(text, text),
    ticket_board.record_autonomous_mode_release_base(text, text),
    ticket_board.stamp_autonomous_mode_release(bigint, text),
    ticket_board.apply_autonomous_mode_releases(),
    ticket_board.end_autonomous_mode(text, text, text),
    ticket_board.set_autonomous_mode(boolean, text),
    ticket_board.auto_disable_autonomous_mode_if_director(),
    ticket_board.trigger_autonomous_mode_director_write(),
    ticket_board.record_autonomous_mode_release(),
    ticket_board.autonomous_mode_status() FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT SELECT ON ticket_board.autonomous_mode_sessions, ticket_board.autonomous_mode_audit,
            ticket_board.autonomous_mode_releases TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION ticket_board.stage_is_director_review(text),
            ticket_board.actor_is_director(text),
            ticket_board.current_autonomous_mode(),
            ticket_board.ticket_autonomous_mode_held(text),
            ticket_board.record_autonomous_mode_release_base(text, text),
            ticket_board.set_autonomous_mode(boolean, text),
            ticket_board.auto_disable_autonomous_mode_if_director(),
            ticket_board.autonomous_mode_status() TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT SELECT ON ticket_board.autonomous_mode_sessions, ticket_board.autonomous_mode_audit,
            ticket_board.autonomous_mode_releases TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION ticket_board.stage_is_director_review(text),
            ticket_board.current_autonomous_mode(),
            ticket_board.ticket_autonomous_mode_held(text),
            ticket_board.autonomous_mode_status() TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
