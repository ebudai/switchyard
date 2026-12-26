-- SYRD-1176: set_blockers on an existing ticket did not wait for a local blocker that was being closed at the same
-- moment. The blocker was then recorded as unresolved although its ticket was done or cancelled, and nothing resolved
-- it later.
--
-- set_blockers now takes the ticket row (FOR UPDATE), every local blocker it names or already waits on (FOR SHARE),
-- the ticket's implementer assignment locks and the ticket each slot would pass to (FOR KEY SHARE) together or not at
-- all (lock_tickets_for_set_blockers). When any of them is held by another writer, it releases everything and waits for that one with nothing held, then tries again.
-- The upgrade resolves any local blocker already left unresolved on a done or cancelled ticket and notifies its owner.
-- schema.sql carries the same functions.
BEGIN;

-- SYRD-1176: everything set_blockers must hold before it reads or writes blockers, taken together or not at all: the
-- ticket itself (FOR UPDATE), every local blocker it names or already waits on (FOR SHARE), its implementer
-- assignment locks, and the ticket each of those slots passes to if this one gives it up (FOR KEY SHARE, as its
-- hand-over notice locks it). Taking the ticket first and then waiting for a blocker or an implementer lock would
-- deadlock with a close, which updates waiting tickets and settles the implementer's slot; so would taking the slot
-- and then waiting for the next ticket, when that one is being closed; taking two blockers in sequence would deadlock
-- when one waits on the other. FOR SHARE on each local blocker waits for a close in progress and holds a
-- close that starts next until set_blockers commits, without blocking a listener's delivery hold (FOR SHARE).
CREATE OR REPLACE FUNCTION ticket_board.lock_tickets_for_set_blockers(p_ticket_id text, p_blocker_ids text[])
RETURNS void
LANGUAGE plpgsql
VOLATILE
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    v_named text[] := ARRAY(
        SELECT DISTINCT ticket_board.normalize_blocker_ref(raw_id)
        FROM unnest(coalesce(p_blocker_ids, ARRAY[]::text[])) AS raw_id
        WHERE raw_id IS NOT NULL
          AND btrim(raw_id) <> ''
          AND NOT ticket_board.is_external_blocker(ticket_board.normalize_blocker_ref(raw_id))
          AND ticket_board.normalize_blocker_ref(raw_id) <> p_ticket_id
        ORDER BY 1
    );
    v_blockers text[];
    v_assignee text;
    v_role text;
    v_wait_id text;
    v_wait_update boolean;
    v_wait_assignment bigint;
BEGIN
    LOOP
        v_wait_id := p_ticket_id;
        v_wait_update := true;
        v_wait_assignment := NULL;
        BEGIN
            SELECT t.assignee
            INTO v_assignee
            FROM ticket_board.tickets t
            WHERE t.id = p_ticket_id
            FOR UPDATE NOWAIT;

            SELECT ARRAY(
                SELECT DISTINCT ref
                FROM (
                    SELECT unnest(v_named) AS ref
                    UNION
                    SELECT b.blocker_ticket_id AS ref
                    FROM ticket_board.ticket_blockers b
                    WHERE b.ticket_id = p_ticket_id
                      AND NOT b.resolved
                      AND NOT ticket_board.is_external_blocker(b.blocker_ticket_id)
                      AND b.blocker_ticket_id <> p_ticket_id
                ) refs
                ORDER BY 1
            ) INTO v_blockers;

            v_wait_update := false;
            FOREACH v_wait_id IN ARRAY v_blockers LOOP
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR SHARE NOWAIT;
            END LOOP;

            IF v_assignee IS NOT NULL AND ticket_board.declared_workflow() IS NOT NULL THEN
                FOR v_role IN
                    SELECT ticket_board.slot_implementers(p_ticket_id, v_assignee, v_assignee)
                LOOP
                    v_wait_assignment := ticket_board.implementer_assignment_lock_key(v_role);
                    IF NOT pg_try_advisory_xact_lock(v_wait_assignment) THEN
                        RAISE lock_not_available;
                    END IF;
                    v_wait_assignment := NULL;
                    v_wait_id := ticket_board.ticket_current_reserved_ticket(v_role, p_ticket_id);
                    PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR KEY SHARE NOWAIT;
                END LOOP;
            END IF;
            RETURN;
        EXCEPTION WHEN lock_not_available THEN  -- releases every lock taken in this attempt
            NULL;
        END;

        BEGIN
            IF v_wait_assignment IS NOT NULL THEN
                PERFORM pg_advisory_xact_lock(v_wait_assignment);
            ELSIF v_wait_update THEN
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR UPDATE;
            ELSE
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR SHARE;
            END IF;
            RAISE EXCEPTION USING ERRCODE = 'SY176', MESSAGE = 'free again';
        EXCEPTION WHEN SQLSTATE 'SY176' THEN  -- it is free: let go of it, and try for all of them
            NULL;
        END;
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.lock_tickets_for_set_blockers(text, text[]) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.set_blockers(
    id text,
    ids text[],
    reason text
)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    actor text;
    current_blockers text[];
    current_reason text;
    next_blockers text[];
    next_reason text := coalesce(reason, '');
