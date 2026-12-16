-- SYRD-1024 (pgu1082): refuse interrupting an execution lease whose command is
-- the runtime's own background-session daemon (`claude daemon run`), and let
-- the listener alert the Director once per backgrounded-session episode.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.is_runtime_daemon_command(p_command text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(p_command, '') ~* (
        '(^|[[:space:]]|/)((node|nodejs|bun)[[:space:]]+[^[:space:]]*/)?claude[[:space:]]+('
        'daemon[[:space:]]+run([[:space:]]|$)'
        '|daemon[[:space:]]+.*--origin([[:space:]]|=|$)'
        '|.*--origin([[:space:]]|=|$).*--spawned-by([[:space:]]|=|$)'
        '|.*--spawned-by([[:space:]]|=|$).*--origin([[:space:]]|=|$)'
        '|.*--json-path([[:space:]]|=|$).*--origin([[:space:]]|=|$)'
        '|.*--origin([[:space:]]|=|$).*--json-path([[:space:]]|=|$)'
        '|\[redacted\][[:space:]]+\[redacted\][[:space:]]+--origin([[:space:]]|=|$)'
        ')'
    );
$$;

CREATE OR REPLACE FUNCTION ticket_board.request_execution_lease_interrupt(p_lease bigint, p_reason text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    l ticket_board.execution_leases%ROWTYPE;
    who text;
    reason text := btrim(coalesce(p_reason, ''));
BEGIN
    PERFORM ticket_board.require_actor(ARRAY['director'], 'set_manually_controlled');
    who := ticket_board.current_app_actor();
    IF reason = '' THEN
        RAISE EXCEPTION 'interrupting a lease needs a reason';
    END IF;
    SELECT * INTO l FROM ticket_board.execution_leases WHERE id = p_lease FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no execution lease %', p_lease;
    END IF;
    IF l.ended_at IS NOT NULL THEN
        RAISE EXCEPTION 'execution lease % has ended (%)', p_lease, l.end_reason;
    END IF;
    IF l.interrupt IS NOT NULL THEN
        RAISE EXCEPTION 'execution lease % is already being interrupted', p_lease;
    END IF;
    IF ticket_board.is_runtime_daemon_command(l.command) THEN
        RAISE EXCEPTION 'refusing to interrupt execution lease %: `%` is the runtime''s own background-session daemon, so interrupting it would kill %''s session; recover the role with switchyard restart-role instead',
            p_lease, l.command, l.role;
    END IF;
    UPDATE ticket_board.execution_leases SET interrupt = jsonb_build_object(
        'requested_by', who, 'reason', reason, 'requested_at', clock_timestamp(), 'stage', 'requested')
    WHERE id = l.id;
    PERFORM ticket_board.clear_execution_lease_alert(l.id, 'interrupt requested by ' || who, true);
    SELECT * INTO l FROM ticket_board.execution_leases WHERE id = p_lease;
    RETURN to_jsonb(l);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.note_backgrounded_role_session(
    p_role text, p_episode text, p_ticket_id text, p_message text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    anchor text;
    dedupe text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_backgrounded_role_session');
    IF btrim(coalesce(p_role, '')) = '' OR btrim(coalesce(p_episode, '')) = ''
            OR btrim(coalesce(p_message, '')) = '' OR length(p_message) > 4000 THEN
        RETURN false;
    END IF;
    dedupe := 'claude_background_session:' || p_role || ':' || p_episode;
    PERFORM pg_advisory_xact_lock(hashtext(dedupe));
    IF EXISTS (SELECT 1 FROM ticket_board.ticket_notification_queue q WHERE q.dedupe_key = dedupe)
       OR EXISTS (SELECT 1 FROM ticket_board.notification_trace nt
                  WHERE nt.kind = 'ticket_update' AND nt.event = 'enqueue' AND nt.detail->>'dedupe_key' = dedupe) THEN
        RETURN false;
    END IF;
    anchor := coalesce(
        (SELECT t.id FROM ticket_board.tickets t WHERE t.id = p_ticket_id),
        ticket_board.provider_hold_anchor(p_role),
        ticket_board.director_notice_anchor());
    IF anchor IS NULL THEN
        RETURN false;
    END IF;
    PERFORM ticket_board.enqueue_notification(
        anchor, 'ticket_update', 'director', p_message,
        jsonb_build_object('kind', 'claude_background_session', 'id', anchor, 'target_role', 'director',
                           'role', p_role, 'episode', p_episode, 'message', p_message),
        dedupe);
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION ticket_board.is_runtime_daemon_command(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_backgrounded_role_session(text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_backgrounded_role_session(text, text, text, text) TO ticket_board_listener;

COMMIT;
