-- SYRD-1274 (pgu1161): notice limits in the workflow, coalesced lease notices,
-- quiet hold clear when nothing is left to do, and queue-wait tracking on leases.

BEGIN;

ALTER TABLE ticket_board.execution_leases
    ADD COLUMN IF NOT EXISTS waiting_since timestamptz,
    ADD COLUMN IF NOT EXISTS waited_seconds double precision NOT NULL DEFAULT 0;

-- Name the active hold limit and how to adjust it when p_what is NULL.
CREATE OR REPLACE FUNCTION ticket_board.note_background_hold(
    p_notification_id bigint, p_reason text, p_alert_after interval, p_what text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    now_at timestamptz := clock_timestamp();
    q ticket_board.ticket_notification_queue%ROWTYPE;
    ep ticket_board.background_hold_episodes%ROWTYPE;
    held_ids bigint[];
    held_tickets text[];
    notice text;
    alert_id bigint;
    limit_secs bigint;
    limit_text text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_background_hold');
    SELECT * INTO q FROM ticket_board.ticket_notification_queue
    WHERE id = p_notification_id AND dead_lettered_at IS NULL;
    -- The Director's own pane is not alerted about: the alert would wait there too.
    IF NOT FOUND OR q.target_role = 'director' THEN
        RETURN;
    END IF;
    INSERT INTO ticket_board.background_hold_episodes AS e
        (target_role, reason, held_since, last_held_at, notification_ids, ticket_ids)
    VALUES (q.target_role, p_reason, now_at, now_at, ARRAY[q.id], ARRAY[q.ticket_id])
    ON CONFLICT (target_role) WHERE cleared_at IS NULL DO UPDATE
    SET last_held_at = now_at,
        reason = EXCLUDED.reason,
        notification_ids = CASE WHEN q.id = ANY(e.notification_ids) THEN e.notification_ids
                                ELSE e.notification_ids || q.id END,
        ticket_ids = CASE WHEN q.ticket_id = ANY(e.ticket_ids) THEN e.ticket_ids
                          ELSE e.ticket_ids || q.ticket_id END
    RETURNING * INTO ep;
    IF ep.alerted_at IS NOT NULL OR now_at - ep.held_since < p_alert_after THEN
        RETURN;
    END IF;
    SELECT array_agg(h.id ORDER BY h.id), array_agg(DISTINCT h.ticket_id)
    INTO held_ids, held_tickets
    FROM ticket_board.ticket_notification_queue h
    WHERE h.id = ANY(ep.notification_ids) AND h.dead_lettered_at IS NULL;
    IF p_what IS NULL THEN
        limit_secs := greatest(0, round(extract(epoch FROM p_alert_after))::bigint);
        limit_text := CASE
            WHEN limit_secs >= 3600 AND limit_secs % 3600 = 0 THEN (limit_secs / 3600)::text || ' h'
            WHEN limit_secs >= 60 AND limit_secs % 60 = 0 THEN (limit_secs / 60)::text || ' min'
            ELSE limit_secs::text || ' s'
        END;
        notice := format(
            '%s''s pane has held %s ticket notice%s (%s) for %s minutes '
            '(limit: %s; `ticket-board-write set-notice-limits --hold <dur>`) '
            'behind background work it is still running (%s). '
            'Nothing was interrupted and nothing will be; they go out when the work ends. A job that never ends -- '
            'a wait loop whose pgrep matches itself, say -- holds them for good: check %s''s pane.',
            ep.target_role, cardinality(held_ids), CASE WHEN cardinality(held_ids) = 1 THEN '' ELSE 's' END,
            array_to_string(held_tickets, ', '), floor(extract(epoch FROM now_at - ep.held_since) / 60)::bigint,
            limit_text, ep.reason, ep.target_role);
    ELSE
        -- The hold says what it is (SYRD-566): a provider's own question, say.
        notice := format('%s''s pane has held %s ticket notice%s (%s) for %s minutes: %s',
            ep.target_role, cardinality(held_ids), CASE WHEN cardinality(held_ids) = 1 THEN '' ELSE 's' END,
            array_to_string(held_tickets, ', '), floor(extract(epoch FROM now_at - ep.held_since) / 60)::bigint,
            p_what);
    END IF;
    alert_id := ticket_board.enqueue_notification(
        q.ticket_id, 'ticket_update', 'director', notice,
        jsonb_build_object('kind', 'background_hold', 'id', q.ticket_id, 'target_role', 'director',
                           'episode', ep.id, 'role', ep.target_role, 'reason', ep.reason,
                           'held_since', ep.held_since, 'notification_ids', to_jsonb(held_ids),
                           'message', notice),
        'background_hold:' || ep.id);
    UPDATE ticket_board.background_hold_episodes
    SET alerted_at = now_at, alert_notification_id = alert_id
    WHERE id = ep.id;
END;
$$;

-- Close the episode and withdraw any unsent alert; only send "The hold has ended" when
-- notices were dead-lettered (nothing is left to do when they were delivered or superseded).
CREATE OR REPLACE FUNCTION ticket_board.background_hold_notice_left()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    ep ticket_board.background_hold_episodes%ROWTYPE;
    how text;
    notice text;
BEGIN
    IF TG_OP = 'UPDATE' AND (OLD.dead_lettered_at IS NOT NULL OR NEW.dead_lettered_at IS NULL) THEN
        RETURN NULL;
    END IF;
    SELECT * INTO ep FROM ticket_board.background_hold_episodes
    WHERE cleared_at IS NULL AND OLD.id = ANY(notification_ids)
    FOR UPDATE;
    IF NOT FOUND OR EXISTS (
        SELECT FROM ticket_board.ticket_notification_queue h
        WHERE h.id = ANY(ep.notification_ids) AND h.id <> OLD.id AND h.dead_lettered_at IS NULL
    ) THEN
        RETURN NULL;
    END IF;
    -- Delivered means sent. A notice dropped as stale is acknowledged too, so
    -- the acknowledgement alone cannot say which it was; the send trace can.
    how := CASE
        WHEN TG_OP = 'UPDATE' THEN 'dead_lettered'
        WHEN EXISTS (SELECT FROM ticket_board.notification_trace t
                     WHERE t.notification_id = OLD.id AND t.event IN ('send', 'send_unconfirmed')) THEN 'delivered'
        ELSE 'superseded'
    END;
    UPDATE ticket_board.background_hold_episodes
    SET cleared_at = clock_timestamp(), clear_reason = how
    WHERE id = ep.id;
    IF ep.alert_notification_id IS NULL THEN
        RETURN NULL;
    END IF;
    IF EXISTS (SELECT FROM ticket_board.ticket_notification_queue a WHERE a.id = ep.alert_notification_id) THEN
        -- Not sent yet: the Director need never hear about a hold that is over.
        PERFORM ticket_board.record_notification_trace(
            a.ticket_id, a.id, a.target_role, a.kind, 'discard', NULL, 'background_hold_cleared', NULL,
            jsonb_build_object('reason', 'background_hold_cleared', 'episode', ep.id, 'clear_reason', how))
        FROM ticket_board.ticket_notification_queue a WHERE a.id = ep.alert_notification_id;
        DELETE FROM ticket_board.ticket_notification_queue WHERE id = ep.alert_notification_id;
        RETURN NULL;
    END IF;
    IF NOT EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = OLD.ticket_id) THEN
        RETURN NULL;  -- the ticket itself is being deleted: nothing to say it on
    END IF;
    -- SYRD-1274: do not send "The hold has ended" when the held notices were delivered or
    -- superseded and nothing is left for the Director to do. Still report dead-lettered ones.
    IF how <> 'dead_lettered' THEN
        RETURN NULL;
    END IF;
    notice := format('The hold on %s''s pane (%s) reported at %s has ended: its ticket notices were dead-lettered.',
                     ep.target_role, array_to_string(ep.ticket_ids, ', '),
                     to_char(ep.alerted_at, 'YYYY-MM-DD HH24:MI:SS TZ'));
    PERFORM ticket_board.enqueue_notification(
        OLD.ticket_id, 'ticket_update', 'director', notice,
        jsonb_build_object('kind', 'background_hold', 'id', OLD.ticket_id, 'target_role', 'director',
                           'episode', ep.id, 'role', ep.target_role, 'cleared', how, 'message', notice),
        'background_hold_cleared:' || ep.id);
    RETURN NULL;
