-- SYRD-1175: the listener's claim of a notice can deadlock with a write to a ticket.
--
-- Every ticket write locks the ticket's row in tickets first (FOR UPDATE or FOR NO KEY UPDATE) and then touches
-- ticket_notification_queue (enqueue, dedupe refresh, or stale-notice removal). claim_notification took the reverse
-- order: it locked a queue row FOR UPDATE SKIP LOCKED, updated it, and then called record_notification_trace, whose
-- INSERT into notification_trace took FOR KEY SHARE on tickets(id) via the foreign key. The same reversed order also
-- existed in notification_delivery_superseded (called by ack_notification and discard_notification),
-- dead_letter_notification, and dismiss_notification_by_key.
--
-- Lock the ticket row FOR KEY SHARE first and the queue row FOR UPDATE second. In claim_notification both use
-- SKIP LOCKED, so a ticket currently locked FOR UPDATE by a writer is skipped immediately without waiting or locking
-- its queue row, and is claimed on the next pass if the write did not retire it. FOR KEY SHARE is the exact lock the
-- notification_trace foreign key takes: it conflicts with FOR UPDATE ticket writes, never blocks on FOR NO KEY UPDATE
-- (so SYRD-631's hold_for_delivery still sees an in-flight bare UPDATE), and remains compatible with hold_for_delivery
-- (FOR SHARE, SYRD-631) and next_ticket_id (SHARE ROW EXCLUSIVE, SYRD-1149).
-- schema.sql carries the same functions.

CREATE OR REPLACE FUNCTION ticket_board.claim_notification(
    p_now timestamptz DEFAULT clock_timestamp(),
    p_claim_timeout interval DEFAULT interval '2 minutes'
)
RETURNS TABLE(notification_id bigint, ticket_id text, target_role text, message text, payload jsonb, attempts integer)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('claim_notification');
    RETURN QUERY
    WITH candidate AS (
        SELECT q.id
        FROM ticket_board.tickets t
        JOIN ticket_board.ticket_notification_queue q ON q.ticket_id = t.id
        WHERE q.next_attempt_at <= p_now
          AND (q.claimed_at IS NULL OR q.claimed_at <= p_now - p_claim_timeout)
          AND q.dead_lettered_at IS NULL
          -- SYRD-1109: a delivery pass looks once at a notice it holds for a busy pane. That hold comes due again within
          -- seconds, so a pass over many of them could find the first due before it reached the last, and never end. The
          -- listener says when its pass began; a caller that does not is left nothing out.
          AND NOT coalesce(q.last_error = 'pane busy'
                           AND q.updated_at >= nullif(current_setting('ticket_board.delivery_pass_began', true), '')::timestamptz,
                           false)
        -- SYRD-1109: among what is due, the User's decisions go first: a ticket leaving User Review (accepted or sent
        -- back), a question asked there, and the User's own comment or edit. A lease or hold alert queued before them
        -- would otherwise take the pane first and keep it busy.
        ORDER BY (coalesce(q.payload ->> 'kind' = 'uat_question', false)
                  OR coalesce(q.payload ->> 'old_state' = 'user_review', false)
                  OR coalesce(split_part(q.payload ->> 'actor', ' ', 1) = 'user', false)) DESC,
                 q.next_attempt_at, q.id
        LIMIT 1
        -- SYRD-1175: lock tickets before ticket_notification_queue, matching every ticket write, and skip any row
        -- whose ticket or queue entry is already locked so a writer is never deadlocked by the listener.
        FOR KEY SHARE OF t SKIP LOCKED
        FOR UPDATE OF q SKIP LOCKED
    ),
    claimed AS (
        UPDATE ticket_board.ticket_notification_queue q
        SET claimed_at = p_now,
            -- What this delivery is of. Set in the same statement that takes
            -- the claim, so nothing can slip between choosing the row and
            -- recording which version of it left (SYRD-159).
            claimed_revision = q.revision,
            attempts = q.attempts + 1,
            updated_at = p_now
        FROM candidate
        WHERE q.id = candidate.id
        RETURNING q.id, q.ticket_id, q.target_role, q.message, q.payload, q.attempts
    ),
    traced AS (
        SELECT ticket_board.record_notification_trace(
            claimed.ticket_id,
            claimed.id,
            claimed.target_role,
            claimed.payload ->> 'kind',
            'claim',
            NULL,
            NULL,
            NULL,
            jsonb_build_object('attempts', claimed.attempts, 'payload', claimed.payload)
        )
        FROM claimed
    )
    SELECT claimed.id, claimed.ticket_id, claimed.target_role, claimed.message, claimed.payload, claimed.attempts
    FROM claimed, traced;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.notification_delivery_superseded(
    p_notification_id bigint,
    p_event text
)
RETURNS boolean
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    current_revision bigint;
    delivered_revision bigint;
