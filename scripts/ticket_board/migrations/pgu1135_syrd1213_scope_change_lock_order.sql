-- SYRD-1213: request_scope_change and set_blockers on one implementer's tickets could deadlock.
--
-- request_scope_change locked its target ticket row (FOR UPDATE), then created a plan ticket (SHARE ROW EXCLUSIVE on
-- ticket_board.tickets), routed it to the plan owner, and finally called set_blockers on the target ticket (needing
-- the target's implementer assignment lock). Meanwhile set_blockers on another ticket of the same implementer took
-- row locks and that implementer's assignment lock before acquiring ROW EXCLUSIVE on ticket_board.tickets in UPDATE,
-- so it queued behind request_scope_change's table lock while holding the assignment lock request_scope_change later
-- waited on.
--
-- lock_tickets_for_set_blockers now takes ROW EXCLUSIVE on ticket_board.tickets first inside each NOWAIT attempt
-- (matching lock_for_workflow_action), and request_scope_change calls lock_for_scope_change first to take all of its
-- locks together or not at all: SHARE ROW EXCLUSIVE on tickets, the target ticket (FOR UPDATE), all of its local
-- blockers (resolved or unresolved, as request_scope_change passes all of them to set_blockers) and any open plan
-- ticket it reuses (FOR SHARE, sorted), all concerned implementer assignment locks (slot_implementers of the target
-- ticket plus the plan owner when creating a plan ticket, sorted), and each slot's current/next reserved ticket
-- (FOR KEY SHARE). schema.sql carries the same functions.
BEGIN;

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
    v_table_held boolean;
BEGIN
    LOOP
        v_wait_id := p_ticket_id;
        v_wait_update := true;
        v_wait_assignment := NULL;
        v_table_held := false;
        BEGIN
            LOCK TABLE ticket_board.tickets IN ROW EXCLUSIVE MODE;
            v_table_held := true;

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
                    IF v_wait_id IS NOT NULL THEN
                        PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR KEY SHARE NOWAIT;
                    END IF;
                END LOOP;
            END IF;
            RETURN;
        EXCEPTION WHEN lock_not_available THEN  -- releases every lock taken in this attempt
            IF NOT v_table_held THEN
                RAISE;  -- caller's own lock_timeout, on the table
            END IF;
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

CREATE OR REPLACE FUNCTION ticket_board.lock_for_scope_change(p_ticket_id text, p_plan_owner text)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    v_ticket ticket_board.tickets;
    v_plan_id text;
    v_blockers text[];
    v_roles text[];
    v_role text;
    v_wait_id text;
    v_wait_mode text;
    v_wait_assignment bigint;
    v_table_held boolean;
BEGIN
    LOOP
        v_wait_id := p_ticket_id;
        v_wait_mode := 'update';
        v_wait_assignment := NULL;
        v_table_held := false;
        BEGIN
            LOCK TABLE ticket_board.tickets IN SHARE ROW EXCLUSIVE MODE;
            v_table_held := true;

            SELECT *
            INTO v_ticket
            FROM ticket_board.tickets t
            WHERE t.id = p_ticket_id
            FOR UPDATE NOWAIT;

            IF NOT FOUND THEN
                RETURN;
            END IF;

            IF ticket_board.plan_terminal_stage(v_ticket.state) OR ticket_board.plan_ticket(v_ticket) THEN
                RETURN;
            END IF;

            SELECT t.id
            INTO v_plan_id
            FROM ticket_board.tickets t
            WHERE ticket_board.plan_ticket(t)
              AND NOT ticket_board.plan_terminal_stage(t.state)
            ORDER BY t.ticket_number DESC
            LIMIT 1;

            SELECT ARRAY(
                SELECT DISTINCT ref
                FROM (
                    SELECT b.blocker_ticket_id AS ref
                    FROM ticket_board.ticket_blockers b
                    WHERE b.ticket_id = p_ticket_id
                      AND NOT ticket_board.is_external_blocker(b.blocker_ticket_id)
                      AND b.blocker_ticket_id <> p_ticket_id
                    UNION
                    SELECT v_plan_id AS ref
                    WHERE v_plan_id IS NOT NULL
                      AND v_plan_id <> p_ticket_id
                ) refs
                ORDER BY 1
            ) INTO v_blockers;

            v_wait_mode := 'share';
            FOREACH v_wait_id IN ARRAY v_blockers LOOP
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR SHARE NOWAIT;
            END LOOP;

            IF ticket_board.declared_workflow() IS NOT NULL THEN
                SELECT ARRAY(
                    SELECT DISTINCT r
                    FROM (
                        SELECT ticket_board.slot_implementers(p_ticket_id, v_ticket.assignee, v_ticket.assignee) AS r
                        UNION
                        SELECT btrim(lower(p_plan_owner)) AS r
                        WHERE v_plan_id IS NULL
                          AND ticket_board.ticket_is_implementer_assignee(btrim(lower(p_plan_owner)))
                    ) roles
                    ORDER BY 1
                ) INTO v_roles;

                v_wait_mode := 'key_share';
                FOREACH v_role IN ARRAY v_roles LOOP
                    v_wait_assignment := ticket_board.implementer_assignment_lock_key(v_role);
                    IF NOT pg_try_advisory_xact_lock(v_wait_assignment) THEN
                        RAISE lock_not_available;
                    END IF;
                    v_wait_assignment := NULL;
                    v_wait_id := ticket_board.ticket_current_reserved_ticket(v_role, p_ticket_id);
                    IF v_wait_id IS NOT NULL THEN
                        PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR KEY SHARE NOWAIT;
                    END IF;
                END LOOP;
            END IF;

            RETURN;
        EXCEPTION WHEN lock_not_available THEN  -- releases every lock taken in this attempt
            IF NOT v_table_held THEN
                RAISE;  -- caller's own lock_timeout, on the table
            END IF;
        END;

        BEGIN
            IF v_wait_assignment IS NOT NULL THEN
                PERFORM pg_advisory_xact_lock(v_wait_assignment);
            ELSIF v_wait_mode = 'update' THEN
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR UPDATE;
            ELSIF v_wait_mode = 'share' THEN
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR SHARE;
            ELSE
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR KEY SHARE;
            END IF;
            RAISE EXCEPTION USING ERRCODE = 'SY213', MESSAGE = 'free again';
        EXCEPTION WHEN SQLSTATE 'SY213' THEN  -- it is free: let go of it, and try for all of them
            NULL;
        END;
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.lock_for_scope_change(text, text) FROM PUBLIC;

-- The Director's scope change: a plan ticket for the owner -- the open one, or a new one -- that the waiting ticket is
-- blocked on. The Director never edits the plan.
CREATE OR REPLACE FUNCTION ticket_board.request_scope_change(p_ticket text, p_reason text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE who text; ticket ticket_board.tickets; plan jsonb := ticket_board.plan_policy(); plan_id text; created boolean := false;
    reason text := btrim(coalesce(p_reason, '')); impl text; impl_to text; blockers text[];
BEGIN
    PERFORM ticket_board.require_actor(ARRAY['director'], 'set_blockers');
    who := ticket_board.current_app_actor();
    IF plan IS NULL THEN
        RAISE EXCEPTION 'this board runs no plan gate; the Director turns it on with: switchyard plan-gate <project> enable';
    END IF;
    IF reason = '' OR length(reason) > 4000 THEN
        RAISE EXCEPTION 'a scope change says what the plan is missing (4000 characters at most)';
    END IF;
    PERFORM ticket_board.lock_for_scope_change(p_ticket, plan->>'owner');
    SELECT * INTO ticket FROM ticket_board.tickets WHERE id = p_ticket FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ticket % does not exist', p_ticket;
    END IF;
    IF ticket_board.plan_terminal_stage(ticket.state) OR ticket_board.plan_ticket(ticket) THEN
        RAISE EXCEPTION '% is % a ticket that waits on the plan; a scope change is for open work the plan does not cover',
            p_ticket, CASE WHEN ticket_board.plan_ticket(ticket) THEN 'a plan ticket, not' ELSE 'closed, not' END;
    END IF;
    SELECT t.id INTO plan_id FROM ticket_board.tickets t
     WHERE ticket_board.plan_ticket(t) AND NOT ticket_board.plan_terminal_stage(t.state)
     ORDER BY t.ticket_number DESC LIMIT 1;
    IF plan_id IS NULL THEN
        plan_id := ticket_board.create_ticket(
            format('Plan: scope change for %s', p_ticket),
            format(E'Scope change requested by the Director for %s (%s).\n\n%s\n\nEdit the plan (%s) and, where a ruling belongs on record, the decision log (%s); nothing else. Audit reviews the whole plan, the User approves it.',
                   p_ticket, ticket.title, reason, plan->>'file', plan->>'decision_log'),
            'analysis', 'director', ARRAY[]::text[], '', true, true);
        UPDATE ticket_board.tickets SET workflow_flags = coalesce(workflow_flags, '{}'::jsonb) || '{"plan_change": true}'::jsonb
         WHERE id = plan_id;
        -- The Director's own declared move from where the new ticket waits into Implementation, to the plan owner.
        -- Performed with its target named: the same action can leave triage for more than one stage (SYRD-888: route
        -- to in_progress and to user_review), and the executor refuses a bare name that matches more than one move.
        SELECT x->>'action', x->>'to' INTO impl, impl_to
          FROM jsonb_array_elements(ticket_board.declared_workflow()->'transitions') x
          JOIN jsonb_array_elements(ticket_board.declared_workflow()->'stages') s ON s->>'name' = x->>'to'
         WHERE x->>'from' = (SELECT state FROM ticket_board.tickets WHERE id = plan_id) AND s->>'kind' = 'implementation'
           AND x->>'primitive' = 'move' AND x->'actors' ? 'director' ORDER BY x->>'action', x->>'to' LIMIT 1;
        IF impl IS NULL THEN
            RAISE EXCEPTION 'this workflow has no Director move from triage into Implementation for the plan ticket';
        END IF;
        PERFORM ticket_board.perform_workflow_action(plan_id, impl,
            jsonb_build_object('assignee', plan->>'owner', 'target', impl_to));
        created := true;
    ELSE
        PERFORM ticket_board.append_ticket_comment(plan_id, who,
            format(E'Scope change requested by the Director for %s (%s).\n\n%s', p_ticket, ticket.title, reason));
    END IF;
    SELECT coalesce(array_agg(blocker_ticket_id ORDER BY position), ARRAY[]::text[]) INTO blockers
      FROM ticket_board.ticket_blockers WHERE ticket_id = p_ticket;
    IF NOT plan_id = ANY(blockers) THEN
        PERFORM ticket_board.set_blockers(p_ticket, blockers || plan_id,
            format('Scope change: waits on plan ticket %s. %s', plan_id, left(reason, 300)));
    END IF;
    RETURN jsonb_build_object('ticket_id', p_ticket, 'plan_ticket', plan_id, 'created', created);
END;
$$;
REVOKE EXECUTE ON FUNCTION ticket_board.request_scope_change(text, text) FROM PUBLIC;

COMMIT;
