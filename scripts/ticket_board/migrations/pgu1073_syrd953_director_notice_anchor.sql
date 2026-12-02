-- SYRD-953 (pgu1073): Director notices about the project, not a ticket, reach the Director with no ticket waiting on it.
--
-- release_available (SYRD-799/940), report_closed (SYRD-827) and the work-pause background report (SYRD-756) hung on
-- provider_hold_anchor('director'), the ticket waiting on the Director; with none -- the usual case for a quiet board
-- now the Router is the default assignee (SYRD-941) -- note_release_available answered 'no_anchor' and told nobody
-- (SYRD-940's VM proof met exactly that). Each now hangs on director_notice_anchor(): that ticket, else the newest open
-- ticket, else the newest. The notice is judged by its own kind (release_notice_currency, its record, its pause), never
-- by the ticket carrying it, and its once-only dedupe is unchanged; delivery is the listener's, under every hold.
-- note_project_idle (SYRD-924), finish_director_rebind and hand_back_break_glass already fall back past the Director's
-- ticket and are unchanged; the board stall digest hangs on a stalled ticket, which it always has. schema.sql carries
-- the same.

CREATE OR REPLACE FUNCTION ticket_board.director_notice_anchor()
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce(
        ticket_board.provider_hold_anchor('director'),
        (SELECT t.id FROM ticket_board.tickets t WHERE NOT ticket_board.ticket_turn_terminal(t.id)
          ORDER BY t.updated_at DESC NULLS LAST, t.ticket_number DESC LIMIT 1),
        (SELECT t.id FROM ticket_board.tickets t ORDER BY t.updated_at DESC NULLS LAST, t.ticket_number DESC LIMIT 1));
$$;

CREATE OR REPLACE FUNCTION ticket_board.note_release_available(p_commit text, p_current text, p_message text)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
-- SYRD-799: root tells this board's Director that a release is ready, once per release. Executable by the database
-- superuser alone -- root, through `runuser -u postgres` on the board's own database, named by root's provisioning
-- record -- and no board role: rbac.sql grants it to none. It upgrades nothing; it queues one Director notice, as any
-- Director notice, held while the pane is busy. 'told', 'already' when this release was told before, or 'no_anchor'
-- when the board has no ticket at all to carry a Director notice (nothing is recorded, so a later install tells it).
-- SYRD-953: it hangs on director_notice_anchor, so a board with no ticket on the Director is told all the same.
-- SYRD-870 (pgu1058): the message is kept with the record, so this board's listener can tell which upstream reports
-- the notice named.
DECLARE anchor text; queued bigint;
BEGIN
    IF coalesce(p_commit, '') !~ '^[0-9a-f]{40}$' OR coalesce(p_current, '') !~ '^[0-9a-f]{40}$' THEN
        RAISE EXCEPTION 'a release notice names two full commits';
    END IF;
    IF btrim(coalesce(p_message, '')) = '' OR length(p_message) > 4000 THEN
        RAISE EXCEPTION 'a release notice carries a message of 1 to 4000 characters';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('ticket_board.release_notices'));
    IF EXISTS (SELECT FROM ticket_board.release_notices r WHERE r.commit = p_commit) THEN
        RETURN 'already';
    END IF;
    anchor := ticket_board.director_notice_anchor();  -- SYRD-953: about the project, not a ticket
    IF anchor IS NULL THEN
        RETURN 'no_anchor';
    END IF;
    queued := ticket_board.enqueue_notification(
        anchor, 'ticket_update', 'director', p_message,
        jsonb_build_object('kind', 'release_available', 'id', anchor, 'target_role', 'director',
                           'commit', p_commit, 'current', p_current, 'message', p_message),
        'release_available:' || p_commit);
    INSERT INTO ticket_board.release_notices (commit, current_release, anchor_ticket, notification_id, message)
    VALUES (p_commit, p_current, anchor, queued, p_message);
    RETURN 'told';
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.note_report_closed(p_upstream text, p_ticket text, p_close_key text,
                                                           p_state text, p_commit text, p_message text, p_tell boolean)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
