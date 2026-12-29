-- SYRD-1279: a role keeps the ticket it has begun when an older one of its tickets comes free.
--
-- Two bugs in ticket_current_reserved_ticket let an older unblocked ticket take an implementer's active slot away from
-- work already handed over:
--   1. Work past implementation (`s.kind = 'implementation'` sorted after `'review'`) took serial_focus back when an
--      earlier ticket moved from a non-holding system stage (e.g. publication) into a review stage (e.g. dat); when that
--      review ticket later closed and unblocked a lower-numbered ticket, serial_focus no longer pointed at the begun
--      implementation ticket, so the older unblocked ticket won by ticket_number and the begun ticket could not submit.
--   2. serial_focus was written when a ticket was routed, before the listener ever told the role of it, so a lower-
--      numbered ticket coming free before delivery lost to an un-notified higher-numbered ticket.
--
-- ticket_active_handed_at records when the role was handed the ticket in its current stage and assignment (including an
-- in-flight transition being typed, an unconfirmed/unsubmitted notice, or a self-claim on a pull board). A begun
-- implementation ticket stays first while it qualifies; entering a review stage does not take the slot from it, while a
-- kick-back from a non-released review stage (note_review_return_serial_focus) takes serial_focus back as today.
-- schema.sql carries the same.

BEGIN;

ALTER TABLE ticket_board.ticket_notification_queue
    ADD COLUMN IF NOT EXISTS sending_at timestamptz;

CREATE OR REPLACE FUNCTION ticket_board.clear_notification_sending_on_unclaim()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
-- SYRD-1279: a sending_at mark belongs to one claim. Whenever a queue row is
-- unclaimed (requeue, dead-letter, re-enqueue, backoff reset) or reclaimed for
-- a new attempt (claimed_at changes), clear sending_at so the next attempt
-- starts clean without touching any of those functions' lock order.
BEGIN
    IF NEW.claimed_at IS NULL OR NEW.claimed_at IS DISTINCT FROM OLD.claimed_at THEN
        NEW.sending_at := NULL;
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.clear_notification_sending_on_unclaim() FROM PUBLIC;

DROP TRIGGER IF EXISTS ticket_notification_queue_clear_sending_on_unclaim ON ticket_board.ticket_notification_queue;
CREATE TRIGGER ticket_notification_queue_clear_sending_on_unclaim
BEFORE UPDATE OF claimed_at ON ticket_board.ticket_notification_queue
FOR EACH ROW EXECUTE FUNCTION ticket_board.clear_notification_sending_on_unclaim();

