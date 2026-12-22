-- SYRD-1061 (pgu1089): automatic agy quota hold recovery, extension, and menu recovery notice.
BEGIN;

-- End a provider quota hold because quota returned (e.g. from `agy usage`), wake waiting notices,
-- and when nothing is waiting and the role still owns an active non-terminal ticket, enqueue one
-- continuation update so interrupted work resumes without human intervention.
CREATE OR REPLACE FUNCTION ticket_board.end_provider_hold_recovered(
    p_id bigint,
    p_reason text,
    p_enqueue_continue boolean DEFAULT true
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    hold ticket_board.provider_quota_holds;
    anchor text;
    v_reason text := coalesce(nullif(btrim(p_reason), ''), 'agy_usage_recovered');
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('end_provider_hold_recovered');
    SELECT * INTO hold FROM ticket_board.provider_quota_holds h
    WHERE h.id = p_id AND h.state IN ('held', 'released') FOR UPDATE;
    IF hold.id IS NULL THEN
        RETURN false;
    END IF;
    -- Delegate to end_provider_hold so SYRD-1038 autonomous-mode rules and queue wakeups stay in one place.
    PERFORM ticket_board.end_provider_hold(p_id, v_reason, 'listener');
    IF NOT coalesce(p_enqueue_continue, false) THEN
        RETURN false;
    END IF;
    IF EXISTS (
        SELECT 1 FROM ticket_board.ticket_notification_queue q
        WHERE q.target_role = hold.role AND q.dead_lettered_at IS NULL
    ) THEN
        RETURN false;
    END IF;
    SELECT coalesce(
        (SELECT t.id FROM ticket_board.tickets t
         WHERE t.id = ticket_board.ticket_current_reserved_ticket(hold.role)
           AND NOT ticket_board.ticket_turn_terminal(t.id)
           AND NOT t.manually_controlled),
        (SELECT t.id FROM ticket_board.tickets t
         WHERE ticket_board.transition_target_role(t.state, t.assignee) = hold.role
           AND NOT ticket_board.ticket_turn_terminal(t.id)
           AND NOT t.manually_controlled
           AND coalesce(t.queued_for_assignee, '') = ''
           AND coalesce(t.queued_behind_ticket, '') = ''
         ORDER BY t.updated_at DESC NULLS LAST LIMIT 1)
    ) INTO anchor;
    IF anchor IS NULL THEN
        RETURN false;
    END IF;
    PERFORM ticket_board.enqueue_notification(
        anchor,
        'ticket_update',
        hold.role,
        format('%s: your %s quota is back. Continue the work you were on.', anchor, hold.runtime),
        (SELECT jsonb_build_object(
            'kind', 'ticket_update', 'id', t.id, 'title', t.title, 'state', t.state,
            'assignee', t.assignee, 'updated_at', t.updated_at,
            'ticket_number', t.ticket_number, 'target_role', hold.role,
            'actor', 'listener', 'change_summary', 'provider quota hold ended',
            'reason', 'provider_quota_continue', 'hold', hold.id)
         FROM ticket_board.tickets t WHERE t.id = anchor),
        format('provider-quota-continue:%s', hold.id));
    RETURN true;
END;
$$;

-- Move an existing provider quota hold to a new reset/deadline when `agy usage` at reset time
-- still reports 0 remaining quota, without releasing or emitting a duplicate Director alert.
CREATE OR REPLACE FUNCTION ticket_board.extend_provider_hold(
    p_id bigint,
    p_observed timestamptz,
    p_reset timestamptz,
    p_deadline timestamptz,
    p_message text DEFAULT ''
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    cur ticket_board.provider_quota_holds;
    v_msg text := left(coalesce(p_message, ''), 240);
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('extend_provider_hold');
    SELECT * INTO cur FROM ticket_board.provider_quota_holds h
    WHERE h.id = p_id AND h.state IN ('held', 'released') FOR UPDATE;
    IF cur.id IS NULL THEN
        RETURN jsonb_build_object('ended', true);
    END IF;
    UPDATE ticket_board.provider_quota_holds h
    SET state = 'held',
        reset_at = p_reset,
        deadline = p_deadline,
        evidence_at = greatest(h.evidence_at, coalesce(p_observed, clock_timestamp())),
        evidence = h.evidence
            || jsonb_build_object('reset_given', p_reset IS NOT NULL)
            || CASE WHEN v_msg <> '' THEN jsonb_build_object('message', v_msg) ELSE '{}'::jsonb END,
        renewals = h.renewals + CASE WHEN p_deadline > h.deadline THEN 1 ELSE 0 END,
        history = h.history || jsonb_build_array(jsonb_build_object(
            'at', clock_timestamp(), 'event', 'extended',
            'observed_at', coalesce(p_observed, clock_timestamp()),
            'reset_at', p_reset, 'deadline', p_deadline))
    WHERE h.id = cur.id;
    RETURN jsonb_build_object('hold', cur.id, 'extended', true, 'deadline', p_deadline);
END;
$$;

-- Tell the Director once per menu-recovery episode for information; recovery proceeds without waiting.
CREATE OR REPLACE FUNCTION ticket_board.note_agy_menu_recovery(
    p_role text,
    p_episode text,
    p_message text
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    anchor text;
    dedupe text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_agy_menu_recovery');
    IF btrim(coalesce(p_role, '')) = '' OR btrim(coalesce(p_episode, '')) = ''
            OR btrim(coalesce(p_message, '')) = '' OR length(p_message) > 4000 THEN
        RETURN false;
    END IF;
    dedupe := 'agy_menu_recovery:' || p_role || ':' || p_episode;
    PERFORM pg_advisory_xact_lock(hashtext(dedupe));
    IF EXISTS (SELECT 1 FROM ticket_board.ticket_notification_queue q WHERE q.dedupe_key = dedupe)
       OR EXISTS (SELECT 1 FROM ticket_board.notification_trace nt
                  WHERE nt.kind = 'ticket_update' AND nt.event = 'enqueue' AND nt.detail->>'dedupe_key' = dedupe) THEN
        RETURN false;
    END IF;
    anchor := coalesce(
        ticket_board.provider_hold_anchor(p_role),
        ticket_board.director_notice_anchor());
    IF anchor IS NULL THEN
        RETURN false;
    END IF;
    PERFORM ticket_board.enqueue_notification(
        anchor,
        'ticket_update',
        'director',
        p_message,
        jsonb_build_object(
            'kind', 'agy_menu_recovery', 'id', anchor, 'target_role', 'director',
            'role', p_role, 'episode', p_episode, 'message', p_message),
        dedupe);
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION
    ticket_board.end_provider_hold_recovered(bigint, text, boolean),
    ticket_board.extend_provider_hold(bigint, timestamptz, timestamptz, timestamptz, text),
    ticket_board.note_agy_menu_recovery(text, text, text) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.end_provider_hold_recovered(bigint, text, boolean),
            ticket_board.extend_provider_hold(bigint, timestamptz, timestamptz, timestamptz, text),
            ticket_board.note_agy_menu_recovery(text, text, text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
