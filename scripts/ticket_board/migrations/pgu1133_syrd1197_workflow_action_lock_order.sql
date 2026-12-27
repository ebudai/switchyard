-- SYRD-1197: two closes, a close and a route, or two cancels that concern the same implementer slots or linked
-- tickets could deadlock.
--
-- A close locked its own ticket row first, then resolved each waiting dependent's blocker (acquiring each dependent's
-- implementer advisory lock in table order and updating each dependent's row), then settled its own implementer's slot
-- (acquiring its advisory lock and locking the next queued ticket's row FOR KEY SHARE via the hand-over notice's
-- foreign key). A concurrent close, route, or cancel on a linked ticket or the next queued ticket took those same
-- locks in the opposite order.
--
-- perform_workflow_action_as now calls lock_for_workflow_action first to acquire all of them together or not at all:
-- ROW EXCLUSIVE on tickets (keeping table-before-slot order with request_scope_change and creations), the target
-- ticket (FOR UPDATE), every unresolved local dependent when closing (FOR NO KEY UPDATE), every concerned
-- implementer's assignment lock (slot_implementers of the ticket and its dependents, sorted), and the ticket each of
-- those slots would pass to (FOR KEY SHARE). If any lock is busy, the subtransaction rolls back, waits for that one
-- lock with nothing held, lets go of it, and retries. schema.sql carries the same functions.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.lock_for_workflow_action(
    p_actor text,
    p_ticket_id text,
    p_action text,
    p_payload jsonb DEFAULT '{}'::jsonb
)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    v_cfg jsonb := ticket_board.declared_workflow();
    v_state text;
    v_assignee text;
    v_tr jsonb;
    v_candidates int;
    v_new_state text;
    v_new_assignee text;
    v_is_close boolean;
    v_dependents text[];
    v_roles text[];
    v_role text;
    v_wait_id text;
    v_wait_mode text;
    v_wait_assignment bigint;
    v_table_held boolean;