BEGIN
    SELECT q.revision, q.claimed_revision INTO current_revision, delivered_revision
    FROM ticket_board.tickets t
    JOIN ticket_board.ticket_notification_queue q ON q.ticket_id = t.id
    WHERE q.id = p_notification_id
    FOR KEY SHARE OF t
    FOR UPDATE OF q;
    IF NOT FOUND THEN
        RETURN true;
    END IF;
    IF delivered_revision IS NULL OR delivered_revision = current_revision THEN
        RETURN false;
    END IF;
    PERFORM ticket_board.record_notification_trace(
        q.ticket_id, q.id, q.target_role, q.kind, p_event,
        NULL, NULL, NULL,
        jsonb_build_object('attempts', q.attempts, 'payload', q.payload,
                           'delivered_revision', delivered_revision,
                           'current_revision', current_revision)
    )
    FROM ticket_board.ticket_notification_queue q
    WHERE q.id = p_notification_id;
    RETURN true;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.dead_letter_notification(
    p_notification_id bigint,
    p_reason text,
    p_detail jsonb DEFAULT '{}'::jsonb
)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    now_at timestamptz := clock_timestamp();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('dead_letter_notification');
    IF btrim(coalesce(p_reason, '')) = '' THEN
        RAISE EXCEPTION 'dead_letter_notification requires a non-empty reason';
    END IF;

    PERFORM 1
    FROM ticket_board.tickets t
    JOIN ticket_board.ticket_notification_queue q ON q.ticket_id = t.id
    WHERE q.id = p_notification_id
    FOR KEY SHARE OF t
    FOR UPDATE OF q;

    UPDATE ticket_board.ticket_notification_queue
    SET claimed_at = NULL,
        dead_lettered_at = now_at,
        terminal_reason = left(p_reason, 500),
        last_error = left(p_reason, 500),
        updated_at = now_at
    WHERE id = p_notification_id;

    PERFORM ticket_board.record_notification_trace(
        q.ticket_id,
        q.id,
        q.target_role,
        q.kind,
        'dead_letter',
        NULL,
        p_reason,
        NULL,
        jsonb_build_object(
            'reason', p_reason,
            'attempts', q.attempts,
            'payload', q.payload,
            'detail', coalesce(p_detail, '{}'::jsonb)
        )
    )
    FROM ticket_board.ticket_notification_queue q
    WHERE q.id = p_notification_id;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.dismiss_notification_by_key(
    p_ticket_id text,
    p_target_role text,
    p_kind text DEFAULT 'transition',
    p_reason text DEFAULT ''
)
RETURNS bigint
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    notification_id bigint;
    normalized_ticket_id text := upper(btrim(coalesce(p_ticket_id, '')));
    normalized_target_role text := lower(btrim(coalesce(p_target_role, '')));
    normalized_kind text := lower(coalesce(nullif(btrim(p_kind), ''), 'transition'));
BEGIN
    PERFORM ticket_board.enter_ui_delegation('dismiss_notification', normalized_ticket_id,
                                             format('a notice for %s', normalized_ticket_id));  -- SYRD-598
    PERFORM ticket_board.require_actor(ARRAY['director'], 'dismiss_notification');
    PERFORM ticket_board.leave_ui_delegation();
    IF normalized_ticket_id = '' THEN
        RAISE EXCEPTION 'dismiss_notification_by_key requires a non-empty ticket_id';
    END IF;
    IF normalized_target_role = '' THEN
        RAISE EXCEPTION 'dismiss_notification_by_key requires a non-empty target_role';
    END IF;

    SELECT q.id
    INTO notification_id
    FROM ticket_board.tickets t
    JOIN ticket_board.ticket_notification_queue q ON q.ticket_id = t.id
    WHERE q.ticket_id = normalized_ticket_id
      AND q.target_role = normalized_target_role
      AND q.kind = normalized_kind
    ORDER BY q.dead_lettered_at NULLS LAST, q.created_at, q.id
    LIMIT 1
    FOR KEY SHARE OF t
    FOR UPDATE OF q;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'notification for ticket %, target %, kind % not found',
            normalized_ticket_id,
            normalized_target_role,
            normalized_kind;
    END IF;

    PERFORM ticket_board.dismiss_notification(notification_id, p_reason);
    RETURN notification_id;
END;
$$;