CREATE OR REPLACE FUNCTION ticket_board.mark_notification_sending(p_notification_id bigint)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
-- SYRD-1279: record that the listener has passed every gate and is about to
-- recheck and type this claimed transition notice into the role's pane. Takes
-- only the queue row lock (never the serial slot lock), so it cannot deadlock
-- with board actions. If the send is later dropped, requeued, or dead-lettered
-- untyped, clear_notification_sending_on_unclaim clears sending_at and the
-- listener calls settle_aborted_sending_focus in a separate statement.
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('mark_notification_sending');
    UPDATE ticket_board.ticket_notification_queue
    SET sending_at = clock_timestamp()
    WHERE id = p_notification_id
      AND kind = 'transition'
      AND claimed_at IS NOT NULL
      AND dead_lettered_at IS NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.mark_notification_sending(bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.settle_aborted_sending_focus(p_implementer text)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
-- SYRD-1279: after the listener marks a transition notice as sending and then
-- drops, requeues, or dead-letters it without typing anything, settle the
-- role's serial slot in a statement of its own (with no queue row lock held)
-- so an older ticket that unblocked in the meantime takes the slot and is
-- handed over.
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('settle_aborted_sending_focus');
    RETURN ticket_board.settle_serial_focus(p_implementer, true);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.settle_aborted_sending_focus(text) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.mark_notification_sending(bigint),
            ticket_board.settle_aborted_sending_focus(text) TO ticket_board_listener;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION ticket_board.ticket_active_handed_at(p_ticket text, p_role text)
RETURNS timestamptz LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    -- SYRD-1279: when p_role was last handed (or started being handed) p_ticket
    -- in its current stage and assignment, or claimed it itself on a pull board;
    -- NULL if it has not been told of it yet. Anchored at the later of
    -- entered_current_state_at and current_assignment_at so a defer/re-route,
    -- hold release, or reassignment starts fresh while a role session restart
    -- keeps the record.
    SELECT greatest(
        (SELECT max(nt.ts)
           FROM ticket_board.notification_trace nt
          WHERE nt.ticket_id = ns.ticket_id AND nt.target_role = p_role
            AND nt.event IN ('send', 'send_unconfirmed', 'send_unsubmitted')
            AND nt.ts >= greatest(ns.entered_current_state_at, (to_jsonb(ns)->>'current_assignment_at')::timestamptz)
            AND NOT coalesce((nt.detail->>'ticket_blocked')::boolean, false)
            AND NOT EXISTS (
                SELECT FROM ticket_board.notification_trace b
                 WHERE b.notification_id = nt.notification_id
                   AND coalesce((b.detail->>'ticket_blocked')::boolean, false))
            AND (nt.kind = 'transition' OR NOT EXISTS (
                SELECT FROM ticket_board.ticket_notification_queue q
                 WHERE q.ticket_id = ns.ticket_id AND q.target_role = p_role
                   AND q.kind = 'transition' AND q.dead_lettered_at IS NULL)
                AND NOT EXISTS (
                    SELECT FROM ticket_board.notification_trace n
                     WHERE n.notification_id = nt.notification_id
                       AND coalesce((n.detail->>'only_news')::boolean, false)))),
        (SELECT max(q.sending_at)
           FROM ticket_board.ticket_notification_queue q
          WHERE q.ticket_id = ns.ticket_id AND q.target_role = p_role
            AND q.kind = 'transition' AND q.sending_at IS NOT NULL
            AND q.sending_at >= greatest(ns.entered_current_state_at, (to_jsonb(ns)->>'current_assignment_at')::timestamptz)),
        (SELECT max(pc.claimed_at)
           FROM ticket_board.pull_claims pc
          WHERE pc.ticket_id = ns.ticket_id AND pc.role = p_role AND pc.via = 'self'
            AND pc.claimed_at >= greatest(ns.entered_current_state_at, (to_jsonb(ns)->>'current_assignment_at')::timestamptz))
    )
    FROM ticket_board.ticket_notification_state ns
    WHERE ns.ticket_id = p_ticket;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_active_handed_at(text, text) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.ticket_active_handed_at(text, text) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.ticket_active_handed_at(text, text) TO ticket_board_listener;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION ticket_board.note_review_return_serial_focus()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
-- SYRD-1279: a ticket returning from a review stage that had not released its
-- author's slot (user_review_releases, blocked_slot_releases, pull_releases,
-- autonomous_mode_releases) to the same implementer who built it takes
-- serial_focus back ahead of any other implementation work, including a ticket
-- begun while this one was in a non-holding system stage (e.g. publication ->
-- dat -> kick-back). A reviewed ticket reassigned to a different implementer
-- does not steal that role's begun work. Runs before
-- tickets_notification_state_update (so last_implementer_assignee still names
-- who built it before the review), before tickets_z_* release triggers clear
-- release records, and before tickets_zzz_notify_transition checks
-- ticket_serial_waiting.
DECLARE
    v_cfg jsonb := ticket_board.declared_workflow();
    v_impl text;
    v_prev_impl text;
