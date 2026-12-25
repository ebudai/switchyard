-- SYRD-1109: a User's acceptance waited behind other notices for an idle Director pane.
--
-- claim_notification took whatever had been due longest. Among what is due it now takes the User's decisions first: a
-- ticket leaving User Review, a question asked there, and the User's own comment or edit.
-- A delivery pass is also not handed a notice it has itself held for a busy pane: the listener names when the pass
-- began in ticket_board.delivery_pass_began.
-- schema.sql carries the same function.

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
        FROM ticket_board.ticket_notification_queue q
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
        FOR UPDATE SKIP LOCKED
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
