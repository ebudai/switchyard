-- SYRD-1309: an answer to a wait on a ticket queued behind its implementer's active work is told to the owner once,
-- when the ticket takes up the slot, and the Director is not told of an unresolved hand-off while it queues.
--
-- answer_awaiting_role holds the answer of a queued ticket (its owner is not disturbed, and its escalation waits
-- with it) and the wait's reminder says the owner is told when it takes the ticket up. settle_serial_focus, which
-- hands the slot over, calls the new announce_held_wait_answer: it tells the owner of the answer once, behind the
-- hand-over, and re-arms the held escalation 30 minutes from then. enqueue_awaiting_role_handoff words the reminder
-- for a queued ticket. The listener's gate for the escalation is in notification_eligibility.py.
-- add_comment takes the ticket's row FOR UPDATE, which orders a comment against a take-up of that ticket.
-- schema.sql carries the same.

BEGIN;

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
                     -- SYRD-1309: a ticket queued behind its implementer's work is told of an answer when it takes the
                     -- ticket up, and its wait ends then; the reminder says so.
                     WHEN ns.awaiting_role = 'librarian' THEN CASE WHEN ticket_board.ticket_serial_waiting(t.id)
                         THEN ' Your comment answers it; the wait ends when the ticket is taken up.'
                         ELSE ' Your comment answers it and ends the wait.' END
                     -- SYRD-1282: the same rule answer_awaiting_role tells by, so the reminder names its reader.
                     WHEN ticket_board.awaited_answer_recipient(t.state, t.assignee, ns.awaiting_role) IS NULL
                         THEN ' If a comment is all you can give, comment: these reminders stop.'
                     ELSE format(' If a comment is all you can give, comment: these reminders stop and %s is told%s.',
                                 ticket_board.awaited_answer_recipient(t.state, t.assignee, ns.awaiting_role),
                                 CASE WHEN ticket_board.ticket_serial_waiting(t.id)
                                       AND ticket_board.awaited_answer_recipient(t.state, t.assignee, ns.awaiting_role) = t.assignee
                                      THEN ' when it takes the ticket up' ELSE '' END) END),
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
    held boolean;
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
    -- SYRD-1309: a ticket queued behind its implementer's active work is not theirs yet (SYRD-582). Its answer is held:
    -- the owner is told once, when the ticket takes up the slot (announce_held_wait_answer), so the wait stands until
    -- then, and so does its escalation, which the listener holds while the ticket is queued. Only the queued owner's
    -- notice is held: another reader (the Director who asked the owner) is told now. A blocked ticket has no wait to
    -- answer (apply_blockers clears it).
    held := ticket_board.ticket_serial_waiting(p_ticket)
        AND ticket_board.awaited_answer_recipient(t.state, t.assignee, p_role) IS NOT DISTINCT FROM t.assignee;
    IF ends_wait AND NOT held THEN
        UPDATE ticket_board.ticket_notification_state
        SET awaiting_role = '', awaiting_since_at = NULL, nudge_count = 0
        WHERE ticket_id = p_ticket;
    ELSE
        UPDATE ticket_board.ticket_notification_state SET awaiting_answered_at = answered WHERE ticket_id = p_ticket;
    END IF;
    DELETE FROM ticket_board.ticket_notification_queue q
     WHERE q.ticket_id = p_ticket AND q.kind = 'awaiting_role'
       AND (q.payload->>'awaiting_since_at')::timestamptz = ns.awaiting_since_at
       AND ((ends_wait AND NOT held) OR (q.payload->>'step')::integer < 4);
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
    -- SYRD-1309: told when the ticket takes up its slot, not now.
    IF held THEN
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

-- SYRD-568: assigned implementation queues
CREATE OR REPLACE FUNCTION ticket_board.settle_serial_focus(p_implementer text, p_notify boolean DEFAULT true,
                                                            p_moved text DEFAULT NULL)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
