-- SYRD-1174: a ticket routed to an implementer while its active ticket was being closed was never handed over.
--
-- The notice of a move asks whether the ticket waits in its implementer's queue, and the move takes that implementer's
-- assignment lock only later, in settle_serial_focus. In between, a close in progress still showed the old ticket as
-- active: the new one looked queued, so nothing was sent. When the close landed the new ticket was given the slot, and
-- settle_serial_focus leaves a ticket whose own row moved to that notice.
--
-- The question is now asked with the lock held. slot_implementers names the implementers for both places.
-- schema.sql carries the same functions.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.slot_implementers(p_ticket_id text, p_old_assignee text, p_new_assignee text)
RETURNS SETOF text LANGUAGE sql STABLE SET search_path = ticket_board, pg_temp AS $$
-- SYRD-1174: every implementer whose slot a change of this ticket can move, in the order their assignment locks are
-- taken. All of them, and always in this order: two changes that each move two slots would otherwise deadlock.
    SELECT DISTINCT btrim(lower(r)) AS implementer
    FROM unnest(ARRAY[p_old_assignee, p_new_assignee,
        (SELECT ns.last_implementer_assignee FROM ticket_board.ticket_notification_state ns WHERE ns.ticket_id = p_ticket_id)]) r
    WHERE ticket_board.ticket_is_implementer_assignee(btrim(lower(r)))
    ORDER BY implementer;
