-- SYRD-1246: on a pull board, an ephemeral owner released from a hold after another ticket gets a hand-off, not a held update.
--
-- SYRD-1210 gated ticket_left_behind on declared_scheduling() IS NULL, so on a pull board the end of a hold queued a
-- ticket_update instead of a hand-off. The listener held that update (ticket_context_hold) waiting for a restore that
-- only a hand-off starts, leaving the owner never told. Dropping the scheduling gate from ticket_left_behind lets
-- hand_over_after_hold queue one hand-off on pull boards too (so the listener restores the ticket's saved conversation,
-- or parks and tells the Director if it cannot be restored), and keeps role_current_tickets from counting such a ticket
-- as open in the pane. ticket_context_superseded also counts another ticket's confirmed restore of a different
-- conversation as moving the pane on, ticket_context_entries / ticket_context_status carry the restore's confirming
-- SessionStart checkout as left_checkout so two held tickets alternating restores can each prove their checkout, and
-- ticket_left_behind also treats an unfinished restore (open or confirmed with checkout not yet ready) as left behind
-- so a hold set again mid-restore still hands the ticket over when released. schema.sql carries the same.

BEGIN;

-- Every time p_role's pane entered a ticket's conversation, with the checkout
-- it left the previous one at: a clear (the SessionStart its binding recorded),
-- a continuation (the checkout observed when it was decided), or a confirmed
-- restore (the SessionStart that confirmed it). `bound` is whether the entered
-- ticket's conversation has a binding.
CREATE OR REPLACE FUNCTION ticket_board.ticket_context_entries(p_role text)
RETURNS TABLE(ticket_id text, at timestamptz, kind text, checkout jsonb, bound boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT c.ticket_id, c.cleared_at, 'clear', x.evidence->'session_start'->'checkout', x.ticket_id IS NOT NULL
      FROM ticket_board.ticket_role_session_clears c
      LEFT JOIN ticket_board.ticket_role_contexts x ON x.ticket_id = c.ticket_id AND x.role = c.role
     WHERE c.role = p_role
    UNION ALL
    SELECT k.ticket_id, k.applied_at, 'continuation', k.evidence->'observed'->'checkout', true
      FROM ticket_board.ticket_context_continuations k
     WHERE k.role = p_role AND k.decision = 'continue' AND k.applied_at IS NOT NULL
    UNION ALL
    SELECT r.ticket_id, r.resolved_at, 'restore', r.detail->'session_start'->'checkout', true
      FROM ticket_board.ticket_context_restores r
     WHERE r.role = p_role AND r.outcome = 'confirmed';
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_context_entries(text) FROM PUBLIC;

-- SYRD-540 / SYRD-1246: "has the pane moved on from this ticket's conversation?", with a continued ticket entering it
-- at its continuation. A clear or a confirmed restore for another ticket's conversation moves the pane on; continuing
-- into or restoring a package sibling in the same conversation keeps the conversation that holds this one.
CREATE OR REPLACE FUNCTION ticket_board.ticket_context_superseded(p_ticket text, p_role text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce((
        SELECT greatest(mine.at, coalesce(mine_restore.at, '-infinity'::timestamptz)) < latest.at
          FROM (SELECT ticket_board.ticket_context_entered_at(p_ticket, p_role) AS at,
                       (SELECT x.session_id FROM ticket_board.ticket_role_contexts x
                         WHERE x.ticket_id = p_ticket AND x.role = p_role) AS session_id) mine,
               LATERAL (SELECT max(r.resolved_at) AS at FROM ticket_board.ticket_context_restores r
                         WHERE r.ticket_id = p_ticket AND r.role = p_role AND r.outcome = 'confirmed') mine_restore,
               LATERAL (SELECT max(other.at) AS at FROM (
                            SELECT c.cleared_at AS at FROM ticket_board.ticket_role_session_clears c
                             WHERE c.role = p_role AND c.ticket_id <> p_ticket
                            UNION ALL
                            SELECT r.resolved_at AS at FROM ticket_board.ticket_context_restores r
                             WHERE r.role = p_role AND r.ticket_id <> p_ticket AND r.outcome = 'confirmed'
                               AND (mine.session_id IS NULL OR r.session_id IS DISTINCT FROM mine.session_id)
                        ) other) latest
         WHERE mine.at IS NOT NULL AND latest.at IS NOT NULL), false);
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_context_superseded(text, text) FROM PUBLIC;

-- What a delivery of p_ticket to p_role must do about its conversation (SYRD-540),
-- now with the ticket's continuation decision, and the checkout it was left at
-- read from whatever entered the next conversation: a clear, a continuation, or
-- a confirmed restore of another ticket (SYRD-1246).
CREATE OR REPLACE FUNCTION ticket_board.ticket_context_status(p_ticket text, p_role text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('ticket_context_status');
    IF ticket_board.declared_scheduling() IS NULL THEN RETURN jsonb_build_object('superseded', false); END IF;
    RETURN jsonb_build_object(
        'superseded', ticket_board.ticket_context_superseded(p_ticket, p_role),
        'context', (SELECT to_jsonb(x) FROM ticket_board.ticket_role_contexts x WHERE x.ticket_id=p_ticket AND x.role=p_role),
        'open', (SELECT to_jsonb(r) FROM ticket_board.ticket_context_restores r
                  WHERE r.ticket_id=p_ticket AND r.role=p_role AND r.outcome IS NULL),
        'last', (SELECT to_jsonb(r) FROM ticket_board.ticket_context_restores r
                  WHERE r.ticket_id=p_ticket AND r.role=p_role ORDER BY r.id DESC LIMIT 1),
        'parked', ticket_board.ticket_context_parked(p_ticket, p_role),
        -- The checkout as the author LEFT this ticket: recorded when the pane
        -- entered its next ticket's conversation (SYRD-540, SYRD-626, SYRD-1246).
        'left_checkout', (SELECT e.checkout FROM ticket_board.ticket_context_entries(p_role) e
                           WHERE e.ticket_id<>p_ticket AND e.kind IN ('clear', 'continuation', 'restore') AND e.bound
                             AND e.at > greatest(
                                 ticket_board.ticket_context_entered_at(p_ticket, p_role),
                                 coalesce((SELECT max(r.resolved_at) FROM ticket_board.ticket_context_restores r
                                            WHERE r.ticket_id=p_ticket AND r.role=p_role
                                              AND r.outcome='confirmed' AND r.delivered_at IS NOT NULL),
                                          '-infinity'::timestamptz))
                           ORDER BY e.at LIMIT 1),
        -- The ticket's own topic: what it last asked to publish.
        'topic', (SELECT jsonb_build_object('ref', pr.ref, 'commit', pr.commit_hash, 'state', pr.state)
                    FROM ticket_board.publication_requests pr
                   WHERE pr.ticket_id=p_ticket AND pr.state IN ('requested', 'published') ORDER BY pr.id DESC LIMIT 1),
        'continuation', (SELECT to_jsonb(k) FROM ticket_board.ticket_context_continuations k
                          WHERE k.ticket_id=p_ticket AND k.role=p_role));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_context_status(text, text) FROM PUBLIC;

-- SYRD-1210 / SYRD-1246: whether p_role has left p_ticket's conversation for another ticket's (or is still mid-restore
-- on a pull board), so the end of a hold hands p_ticket over again (clearing on a board with no pull policy, or
-- restoring / finishing the restore of its saved conversation on a pull board).
-- role_session_left_behind is the listener's clear-on-return question, which stays for non-pull boards only.
CREATE OR REPLACE FUNCTION ticket_board.ticket_left_behind(p_ticket text, p_role text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.workflow_roles r
                    WHERE r.name = p_role AND coalesce((r.definition->>'ephemeral')::boolean, false))
       AND (ticket_board.ticket_context_superseded(p_ticket, p_role)
            OR (ticket_board.declared_scheduling() IS NOT NULL
                AND EXISTS (SELECT FROM (
                                SELECT r.outcome, r.checkout_state
                                  FROM ticket_board.ticket_context_restores r
                                 WHERE r.ticket_id = p_ticket AND r.role = p_role
                                 ORDER BY r.id DESC LIMIT 1
                            ) last_r
                             WHERE last_r.outcome IS NULL
                                OR (last_r.outcome = 'confirmed' AND coalesce(last_r.checkout_state, '') <> 'ready'))));
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_left_behind(text, text) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.ticket_context_status(text, text) TO ticket_board_listener;
    END IF;
END;
$$;

COMMIT;