-- SYRD-568: record which ticket holds an implementer's slot, and hand it over
-- when that changes. Called after every change that can move the slot; the
-- slot itself is ticket_current_reserved_ticket's answer, so this records it
-- and never decides it. An activation is the row written here, once, in the
-- transaction that caused it: a listener restart, or this being called again,
-- finds the row and sends nothing more.
DECLARE
    v_implementer text := btrim(lower(coalesce(p_implementer, '')));
    v_held text;
    v_active text;
    v_ticket ticket_board.tickets%ROWTYPE;
    v_message text;
BEGIN
    IF ticket_board.declared_workflow() IS NULL OR v_implementer = ''
       OR NOT ticket_board.ticket_is_implementer_assignee(v_implementer) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock(ticket_board.implementer_assignment_lock_key(v_implementer));
    v_held := ticket_board.ticket_current_reserved_ticket(v_implementer);
    SELECT f.ticket_id INTO v_active FROM ticket_board.serial_focus f WHERE f.implementer = v_implementer FOR UPDATE;
    -- Nothing can hold the slot (the active ticket finished, or is blocked
    -- with nothing behind it): the record stays. A ticket blocked and then
    -- unblocked with nothing in between is the same work, so it has nothing
    -- new to be handed; its unblock notice says what changed.
    IF v_held IS NULL THEN
        RETURN NULL;
    END IF;
    IF v_active IS NOT DISTINCT FROM v_held THEN
        RETURN v_held;
    END IF;
    INSERT INTO ticket_board.serial_focus (implementer, ticket_id) VALUES (v_implementer, v_held)
    ON CONFLICT (implementer) DO UPDATE SET ticket_id = EXCLUDED.ticket_id, activated_at = clock_timestamp();
    SELECT * INTO v_ticket FROM ticket_board.tickets t WHERE t.id = v_held;
    -- Only a change of hands caused by something else is announced. The
    -- ticket whose own row moved (p_moved) is told by whatever moved it -- a
    -- route's transition notice, a reassignment's, an unblock's, a released
    -- blocker's -- and that runs after this trigger, so it cannot be seen
    -- here. The first record for an implementer (a board that predates the
    -- queue, or declared its workflow later) only writes down what already
    -- holds. Work in review needs no handoff to its author, and a handoff
    -- already queued for this stage is not repeated.
    IF p_notify AND v_active IS NOT NULL AND v_held IS DISTINCT FROM p_moved
       AND ticket_board.declared_stage_kind(v_ticket.state) = 'implementation'
       AND v_ticket.assignee = v_implementer
       AND NOT EXISTS (
           SELECT FROM ticket_board.ticket_notification_queue q
           WHERE q.ticket_id = v_held AND q.kind = 'transition' AND q.target_role = v_implementer
             AND coalesce(q.payload->>'new_state', q.payload->>'state') = v_ticket.state
             AND q.dead_lettered_at IS NULL) THEN
        v_message := ticket_board.transition_message(
            v_ticket.id, v_ticket.title, NULL, v_ticket.state,
            ticket_board.ticket_state_already_announced(v_ticket.id, v_implementer, v_ticket.state))
            || ': it was waiting in your queue and is now your active ticket';
        PERFORM ticket_board.enqueue_notification(
            v_ticket.id, 'transition', v_implementer, v_message,
            jsonb_build_object(
                'kind', 'transition', 'id', v_ticket.id, 'title', v_ticket.title,
                'old_state', v_ticket.state, 'new_state', v_ticket.state, 'assignee', v_ticket.assignee,
                'updated_at', v_ticket.updated_at, 'ticket_number', v_ticket.ticket_number,
                'target_role', v_implementer, 'message', v_message, 'serial_activation', true),
            'serial_activation:' || v_ticket.id || ':' || v_implementer || ':' || pg_current_xact_id()::text);
    END IF;
    -- SYRD-1309: an answer held while the ticket waited is told now, once, after the hand-over.
    PERFORM ticket_board.announce_held_wait_answer(v_held, v_implementer);
    RETURN v_held;