BEGIN
    IF v_cfg IS NULL OR OLD.state IS NOT DISTINCT FROM NEW.state THEN
        RETURN NULL;
    END IF;
    IF ticket_board.declared_stage_kind(OLD.state) IS DISTINCT FROM 'review'
       OR ticket_board.declared_stage_kind(NEW.state) IS DISTINCT FROM 'implementation'
       OR NEW.manually_controlled THEN
        RETURN NULL;
    END IF;
    v_impl := btrim(lower(coalesce(NEW.assignee, '')));
    IF v_impl = '' OR NOT ticket_board.ticket_is_implementer_assignee(v_impl) THEN
        RETURN NULL;
    END IF;
    SELECT btrim(lower(coalesce(ns.last_implementer_assignee, '')))
    INTO v_prev_impl
    FROM ticket_board.ticket_notification_state ns
    WHERE ns.ticket_id = NEW.id;
    IF v_prev_impl IS DISTINCT FROM v_impl THEN
        RETURN NULL;
    END IF;
    IF (ticket_board.declared_scheduling() IS NOT NULL
        AND EXISTS (SELECT FROM ticket_board.pull_releases r WHERE r.ticket_id = NEW.id))
       OR (ticket_board.declared_scheduling() IS NULL
           AND coalesce(v_cfg->>'reservation', 'review') = 'review'
           AND EXISTS (SELECT FROM ticket_board.user_review_releases u WHERE u.ticket_id = NEW.id))
       OR EXISTS (SELECT FROM ticket_board.blocked_slot_releases b WHERE b.ticket_id = NEW.id)
       OR EXISTS (SELECT FROM ticket_board.autonomous_mode_releases a
                   WHERE a.ticket_id = NEW.id AND a.left_stage_at IS NULL) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock(ticket_board.implementer_assignment_lock_key(r))
    FROM ticket_board.slot_implementers(NEW.id, OLD.assignee, NEW.assignee) r;
    INSERT INTO ticket_board.serial_focus (implementer, ticket_id) VALUES (v_impl, NEW.id)
    ON CONFLICT (implementer) DO UPDATE SET ticket_id = EXCLUDED.ticket_id, activated_at = clock_timestamp();
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_review_return_serial_focus() FROM PUBLIC;

DROP TRIGGER IF EXISTS tickets_y_review_return_focus ON ticket_board.tickets;
DROP TRIGGER IF EXISTS tickets_a_review_return_focus ON ticket_board.tickets;
CREATE TRIGGER tickets_a_review_return_focus
AFTER UPDATE OF state ON ticket_board.tickets
FOR EACH ROW EXECUTE FUNCTION ticket_board.note_review_return_serial_focus();

