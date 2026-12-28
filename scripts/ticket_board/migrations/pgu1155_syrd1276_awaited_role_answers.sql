-- SYRD-1276: a comment by the awaited role stops its reminders and tells the ticket's owner once; a Librarian's
-- ends the wait.

BEGIN;

-- SYRD-1276: when the awaited role last commented on a wait it had been told of. Of a wait only if not older than it.
ALTER TABLE ticket_board.ticket_notification_state
    ADD COLUMN IF NOT EXISTS awaiting_answered_at timestamptz;

-- SYRD-1276: a held review its owner has approved waits for who takes it next, not for an answer (SYRD-22, SYRD-180).
CREATE OR REPLACE FUNCTION ticket_board.wait_follows_approval(t ticket_board.tickets)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
    SELECT t.manually_controlled AND (ticket_board.pending_held_review(t.id) IS NOT NULL
                                      OR CASE t.state WHEN 'inspection' THEN t.inspector_signoff
                                                      WHEN 'audit' THEN t.audit_signoff
                                                      WHEN 'user_review' THEN t.user_signoff
                                                      ELSE false END);
$$;
REVOKE ALL ON FUNCTION ticket_board.wait_follows_approval(ticket_board.tickets) FROM PUBLIC;
CREATE OR REPLACE FUNCTION ticket_board.enqueue_awaiting_role_handoff(p_ticket_id text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = ticket_board, pg_temp AS $$
DECLARE
    t ticket_board.tickets%ROWTYPE;
    ns ticket_board.ticket_notification_state%ROWTYPE;
    step integer;
    offsets interval[] := ARRAY[interval '0', interval '5 minutes', interval '15 minutes', interval '30 minutes', interval '4 hours'];
    recipient text;
BEGIN
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket_id FOR UPDATE;
    SELECT * INTO ns FROM ticket_board.ticket_notification_state WHERE ticket_id = p_ticket_id FOR UPDATE;
    IF NOT ticket_board.workflow_wait_stage(t.state)
       OR ns.awaiting_role = '' OR ns.awaiting_since_at IS NULL
       OR ns.awaiting_notified_since_at = ns.awaiting_since_at THEN
        RETURN;
    END IF;
    -- SYRD-148: the same rule as the legacy definition above. This is the one
    -- a board with a declared workflow actually runs, and it overrides that
    -- one, so a guard added only there is a guard this board never reaches.
    IF ticket_board.ticket_has_unresolved_blockers(p_ticket_id) THEN
        RETURN;
    END IF;
    -- SYRD-549: a wait on the User is recorded and sends nothing; see
    -- wait_target_kind. Marked handed over, so a repeated request is too.
    IF ticket_board.wait_target_kind(ns.awaiting_role) = 'external' THEN
        UPDATE ticket_board.ticket_notification_state
        SET awaiting_notified_since_at = ns.awaiting_since_at WHERE ticket_id = p_ticket_id;
        RETURN;
    END IF;
    FOR step IN 1..4 LOOP
        recipient := CASE WHEN step = 4 THEN 'director' ELSE ns.awaiting_role END;
        PERFORM ticket_board.enqueue_notification(
            t.id, 'awaiting_role', recipient,
            format('%s -- %s: %s is awaiting %s. %s Read the ticket and act or explicitly clear/retarget the wait.%s',
                t.id, t.title, t.assignee, ns.awaiting_role,
                CASE WHEN step = 4 THEN 'Unresolved handoff escalated to director after 30 minutes.'
                     WHEN step = 1 THEN 'New handoff.' ELSE 'Handoff remains unresolved.' END,
                -- SYRD-1276: what a comment does, to a role that may be able to do nothing else here.
                CASE WHEN step = 4 OR ticket_board.wait_follows_approval(t) THEN ''
                     WHEN ns.awaiting_role = 'librarian' THEN ' Your comment answers it and ends the wait.'
                     -- The Director awaited on its own or nobody's ticket: there is no one else to tell.
                     WHEN ns.awaiting_role = 'director' AND t.assignee IN ('', 'unassigned', 'director')
                         THEN ' If a comment is all you can give, comment: these reminders stop.'
                     ELSE format(' If a comment is all you can give, comment: these reminders stop and %s is told.',
                                 CASE WHEN t.assignee IN ('', 'unassigned', ns.awaiting_role) THEN 'director'
                                      ELSE t.assignee END) END),
            jsonb_build_object('kind', 'awaiting_role', 'id', t.id, 'state', t.state,
                'assignee', t.assignee, 'awaiting_role', ns.awaiting_role,
                'awaiting_since_at', ns.awaiting_since_at, 'step', step,
                'expires_at', ns.awaiting_since_at + offsets[step + 1]),
            format('awaiting_role:%s:%s:%s', t.id, ns.awaiting_since_at, step),
            ns.awaiting_since_at + offsets[step]);
    END LOOP;
    UPDATE ticket_board.ticket_notification_state
    SET awaiting_notified_since_at = ns.awaiting_since_at WHERE ticket_id = p_ticket_id;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.set_awaiting_role(
    id text,
    awaiting_role text
)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    actor text;
    normalized_role text := lower(btrim(coalesce(awaiting_role, '')));
BEGIN
    -- The list is the legacy board's. Under a declared workflow require_actor
    -- admits by the caller's own `await_role` capability and ignores it, so a
    -- custom-named role holding the capability may record a wait (SYRD-549).
    actor := ticket_board.require_actor(
        ARRAY['director', 'main', 'app', 'ops', 'audit', 'inspector', 'perf', 'research'],
        'set_awaiting_role'
    );
    -- A pane role, or the declared User (SYRD-549).
    IF ticket_board.wait_target_kind(normalized_role) IS NULL THEN
        RAISE EXCEPTION 'invalid awaiting_role: %', awaiting_role;
    END IF;
    -- SYRD-662: a wait on the User is the Director's await-user, never a
    -- dependency anyone records. From Implementation it hid work the User never
    -- saw in User Review (SYRD-222). Refused before anything is written.
    IF ticket_board.wait_target_kind(normalized_role) = 'external'
       AND NOT ticket_board.user_wait_pending(set_awaiting_role.id) THEN
        RAISE EXCEPTION 'a dependency cannot name the User: %',
            ticket_board.user_wait_guidance(set_awaiting_role.id, ticket_board.current_app_actor());
    END IF;
    IF normalized_role = ticket_board.current_app_actor() THEN
        RAISE EXCEPTION 'awaiting_role cannot be the caller role: %', normalized_role;
    END IF;
    -- SYRD-148: an awaiting-role handoff is an actionable instruction to
    -- somebody else. A ticket whose own dependency has not resolved cannot
    -- give one: the named role would be told to act on work that cannot
    -- proceed, and after thirty minutes the Director would be told they had
    -- ignored it. Refused rather than accepted quietly, and the blockers are
    -- named so the caller knows what has to move first.
    IF ticket_board.ticket_has_unresolved_blockers(set_awaiting_role.id) THEN
        RAISE EXCEPTION 'unresolved blocker prevents an awaiting-role handoff: %',
            ticket_board.unresolved_blocker_list(set_awaiting_role.id);
    END IF;
    -- Lock in ticket -> notification-state order, as ticket activity triggers do.
    PERFORM 1 FROM ticket_board.tickets t
    WHERE t.id = set_awaiting_role.id AND ticket_board.workflow_wait_stage(t.state)
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'active ticket not found for awaiting_role: %', id;
    END IF;
    IF EXISTS (SELECT 1 FROM ticket_board.ticket_notification_state ns
               WHERE ns.ticket_id = id AND ns.awaiting_role = normalized_role
                 AND ns.awaiting_since_at IS NOT NULL
                 -- SYRD-1276: asked again after an answer, it is a new question and is handed over anew.
                 AND (ns.awaiting_answered_at IS NULL OR ns.awaiting_answered_at < ns.awaiting_since_at)) THEN
        PERFORM ticket_board.enqueue_awaiting_role_handoff(id);
        RETURN;
    END IF;
    UPDATE ticket_board.ticket_notification_state ns
    SET awaiting_role = normalized_role,
        awaiting_since_at = clock_timestamp(),
        last_activity_at = clock_timestamp(),
        nudge_count = 0
    FROM ticket_board.tickets t
    WHERE t.id = set_awaiting_role.id
      AND ns.ticket_id = t.id
      AND ticket_board.workflow_wait_stage(t.state);
    IF NOT FOUND THEN
        RAISE EXCEPTION 'active ticket not found for awaiting_role: %', id;
    END IF;
    PERFORM ticket_board.touch_ticket(id);
    PERFORM ticket_board.enqueue_awaiting_role_handoff(id);
END;
$$;

-- SYRD-1276: a comment by the awaited role, made after it was told of the wait, is an answer. Its reminders stop and
-- the one who asked -- the ticket's owner -- is told once. A Librarian may only comment outside its own stage, so its
-- comment ends the wait; any other role's leaves it standing until it acts or the wait is cleared, and the 30-minute
-- escalation counts from its last comment. True when the owner was told here, in place of the ordinary notice.
CREATE OR REPLACE FUNCTION ticket_board.answer_awaiting_role(p_ticket text, p_role text)
RETURNS boolean
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    t ticket_board.tickets%ROWTYPE;
    ns ticket_board.ticket_notification_state%ROWTYPE;
    answered timestamptz := clock_timestamp();
    ends_wait boolean := p_role = 'librarian';
    first_answer boolean;
    asker text;
    message text;
BEGIN
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket;
    SELECT * INTO ns FROM ticket_board.ticket_notification_state WHERE ticket_id = p_ticket FOR UPDATE;
    IF NOT FOUND OR ns.awaiting_role IS DISTINCT FROM p_role OR ns.awaiting_since_at IS NULL THEN
        RETURN false;
    END IF;
    IF ticket_board.wait_follows_approval(t) THEN
        RETURN false;
    END IF;
    -- Told: this wait's notice was sent to the role. A comment made before that answers nothing.
    IF NOT EXISTS (
        SELECT FROM ticket_board.notification_trace queued
        JOIN ticket_board.notification_trace sent ON sent.notification_id = queued.notification_id
        WHERE queued.ticket_id = p_ticket AND queued.kind = 'awaiting_role' AND queued.event = 'enqueue'
          AND queued.target_role = p_role
          AND (queued.detail->'payload'->>'awaiting_since_at')::timestamptz = ns.awaiting_since_at
          AND sent.event IN ('send', 'send_unconfirmed')) THEN
        RETURN false;
    END IF;
    first_answer := ns.awaiting_answered_at IS NULL OR ns.awaiting_answered_at < ns.awaiting_since_at;
    IF ends_wait THEN
        UPDATE ticket_board.ticket_notification_state
        SET awaiting_role = '', awaiting_since_at = NULL, nudge_count = 0
        WHERE ticket_id = p_ticket;
    ELSE
        UPDATE ticket_board.ticket_notification_state SET awaiting_answered_at = answered WHERE ticket_id = p_ticket;
    END IF;
    DELETE FROM ticket_board.ticket_notification_queue q
     WHERE q.ticket_id = p_ticket AND q.kind = 'awaiting_role'
       AND (q.payload->>'awaiting_since_at')::timestamptz = ns.awaiting_since_at
       AND (ends_wait OR (q.payload->>'step')::integer < 4);
    -- The escalation not yet sent now falls 30 minutes after this comment. A new revision, so that a listener holding
    -- the row can neither acknowledge nor discard it in this version's place (SYRD-159).
    UPDATE ticket_board.ticket_notification_queue q
       SET message = said.words,
           payload = q.payload || jsonb_build_object('expires_at', answered + interval '4 hours'),
           next_attempt_at = answered + interval '30 minutes',
           revision = q.revision + 1,
           claimed_at = NULL,
           last_error = NULL,
           updated_at = answered
      FROM (SELECT format('%s -- %s: %s is awaiting %s. Unresolved handoff escalated to director 30 minutes after %s last commented. Read the ticket and act or explicitly clear/retarget the wait.',
                          t.id, t.title, t.assignee, p_role, p_role) AS words) said
     WHERE q.ticket_id = p_ticket AND q.kind = 'awaiting_role' AND q.dead_lettered_at IS NULL
       AND (q.payload->>'awaiting_since_at')::timestamptz = ns.awaiting_since_at
       AND (q.payload->>'step')::integer = 4;
    IF NOT first_answer THEN
        RETURN false;
    END IF;
    asker := ticket_board.transition_target_role(t.state, t.assignee);
    IF asker IS NULL OR asker = p_role THEN
        asker := 'director';
    END IF;
    IF asker = p_role THEN
        RETURN false;
    END IF;
    -- The instruction first: a Director's notice is cut at 200 characters.
    message := format('%s: %s answered your wait: read its comment, then %s. -- %s', t.id, p_role,
                      CASE WHEN ends_wait THEN 'act; the wait has ended' ELSE 'act or clear-awaiting-role' END, t.title);
    -- Its own key: a later comment's ordinary notice must not replace this one before it is read.
    PERFORM ticket_board.enqueue_notification(
        t.id, 'ticket_update', asker, message,
        jsonb_build_object('kind', 'ticket_update', 'id', t.id, 'title', t.title, 'state', t.state,
            'assignee', t.assignee, 'updated_at', t.updated_at, 'ticket_number', t.ticket_number,
            'target_role', asker, 'message', message, 'actor', p_role, 'change_summary', 'answered your wait',
            'wait_answered', true, 'ends_wait', ends_wait, 'awaiting_since_at', ns.awaiting_since_at),
        format('wait_answered:%s:%s:%s', t.id, p_role, ns.awaiting_since_at),
        -- Held for a moment unless the wait has ended: a role often comments and then clears, and the clear's own
        -- notice says it all.
        answered + CASE WHEN ends_wait THEN interval '0' ELSE interval '30 seconds' END);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.answer_awaiting_role(text, text) FROM PUBLIC;

-- SYRD-1276: an answered notice not yet read, overtaken by a newer wait, must not tell its reader to clear a wait nor
-- that one has ended: it now names the comment and the wait that stands. A new revision, so that a listener holding the
-- old words can neither acknowledge nor discard the row in their place (SYRD-159).
CREATE OR REPLACE FUNCTION ticket_board.reword_overtaken_answers()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
BEGIN
    -- Where the newer wait names the notice's own reader -- a question asked back -- its hand-off says what to do, and
    -- nothing may tell that reader to leave it: the notice is dropped.
    DELETE FROM ticket_board.ticket_notification_queue q
     WHERE q.ticket_id = NEW.ticket_id AND q.payload ? 'wait_answered' AND q.target_role = NEW.awaiting_role;
    UPDATE ticket_board.ticket_notification_queue q
       SET message = format('%s: %s answered an earlier wait: read its comment. A newer wait on %s stands; leave it. -- %s',
                            q.ticket_id, q.payload->>'actor', NEW.awaiting_role, q.payload->>'title'),
           payload = q.payload || jsonb_build_object('awaiting_since_at', NEW.awaiting_since_at, 'ends_wait', false),
           revision = q.revision + 1,
           claimed_at = NULL,
           next_attempt_at = clock_timestamp(),
           last_error = NULL,
           updated_at = clock_timestamp()
     WHERE q.ticket_id = NEW.ticket_id AND q.kind = 'ticket_update' AND q.payload ? 'wait_answered'
       AND q.dead_lettered_at IS NULL;
    IF FOUND THEN
        UPDATE ticket_board.ticket_notification_queue q
           SET payload = q.payload || jsonb_build_object('message', q.message)
         WHERE q.ticket_id = NEW.ticket_id AND q.payload ? 'wait_answered';
        PERFORM pg_notify('ticket_board_state_transition', jsonb_build_object('kind', 'wake', 'id', NEW.ticket_id)::text);
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.reword_overtaken_answers() FROM PUBLIC;
DROP TRIGGER IF EXISTS ticket_notification_state_reword_answers ON ticket_board.ticket_notification_state;
CREATE TRIGGER ticket_notification_state_reword_answers
AFTER UPDATE OF awaiting_since_at ON ticket_board.ticket_notification_state
FOR EACH ROW
WHEN (NEW.awaiting_since_at IS NOT NULL AND NEW.awaiting_since_at IS DISTINCT FROM OLD.awaiting_since_at)
EXECUTE FUNCTION ticket_board.reword_overtaken_answers();

CREATE OR REPLACE FUNCTION ticket_board.add_comment(
    id text,
    text text,
    urgent boolean
)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    actor text;
    comment_actor text;
    operators text[];
    comment_at text;
BEGIN
    actor := ticket_board.require_actor(ARRAY['director', 'user', 'main', 'app', 'ops', 'audit', 'inspector', 'perf', 'research'], 'add_comment');
    comment_actor := ticket_board.current_app_actor();
    -- The ticket's row first, as release_external_blocker and set_blockers take it: a comment and a release
    -- at once are ordered, where both appending at the same position deadlocked.
    PERFORM 1 FROM ticket_board.tickets t WHERE t.id = add_comment.id FOR NO KEY UPDATE;
    PERFORM ticket_board.append_ticket_comment(id, comment_actor, text, urgent);
    PERFORM set_config('ticket_board.awaiting_role_comment_touch', 'on', true);
    PERFORM ticket_board.touch_ticket(id);
    PERFORM set_config('ticket_board.awaiting_role_comment_touch', '', true);
    -- Read holding the ticket's row: a release committed first is seen here, and one made after waits for
    -- this comment, whose Director notice it then makes stale.
    operators := CASE WHEN comment_actor = 'user' AND NOT ticket_board.ticket_turn_terminal(id)
                      THEN ticket_board.standing_operator_blockers(id) END;
    -- SYRD-1276: the awaited role's answer tells the owner itself.
    IF ticket_board.answer_awaiting_role(id, comment_actor) THEN
        NULL;
    ELSIF cardinality(operators) > 0 THEN
        PERFORM ticket_board.notify_operator_response(id, operators, urgent);
    ELSIF urgent OR comment_actor IN ('director', 'user') THEN
        -- SYRD-797: the notice names the comment, by the time the ticket shows for it, so its reader finds it even
        -- when it is not the newest: on SAPI-69 a Director approval and ops' own comment crossed by two seconds, and
        -- ops, seeing its own comment last, read the wake as no new comment.
        SELECT c.ts_text INTO comment_at FROM ticket_board.ticket_comments c
         WHERE c.ticket_id = add_comment.id ORDER BY c.position DESC LIMIT 1;
        PERFORM ticket_board.notify_ticket_owner_in_place_change(id, 'new comment' || coalesce(' at ' || comment_at, ''));
    END IF;
END;
$$;

COMMIT;