END;
$$;

-- SYRD-1309: what a ticket that waited in its implementer's queue owes its owner when it takes up the slot. An answer
-- that came while it waited (answer_awaiting_role held it), or one whose notice the listener dropped because the ticket
-- lost the slot before it was typed, is told once: told means typed (a send), never merely queued. The escalation of a
-- wait that still stands is re-armed here, 30 minutes from now, whether or not the answer was already told: the listener
-- dropped it if it fell due while the ticket waited. One already sent is not sent again.
CREATE OR REPLACE FUNCTION ticket_board.announce_held_wait_answer(p_ticket_id text, p_implementer text)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    t ticket_board.tickets%ROWTYPE;
    ns ticket_board.ticket_notification_state%ROWTYPE;
    wait_since timestamptz;
    ended jsonb;
    asker text;
    ends_wait boolean;
    comment_at text;
    message text;
BEGIN
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket_id;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    -- Read without a lock: waiting for this row from here deadlocked with a writer that holds it and then updates the
    -- ticket. An answer is ordered by the ticket's row instead: settle_serial_focus's record of the slot holds it FOR
    -- KEY SHARE by now, so a comment's UPDATE of the ticket is either committed and read here, or waits and then finds
    -- the ticket active.
    SELECT * INTO ns FROM ticket_board.ticket_notification_state WHERE ticket_id = p_ticket_id;
    IF NOT FOUND OR t.assignee IS DISTINCT FROM p_implementer
       OR ticket_board.declared_stage_kind(t.state) IS DISTINCT FROM 'implementation'
       OR ticket_board.wait_follows_approval(t) THEN
        RETURN;
    END IF;
    IF ns.awaiting_role = '' THEN
        -- A Librarian's answer ends its wait as its notice is queued. If that notice was dropped before it was typed,
        -- no wait is left to say so: it is found by what was queued for it in this visit to the stage.
        SELECT tr.detail->'payload' INTO ended
          FROM ticket_board.notification_trace tr
         WHERE tr.ticket_id = p_ticket_id AND tr.kind = 'ticket_update' AND tr.event = 'enqueue'
           AND tr.detail->'payload'->>'ends_wait' = 'true'
           AND tr.ts >= ns.entered_current_state_at
         ORDER BY tr.id DESC LIMIT 1;
        wait_since := (ended->>'awaiting_since_at')::timestamptz;
    ELSIF ns.awaiting_answered_at >= ns.awaiting_since_at THEN
        wait_since := ns.awaiting_since_at;
    END IF;
    IF wait_since IS NULL THEN
        RETURN;  -- nothing was answered
    END IF;
    IF ns.awaiting_role NOT IN ('', 'librarian') AND NOT EXISTS (
        SELECT FROM ticket_board.notification_trace queued
        JOIN ticket_board.notification_trace sent ON sent.notification_id = queued.notification_id
        WHERE queued.ticket_id = p_ticket_id AND queued.kind = 'awaiting_role' AND queued.event = 'enqueue'
          AND queued.detail->'payload'->>'step' = '4'
          AND (queued.detail->'payload'->>'awaiting_since_at')::timestamptz = wait_since
          AND sent.event IN ('send', 'send_unconfirmed')) THEN
        PERFORM ticket_board.enqueue_notification(
            t.id, 'awaiting_role', 'director',
            format('%s -- %s: %s is awaiting %s. Unresolved handoff escalated to director: %s has answered, and the wait still stands 30 minutes after the ticket was taken up. Read the ticket and act or explicitly clear/retarget the wait.',
                   t.id, t.title, t.assignee, ns.awaiting_role, ns.awaiting_role),
            jsonb_build_object('kind', 'awaiting_role', 'id', t.id, 'state', t.state,
                'assignee', t.assignee, 'awaiting_role', ns.awaiting_role,
                'awaiting_since_at', wait_since, 'step', 4,
                'expires_at', clock_timestamp() + interval '4 hours'),
            format('awaiting_role:%s:%s:%s', t.id, wait_since, 4),
            clock_timestamp() + interval '30 minutes');
    END IF;
    IF ns.awaiting_role = 'librarian' THEN
        -- A Librarian's answer ends its wait, as it does on an active ticket, now that the owner can act on it.
        UPDATE ticket_board.ticket_notification_state
        SET awaiting_role = '', awaiting_since_at = NULL, nudge_count = 0
        WHERE ticket_id = p_ticket_id;
        DELETE FROM ticket_board.ticket_notification_queue q
         WHERE q.ticket_id = p_ticket_id AND q.kind = 'awaiting_role'
           AND (q.payload->>'awaiting_since_at')::timestamptz = wait_since;
    END IF;
    IF EXISTS (
        SELECT FROM ticket_board.notification_trace queued
        JOIN ticket_board.notification_trace sent ON sent.notification_id = queued.notification_id
        WHERE queued.ticket_id = p_ticket_id AND queued.kind = 'ticket_update' AND queued.event = 'enqueue'
          AND queued.detail->'payload'->>'wait_answered' = 'true'
          AND (queued.detail->'payload'->>'awaiting_since_at')::timestamptz = wait_since
          AND sent.event IN ('send', 'send_unconfirmed')) THEN
        RETURN;
    END IF;
    IF ns.awaiting_role = '' THEN
        PERFORM ticket_board.enqueue_notification(
            t.id, 'ticket_update', ended->>'target_role', ended->>'message', ended,
            format('wait_answered:%s:%s:%s', t.id, ended->>'actor', wait_since));
        RETURN;
    END IF;
    asker := ticket_board.awaited_answer_recipient(t.state, t.assignee, ns.awaiting_role);
    IF asker IS NULL THEN
        RETURN;
    END IF;
    ends_wait := ns.awaiting_role = 'librarian';
    -- The first comment of the answer: from it on, the owner reads the awaited role's comments (SYRD-1290).
    SELECT c.ts_text INTO comment_at FROM ticket_board.ticket_comments c
     WHERE c.ticket_id = p_ticket_id AND c.who = ns.awaiting_role AND c.ts >= wait_since
     ORDER BY c.position LIMIT 1;
    message := format('%s: %s answered your wait: read its comments%s, then %s. -- %s', t.id, ns.awaiting_role,
                      coalesce(' from ' || comment_at || ' on', ''),
                      CASE WHEN ends_wait THEN 'act; the wait has ended' ELSE 'act or clear-awaiting-role' END, t.title);
    PERFORM ticket_board.enqueue_notification(
        t.id, 'ticket_update', asker, message,
        jsonb_build_object('kind', 'ticket_update', 'id', t.id, 'title', t.title, 'state', t.state,
            'assignee', t.assignee, 'updated_at', t.updated_at, 'ticket_number', t.ticket_number,
            'target_role', asker, 'message', message, 'actor', ns.awaiting_role, 'change_summary', 'answered your wait',
            'wait_answered', true, 'ends_wait', ends_wait, 'awaiting_since_at', wait_since,
            'comment_at', comment_at),
        format('wait_answered:%s:%s:%s', t.id, ns.awaiting_role, wait_since));
END;
$$;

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
    -- SYRD-1309: FOR UPDATE, which the UPDATE below takes anyway, before anything is written: behind a take-up of this
    -- ticket a comment then waits here holding nothing. Waiting at that UPDATE instead, it held the notification row,
    -- which ending a Librarian's answered wait writes, and the two deadlocked.
    PERFORM 1 FROM ticket_board.tickets t WHERE t.id = add_comment.id FOR UPDATE;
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

REVOKE ALL ON FUNCTION ticket_board.announce_held_wait_answer(text, text) FROM PUBLIC;

COMMIT;
