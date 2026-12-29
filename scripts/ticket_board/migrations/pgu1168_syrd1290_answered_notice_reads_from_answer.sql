-- SYRD-1290: the notice of an answered wait reads from the time of the answer's first comment on, not from that one
-- comment. An answer may take more than one comment by the awaited role before the owner looks ("I will look now.", then
-- "Approved: do step 3."), and the notice named only the first. The words now say "read its comments from <time> on";
-- SYRD-1283's time is the same, so no other notice changes and none is added.

BEGIN;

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
    message := format('%s: %s answered your wait: read its comments%s, then %s. -- %s', t.id, p_role,
                      coalesce(' from ' || comment_at || ' on', ''),  -- SYRD-1290: first_answer holds, so this is the answer's first comment; a later one before the owner looks is read from it on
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
REVOKE ALL ON FUNCTION ticket_board.answer_awaiting_role(text, text) FROM PUBLIC;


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
       SET message = format('%s: %s answered an earlier wait: read its comments%s. A newer wait on %s stands; leave it. -- %s',
                            q.ticket_id, q.payload->>'actor', coalesce(' from ' || (q.payload->>'comment_at') || ' on', ''),
                            NEW.awaiting_role, q.payload->>'title'),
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


COMMIT;
