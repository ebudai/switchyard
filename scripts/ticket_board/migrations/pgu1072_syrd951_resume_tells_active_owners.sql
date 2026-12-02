-- SYRD-951 (pgu1072): resuming after any pause tells each role holding active, runnable work to carry on with it.
--
-- 2026-12-01: syrd was drained for a reboot (pause 12, mode drain). main stopped SYRD-940 cleanly and recorded where it
-- was; at the resume its pane came back idle holding SYRD-940, and nothing told it to carry on -- the Director woke it
-- by hand an hour later. resume_work told only work_pause_roles rows a stop pause had interrupted or told, and a drain
-- writes none, so a drain's resume told nobody by construction.
--
-- Now, after those (unchanged: a stop's interrupted and told roles, once each), every other role that holds active,
-- runnable work is told once, on that ticket: the one it holds reserved, else its newest -- a ticket it owns now, not
-- terminal, not under manual control, no unresolved blocker, not waiting on another role, and not queued behind its own
-- active ticket, nor waiting behind it in its stage (ticket_serial_waiting) -- so a role queued behind its
-- active ticket is told of the active one alone. Not the Director: work_pause_notice_is_current keeps resume notices off its pane (it is
-- the one who resumes, or is told otherwise). A role with only blocked
-- or waiting work is told nothing. One notice per role per pause, the stop's included (the same dedupe key and
-- resumed_notice_at, recorded in work_pause_roles for a role the pause never touched). Delivery is the listener's: only
-- to an idle pane with an empty composer, under every usual hold. schema.sql carries the same.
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
    PERFORM pg_notify('ticket_board_state_transition',
                      jsonb_build_object('kind', 'work_resumed', 'pause', cur.id)::text);
    RETURN jsonb_build_object('pause', cur.id, 'resumed', true, 'by', actor, 'mode', cur.mode,
                              'released_notices', released, 'told', to_jsonb(told));
END;
$$;