END;
$$;

-- Track queue-wait state from p_evidence->>'waiting' without changing the 13-arg signature.
CREATE OR REPLACE FUNCTION ticket_board.observe_execution_lease(
    p_role text, p_child text, p_pid integer, p_pgid integer, p_start_ticks bigint, p_started_at timestamptz,
    p_command text, p_ticket_id text, p_turn_started_at timestamptz, p_deadline timestamptz, p_source text,
    p_hard boolean, p_evidence jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    l ticket_board.execution_leases%ROWTYPE;
    is_waiting boolean := coalesce((p_evidence->>'waiting')::boolean, false);
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('observe_execution_lease');
    SELECT * INTO l FROM ticket_board.execution_leases WHERE role = p_role AND child = p_child FOR UPDATE;
    IF FOUND THEN
        IF l.ended_at IS NULL AND l.ticket_id IS NULL AND btrim(coalesce(p_ticket_id, '')) <> '' THEN
            UPDATE ticket_board.execution_leases
               SET ticket_id = (SELECT t.id FROM ticket_board.tickets t WHERE t.id = p_ticket_id)
             WHERE id = l.id
            RETURNING * INTO l;
        END IF;
        RETURN ticket_board.observe_execution_lease_again(l, p_turn_started_at, p_deadline, p_source, p_hard, p_evidence);
    END IF;
    INSERT INTO ticket_board.execution_leases (role, child, ticket_id, turn_started_at, pid, pgid, start_ticks, started_at,
                                               command, deadline, deadline_source, hard, waiting_since, evidence)
    VALUES (p_role, p_child, (SELECT t.id FROM ticket_board.tickets t WHERE t.id = p_ticket_id), p_turn_started_at,
            p_pid, p_pgid, p_start_ticks, p_started_at, left(coalesce(p_command, ''), 240), p_deadline, p_source,
            coalesce(p_hard, false), CASE WHEN is_waiting THEN coalesce(p_started_at, clock_timestamp()) ELSE NULL END,
            jsonb_build_array(p_evidence))
    ON CONFLICT (role, child) DO NOTHING
    RETURNING * INTO l;
    IF FOUND THEN
        RETURN to_jsonb(l);
    END IF;
    -- Another listener recorded it in between.
    SELECT * INTO l FROM ticket_board.execution_leases WHERE role = p_role AND child = p_child FOR UPDATE;
    IF l.ended_at IS NULL AND l.ticket_id IS NULL AND btrim(coalesce(p_ticket_id, '')) <> '' THEN
        UPDATE ticket_board.execution_leases
           SET ticket_id = (SELECT t.id FROM ticket_board.tickets t WHERE t.id = p_ticket_id)
         WHERE id = l.id
        RETURNING * INTO l;
    END IF;
    RETURN ticket_board.observe_execution_lease_again(l, p_turn_started_at, p_deadline, p_source, p_hard, p_evidence);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.observe_execution_lease_again(
    l ticket_board.execution_leases, p_turn_started_at timestamptz, p_deadline timestamptz, p_source text,
    p_hard boolean, p_evidence jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    now_at timestamptz := clock_timestamp();
    is_waiting boolean := coalesce((p_evidence->>'waiting')::boolean, false);
    wait_delta double precision := 0;
    new_waiting_since timestamptz := l.waiting_since;
    new_waited double precision := l.waited_seconds;
    new_deadline timestamptz := l.deadline;
    new_source text := l.deadline_source;
    new_hard boolean := l.hard;
BEGIN
    IF l.ended_at IS NOT NULL THEN
        RETURN to_jsonb(l);
    END IF;
    IF is_waiting THEN
        IF l.waiting_since IS NULL THEN
            new_waiting_since := now_at;
        END IF;
        IF p_source = 'hard' AND l.deadline_source <> 'extended' THEN
            new_deadline := p_deadline;
            new_source := p_source;
            new_hard := coalesce(p_hard, false);
        END IF;
    ELSE
        IF l.waiting_since IS NOT NULL THEN
            wait_delta := greatest(0, extract(epoch FROM now_at - l.waiting_since));
            new_waited := l.waited_seconds + wait_delta;
            new_waiting_since := NULL;
        END IF;
        -- A declaration replaces the default; the Director's extension outranks both.
        IF p_source IN ('declared', 'hard') AND l.deadline_source <> 'extended' THEN
            new_deadline := p_deadline;
            new_source := p_source;
            new_hard := coalesce(p_hard, false);
        ELSIF wait_delta > 0 THEN
            new_deadline := l.deadline + make_interval(secs => wait_delta);
        END IF;
    END IF;
    UPDATE ticket_board.execution_leases SET
        last_seen_at = now_at,
        -- The last few looks only: evidence for a person, never proof of progress.
        evidence = (SELECT coalesce(jsonb_agg(e ORDER BY n), '[]'::jsonb) FROM (
                        SELECT e, n FROM jsonb_array_elements(l.evidence || jsonb_build_array(p_evidence))
                            WITH ORDINALITY AS x(e, n)
                        ORDER BY n DESC LIMIT 6) kept),
        deadline = new_deadline,
        deadline_source = new_source,
        hard = new_hard,
        waiting_since = new_waiting_since,
        waited_seconds = new_waited,
        -- Only a turn it never had: a change of turn is note_execution_lease_turn's, which clears the alert.
        turn_started_at = coalesce(l.turn_started_at, p_turn_started_at)
    WHERE id = l.id
    RETURNING * INTO l;
    RETURN to_jsonb(l);
END;
$$;

-- Guard shared notification withdrawal when several leases share one coalesced notice.
CREATE OR REPLACE FUNCTION ticket_board.clear_execution_lease_alert(p_lease bigint, p_reason text, p_withdraw boolean)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    l ticket_board.execution_leases%ROWTYPE;
BEGIN
    SELECT * INTO l FROM ticket_board.execution_leases WHERE id = p_lease FOR UPDATE;
    IF NOT FOUND OR l.alerted_at IS NULL OR l.alert_cleared_at IS NOT NULL THEN
        RETURN false;
    END IF;
    UPDATE ticket_board.execution_leases SET alert_cleared_at = clock_timestamp(), alert_clear_reason = p_reason
    WHERE id = p_lease;
    IF p_withdraw AND l.alert_notification_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM ticket_board.execution_leases o
        WHERE o.id <> l.id AND o.alert_notification_id = l.alert_notification_id
          AND o.ended_at IS NULL AND o.alert_cleared_at IS NULL
    ) THEN
        DELETE FROM ticket_board.ticket_notification_queue
        WHERE id = l.alert_notification_id AND claimed_at IS NULL AND dead_lettered_at IS NULL;
    END IF;
    RETURN true;
END;
$$;

-- One combined expired-lease notice for several commands of one role on one ticket.
CREATE OR REPLACE FUNCTION ticket_board.note_execution_lease_alerts(
    p_leases bigint[], p_ticket_id text, p_notice text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    ids bigint[];
    v_role text;
    alert_id bigint;
    dedupe text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_execution_lease_alerts');
    IF p_leases IS NULL OR cardinality(p_leases) = 0 OR btrim(coalesce(p_notice, '')) = ''
            OR NOT EXISTS (SELECT 1 FROM ticket_board.tickets t WHERE t.id = p_ticket_id) THEN
        RETURN false;
    END IF;
    SELECT array_agg(l.id ORDER BY l.id), min(l.role)
    INTO ids, v_role
    FROM (
        SELECT * FROM ticket_board.execution_leases
        WHERE id = ANY(p_leases)
        ORDER BY id
        FOR UPDATE
    ) l
    WHERE l.ended_at IS NULL
      AND l.state <> 'stale'
      AND l.alerted_deadline IS DISTINCT FROM l.deadline;
    IF ids IS NULL OR cardinality(ids) = 0 THEN
        RETURN false;
    END IF;
    IF EXISTS (
        SELECT 1 FROM ticket_board.execution_leases l
        WHERE l.id = ANY(ids) AND l.role <> v_role
    ) THEN
        RETURN false;
    END IF;
    dedupe := 'execution_lease_batch:' || v_role || ':' || array_to_string(ids, ',') || ':' || (
        SELECT string_agg(floor(extract(epoch FROM l.deadline))::bigint::text, ',' ORDER BY l.id)
        FROM ticket_board.execution_leases l WHERE l.id = ANY(ids)
    );
    UPDATE ticket_board.execution_leases SET state = 'expired' WHERE id = ANY(ids);
    alert_id := ticket_board.enqueue_notification(
        p_ticket_id, 'ticket_update', 'director', p_notice,
        jsonb_build_object('kind', 'execution_lease', 'id', p_ticket_id, 'target_role', 'director', 'role', v_role,
                           'lease', ids[1], 'leases', to_jsonb(ids), 'alert', 'expired', 'message', p_notice),
        dedupe);
    UPDATE ticket_board.execution_leases
    SET alert_kind = 'expired',
        alerted_at = clock_timestamp(),
        alerted_deadline = deadline,
        alert_notification_id = alert_id,
        alert_cleared_at = NULL,
        alert_clear_reason = NULL
    WHERE id = ANY(ids);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_execution_lease_alerts(bigint[], text, text) FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_execution_lease_alerts(bigint[], text, text) TO ticket_board_listener;
    END IF;
END;
$$;

-- Preserve notice_limits alongside board_stall and batch_testing across re-provisioning.
CREATE OR REPLACE FUNCTION ticket_board.provisioned_workflow(p_document jsonb)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN d IS NULL THEN p_document
                ELSE (p_document - 'board_stall' - 'batch_testing' - 'notice_limits')
                     || CASE WHEN ticket_board.declared_board_stall_seconds() IS NULL THEN '{}'::jsonb
                             ELSE jsonb_build_object('board_stall', jsonb_build_object(
                                      'threshold_seconds', ticket_board.declared_board_stall_seconds())) END
                     || CASE WHEN ticket_board.test_batch_every(d) IS NULL THEN '{}'::jsonb
                             ELSE jsonb_build_object('batch_testing', d->'batch_testing') END
                     || CASE WHEN jsonb_typeof(d->'notice_limits') = 'object'
                             THEN jsonb_build_object('notice_limits', d->'notice_limits')
                             ELSE '{}'::jsonb END
           END
      FROM (SELECT ticket_board.declared_workflow() AS d) w;
$$;

COMMIT;
