-- SYRD-1225 (pgu1137): a drain interrupts a role's turn that keeps running two minutes after handing in its ticket,
-- tells the Director once, and tells the role after resume to carry on with its queue.
-- schema.sql carries the same.

BEGIN;

CREATE TABLE IF NOT EXISTS ticket_board.role_last_handin (
    role text PRIMARY KEY,
    ticket_id text NOT NULL,
    action text NOT NULL,
    handed_in_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON ticket_board.role_last_handin FROM PUBLIC;

-- Record a non-Director role's latest hand-in (submission, sign-off or kick-back), whether or not a drain stands, so
-- a ticket handed in shortly before a drain began is covered too, counted from the start of the drain.
CREATE OR REPLACE FUNCTION ticket_board.note_role_handin(p_role text, p_ticket_id text, p_action text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    IF coalesce(btrim(p_role), '') = '' OR coalesce(btrim(p_ticket_id), '') = '' THEN
        RETURN;
    END IF;
    INSERT INTO ticket_board.role_last_handin (role, ticket_id, action, handed_in_at)
    VALUES (p_role, p_ticket_id, coalesce(nullif(btrim(p_action), ''), 'handin'), clock_timestamp())
    ON CONFLICT (role) DO UPDATE
       SET ticket_id = EXCLUDED.ticket_id,
           action = EXCLUDED.action,
           handed_in_at = EXCLUDED.handed_in_at;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_role_handin(text, text, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.role_last_handin(p_role text)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT to_jsonb(h) FROM ticket_board.role_last_handin h WHERE h.role = p_role;
$$;
REVOKE ALL ON FUNCTION ticket_board.role_last_handin(text) FROM PUBLIC;

-- Tell the Director once (one line) when a drain interrupts a role's turn that kept running two minutes after handing
-- in its ticket.
CREATE OR REPLACE FUNCTION ticket_board.report_work_pause_drain_interrupt(p_pause bigint, p_role text, p_runtime text,
                                                                          p_ticket text, p_turn double precision)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    cur ticket_board.work_pauses;
    anchor text;
BEGIN
    SELECT * INTO cur FROM ticket_board.work_pauses WHERE id = p_pause AND ended_at IS NULL AND mode = 'drain';
    IF cur.id IS NULL THEN RETURN NULL; END IF;
    anchor := coalesce(nullif(p_ticket, ''), ticket_board.provider_hold_anchor(p_role),
                       ticket_board.director_notice_anchor());
    IF anchor IS NULL THEN RETURN NULL; END IF;
    RETURN ticket_board.enqueue_notification(
        anchor, 'ticket_update', 'director',
        format('Work paused (drain, pause %s): interrupted %s''s %s turn -- still running 2m after handing in %s; '
               'conversation kept.', cur.id, p_role, coalesce(nullif(p_runtime, ''), 'pane'),
               coalesce(nullif(p_ticket, ''), 'its ticket')),
        jsonb_build_object('kind', 'work_pause_drain_interrupt', 'reason', 'work_pause_drain_interrupt',
                           'pause', cur.id, 'role', p_role, 'runtime', coalesce(p_runtime, ''),
                           'ticket', coalesce(p_ticket, ''), 'id', anchor, 'target_role', 'director'),
        format('work-pause-drain-interrupt:%s:%s:%s', cur.id, p_role, coalesce(p_turn::text, '')));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.report_work_pause_drain_interrupt(bigint, text, text, text, double precision) FROM PUBLIC;

-- The listener interrupted p_role's running turn for this pause, a stop or a drain (SYRD-1193, SYRD-1225): recorded once per turn.
-- False when this pause already interrupted that turn, or no longer stands. For a drain post-hand-in interrupt,
-- queues the Director's one-line notice in the same transaction so a listener crash or key-send failure never drops it.
CREATE OR REPLACE FUNCTION ticket_board.note_work_pause_interrupt(p_pause bigint, p_role text, p_runtime text,
                                                                  p_turn double precision, p_detail jsonb)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE cur ticket_board.work_pauses; prior ticket_board.work_pause_roles;
BEGIN
    SELECT * INTO cur FROM ticket_board.work_pauses WHERE id = p_pause AND ended_at IS NULL;
    IF cur.id IS NULL OR ticket_board.role_paused(p_role) IS DISTINCT FROM p_pause THEN RETURN false; END IF;
    SELECT * INTO prior FROM ticket_board.work_pause_roles WHERE pause_id = p_pause AND role = p_role FOR UPDATE;
    IF prior.interrupted_at IS NOT NULL AND prior.turn_started_at IS NOT DISTINCT FROM p_turn THEN RETURN false; END IF;
    INSERT INTO ticket_board.work_pause_roles AS w (pause_id, role, runtime, turn_started_at, interrupted_at, interrupt)
    VALUES (p_pause, p_role, coalesce(p_runtime, ''), p_turn, clock_timestamp(), p_detail)
    ON CONFLICT (pause_id, role) DO UPDATE
       SET runtime = EXCLUDED.runtime, turn_started_at = EXCLUDED.turn_started_at,
           interrupted_at = EXCLUDED.interrupted_at, interrupt = EXCLUDED.interrupt,
           settled = NULL, settled_at = NULL;
    IF p_detail->>'why' = 'drain_post_handin' THEN
        PERFORM ticket_board.report_work_pause_drain_interrupt(
            p_pause, p_role, coalesce(p_runtime, ''), coalesce(p_detail->>'ticket', ''), p_turn);
    END IF;
    RETURN true;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.work_pause_notice_text(p_kind text, p_pause ticket_board.work_pauses,
                                                               p_ticket text)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE p_kind
        WHEN 'work_pause' THEN format(
            'WORK PAUSED (pause %s): %s stopped all work in this project -- "%s". Your turn was interrupted on '
            'purpose. Record where you are on %s now: one board comment saying what is done, what is half-done and '
            'what is next. Then start nothing new -- no new command, ticket or transition -- until you are told work '
            'has resumed.', p_pause.id, p_pause.began_by, left(p_pause.reason, 300), coalesce(p_ticket, 'your ticket'))
        WHEN 'work_resumed_queue' THEN format(
            'WORK RESUMED (pause %s ended): %s resumed work%s. Carry on with your queue.',
            p_pause.id, p_pause.ended_by,
            CASE WHEN p_pause.end_reason IS NULL THEN ' (no reason given)'
                 ELSE ' -- "' || left(p_pause.end_reason, 300) || '"' END)
        ELSE format(
            'WORK RESUMED (pause %s ended): %s resumed work%s. Carry on with %s from where you recorded you were.',
            p_pause.id, p_pause.ended_by,
            CASE WHEN p_pause.end_reason IS NULL THEN ' (no reason given)'
                 ELSE ' -- "' || left(p_pause.end_reason, 300) || '"' END,
            coalesce(p_ticket, 'your ticket')) END;
$$;
REVOKE ALL ON FUNCTION ticket_board.work_pause_notice_text(text, ticket_board.work_pauses, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.work_pause_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE p_payload->>'kind'
        WHEN 'work_resumed' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NOT NULL)
            AND NOT EXISTS (SELECT FROM ticket_board.work_pauses p WHERE p.id > (p_payload->>'pause')::bigint)
        WHEN 'work_resume_not_started' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NOT NULL)
            AND NOT EXISTS (SELECT FROM ticket_board.work_pauses p WHERE p.id > (p_payload->>'pause')::bigint)
        WHEN 'work_pause_background' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NULL)
        WHEN 'work_pause_director' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NULL
               AND jsonb_array_length(p.changes) = (p_payload->>'change')::int)
        WHEN 'work_pause_drain_interrupt' THEN EXISTS (
            SELECT FROM ticket_board.work_pauses p
             WHERE p.id = (p_payload->>'pause')::bigint AND p.ended_at IS NULL)
        ELSE true END;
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
    listed text;
    not_started text[] := '{}';
    held jsonb;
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
        -- One interrupted but never told -- its prompt came back to its composer, or a drain stopped it after hand-in
        -- (SYRD-1225) -- is told all the same.
        anchor := coalesce(r.notice_ticket, nullif(r.interrupt->>'ticket', ''),
                           ticket_board.provider_hold_anchor(r.role));
        CONTINUE WHEN anchor IS NULL;
        PERFORM ticket_board.enqueue_notification(
            anchor, 'ticket_update', r.role,
            ticket_board.work_pause_notice_text(
                CASE WHEN r.interrupt->>'why' = 'drain_post_handin' THEN 'work_resumed_queue' ELSE 'work_resumed' END,
                cur, anchor),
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
    -- SYRD-1151: what each waiting implementer's slot holds before the releases, to tell whom they moved on.
    SELECT coalesce(jsonb_object_agg(w.assignee, ticket_board.ticket_current_reserved_ticket(w.assignee)), '{}')
      INTO held
      FROM (SELECT DISTINCT t.assignee FROM ticket_board.tickets t WHERE ticket_board.ticket_serial_waiting(t.id)) w;
    PERFORM ticket_board.apply_autonomous_mode_releases();
    -- SYRD-1151: an implementer told nothing above whose runnable tickets only wait in its serial queue -- behind one in
    -- another role's hands -- sits idle after a restart with nobody aware. The Director is told, once per pause, which
    -- tickets and what they wait behind. The role itself is not: a queued ticket cannot be submitted. A role the
    -- releases just gave its next ticket is left out: its hand-off starts it.
    SELECT string_agg(format('%s: %s%s queued behind %s.', q.role, array_to_string(q.ids[1:5], ', '),
                             CASE WHEN cardinality(q.ids) > 5 THEN format(' and %s more', cardinality(q.ids) - 5)
                                  ELSE '' END,
                             coalesce((SELECT format('%s (%s, with %s%s)', h.id, h.state,
                                                     coalesce(nullif(h.assignee, ''), 'nobody'),
                                                     CASE WHEN ticket_board.ticket_awaiting_role_is_active(
                                                                   hs.awaiting_role, hs.awaiting_since_at, now_at)
                                                          THEN ', waiting on ' || hs.awaiting_role ELSE '' END)
                                         FROM ticket_board.tickets h
                                         JOIN ticket_board.ticket_notification_state hs ON hs.ticket_id = h.id
                                        WHERE h.id = ticket_board.ticket_current_reserved_ticket(q.role)),
                                      'no active ticket')), ' ' ORDER BY q.role),
           (array_agg(q.ids[1] ORDER BY q.role))[1], coalesce(array_agg(q.role ORDER BY q.role), '{}')
      INTO listed, anchor, not_started
      FROM (SELECT t.assignee AS role, array_agg(t.id ORDER BY t.ticket_number) AS ids
              FROM ticket_board.tickets t
              JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
             WHERE ticket_board.ticket_serial_waiting(t.id)
               AND NOT (t.assignee = ANY(told))
               AND ticket_board.ticket_current_reserved_ticket(t.assignee) IS NOT DISTINCT FROM held->>t.assignee
               AND NOT EXISTS (SELECT 1 FROM ticket_board.ticket_blockers tb
                                 LEFT JOIN ticket_board.tickets blocker ON blocker.id = tb.blocker_ticket_id
                                WHERE tb.ticket_id = t.id
                                  AND (blocker.id IS NULL OR blocker.state NOT IN ('done', 'cancelled')))
               AND NOT (ticket_board.ticket_awaiting_role_is_active(ns.awaiting_role, ns.awaiting_since_at, now_at)
                        AND ns.awaiting_role IS DISTINCT FROM t.assignee)
             GROUP BY t.assignee) q;
    IF listed IS NOT NULL THEN
        PERFORM ticket_board.enqueue_notification(
            anchor, 'ticket_update', 'director',
            format('WORK RESUMED (pause %s ended): not started, though open -- %s A queued ticket cannot be submitted '
                   'until it is the active one, so the board asks nobody to start it. To have a role work ahead all the '
                   'same, send it a line naming the ticket.', cur.id, listed),
            jsonb_build_object('kind', 'work_resume_not_started', 'reason', 'work_resume_not_started', 'pause', cur.id,
                               'roles', to_jsonb(not_started), 'id', anchor, 'target_role', 'director'),
            format('work-resume-not-started:%s', cur.id));
    END IF;
    PERFORM pg_notify('ticket_board_state_transition',
                      jsonb_build_object('kind', 'work_resumed', 'pause', cur.id)::text);
    RETURN jsonb_build_object('pause', cur.id, 'resumed', true, 'by', actor, 'mode', cur.mode,
                              'released_notices', released, 'told', to_jsonb(told),
                              'not_started', to_jsonb(not_started));
END;
$$;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_role_handin(text, text, text) TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION ticket_board.role_last_handin(text) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.role_last_handin(text) TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION ticket_board.report_work_pause_drain_interrupt(bigint, text, text, text, double precision)
            TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
