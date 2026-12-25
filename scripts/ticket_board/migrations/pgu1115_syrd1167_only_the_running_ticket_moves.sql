-- SYRD-1167: a role that moves to its fallback takes only the ticket it is working on with it.
--
-- record_role_fallback_switch marked every ticket in the role's stage as handed over to the fallback, those waiting in its
-- queue too, and end_role_fallback did the same on a return in the middle of a ticket. The listener returns a role only
-- before a ticket that has not started, so it stayed on its fallback until that whole queue was done, and each of those
-- tickets would have started without a session, and a model, of its own. Now:
--   * role_current_tickets is the one answer to what a role is on, and what it takes next; the listener asks it too;
--   * both functions move only work that has begun;
--   * tickets marked this way before, and never handed over, are put right below.
-- schema.sql carries the same functions.

BEGIN;

-- What an upgrade took back of a ticket's records because its role was never given the ticket: the rows, whole (SYRD-1167).
CREATE TABLE IF NOT EXISTS ticket_board.taken_back_marks (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    role text NOT NULL,
    reason text NOT NULL,
    records jsonb NOT NULL,
    taken_back_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON ticket_board.taken_back_marks FROM PUBLIC;

-- SYRD-1167: whether p_role was already sent p_ticket to work on, in this assignment. Its hand-off (`transition`) being
-- sent says so; so does any other notice once no hand-off is queued. A notice sent while the ticket had an unresolved
-- blocker hands nothing over.
CREATE OR REPLACE FUNCTION ticket_board.ticket_was_handed_over(p_ticket text, p_role text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM ticket_board.ticket_notification_state ns
          JOIN ticket_board.notification_trace nt ON nt.ticket_id = ns.ticket_id
         WHERE ns.ticket_id = p_ticket AND nt.target_role = p_role
           AND nt.event IN ('send', 'send_unconfirmed') AND nt.ts >= ns.current_assignment_at
           AND NOT coalesce((nt.detail->>'ticket_blocked')::boolean, false)
           AND NOT EXISTS (
               SELECT FROM ticket_board.notification_trace b
                WHERE b.notification_id = nt.notification_id
                  AND coalesce((b.detail->>'ticket_blocked')::boolean, false))
           AND (nt.kind = 'transition' OR NOT EXISTS (
               SELECT FROM ticket_board.ticket_notification_queue q
                WHERE q.ticket_id = ns.ticket_id AND q.target_role = p_role
                  AND q.kind = 'transition' AND q.dead_lettered_at IS NULL)));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_was_handed_over(text, text) FROM PUBLIC;

-- SYRD-1167: the tickets p_role is on, or, when it is on none, the one it takes next. The rest of its queue only waits:
-- nothing about it has started, whatever provider the role runs on meanwhile.
--   * In an implementation stage an implementer is on the ticket that holds its slot (ticket_current_reserved_ticket).
--   * In any other stage nothing holds a slot: the role is on what it was handed, and else takes next what it is told
--     of first.
-- `begun`: the role was handed the ticket before, so it is no first hand-off. `open_here`: and its conversation is the
-- pane's now, since it was handed over in this assignment, or no other ticket's conversation has begun since.
CREATE OR REPLACE FUNCTION ticket_board.role_current_tickets(p_role text)
RETURNS TABLE(ticket_id text, begun boolean, open_here boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH slot AS MATERIALIZED (
        -- Router holds unrouted work in Implementation and is no implementer: it has no slot there.
        SELECT i.has_one, CASE WHEN i.has_one THEN ticket_board.ticket_current_reserved_ticket(p_role) END AS holder
          FROM (SELECT ticket_board.ticket_is_implementer_assignee(p_role) AS has_one) i
    ), mine AS MATERIALIZED (
        SELECT t.id, t.ticket_number, t.id IS NOT DISTINCT FROM slot.holder AS holds_slot, ns.current_assignment_at,
               ticket_board.ticket_context_entered_at(t.id, p_role) AS entered_at,
               ticket_board.ticket_was_handed_over(t.id, p_role) AS handed_over
          FROM ticket_board.tickets t
          JOIN ticket_board.workflow_stages s ON s.name = t.state
          JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
         CROSS JOIN slot
         WHERE NOT s.is_terminal
           AND t.assignee = p_role
           AND NOT t.manually_controlled
           AND coalesce(t.queued_for_assignee, '') = ''
           AND coalesce(t.queued_behind_ticket, '') = ''
           AND NOT EXISTS (SELECT FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved)
           AND (t.id IS NOT DISTINCT FROM slot.holder
                OR NOT (slot.has_one AND coalesce(ticket_board.declared_stage_kind(t.state), '') = 'implementation'))
    ), judged AS MATERIALIZED (
        SELECT m.id, m.ticket_number, m.holds_slot, m.entered_at IS NOT NULL OR m.handed_over AS begun,
               m.handed_over OR coalesce(m.entered_at >= m.current_assignment_at, false)
               OR (m.entered_at IS NOT NULL AND NOT ticket_board.ticket_context_superseded(m.id, p_role)) AS open_here
          FROM mine m
    )
    SELECT j.id, j.begun, j.open_here
      FROM judged j
     WHERE j.holds_slot OR j.open_here
        OR (NOT EXISTS (SELECT FROM judged o WHERE o.holds_slot OR o.open_here)
            AND j.id = (SELECT w.id FROM judged w
                         ORDER BY (SELECT min(q.id) FROM ticket_board.ticket_notification_queue q
                                    WHERE q.ticket_id = w.id AND q.target_role = p_role AND q.kind = 'transition'
                                      AND q.dead_lettered_at IS NULL) NULLS LAST, w.ticket_number
                         LIMIT 1))
     ORDER BY j.ticket_number;
$$;
REVOKE ALL ON FUNCTION ticket_board.role_current_tickets(text) FROM PUBLIC;

-- 14-arg record_role_fallback_switch recording optional fallback_level and fallback_level_source (SYRD-1039).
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
    -- SYRD-1167: only work under way moves with the role. A ticket it has not started stays not started, so its
    -- first hand-off still gets a fresh session, on the provider the role is on by then.
    FOR v_in_flight IN
        SELECT t.id, t.title, t.state
          FROM ticket_board.role_current_tickets(p_role) k
          JOIN ticket_board.tickets t ON t.id = k.ticket_id
         WHERE k.begun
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

CREATE OR REPLACE FUNCTION ticket_board.end_role_fallback(
    p_role text, p_reason text, p_notify boolean, p_handover boolean)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_cur ticket_board.role_provider_fallbacks%ROWTYPE;
    v_hold ticket_board.provider_quota_holds%ROWTYPE;
    v_reg ticket_board.role_runtime_assignments%ROWTYPE;
    v_in_flight record;
    v_handoff_tickets text[] := ARRAY[]::text[];
    v_anchor text;
    v_msg text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('end_role_fallback');
    SELECT * INTO v_cur FROM ticket_board.role_provider_fallbacks f
     WHERE f.role = p_role AND f.ended_at IS NULL FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ended', false, 'role', p_role);
    END IF;
    IF coalesce(p_handover, false) THEN
        FOR v_hold IN SELECT * FROM ticket_board.provider_quota_holds h
                       WHERE h.role = p_role AND h.state IN ('held', 'released') FOR UPDATE LOOP
            PERFORM ticket_board.end_provider_hold(v_hold.id, 'fallback_switched');
        END LOOP;
    END IF;
    UPDATE ticket_board.role_provider_fallbacks
       SET ended_at = clock_timestamp(),
           end_reason = coalesce(nullif(btrim(p_reason), ''), 'primary_hold_cleared')
     WHERE id = v_cur.id;
    IF coalesce(p_handover, false) THEN
        UPDATE ticket_board.ticket_notification_queue q
           SET next_attempt_at = clock_timestamp()
         WHERE q.target_role = p_role
           AND q.dead_lettered_at IS NULL
           AND q.last_error LIKE 'provider_quota_hold%';
    END IF;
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
    IF coalesce(p_handover, false) THEN
        SELECT * INTO v_reg FROM ticket_board.role_runtime_assignments a WHERE a.role = p_role;
        -- SYRD-1167: only work under way moves with the role. A ticket it has not started stays not started, so its
        -- first hand-off still gets a fresh session, on the provider the role is on by then.
        FOR v_in_flight IN
            SELECT t.id, t.title, t.state
              FROM ticket_board.role_current_tickets(p_role) k
              JOIN ticket_board.tickets t ON t.id = k.ticket_id
             WHERE k.begun
             ORDER BY t.ticket_number
        LOOP
            DELETE FROM ticket_board.ticket_context_restores WHERE ticket_id = v_in_flight.id AND role = p_role;
            DELETE FROM ticket_board.ticket_role_contexts WHERE ticket_id = v_in_flight.id AND role = p_role;
            INSERT INTO ticket_board.ticket_role_session_clears (ticket_id, role)
            VALUES (v_in_flight.id, p_role)
            ON CONFLICT (ticket_id, role) DO UPDATE SET cleared_at = clock_timestamp();
            PERFORM ticket_board.note_ticket_role_session(
                v_in_flight.id, p_role, v_cur.primary_runtime, coalesce(v_cur.primary_model, ''), '', v_reg.generation, NULL,
                '', NULL, false);
            IF NOT EXISTS (
                SELECT 1 FROM ticket_board.ticket_notification_queue q
                 WHERE q.ticket_id = v_in_flight.id AND q.target_role = p_role AND q.dead_lettered_at IS NULL
            ) THEN
                PERFORM ticket_board.enqueue_notification(
                    v_in_flight.id, 'transition', p_role,
                    format('%s -- %s continues here on its primary (%s%s) after fallback %s (%s / %s) hit a quota hold. '
                           'Check the current branch/worktree state and continue %s.',
                           v_in_flight.id, v_in_flight.title, v_cur.primary_runtime,
                           CASE WHEN coalesce(v_cur.primary_model, '') <> '' THEN ' / ' || v_cur.primary_model ELSE '' END,
                           v_cur.fallback_index, v_cur.fallback_runtime, v_cur.fallback_model,
                           v_in_flight.id),
                    jsonb_build_object('kind', 'provider_fallback_return_handoff', 'id', v_in_flight.id,
                                       'new_state', v_in_flight.state, 'state', v_in_flight.state,
                                       'assignee', p_role, 'target_role', p_role, 'fallback_id', v_cur.id,
                                       'primary_runtime', v_cur.primary_runtime, 'primary_model', coalesce(v_cur.primary_model, '')),
                    format('provider-fallback-return-handoff:%s:%s', v_cur.id, v_in_flight.id));
            END IF;
            v_handoff_tickets := v_handoff_tickets || v_in_flight.id;
        END LOOP;
    END IF;
    PERFORM pg_notify('ticket_board_events', jsonb_build_object('kind', 'provider_fallback', 'role', p_role)::text);
    RETURN jsonb_build_object('ended', true, 'id', v_cur.id, 'role', p_role,
                              'end_reason', coalesce(nullif(btrim(p_reason), ''), 'primary_hold_cleared'),
                              'handoff_tickets', to_jsonb(v_handoff_tickets));
END;
$$;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.ticket_was_handed_over(text, text),
            ticket_board.role_current_tickets(text) TO ticket_board_listener;
    END IF;
END $$;

-- What a switch or a return marked and its role was never given. The mark carries the moment of the switch. A role can be
-- given a ticket in more ways than by a hand-off: one whose hand-off was dropped starts when it hears of an update, and one
-- that was claimed starts with the answer to the claim. So anything it was sent about the ticket keeps the mark, unless the
-- ticket was blocked at that moment; so do the listener's own clear (`session_clear`), a claim, a continued conversation and
-- a commit, and holding the role's place with no notice waiting. A waiting ticket that was only mentioned to its role keeps
-- a false mark by this, since the two cannot be told apart. A conversation on record or counted use proves nothing: the
-- listener works both out from the note the switch wrote, so on syrd every waiting ticket had some.
CREATE TEMP TABLE syrd1167_marked ON COMMIT DROP AS
SELECT c.ticket_id, c.role
  FROM ticket_board.ticket_role_session_clears c
  JOIN ticket_board.tickets t ON t.id = c.ticket_id
  JOIN ticket_board.workflow_stages s ON s.name = t.state AND NOT s.is_terminal
 WHERE EXISTS (SELECT FROM ticket_board.role_provider_fallbacks f
                WHERE f.role = c.role
                  AND ((c.cleared_at >= f.switched_at AND c.cleared_at < f.switched_at + interval '1 minute')
                       OR (c.cleared_at >= f.ended_at AND c.cleared_at < f.ended_at + interval '1 minute')))
   AND NOT EXISTS (SELECT FROM ticket_board.notification_trace nt
                    WHERE nt.ticket_id = c.ticket_id AND nt.target_role = c.role
                      AND (nt.event = 'session_clear'
                           OR (nt.event IN ('send', 'send_unconfirmed')
                               AND NOT coalesce((nt.detail->>'ticket_blocked')::boolean, false))))
   AND NOT EXISTS (SELECT FROM ticket_board.pull_claims p WHERE p.ticket_id = c.ticket_id AND p.role = c.role)
   AND NOT EXISTS (SELECT FROM ticket_board.ticket_role_sessions r
                    WHERE r.ticket_id = c.ticket_id AND r.role = c.role AND r.commit_hash IS NOT NULL)
   AND NOT EXISTS (SELECT FROM ticket_board.ticket_context_continuations k
                    WHERE k.ticket_id = c.ticket_id AND k.role = c.role AND k.applied_at IS NOT NULL)
   AND NOT (EXISTS (SELECT FROM ticket_board.role_current_tickets(c.role) k WHERE k.ticket_id = c.ticket_id)
            AND NOT EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                             WHERE q.ticket_id = c.ticket_id AND q.target_role = c.role AND q.dead_lettered_at IS NULL));

-- Kept whole: a mark taken back wrongly can be read there and put back.
INSERT INTO ticket_board.taken_back_marks (ticket_id, role, reason, records)
SELECT m.ticket_id, m.role, 'marked as started by a switch of provider, and never given',
       jsonb_build_object(
           'clears', (SELECT jsonb_agg(to_jsonb(c)) FROM ticket_board.ticket_role_session_clears c WHERE c.ticket_id = m.ticket_id AND c.role = m.role),
           'sessions', (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.id) FROM ticket_board.ticket_role_sessions r WHERE r.ticket_id = m.ticket_id AND r.role = m.role),
           'usage', (SELECT jsonb_agg(to_jsonb(u) ORDER BY u.id) FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = m.ticket_id AND u.role = m.role),
           'contexts', (SELECT jsonb_agg(to_jsonb(x)) FROM ticket_board.ticket_role_contexts x WHERE x.ticket_id = m.ticket_id AND x.role = m.role),
           'handed_at', (SELECT p.handed_at FROM ticket_board.ticket_stage_periods p
                          WHERE p.ticket_id = m.ticket_id AND p.role = m.role AND p.left_at IS NULL))
  FROM syrd1167_marked m;

