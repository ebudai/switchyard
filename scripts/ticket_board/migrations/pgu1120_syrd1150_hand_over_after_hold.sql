-- SYRD-1150: a ticket held before its hand-off went out was never handed over when the hold ended.
--
-- The listener drops a queued hand-off once its ticket is held. The end of the hold then told the owner of a change, in
-- whatever conversation it had, possibly in the middle of another review, and an ephemeral role started the ticket there
-- instead of in a fresh one. Now the owner is handed the ticket, once, with what ended the hold; an owner that has it
-- already is told of the change, as before. schema.sql carries the same functions and triggers.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.notify_ticket_owner_in_place_change(
    p_ticket_id text,
    p_change_summary text DEFAULT NULL
)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    ticket_row ticket_board.tickets%ROWTYPE;
    actor text;
    target_role text;
    change_summary text := nullif(btrim(coalesce(p_change_summary, '')), '');
    message text;
    v_owner text;
BEGIN
    actor := ticket_board.current_app_actor();
    -- SYRD-598: the User decided; the board UI lent the control role's operation permission.
    IF EXISTS (SELECT FROM ticket_board.ui_delegations g WHERE g.consumed_txid = txid_current()
               AND g.decided_by = actor) THEN
        actor := actor || ' (through the board UI, using the control role''s operation permission)';
    END IF;
    SELECT *
    INTO ticket_row
    FROM ticket_board.tickets
    WHERE id = p_ticket_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'ticket not found: %', p_ticket_id;
    END IF;

    target_role := ticket_board.transition_target_role(ticket_row.state, ticket_row.assignee);
    IF target_role IS NULL OR actor IS NULL OR actor = target_role THEN
        RETURN;
    END IF;
    -- SYRD-582: a ticket queued behind its implementer's active work is not
    -- their work yet. A comment, edit or reassignment on it woke them with it
    -- anyway (Otto's OTTO-134: the Director's routing comment arrived as work
    -- the board then refused to accept). It is handed over once, when it
    -- becomes active, and the ticket it hands over carries every change. A
    -- ticket held back by its own blocker still tells its owner what changed,
    -- as before: it cannot be submitted, and the change may be what frees it.
    IF ticket_board.ticket_serial_waiting(p_ticket_id)
       AND NOT ticket_board.ticket_has_unresolved_blockers(p_ticket_id) THEN
        RETURN;
    END IF;

    v_owner := target_role;
    -- SYRD-1150: a hand-off that waits a moment after a cleared wait takes the change with it, and goes at once. Told on
    -- its own, the owner would start on the ticket now, and be cleared for its hand-off seconds later. Not a new hold, which
    -- drops that hand-off, nor the wait cleared once more, which waits its own moment.
    UPDATE ticket_board.ticket_notification_queue q
       SET message = q.message || said.words,
           payload = (q.payload - 'moment') || jsonb_build_object('message', q.message || said.words),
           revision = q.revision + 1,
           next_attempt_at = clock_timestamp(),
           updated_at = clock_timestamp()
      FROM (SELECT coalesce('; ' || change_summary, '') || ' by ' || actor AS words) said
     WHERE q.ticket_id = p_ticket_id AND q.target_role = v_owner
       AND q.kind = 'transition' AND q.payload ? 'moment'
       AND q.claimed_at IS NULL AND q.dead_lettered_at IS NULL
       AND NOT ticket_board.ticket_is_held(p_ticket_id)
       AND coalesce(change_summary, '') NOT LIKE 'the wait on % was cleared';
    IF FOUND THEN
        PERFORM pg_notify('ticket_board_state_transition', jsonb_build_object('kind', 'wake', 'id', p_ticket_id)::text);
        RETURN;
    END IF;

    message := ticket_board.ticket_update_message(
        p_ticket_id,
        ticket_row.title,
        ticket_row.state,
        actor,
        change_summary
    );

    PERFORM ticket_board.enqueue_notification(
        p_ticket_id,
        'ticket_update',
        target_role,
        message,
        jsonb_build_object(
            'kind', 'ticket_update',
            'id', p_ticket_id,
            'title', ticket_row.title,
            'state', ticket_row.state,
            'assignee', ticket_row.assignee,
            'updated_at', ticket_row.updated_at,
            'ticket_number', ticket_row.ticket_number,
            'target_role', target_role,
            'message', message,
            'actor', actor,
            'change_summary', change_summary
        ),
        -- SYRD-159: the wake is identified by what it is about -- this ticket,
        -- this role -- not by the transaction that happened to raise it. Keyed
        -- on pg_current_xact_id(), one user-visible change delivered as two
        -- writes (set the blockers, then say why) minted two rows with two keys
        -- and woke the assignee twice for one thing to read. The queue already
        -- knows how to collapse: ON CONFLICT refreshes the pending row's message
        -- and re-arms it, and a delivered row is deleted by ack_notification, so
        -- a stable key means "at most one unread wake per ticket per role" and
        -- the next change after delivery still mints its own.
        --
        -- The role belongs in the key for a second reason: without it, two
        -- notifications raised in one transaction for two different roles
        -- collide, and ON CONFLICT ... SET target_role = EXCLUDED.target_role
        -- would silently retarget the first role's wake to the second.
        'ticket_update:' || p_ticket_id || ':' || target_role
    );
