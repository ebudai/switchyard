-- SYRD-1282: a wait's reminder names the role a comment by the awaited role tells, and that is the role the answer
-- tells: one rule, awaited_answer_recipient, for both. It named the ticket's assignee, which is not always the one
-- answer_awaiting_role tells (a ticket in User Review is told to the Director, for one).

BEGIN;

-- SYRD-1282: the one rule for who a comment by the awaited role tells. answer_awaiting_role tells it and the wait's
-- reminder names it, so the two cannot differ. NULL: nobody is told, which is the Director awaited on its own or
-- nobody's ticket (no target role, or the target is the Director itself).
CREATE OR REPLACE FUNCTION ticket_board.awaited_answer_recipient(p_state text, p_assignee text, p_awaiting text)
RETURNS text
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    target text := NULLIF(ticket_board.transition_target_role(p_state, p_assignee), '');
BEGIN
    IF target IS NULL OR target = p_awaiting THEN
        target := 'director';
    END IF;
    IF target = p_awaiting THEN
        RETURN NULL;
    END IF;
    RETURN target;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.awaited_answer_recipient(text, text, text) FROM PUBLIC;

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
                     -- SYRD-1282: the same rule answer_awaiting_role tells by, so the reminder names its reader.
                     WHEN ticket_board.awaited_answer_recipient(t.state, t.assignee, ns.awaiting_role) IS NULL
                         THEN ' If a comment is all you can give, comment: these reminders stop.'
                     ELSE format(' If a comment is all you can give, comment: these reminders stop and %s is told.',
                                 ticket_board.awaited_answer_recipient(t.state, t.assignee, ns.awaiting_role)) END),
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
    comment_at text;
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
    -- SYRD-1282: the same rule the wait's reminder names its reader by.
    asker := ticket_board.awaited_answer_recipient(t.state, t.assignee, p_role);
    IF asker IS NULL THEN
        RETURN false;
    END IF;
    -- SYRD-1283: the answer is named by the time the ticket shows for it, as SYRD-797's ordinary notice names a comment:
    -- the reader's own may be the newest by now. add_comment has just appended it, holding the ticket's row.
    SELECT c.ts_text INTO comment_at FROM ticket_board.ticket_comments c
     WHERE c.ticket_id = p_ticket ORDER BY c.position DESC LIMIT 1;
    -- The instruction first: a Director's notice is cut at 200 characters.
    message := format('%s: %s answered your wait: read its comment%s, then %s. -- %s', t.id, p_role,
                      coalesce(' at ' || comment_at, ''),
                      CASE WHEN ends_wait THEN 'act; the wait has ended' ELSE 'act or clear-awaiting-role' END, t.title);
    -- Its own key: a later comment's ordinary notice must not replace this one before it is read.
    PERFORM ticket_board.enqueue_notification(
        t.id, 'ticket_update', asker, message,
        jsonb_build_object('kind', 'ticket_update', 'id', t.id, 'title', t.title, 'state', t.state,
            'assignee', t.assignee, 'updated_at', t.updated_at, 'ticket_number', t.ticket_number,
            'target_role', asker, 'message', message, 'actor', p_role, 'change_summary', 'answered your wait',
            'wait_answered', true, 'ends_wait', ends_wait, 'awaiting_since_at', ns.awaiting_since_at,
            'comment_at', comment_at),
        format('wait_answered:%s:%s:%s', t.id, p_role, ns.awaiting_since_at),
        -- Held for a moment unless the wait has ended: a role often comments and then clears, and the clear's own
        -- notice says it all.
        answered + CASE WHEN ends_wait THEN interval '0' ELSE interval '30 seconds' END);
    RETURN true;
END;
$$;

COMMIT;