BEGIN
    PERFORM ticket_board.enter_ui_delegation('set_blockers', set_blockers.id, format('ticket %s', set_blockers.id));  -- SYRD-598
    actor := ticket_board.require_actor(ARRAY['director'], 'set_blockers');
    PERFORM ticket_board.leave_ui_delegation();
    PERFORM ticket_board.lock_tickets_for_set_blockers(set_blockers.id, ids);
    SELECT tickets.blocked_reason
    INTO current_reason
    FROM ticket_board.tickets
    WHERE tickets.id = set_blockers.id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ticket not found: %', id;
    END IF;

    SELECT COALESCE(array_agg(blocker_ticket_id ORDER BY position), ARRAY[]::text[])
    INTO current_blockers
    FROM ticket_board.ticket_blockers
    WHERE ticket_id = set_blockers.id;

    SELECT COALESCE(array_agg(blocker_id ORDER BY first_ord), ARRAY[]::text[])
    INTO next_blockers
    FROM (
        SELECT ticket_board.normalize_blocker_ref(raw_id) AS blocker_id, min(ord) AS first_ord
        FROM unnest(coalesce(ids, ARRAY[]::text[])) WITH ORDINALITY AS input(raw_id, ord)
        GROUP BY ticket_board.normalize_blocker_ref(raw_id)
    ) AS normalized;

    PERFORM ticket_board.apply_blockers(id, ids, reason);
    PERFORM ticket_board.touch_ticket(id);
    IF current_blockers IS DISTINCT FROM next_blockers OR coalesce(current_reason, '') IS DISTINCT FROM next_reason THEN
        PERFORM ticket_board.notify_ticket_owner_in_place_change(id, 'blockers');
    END IF;
END;
$$;

-- SYRD-1176: resolve any local blocker already left unresolved on a done or cancelled ticket of this board, and tell
-- each dependent ticket's owner as a normal close would. External and operator: blockers are never touched.
DO $$
DECLARE
    v_dependent record;
    v_resolved_tickets text[];
BEGIN
    WITH resolved_rows AS (
        UPDATE ticket_board.ticket_blockers b
           SET resolved = true
          FROM ticket_board.tickets blocker
         WHERE blocker.id = b.blocker_ticket_id
           AND NOT b.resolved
           AND NOT ticket_board.is_external_blocker(b.blocker_ticket_id)
           AND blocker.state IN ('done', 'cancelled')
        RETURNING b.ticket_id
    )
    SELECT coalesce(array_agg(DISTINCT ticket_id), ARRAY[]::text[])
    INTO v_resolved_tickets
    FROM resolved_rows;

    FOR v_dependent IN
        SELECT t.id, t.title, t.state, t.assignee, t.updated_at, t.ticket_number, t.manually_controlled
        FROM ticket_board.tickets t
        WHERE t.id = ANY(v_resolved_tickets)
        ORDER BY t.ticket_number
    LOOP
        -- As file_report/pgu1023 do: a non-role workflow_actor for the source_json refresh alone.
        PERFORM set_config('ticket_board.workflow_actor', 'migration:pgu1126', true);
        PERFORM ticket_board.refresh_ticket_source_json(v_dependent.id);
        PERFORM set_config('ticket_board.workflow_actor', '', true);
        IF NOT v_dependent.manually_controlled
           AND NOT ticket_board.ticket_has_unresolved_blockers(v_dependent.id)
           AND ticket_board.unblock_transition_target_role(v_dependent.state, v_dependent.assignee) IS NOT NULL
           AND NOT ticket_board.ticket_serial_waiting(v_dependent.id)
           AND NOT EXISTS (
               SELECT FROM ticket_board.ticket_notification_queue q
               WHERE q.ticket_id = v_dependent.id
                 AND q.kind = 'transition'
                 AND q.payload ? 'serial_activation'
                 AND q.xmin = pg_current_xact_id()::xid) THEN
            PERFORM ticket_board.enqueue_unblock_notification(
                v_dependent.id,
                v_dependent.title,
                NULL,
                v_dependent.state,
                v_dependent.assignee,
                v_dependent.updated_at,
                v_dependent.ticket_number,
                ticket_board.unblock_transition_message(
                    v_dependent.id,
                    v_dependent.title,
                    v_dependent.state,
                    ticket_board.ticket_state_already_announced(
                        v_dependent.id,
                        ticket_board.unblock_transition_target_role(v_dependent.state, v_dependent.assignee),
                        v_dependent.state
                    )
                )
            );
        END IF;
    END LOOP;
END;
$$;

COMMIT;