END;
$$;

-- See SYRD-1167 (pgu1115).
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
                  AND q.kind = 'transition' AND q.dead_lettered_at IS NULL)
               -- SYRD-1150: nor one that was only news when it was sent, though its hand-off was dropped since.
               AND NOT EXISTS (
                   SELECT FROM ticket_board.notification_trace n
                    WHERE n.notification_id = nt.notification_id
                      AND coalesce((n.detail->>'only_news')::boolean, false))));
$$;

-- Whether something keeps the ticket from being worked now: a blocker, a recorded wait on somebody else, manual control.
CREATE OR REPLACE FUNCTION ticket_board.ticket_is_held(p_ticket text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce((
        SELECT t.manually_controlled OR t.parked OR ticket_board.ticket_has_unresolved_blockers(t.id)
               OR coalesce(btrim(ns.awaiting_role), '')
                  NOT IN ('', coalesce(ticket_board.transition_target_role(t.state, t.assignee), t.assignee))
          FROM ticket_board.tickets t
          LEFT JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
         WHERE t.id = p_ticket), false);
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_is_held(text) FROM PUBLIC;

-- Whether a notice that is no hand-off only brings p_role news of the ticket: it is held, or its hand-off is still to
-- come. The listener records the answer with each send, because neither can be read afterwards.
CREATE OR REPLACE FUNCTION ticket_board.ticket_notice_is_news(p_ticket text, p_role text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.ticket_is_held(p_ticket)
        OR EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                    WHERE q.ticket_id = p_ticket AND q.target_role = p_role AND q.kind = 'transition'
                      AND q.dead_lettered_at IS NULL);
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_notice_is_news(text, text) FROM PUBLIC;

-- Hand the ticket to its owner, now that a hold on it ended (p_ended says how), if the owner was never handed it in this
-- assignment and nothing else holds it. The hand-off says what ended the hold, with the reason a release recorded, and
-- takes the place of the owner's change notice. One hand-off: one still queued from before the hold is kept, and says so
-- too. An owner that has the ticket already gets its change notice as before.
--
-- Not for the Director, who has one conversation and is told of changes, nor for an owner that ended the hold itself.
-- p_moment is how long it waits for the comment that usually follows (SYRD-797).
CREATE OR REPLACE FUNCTION ticket_board.hand_over_after_hold(p_ticket text, p_ended text, p_moment interval)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    t ticket_board.tickets%ROWTYPE;
    v_role text;
    v_actor text := coalesce(nullif(current_setting('ticket_board.caller_role', true), ''), 'the board');
    v_ended text := p_ended;
    v_said text := '';
    v_message text;
    v_told ticket_board.ticket_notification_queue%ROWTYPE;
    v_queued ticket_board.ticket_notification_queue%ROWTYPE;
    v_again integer;
BEGIN
    IF current_setting('ticket_board.suppress_transition_notify', true) = 'on' THEN
        RETURN false;
    END IF;
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket;
    v_role := ticket_board.transition_target_role(t.state, t.assignee);
    IF v_role IS NULL OR v_role IN ('director', v_actor) OR coalesce(t.queued_for_assignee, '') <> ''
       OR EXISTS (SELECT FROM ticket_board.workflow_stages s WHERE s.name = t.state AND s.is_terminal)
       OR ticket_board.ticket_is_held(t.id) OR ticket_board.ticket_serial_waiting(t.id)
       OR ticket_board.ticket_was_handed_over(t.id, v_role) THEN
        RETURN false;
    END IF;

    SELECT q.* INTO v_queued FROM ticket_board.ticket_notification_queue q
     WHERE q.ticket_id = t.id AND q.target_role = v_role AND q.kind = 'transition' AND q.dead_lettered_at IS NULL
       AND q.payload->>'new_state' = t.state
     ORDER BY q.id LIMIT 1;
    IF v_queued.id IS NOT NULL THEN
        -- Typed into the pane already, its proof still open (SYRD-565): it is handed over.
        IF EXISTS (SELECT FROM ticket_board.notification_proofs p
                    WHERE p.notification_id = v_queued.id AND p.state IN ('unsubmitted', 'receipt_pending')) THEN
            RETURN false;
        END IF;
        -- The listener is writing this very row, and may next wait for the ticket this transaction holds. It goes out as
        -- it is, and the owner is told of the change on its own.
        SELECT q.* INTO v_queued FROM ticket_board.ticket_notification_queue q WHERE q.id = v_queued.id FOR UPDATE SKIP LOCKED;
        IF NOT FOUND THEN
            RETURN false;
        END IF;
        -- A blocking ticket that was done sent a second one.
        WITH again AS (
            DELETE FROM ticket_board.ticket_notification_queue d WHERE d.id IN (
                SELECT q.id FROM ticket_board.ticket_notification_queue q
                 WHERE q.ticket_id = t.id AND q.target_role = v_role AND q.kind = 'transition' AND q.dead_lettered_at IS NULL
                   AND q.payload->>'new_state' = t.state AND q.id > v_queued.id AND q.claimed_at IS NULL
                   FOR UPDATE SKIP LOCKED)
            RETURNING d.id, d.payload)
        SELECT count(*) INTO v_again FROM again a, LATERAL (
            SELECT ticket_board.record_notification_trace(t.id, a.id, v_role, 'transition', 'drop', NULL,
                'one_hand_off', NULL, jsonb_build_object('payload', a.payload, 'kept', v_queued.id))) traced;
    END IF;

    SELECT q.* INTO v_told FROM ticket_board.ticket_notification_queue q
     WHERE q.dedupe_key = 'ticket_update:' || t.id || ':' || v_role AND q.dead_lettered_at IS NULL
       AND NOT EXISTS (SELECT FROM ticket_board.notification_proofs p
                        WHERE p.notification_id = q.id AND p.state IN ('unsubmitted', 'receipt_pending'))
       FOR UPDATE SKIP LOCKED;
    IF v_told.payload->>'change_summary' LIKE 'external blocker released (%' THEN
        -- What the release said, and by whom. Another way out than a blocker's is said after it.
        v_actor := coalesce(v_told.payload->>'actor', v_actor);
        v_ended := (v_told.payload->>'change_summary')
                   || CASE WHEN p_ended IS NULL OR p_ended = 'its blockers were cleared' THEN '' ELSE '; ' || p_ended END;
    END IF;
    IF v_ended IS NOT NULL THEN
        v_said := ', released by ' || v_actor || ': ' || v_ended;
    END IF;

    IF p_moment > interval '0' AND v_queued.payload ? 'moment' THEN  -- cleared once more: a comment may follow this one
        UPDATE ticket_board.ticket_notification_queue q SET next_attempt_at = clock_timestamp() + p_moment
         WHERE q.id = v_queued.id AND q.claimed_at IS NULL;
    END IF;
    IF v_queued.id IS NOT NULL AND v_said <> '' AND position(v_said IN v_queued.message) = 0 THEN
        IF v_queued.claimed_at IS NULL THEN
            UPDATE ticket_board.ticket_notification_queue q
               SET message = q.message || v_said,
                   payload = q.payload || jsonb_build_object('message', q.message || v_said, 'actor', v_actor),
                   revision = q.revision + 1, updated_at = clock_timestamp()
             WHERE q.id = v_queued.id;
        ELSE
            -- Claimed, and not typed yet: the listener asks for the row before it types (SYRD-883), so the one it took is
            -- never sent, and this one is.
            PERFORM ticket_board.record_notification_trace(t.id, v_queued.id, v_role, 'transition', 'drop', NULL,
                'released_after_claim', NULL, jsonb_build_object('payload', v_queued.payload));
            DELETE FROM ticket_board.ticket_notification_queue q WHERE q.id = v_queued.id;
            v_message := v_queued.message || v_said;
        END IF;
    ELSIF v_queued.id IS NULL THEN
        v_message := ticket_board.transition_message(t.id, t.title, NULL, t.state,
                                                     ticket_board.ticket_state_already_announced(t.id, v_role, t.state)) || v_said;
    END IF;
    IF v_message IS NOT NULL THEN
        PERFORM ticket_board.enqueue_notification(
            t.id, 'transition', v_role, v_message,
            coalesce(v_queued.payload, '{}'::jsonb) || jsonb_build_object(
                'kind', 'transition', 'id', t.id, 'title', t.title, 'new_state', t.state, 'assignee', t.assignee,
                'updated_at', t.updated_at, 'ticket_number', t.ticket_number, 'target_role', v_role,
                'message', v_message, 'actor', v_actor)
                || CASE WHEN v_queued.id IS NULL AND p_moment > interval '0' THEN '{"moment": true}'::jsonb ELSE '{}'::jsonb END,
            'transition:hold_ended:' || t.id || ':' || v_role || ':' || pg_current_xact_id()::text,
            clock_timestamp() + CASE WHEN v_queued.id IS NULL THEN p_moment ELSE interval '0' END);
    END IF;

    IF v_told.id IS NOT NULL THEN
        PERFORM ticket_board.record_notification_trace(t.id, v_told.id, v_role, v_told.kind, 'drop', NULL,
            'handed_over_instead', NULL, jsonb_build_object('payload', v_told.payload));
        DELETE FROM ticket_board.ticket_notification_queue q WHERE q.id = v_told.id;
    END IF;
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.hand_over_after_hold(text, text, interval) FROM PUBLIC;

-- Every way a hold can end, seen where it is recorded, so no operation has to say so. At the end of the transaction:
-- replacing the blockers deletes them all first, a release tells the owner why only after it deleted the blocker, and a
-- released approval moves the ticket on.
CREATE OR REPLACE FUNCTION ticket_board.note_hold_ended()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    IF TG_TABLE_NAME = 'ticket_blockers' THEN
        -- A blocking ticket that is done sends its own hand-off (notify_unblocked_dependents), which says so.
        PERFORM ticket_board.hand_over_after_hold(OLD.ticket_id,
            CASE WHEN TG_OP = 'DELETE' THEN 'its blockers were cleared' END, interval '0');
    ELSIF TG_TABLE_NAME = 'tickets' THEN
        IF EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = NEW.id AND t.state = NEW.state) THEN
            PERFORM ticket_board.hand_over_after_hold(NEW.id, 'manual control ended', interval '0');
        END IF;
    ELSIF EXISTS (SELECT FROM ticket_board.ticket_notification_state ns
                   WHERE ns.ticket_id = NEW.ticket_id AND ns.current_assignment_at = NEW.current_assignment_at) THEN
        -- Not a wait that ended because the ticket moved: the move tells of itself.
        PERFORM ticket_board.hand_over_after_hold(NEW.ticket_id, format('the wait on %s was cleared', OLD.awaiting_role),
                                                  interval '30 seconds');
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_hold_ended() FROM PUBLIC;