CREATE OR REPLACE FUNCTION ticket_board.ticket_current_reserved_ticket(p_implementer text,p_excluding_ticket_id text DEFAULT NULL)
RETURNS text LANGUAGE sql STABLE AS $$
 -- Which ticket holds an implementer's one serial slot. Under the default
 -- 'review' policy: its own implementation ticket, or one of its tickets in a
 -- review stage. Under a tenant's 'lifecycle' policy (SYRD-276) a ticket also
 -- keeps holding its implementer wherever else it goes before it is finished --
 -- analysis after a User reopen, most importantly -- so a kickback can never
 -- leave that implementer free to take a second ticket and then hand the first
 -- one back to them. Terminal stages, parked tickets, draft stages and manual
 -- control never hold.
 --
 -- Under a pull policy (SYRD-539) a review stage holds only until the ticket's
 -- declared approval out of `release_after` is recorded; rework re-entering
 -- implementation clears that record, so it holds its author again.
 --
 -- SYRD-582: under the default 'review' policy on a Director-dispatched board,
 -- a ticket that has reached a human's review (user_review_releases) holds
 -- nothing: its author is free for the next ticket while the User reviews,
 -- and stays free through the stages after it. Rework re-entering
 -- implementation clears that record and queues behind the author's new
 -- active ticket. Every other review stage still holds, the lifecycle policy
 -- still holds through User review, and a pull board keeps its own release.
 --
 -- SYRD-1038: a ticket stamped in autonomous_mode_releases while in a
 -- Director-owned review stage holds nothing until its pass ends (rework
 -- re-entering implementation, deferring into draft, or reaching a terminal
 -- stage), even after autonomous mode turns off or the ticket advances to a
 -- later review stage, so an implementer who has started other work is never
 -- re-reserved mid-flight.
 --
 -- SYRD-568: an implementer may have several tickets assigned in its
 -- implementation stage, and only one of them holds the slot.
 --
 -- A ticket with an unresolved blocker holds nothing. SYRD-772: past
 -- implementation too -- a ticket behind another ticket, another board or a
 -- person is recorded as released when its blocker is (blocked_slot_releases),
 -- and stays released once unblocked, until rework re-enters implementation, so
 -- it never takes the slot back from the work handed over. SYRD-1279: the
 -- implementation ticket in serial_focus that the implementer was already told
 -- of (or started being handed, or claimed itself) keeps the slot while it
 -- still qualifies, even if another ticket unblocks or enters a review stage;
 -- a kick-back from a non-released review stage moves serial_focus back to the
 -- returned ticket. An unbegun ticket yields to work past implementation that
 -- still holds its author, a ticket returning from review (or a lifecycle
 -- stage) that already held serial_focus, SYRD-1231's first_in_queue repairs,
 -- and finally the lowest ticket number, which decides only which waiting
 -- ticket is next.
 SELECT CASE WHEN ticket_board.declared_workflow() IS NULL THEN ticket_board.legacy_current_reserved_ticket(p_implementer,p_excluding_ticket_id)
 --
 -- The document is read once and its stages joined, and only tickets that
 -- name the implementer are considered: the waiting check asks this for every
 -- queued ticket, and reading the document again for every ticket on the
 -- board made that seconds (SYRD-568). The conditions are the same.
 ELSE (
 WITH doc AS MATERIALIZED (SELECT ticket_board.declared_workflow() AS cfg),
 stages AS MATERIALIZED (
   SELECT x->>'name' AS name, x->>'kind' AS kind, coalesce((x->>'terminal')::boolean, false) AS terminal
   FROM doc, jsonb_array_elements(doc.cfg->'stages') x),
 candidates AS (
   SELECT t.id, t.ticket_number, s.kind,
          (f.ticket_id IS NOT NULL AND s.kind = 'implementation'
           AND ticket_board.ticket_active_handed_at(t.id, p_implementer) IS NOT NULL) AS begun_focus,
          (f.ticket_id IS NOT NULL
           AND EXISTS (
             SELECT FROM stages ps
              WHERE ps.name = ns.previous_state
                AND (ps.kind = 'review'
                     OR (coalesce((SELECT d.cfg->>'reservation' FROM doc d),'review')='lifecycle'
                         AND ps.kind = 'system' AND NOT ps.terminal
                         AND f.activated_at < ns.entered_current_state_at)))) AS focus_returned,
          NOT EXISTS (SELECT FROM ticket_board.first_in_queue p WHERE p.ticket_id = t.id) AS in_turn
   FROM ticket_board.tickets t
   JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id=t.id
   JOIN stages s ON s.name=t.state
   LEFT JOIN ticket_board.serial_focus f ON f.implementer=p_implementer AND f.ticket_id=t.id
   WHERE (p_excluding_ticket_id IS NULL OR t.id<>p_excluding_ticket_id) AND NOT t.manually_controlled
   AND (t.assignee=p_implementer OR ns.last_implementer_assignee=p_implementer)
   AND (
     (s.kind IN ('implementation','review')
      AND (CASE WHEN s.kind='implementation' THEN t.assignee ELSE ns.last_implementer_assignee END)=p_implementer
      AND NOT (s.kind='review' AND ticket_board.declared_scheduling() IS NOT NULL
               AND EXISTS (SELECT FROM ticket_board.pull_releases r WHERE r.ticket_id=t.id))
      AND NOT (s.kind='review' AND ticket_board.declared_scheduling() IS NULL
               AND coalesce((SELECT d.cfg->>'reservation' FROM doc d),'review')='review'
               AND EXISTS (SELECT FROM ticket_board.user_review_releases u WHERE u.ticket_id=t.id))
      AND NOT (s.kind='implementation' AND ticket_board.ticket_has_unresolved_blockers(t.id)))
     OR (coalesce((SELECT d.cfg->>'reservation' FROM doc d),'review')='lifecycle'
      AND s.kind='system' AND NOT s.terminal AND NOT t.parked
      AND ns.last_implementer_assignee=p_implementer)
   )
   AND NOT (s.kind<>'implementation' AND EXISTS (SELECT FROM ticket_board.blocked_slot_releases b WHERE b.ticket_id=t.id))
   AND NOT (s.kind<>'implementation' AND EXISTS (SELECT FROM ticket_board.autonomous_mode_releases a WHERE a.ticket_id=t.id AND a.left_stage_at IS NULL))
 )
 SELECT c.id FROM candidates c
 ORDER BY NOT c.begun_focus, c.kind = 'implementation', NOT c.focus_returned, c.in_turn, c.ticket_number
 LIMIT 1) END;
$$;

-- Re-settle every implementer's recorded slot against the rule above, handing
-- over the newly active ticket if the upgrade changed who holds the slot.
SELECT ticket_board.settle_serial_focus(i.name, true)
FROM (SELECT DISTINCT btrim(lower(role)) AS name
      FROM ticket_board.workflow_stages ws, unnest(ws.owner_roles) AS role) i;

COMMIT;