-- SYRD-827: the reporting board's listener records one close of a ticket its project filed upstream, and, with
-- p_tell, queues one Director notice for it -- as any Director notice, held while the pane is busy. 'told';
-- 'recorded' (p_tell false: a close too old to announce, kept so it is never announced); 'already' when this close
-- was recorded before; or 'no_anchor' when the board has no ticket to carry a Director notice (nothing is recorded,
-- so a later pass tells it). Granted to ticket_board_listener alone (rbac.sql).
DECLARE anchor text; queued bigint;
BEGIN
    IF coalesce(p_upstream, '') !~ '^[a-z0-9][a-z0-9_]{0,39}$' OR coalesce(p_ticket, '') !~ '^[A-Z][A-Z0-9]*-[0-9]+$'
       OR coalesce(p_close_key, '') !~ '^[a-z_]{1,40}#[0-9]{1,9}$' OR btrim(coalesce(p_state, '')) = '' THEN
        RAISE EXCEPTION 'a report close names its upstream project, ticket, close and state';
    END IF;
    IF coalesce(p_commit, '') !~ '^([0-9a-f]{7,40})?$' THEN
        RAISE EXCEPTION 'a report close names its commit as a hash, or not at all';
    END IF;
    IF btrim(coalesce(p_message, '')) = '' OR length(p_message) > 4000 THEN
        RAISE EXCEPTION 'a report close notice carries a message of 1 to 4000 characters';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('ticket_board.report_closures'));
    IF EXISTS (SELECT FROM ticket_board.report_closures r
                WHERE r.upstream = p_upstream AND r.ticket_id = p_ticket AND r.close_key = p_close_key) THEN
        RETURN 'already';
    END IF;
    IF NOT coalesce(p_tell, false) THEN
        INSERT INTO ticket_board.report_closures (upstream, ticket_id, close_key, state, commit_hash, told)
        VALUES (p_upstream, p_ticket, p_close_key, p_state, coalesce(p_commit, ''), false);
        RETURN 'recorded';
    END IF;
    anchor := ticket_board.director_notice_anchor();  -- SYRD-953: about the project, not a ticket
    IF anchor IS NULL THEN
        RETURN 'no_anchor';
    END IF;
    queued := ticket_board.enqueue_notification(
        anchor, 'ticket_update', 'director', p_message,
        jsonb_build_object('kind', 'report_closed', 'id', anchor, 'target_role', 'director', 'upstream', p_upstream,
                           'upstream_ticket', p_ticket, 'upstream_state', p_state, 'commit', coalesce(p_commit, ''),
                           'message', p_message),
        'report_closed:' || p_upstream || ':' || p_ticket || ':' || p_close_key);
    INSERT INTO ticket_board.report_closures (upstream, ticket_id, close_key, state, commit_hash, told, anchor_ticket,
                                              notification_id)
    VALUES (p_upstream, p_ticket, p_close_key, p_state, coalesce(p_commit, ''), true, anchor, queued);
    RETURN 'told';
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.report_work_pause_background(p_pause bigint, p_role text, p_commands jsonb)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE cur ticket_board.work_pauses; prior ticket_board.work_pause_roles; anchor text; listed text; notice bigint;
BEGIN
    SELECT * INTO cur FROM ticket_board.work_pauses WHERE id = p_pause AND ended_at IS NULL AND mode = 'stop';
    IF cur.id IS NULL OR jsonb_typeof(p_commands) IS DISTINCT FROM 'array' OR jsonb_array_length(p_commands) = 0 THEN
        RETURN NULL;
    END IF;
    SELECT * INTO prior FROM ticket_board.work_pause_roles WHERE pause_id = p_pause AND role = p_role FOR UPDATE;
    IF prior.background_reported_at IS NOT NULL THEN RETURN NULL; END IF;
    SELECT string_agg(format('pid %s (%s) on %s', c->>'pid', left(coalesce(c->>'command', '?'), 120),
                             coalesce(nullif(c->>'ticket', ''), 'no ticket')), '; ' ORDER BY (c->>'pid')::bigint)
      INTO listed FROM jsonb_array_elements(p_commands) c;
    anchor := coalesce((SELECT nullif(c->>'ticket', '') FROM jsonb_array_elements(p_commands) c
                         WHERE nullif(c->>'ticket', '') IS NOT NULL LIMIT 1), ticket_board.provider_hold_anchor(p_role),
                       ticket_board.director_notice_anchor());  -- SYRD-953: the report is the Director's
    IF anchor IS NOT NULL THEN
        notice := ticket_board.enqueue_notification(
            anchor, 'ticket_update', 'director',
            format('Work paused (stop now, pause %s): %s had background commands running, left running -- %s. '
                   'Nothing was killed. To see them: ticket-board-read leases --role %s; to stop one deliberately: '
                   'ticket-board-write interrupt-lease LEASE --reason-file PATH.', cur.id, p_role, listed, p_role),
            jsonb_build_object('kind', 'work_pause_background', 'reason', 'work_pause_background', 'pause', cur.id,
                               'role', p_role, 'id', anchor, 'target_role', 'director', 'commands', p_commands),
            format('work-pause-background:%s:%s', cur.id, p_role));
    END IF;
    INSERT INTO ticket_board.work_pause_roles AS w (pause_id, role, background, background_reported_at)
    VALUES (p_pause, p_role, p_commands, clock_timestamp())
    ON CONFLICT (pause_id, role) DO UPDATE
       SET background = EXCLUDED.background, background_reported_at = EXCLUDED.background_reported_at;
    RETURN notice;
END;
$$;

REVOKE ALL ON FUNCTION ticket_board.director_notice_anchor() FROM PUBLIC;