BEGIN
    IF v_cfg IS NULL THEN
        RETURN;
    END IF;

    LOOP
        v_wait_id := p_ticket_id;
        v_wait_mode := 'update';
        v_wait_assignment := NULL;
        v_table_held := false;
        BEGIN
            LOCK TABLE ticket_board.tickets IN ROW EXCLUSIVE MODE;
            v_table_held := true;

            SELECT t.state, t.assignee
            INTO v_state, v_assignee
            FROM ticket_board.tickets t
            WHERE t.id = p_ticket_id
            FOR UPDATE NOWAIT;

            IF NOT FOUND THEN
                RETURN;
            END IF;

            SELECT count(*)
            INTO v_candidates
            FROM jsonb_array_elements(v_cfg->'transitions') x
            WHERE x->>'from' = v_state
              AND x->>'action' = p_action
              AND (p_payload->>'target' IS NULL OR x->>'to' = p_payload->>'target');

            IF v_candidates <> 1 THEN
                RETURN;
            END IF;

            SELECT x
            INTO v_tr
            FROM jsonb_array_elements(v_cfg->'transitions') x
            WHERE x->>'from' = v_state
              AND x->>'action' = p_action
              AND (p_payload->>'target' IS NULL OR x->>'to' = p_payload->>'target');

            IF NOT ticket_board.transition_allows_actor(v_cfg, v_tr, p_actor)
               OR ((v_tr->>'owner_scoped')::boolean AND v_assignee <> p_actor) THEN
                RETURN;
            END IF;

            v_new_state := v_tr->>'to';
            v_new_assignee := coalesce(nullif(p_payload->>'assignee', ''), v_assignee);
            -- Pull-board claim sets NEW.assignee := actor in lock_pull_assignment.
            IF ticket_board.declared_scheduling() IS NOT NULL
               AND v_state = ticket_board.declared_scheduling()->>'ready_stage'
               AND ticket_board.declared_stage_kind(v_new_state) = 'implementation'
               AND p_actor IS NOT NULL
               AND EXISTS (
                   SELECT FROM ticket_board.scheduling_claim_transitions(v_cfg) x
                   WHERE x->>'action' = p_action
                     AND ticket_board.transition_allows_actor(v_cfg, x, p_actor)
               ) THEN
                v_new_assignee := p_actor;
            END IF;

            v_is_close := (v_state NOT IN ('done', 'cancelled') AND v_new_state IN ('done', 'cancelled'));

            IF v_is_close THEN
                SELECT ARRAY(
                    SELECT DISTINCT b.ticket_id
                    FROM ticket_board.ticket_blockers b
                    WHERE b.blocker_ticket_id = p_ticket_id
                      AND NOT b.resolved
                      AND b.ticket_id <> p_ticket_id
                    ORDER BY 1
                ) INTO v_dependents;

                v_wait_mode := 'no_key_update';
                FOREACH v_wait_id IN ARRAY v_dependents LOOP
                    PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR NO KEY UPDATE NOWAIT;
                END LOOP;
            ELSE
                v_dependents := ARRAY[]::text[];
            END IF;

            SELECT ARRAY(
                SELECT DISTINCT r
                FROM (
                    SELECT ticket_board.slot_implementers(p_ticket_id, v_assignee, v_new_assignee) AS r
                    UNION
                    SELECT ticket_board.slot_implementers(d.id, d.assignee, d.assignee) AS r
                    FROM ticket_board.tickets d
                    WHERE d.id = ANY(v_dependents)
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
                IF v_wait_id IS NOT NULL AND NOT (v_wait_id = ANY(v_dependents)) THEN
                    PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR KEY SHARE NOWAIT;
                END IF;
            END LOOP;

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
            ELSIF v_wait_mode = 'no_key_update' THEN
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR NO KEY UPDATE;
            ELSE
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_wait_id FOR KEY SHARE;
            END IF;
            RAISE EXCEPTION USING ERRCODE = 'SY197', MESSAGE = 'free again';
        EXCEPTION WHEN SQLSTATE 'SY197' THEN  -- it is free: let go of it, and try for all of them
            NULL;
        END;
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.lock_for_workflow_action(text, text, text, jsonb) FROM PUBLIC;

-- Granted to nobody: it takes the actor as an argument, so reaching it would be
-- reaching past the actor check. Its two callers are SECURITY DEFINER functions
-- in this schema, and both establish who they are first.
CREATE OR REPLACE FUNCTION ticket_board.perform_workflow_action_as(
    p_actor text, p_narrator text, id text, action text, payload jsonb DEFAULT '{}'::jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=ticket_board,pg_temp AS $$
DECLARE cfg jsonb:=ticket_board.declared_workflow(); t ticket_board.tickets; tr jsonb; actor text:=p_actor; candidates int; handoff text; source_stage jsonb;
BEGIN
    IF ticket_board.current_actor_role()<>'ticket_board_service' OR actor IS NULL THEN RAISE EXCEPTION 'workflow action requires registered service actor' USING ERRCODE='42501'; END IF;
    PERFORM ticket_board.lock_for_workflow_action(actor, perform_workflow_action_as.id, action, payload);
    SELECT * INTO STRICT t FROM ticket_board.tickets WHERE tickets.id=perform_workflow_action_as.id FOR UPDATE;
    SELECT count(*) INTO candidates FROM jsonb_array_elements(cfg->'transitions') x WHERE x->>'from'=t.state AND x->>'action'=action
        AND (payload->>'target' IS NULL OR x->>'to'=payload->>'target');
    IF candidates<>1 THEN RAISE EXCEPTION 'unknown or ambiguous workflow action; specify target'; END IF;
    SELECT x INTO tr FROM jsonb_array_elements(cfg->'transitions') x WHERE x->>'from'=t.state AND x->>'action'=action
        AND (payload->>'target' IS NULL OR x->>'to'=payload->>'target');
    IF NOT ticket_board.transition_allows_actor(cfg,tr,actor) OR ((tr->>'owner_scoped')::boolean AND t.assignee<>actor) THEN
        RAISE EXCEPTION 'actor cannot perform workflow action' USING ERRCODE='42501'; END IF;
    SELECT x INTO source_stage FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name'=t.state;
    IF t.manually_controlled AND tr->>'primitive'='approve' AND ticket_board.workflow_flag(to_jsonb(t),source_stage->>'signoff',cfg) THEN
        -- Repeated decisions neither mint a new wait generation nor reopen a resolved one.
        PERFORM ticket_board.enqueue_awaiting_role_handoff(t.id);
        RETURN;
    END IF;
    IF (tr->>'require_reason')::boolean AND btrim(coalesce(payload->>'text',payload->>'reason',''))='' THEN RAISE EXCEPTION 'reason required'; END IF;
    IF payload ? 'commit_hash' AND (payload->>'commit_hash') !~ '^[0-9a-fA-F]{7,40}$' THEN RAISE EXCEPTION 'invalid commit hash'; END IF;
    -- SYRD-217: an approval accepted on somebody else's word is held to more
    -- than that role's own sign-off would be. The stage's gate must actually
    -- be open, the acceptance must name the exact candidate already recorded
    -- -- naming a different one approves something nobody tested, and
    -- silently replacing it is worse -- and every other review this ticket is
    -- subject to must already have been given.
    --
    -- Stricter than the role's own sign-off, deliberately. The User signing
    -- off an unaudited ticket is their own mistake to make, in front of the
    -- work; the same thing relayed is a mistake nobody in the conversation is
    -- placed to catch.
    IF tr->>'relays_decision_of' IS NOT NULL AND tr->>'primitive'='approve' THEN
        IF source_stage->>'gate' IS NOT NULL
           AND NOT ticket_board.workflow_flag(to_jsonb(t),source_stage->>'gate',cfg) THEN
            RAISE EXCEPTION 'relayed approval requires this stage to be gated on: %', source_stage->>'gate'; END IF;
        IF t.commit_exempt AND btrim(coalesce(t.commit_hash,''))='' THEN
            -- Nothing was built, so there is nothing to name; naming one
            -- anyway would be accepting an artefact this ticket never had.
            IF payload ? 'commit_hash' THEN
                RAISE EXCEPTION 'relayed approval cannot name a commit on a commit-exempt ticket'; END IF;
        ELSIF btrim(coalesce(t.commit_hash,''))='' OR payload->>'commit_hash' IS DISTINCT FROM t.commit_hash THEN
            RAISE EXCEPTION 'relayed approval must name the recorded candidate commit'; END IF;
        IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') x
                    WHERE x->>'name'<>t.state
                      AND x->>'signoff' IS NOT NULL AND x->>'gate' IS NOT NULL
                      AND ticket_board.workflow_flag(to_jsonb(t),x->>'gate',cfg)
                      AND NOT ticket_board.workflow_flag(to_jsonb(t),x->>'signoff',cfg)) THEN
            RAISE EXCEPTION 'relayed approval requires the earlier reviews this ticket is subject to'; END IF;
    END IF;
    IF btrim(coalesce(payload->>'text',payload->>'reason',''))<>'' THEN
        -- SYRD-214: a relayed decision says whose it was, in the record itself.
        --
        -- What the preamble adds is the one thing a reader cannot otherwise
        -- tell: that the decision came from somebody who does not operate the
        -- board, and that the role exercising the action is not claiming to
        -- have made it or to have done the review behind it. It names the
        -- actor rather than the narrator because the actor is whose authority
        -- the transition's actor list was checked against. (The two differ
        -- only on the SYRD-133 recovery path, which cannot reach a relay: its
        -- transitions are allow_no_code and so leave implementation, while a
        -- relay is a return and so enters it.) Composed here rather than left
        -- to whoever types the reason: provenance that depends on wording is
        -- provenance that goes missing the first time somebody is in a hurry.
        PERFORM ticket_board.append_ticket_comment(
            t.id,
            coalesce(p_narrator,actor),
            CASE
            WHEN tr->>'relays_decision_of' IS NULL THEN
                coalesce(payload->>'text',payload->>'reason')
            -- One E-string per branch: only the first of a run of adjacent
            -- literals takes the E prefix, so a continuation carrying \n or an
            -- escaped quote would be neither escaped nor balanced.
            WHEN tr->>'primitive'='approve' THEN
                -- A relayed approval IS the sign-off, so the record says so
                -- rather than disclaiming it. What it still will not say is
                -- that the relayer reviewed anything (SYRD-217).
                format(
                    E'%1$s relayed this decision from %2$s, who reported it outside the board. It is recorded as %2$s sign-off, decided by %2$s and entered by %1$s, and %1$s did not perform the review behind it.\n\n%3$s',
                    actor,
                    tr->>'relays_decision_of',
                    coalesce(payload->>'text',payload->>'reason'))
            ELSE
                format(
                    E'%1$s relayed this decision from %2$s, who reported it outside the board. It is recorded as the decision of %2$s, it is not %2$s sign-off, and %1$s did not perform the review behind it.\n\n%3$s',
                    actor,
                    tr->>'relays_decision_of',
                    coalesce(payload->>'text',payload->>'reason'))
            END);
    END IF;
    PERFORM set_config('ticket_board.held_review_target','',true);
    PERFORM set_config('ticket_board.workflow_action',action,true);
    PERFORM set_config('ticket_board.workflow_actor',actor,true);
    UPDATE ticket_board.tickets SET state=tr->>'to',
        assignee=coalesce(nullif(payload->>'assignee',''),assignee),
        commit_hash=coalesce(payload->>'commit_hash',commit_hash)
        WHERE tickets.id=t.id;
    PERFORM set_config('ticket_board.workflow_action','',true);
    PERFORM set_config('ticket_board.workflow_actor','',true);
    handoff:=nullif(current_setting('ticket_board.held_review_target',true),'');
    PERFORM set_config('ticket_board.held_review_target','',true);
    IF handoff IS NOT NULL THEN
        UPDATE ticket_board.ticket_notification_state SET awaiting_role=handoff, awaiting_since_at=clock_timestamp(),
            last_activity_at=clock_timestamp(), nudge_count=0 WHERE ticket_id=t.id;
        PERFORM ticket_board.enqueue_awaiting_role_handoff(t.id);
    END IF;
END;
$$;

COMMIT;