DELETE FROM ticket_board.ticket_role_session_clears c USING syrd1167_marked m
 WHERE c.ticket_id = m.ticket_id AND c.role = m.role;
DELETE FROM ticket_board.ticket_role_sessions r USING syrd1167_marked m
 WHERE r.ticket_id = m.ticket_id AND r.role = m.role;
DELETE FROM ticket_board.ticket_token_usage u USING syrd1167_marked m
 WHERE u.ticket_id = m.ticket_id AND u.role = m.role;
-- On a board with a pull policy the listener then found no conversation behind the mark, and wrote that down.
DELETE FROM ticket_board.ticket_role_contexts x USING syrd1167_marked m
 WHERE x.ticket_id = m.ticket_id AND x.role = m.role;
UPDATE ticket_board.ticket_stage_periods p SET handed_at = NULL
  FROM syrd1167_marked m
 WHERE p.ticket_id = m.ticket_id AND p.role = m.role AND p.left_at IS NULL AND p.handed_at IS NOT NULL;
UPDATE ticket_board.ticket_cross_model_flags f
   SET resolved_at = clock_timestamp(), resolved_reason = 'the ticket had not started on the fallback'
  FROM syrd1167_marked m
 WHERE f.ticket_id = m.ticket_id AND f.role = m.role AND f.resolved_at IS NULL;
UPDATE ticket_board.shared_allowance_asks a SET ended_at = clock_timestamp(), end_reason = 'the ticket had not started'
  FROM syrd1167_marked m
 WHERE a.ticket_id = m.ticket_id AND a.role = m.role AND a.ended_at IS NULL;

COMMIT;