$$;
REVOKE ALL ON FUNCTION ticket_board.slot_implementers(text, text, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.settle_serial_focus_for_ticket()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
-- SYRD-568: a ticket's stage, owner, manual control or parking moved, so the
-- slot of every implementer it can hold may have moved with it.
DECLARE v_role text;
BEGIN
    IF ticket_board.declared_workflow() IS NULL THEN RETURN NULL; END IF;
    IF TG_OP = 'UPDATE'
       AND OLD.state IS NOT DISTINCT FROM NEW.state AND OLD.assignee IS NOT DISTINCT FROM NEW.assignee
       AND OLD.manually_controlled IS NOT DISTINCT FROM NEW.manually_controlled
       AND OLD.parked IS NOT DISTINCT FROM NEW.parked THEN
        RETURN NULL;
    END IF;
    FOR v_role IN
        SELECT ticket_board.slot_implementers(NEW.id, CASE WHEN TG_OP = 'UPDATE' THEN OLD.assignee END, NEW.assignee)
    LOOP
        PERFORM ticket_board.settle_serial_focus(v_role, true, NEW.id);
    END LOOP;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.notify_ticket_state_transition()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    current_state text;
    current_assignee text;
    message text;
    recommendation text;
    note text;
BEGIN
    IF current_setting('ticket_board.suppress_create_notify', true) = 'on' THEN
        RETURN NULL;
    END IF;
    IF current_setting('ticket_board.suppress_transition_notify', true) = 'on' THEN
        RETURN NULL;
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF OLD.state IS NOT DISTINCT FROM NEW.state THEN
            RETURN NULL;
        END IF;
        -- Manual control is a deliberate silence: no nudges, no reminders, no
        -- announcement of every edit while the Director steers a ticket by
        -- hand. It was also silencing the one message that is not a reminder.
        -- An actionable transition that moves work to a DIFFERENT owner is a
        -- handoff, and the new owner is the one person who cannot be expected
        -- to find out any other way -- on the live case, Audit sat idle while
        -- the work waited for it, and a Director had to hand-deliver a comment
        -- (SYRD-107).
        --
        -- Narrow on purpose, and every clause is a case that must stay silent:
        -- a destination nobody owns or that notifies nobody has no target at
        -- all, and a move that keeps the same owner is not a handoff.
        IF coalesce(OLD.manually_controlled, false) OR coalesce(NEW.manually_controlled, false) THEN
            IF ticket_board.transition_target_role(NEW.state, NEW.assignee) IS NULL
               OR ticket_board.transition_target_role(NEW.state, NEW.assignee)
                  IS NOT DISTINCT FROM ticket_board.transition_target_role(OLD.state, OLD.assignee) THEN
                RETURN NULL;
            END IF;
        END IF;
        IF ticket_board.ticket_has_unresolved_blockers(NEW.id) THEN
            RETURN NULL;
        END IF;
        -- SYRD-568: a ticket waiting in its implementer's queue is handed over
        -- when it becomes that implementer's active ticket, by
        -- settle_serial_focus, and not before.
        --
        -- SYRD-1174: whether it waits is asked with the slot's lock held, as settle_serial_focus holds it a moment later.
        -- Asked before, a ticket routed while the active one was being closed still looked queued: nothing was sent, and
        -- then it was given the slot without a word. The same locks in the same order as there, so nothing new is waited for.
        IF ticket_board.declared_stage_kind(NEW.state) = 'implementation' THEN
            PERFORM pg_advisory_xact_lock(ticket_board.implementer_assignment_lock_key(r))
            FROM ticket_board.slot_implementers(NEW.id, OLD.assignee, NEW.assignee) r;
        END IF;
        IF ticket_board.ticket_serial_waiting(NEW.id) THEN
            RETURN NULL;
        END IF;
        -- SYRD-1038: while autonomous mode is on, Director transition notices for
        -- released tickets are folded into the single return summary notice.
        IF ticket_board.transition_target_role(NEW.state, NEW.assignee) = 'director'
           AND ticket_board.ticket_autonomous_mode_held(NEW.id) THEN
            UPDATE ticket_board.autonomous_mode_releases
               SET suppressed_notice_count = suppressed_notice_count + 1
             WHERE ticket_id = NEW.id AND left_stage_at IS NULL AND stage = NEW.state;
            RETURN NULL;
        END IF;
        message := ticket_board.transition_message(
            NEW.id,
            NEW.title,
            OLD.state,
            NEW.state,
            ticket_board.ticket_state_already_announced(
                NEW.id,
                ticket_board.transition_target_role(NEW.state, NEW.assignee),
                NEW.state
            )
        );
        IF OLD.state = 'inspection' AND NEW.state = 'in_progress' THEN
            SELECT c.text
            INTO recommendation
            FROM ticket_board.ticket_comments AS c
            WHERE c.ticket_id = NEW.id
              AND btrim(c.text) <> ''
              AND c.xmin = pg_current_xact_id()::xid
            ORDER BY c.position DESC
            LIMIT 1;
            IF recommendation IS NOT NULL THEN
                message := message || ': ' || recommendation;
            END IF;
        END IF;
        -- SYRD-838: a note the User typed with an acceptance is for the Director, who acts on it while closing
        -- the ticket, so it rides in the notice that hands the ticket over. It is the User's comment written by
        -- this same acceptance -- Accept carries it as the action's own text -- and only an approval out of the
        -- User's review counts, so a message sent back with the ticket, or a comment from before, is never one.
        -- A long note is cut in the notice; the comment keeps all of it.
        IF (ticket_board.declared_workflow() IS NULL AND OLD.state = 'user_review' AND NEW.user_signoff)
           OR EXISTS (
               SELECT FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') AS s,
                           jsonb_array_elements(ticket_board.declared_workflow()->'transitions') AS x
               WHERE s->>'name' = OLD.state AND s->>'kind' = 'review' AND s->'owners' ? 'user'
                 AND x->>'from' = OLD.state AND x->>'to' = NEW.state AND x->>'primitive' = 'approve'
                 AND x->>'action' = current_setting('ticket_board.workflow_action', true)) THEN
            SELECT btrim(c.text)
            INTO note
            FROM ticket_board.ticket_comments AS c
            WHERE c.ticket_id = NEW.id
              AND c.who = 'user'
              AND btrim(c.text) <> ''
              AND c.xmin = pg_current_xact_id()::xid
            ORDER BY c.position DESC
            LIMIT 1;
            IF note IS NOT NULL THEN
                message := message || ': the User accepted it, with a note: '
                    || CASE WHEN char_length(note) <= 4000 THEN note
                            ELSE left(note, 4000) || ' ... (the whole note is the User''s comment on the ticket)' END;
            END IF;
        -- SYRD-1023: a message the User sent to the Director from User Review (user_send_to_director into
        -- user_feedback, or user_reopen into analysis, on declared and legacy boards alike) rides in the
        -- transition notice handed to the Director's pane. Only the User's comment written in this same
        -- transaction counts, so an earlier comment or a Director-initiated move never re-sends old text.
        ELSIF (ticket_board.declared_workflow() IS NULL
               AND OLD.state = 'user_review' AND NOT NEW.user_signoff AND NEW.state = 'analysis')
           OR EXISTS (
               SELECT FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') AS s,
                           jsonb_array_elements(ticket_board.declared_workflow()->'stages') AS d,
                           jsonb_array_elements(ticket_board.declared_workflow()->'transitions') AS x
               WHERE s->>'name' = OLD.state AND s->>'kind' = 'review' AND s->'owners' ? 'user'
                 AND d->>'name' = NEW.state AND d->>'kind' <> 'review' AND d->'owners' = '["director"]'::jsonb
                 AND x->>'from' = OLD.state AND x->>'to' = NEW.state AND x->>'primitive' <> 'approve'
                 AND x->>'action' = current_setting('ticket_board.workflow_action', true)) THEN
            SELECT btrim(c.text)
            INTO note
            FROM ticket_board.ticket_comments AS c
            WHERE c.ticket_id = NEW.id
              AND c.who = 'user'
              AND btrim(c.text) <> ''
              AND c.xmin = pg_current_xact_id()::xid
            ORDER BY c.position DESC
            LIMIT 1;
            IF note IS NOT NULL THEN
                message := message || ': the User sent a message: '
                    || CASE WHEN char_length(note) <= 4000 THEN note
                            ELSE left(note, 4000) || ' ... (the whole message is the User''s comment on the ticket)' END;
            END IF;
        END IF;

        PERFORM ticket_board.enqueue_transition_notification(
            NEW.id,
            NEW.title,
            OLD.state,
            NEW.state,
            NEW.assignee,
            NEW.updated_at,
            NEW.ticket_number,
            message
        );
        RETURN NULL;
    END IF;

    IF TG_OP = 'INSERT' THEN
        IF coalesce(NEW.manually_controlled, false) THEN
            RETURN NULL;
        END IF;

        SELECT state, assignee
        INTO current_state, current_assignee
        FROM ticket_board.tickets
        WHERE id = NEW.id;
        IF current_state IS DISTINCT FROM NEW.state OR current_assignee IS DISTINCT FROM NEW.assignee THEN
            RETURN NULL;
        END IF;
        IF ticket_board.ticket_has_unresolved_blockers(NEW.id) THEN
            RETURN NULL;
        END IF;
        IF ticket_board.ticket_serial_waiting(NEW.id) THEN  -- SYRD-568, as above
            RETURN NULL;
        END IF;
        -- SYRD-1038: fold Director transition notices for tickets released under autonomous mode.
        IF ticket_board.transition_target_role(NEW.state, NEW.assignee) = 'director'
           AND ticket_board.ticket_autonomous_mode_held(NEW.id) THEN
            UPDATE ticket_board.autonomous_mode_releases
               SET suppressed_notice_count = suppressed_notice_count + 1
             WHERE ticket_id = NEW.id AND left_stage_at IS NULL AND stage = NEW.state;
            RETURN NULL;
        END IF;

        IF ticket_board.transition_target_role(NEW.state, NEW.assignee) IS NOT NULL THEN
            PERFORM ticket_board.enqueue_transition_notification(
                NEW.id,
                NEW.title,
                NULL,
                NEW.state,
                NEW.assignee,
                NEW.updated_at,
                NEW.ticket_number,
                ticket_board.transition_message(NEW.id, NEW.title, NULL, NEW.state, false)
            );
        END IF;
        RETURN NULL;
    END IF;

    RAISE EXCEPTION 'unsupported trigger operation for notify_ticket_state_transition: %', TG_OP;
END;
$$;

COMMIT;