DROP TRIGGER IF EXISTS ticket_blockers_hold_ended ON ticket_board.ticket_blockers;
CREATE CONSTRAINT TRIGGER ticket_blockers_hold_ended AFTER DELETE ON ticket_board.ticket_blockers
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NOT OLD.resolved)
    EXECUTE FUNCTION ticket_board.note_hold_ended();
DROP TRIGGER IF EXISTS ticket_blockers_hold_resolved ON ticket_board.ticket_blockers;
CREATE CONSTRAINT TRIGGER ticket_blockers_hold_resolved AFTER UPDATE ON ticket_board.ticket_blockers
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.resolved AND NOT OLD.resolved)
    EXECUTE FUNCTION ticket_board.note_hold_ended();
DROP TRIGGER IF EXISTS tickets_hold_ended ON ticket_board.tickets;
CREATE CONSTRAINT TRIGGER tickets_hold_ended AFTER UPDATE ON ticket_board.tickets
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (OLD.manually_controlled AND NOT NEW.manually_controlled)
    EXECUTE FUNCTION ticket_board.note_hold_ended();
DROP TRIGGER IF EXISTS ticket_notification_state_hold_ended ON ticket_board.ticket_notification_state;
CREATE CONSTRAINT TRIGGER ticket_notification_state_hold_ended AFTER UPDATE ON ticket_board.ticket_notification_state
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (OLD.awaiting_role <> '' AND NEW.awaiting_role = '')
    EXECUTE FUNCTION ticket_board.note_hold_ended();

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.ticket_notice_is_news(text, text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
