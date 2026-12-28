-- SYRD-1231: the Detective, an optional role that judges what a test batch left over.
--
--   * a role holding the one capability `test_batch` judges a batch's failures, files a ticket for each cause
--     (file_test_batch_ticket) and records the result of a batch that is to be judged. Nothing else is open to it;
--   * a batch that ends as `to_judge` is handed to it once, for all of its failures, or to the Director where no Detective
--     runs. The listener hands it over again when its session was lost, and to the Director when it does not finish;
--   * a repair goes to the implementer whose commit broke it, before what else waits for that implementer
--     (first_in_queue). schema.sql carries the same.
BEGIN;

-- Tickets that are taken before the others that wait for the same implementer, whatever their number. Work under way is
-- never interrupted for one. The row stays with the ticket, so one that comes back from review is still first.
CREATE TABLE IF NOT EXISTS ticket_board.first_in_queue (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    placed_by text NOT NULL,
    placed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON ticket_board.first_in_queue FROM PUBLIC;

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
 -- it never takes the slot back from the work handed over. Work past
 -- implementation that holds its author comes first, as it always did; among
 -- implementation work the ticket already active (ticket_board.serial_focus)
 -- keeps the slot while it still qualifies, so work routed later, or unblocked
 -- later, never takes it from work under way; otherwise the lowest ticket
 -- number, which is the queue's stated order. SYRD-1231: a repair of what a
 -- test batch found (first_in_queue) comes before the other waiting tickets.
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
   FROM doc, jsonb_array_elements(doc.cfg->'stages') x)
 SELECT t.id FROM ticket_board.tickets t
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
 ORDER BY s.kind='implementation', f.ticket_id IS NULL, NOT EXISTS (SELECT FROM ticket_board.first_in_queue p WHERE p.ticket_id = t.id), t.ticket_number LIMIT 1) END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.serial_queue()
RETURNS TABLE(implementer text, ticket_id text, state text, queue_position integer, active boolean,
              waiting_on text[], active_ticket text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    -- SYRD-568: each implementer's assigned implementation work, in the order
    -- it will be taken: the active ticket first; then the tickets that can
    -- start, first_in_queue before the others (SYRD-1231) and then lowest
    -- number first, the order settle_serial_focus activates them in; then the blocked ones, with what they wait on. Work
    -- already past implementation that still holds its author is listed as
    -- that author's active ticket. Read-only, and empty on a board without a
    -- declared workflow.
    -- Each implementer's slot is asked for once (MATERIALIZED: inlined, it was
    -- asked again for every ticket the join below looks at, which took the
    -- board snapshot from milliseconds to seconds), and so are the stage kinds.
    WITH implementation_stages AS MATERIALIZED (
        SELECT x->>'name' AS name FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') x
        WHERE x->>'kind' = 'implementation'
    ), implementers AS MATERIALIZED (
        -- From the document, not workflow_stages: a ticket read must never wait
        -- on the stage table, which a workflow preview holds exclusively while
        -- it waits for tickets (SYRD-572).
        SELECT DISTINCT btrim(lower(owner)) AS name
        FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') x,
             jsonb_array_elements_text(x->'owners') AS owner
        WHERE x->>'kind' = 'implementation'
    ), held AS MATERIALIZED (
        SELECT i.name, ticket_board.ticket_current_reserved_ticket(i.name) AS ticket FROM implementers i
    ), queued AS (
        SELECT h.name, h.ticket, t.id, t.state, t.ticket_number, t.id IS NOT DISTINCT FROM h.ticket AS active,
               coalesce((SELECT array_agg(b.blocker_ticket_id ORDER BY b.position)
                         FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved),
                        ARRAY[]::text[]) AS waiting_on,
               NOT EXISTS (SELECT FROM ticket_board.first_in_queue p WHERE p.ticket_id = t.id) AS in_turn
        FROM held h
        JOIN ticket_board.tickets t
          ON t.id = h.ticket
          OR (t.assignee = h.name AND NOT t.manually_controlled
              AND t.state IN (SELECT s.name FROM implementation_stages s))
    )
    SELECT q.name, q.id, q.state,
           (row_number() OVER (PARTITION BY q.name
                               ORDER BY q.active DESC, cardinality(q.waiting_on) > 0, q.in_turn, q.ticket_number))::integer,
           q.active, q.waiting_on, coalesce(q.ticket, '')
    FROM queued q
    ORDER BY q.name, 4;
$$;

-- What the pull queue is, read from the same predicates the claim uses:
-- admitted work with who may take it (anyone, or the one author it waits
-- for), and work currently held because it was pulled.
CREATE OR REPLACE FUNCTION ticket_board.pull_queue_status()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN ticket_board.declared_scheduling() IS NULL THEN jsonb_build_object('enabled', false)
    ELSE jsonb_build_object(
        'enabled', true,
        'ready_work', coalesce((SELECT jsonb_agg(jsonb_build_object(
                'id', t.id, 'title', t.title,
                'priority', coalesce((t.workflow_flags->>'priority')::int, 0),
                'ready_since', ns.entered_current_state_at,
                'waiting_for', nullif(btrim(t.queued_for_assignee), ''),
                'behind', nullif(btrim(t.queued_behind_ticket), ''),
                'claimable', NOT t.parked AND NOT t.manually_controlled
                             AND NOT ticket_board.ticket_has_unresolved_blockers(t.id)
                             AND coalesce(btrim(ns.awaiting_role), '') = '')
              ORDER BY (nullif(btrim(t.queued_for_assignee), '') IS NULL), NOT EXISTS (SELECT FROM ticket_board.first_in_queue p WHERE p.ticket_id = t.id), coalesce((t.workflow_flags->>'priority')::int, 0) DESC,
                       ns.entered_current_state_at, t.ticket_number)
            FROM ticket_board.tickets t JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
            WHERE t.state = ticket_board.declared_scheduling()->>'ready_stage'), '[]'::jsonb),
        'claimed', coalesce((SELECT jsonb_agg(jsonb_build_object('id', t.id, 'role', c.role, 'via', c.via,
                                                              'claimed_at', c.claimed_at) ORDER BY c.claimed_at)
            FROM ticket_board.tickets t
            JOIN LATERAL (SELECT * FROM ticket_board.pull_claims pc WHERE pc.ticket_id = t.id ORDER BY pc.id DESC LIMIT 1) c ON true
            WHERE ticket_board.declared_stage_kind(t.state) = 'implementation' AND t.assignee = c.role), '[]'::jsonb))
    END;
$$;

-- Claim the next ready ticket for p_role, atomically. Idempotent: a role that
-- already holds work gets that ticket back and nothing changes.
CREATE OR REPLACE FUNCTION ticket_board.claim_ready_ticket(p_role text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE cfg jsonb:=ticket_board.declared_workflow(); policy jsonb:=ticket_board.declared_scheduling(); caller text:=ticket_board.current_actor_role();
    tr jsonb; held text; candidate record; via text; refusal text; tried text[]:='{}';
BEGIN
    IF caller='ticket_board_service' THEN
        -- A worker claims only for itself: its role is the process-bound caller.
        IF p_role IS DISTINCT FROM ticket_board.current_app_actor() THEN
            RAISE EXCEPTION 'a worker can claim only for itself' USING ERRCODE='42501'; END IF;
        via:='self';
    ELSIF caller='ticket_board_listener' THEN
        via:='listener';
    ELSE
        RAISE EXCEPTION 'claim requires the board service or listener' USING ERRCODE='42501';
    END IF;
    IF policy IS NULL THEN RAISE EXCEPTION 'this workflow does not use pull scheduling'; END IF;
    SELECT x INTO tr FROM ticket_board.scheduling_claim_transitions(cfg) x WHERE ticket_board.transition_allows_actor(cfg, x, p_role);
    IF tr IS NULL OR NOT EXISTS (SELECT FROM ticket_board.workflow_roles r WHERE r.name=p_role AND (r.definition->>'active')::boolean) THEN
        RAISE EXCEPTION 'role % cannot claim ready work', p_role USING ERRCODE='42501'; END IF;
    PERFORM pg_advisory_xact_lock(ticket_board.implementer_assignment_lock_key(p_role));
    held:=ticket_board.ticket_current_reserved_ticket(p_role);
    IF held IS NOT NULL THEN
        RETURN jsonb_build_object('claimed', false, 'ticket', held, 'reason', 'holding');
    END IF;
    -- SYRD-628: the claimant's provider cohort is at its ceiling. Not a
    -- failure, and not idle capacity: the other cohorts keep pulling.
    refusal:=ticket_board.cohort_claim_refusal(p_role);
    IF refusal IS NOT NULL THEN
        RETURN jsonb_build_object('claimed', false, 'ticket', NULL, 'reason', 'ceiling', 'detail', refusal);
    END IF;
    -- One candidate at a time (SYRD-628). A FOR loop over this query fetches
    -- rows in batches, so FOR UPDATE locked every ready ticket at once and a
    -- worker claiming at the same moment skipped them all: "nothing ready"
    -- with work waiting.
    LOOP
        SELECT t.id INTO candidate FROM ticket_board.tickets t JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id=t.id
        WHERE ticket_board.ticket_ready_for_pull(t.id, p_role) AND t.id <> ALL (tried)
        ORDER BY (coalesce(btrim(t.queued_for_assignee),'')=p_role) DESC,
                 NOT EXISTS (SELECT FROM ticket_board.first_in_queue p WHERE p.ticket_id = t.id),  -- SYRD-1231
                 coalesce((t.workflow_flags->>'priority')::int, 0) DESC,
                 ns.entered_current_state_at, t.ticket_number
        LIMIT 1
        FOR UPDATE OF t SKIP LOCKED;
        EXIT WHEN candidate.id IS NULL;
        tried := tried || candidate.id;
        BEGIN
            PERFORM set_config('ticket_board.workflow_action', tr->>'action', true);
            PERFORM set_config('ticket_board.workflow_actor', p_role, true);
            UPDATE ticket_board.tickets SET state=tr->>'to', assignee=p_role, queued_for_assignee='', queued_behind_ticket=''
             WHERE id=candidate.id;
            PERFORM set_config('ticket_board.workflow_action', '', true);
            PERFORM set_config('ticket_board.workflow_actor', '', true);
            IF (SELECT state FROM ticket_board.tickets WHERE id=candidate.id) IS DISTINCT FROM tr->>'to' THEN
                RAISE EXCEPTION 'claim diverted';
            END IF;
            INSERT INTO ticket_board.pull_claims(ticket_id, role, via) VALUES (candidate.id, p_role, via);
            RETURN jsonb_build_object('claimed', true, 'ticket', candidate.id, 'via', via);
        EXCEPTION WHEN OTHERS THEN
            -- A gate or rule refused this one; it stays where it was, and the next is tried.
            PERFORM set_config('ticket_board.workflow_action', '', true);
            PERFORM set_config('ticket_board.workflow_actor', '', true);
        END;
    END LOOP;
    RETURN jsonb_build_object('claimed', false, 'ticket', NULL, 'reason', 'nothing ready');
END;
$$;

-- Who has what a batch left over to judge, since when, how often it was handed over, and the Detective's last notice of it.
ALTER TABLE ticket_board.test_batches
    ADD COLUMN IF NOT EXISTS judge text,
    ADD COLUMN IF NOT EXISTS handed_at timestamptz,
    ADD COLUMN IF NOT EXISTS hand_offs integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS judge_notice bigint;

-- The tickets filed for what a batch left over: one for each cause.
CREATE TABLE IF NOT EXISTS ticket_board.test_batch_repairs (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    batch_id bigint NOT NULL REFERENCES ticket_board.test_batches(id) ON DELETE CASCADE,
    cause_ticket_id text REFERENCES ticket_board.tickets(id) ON DELETE SET NULL,
    cause_commit text CHECK (cause_commit ~ '^[0-9a-f]{7,40}$'),
    undo text NOT NULL DEFAULT '',  -- why undoing that commit is recommended to the Director; empty: it is not
    filed_by text NOT NULL,
    filed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS test_batch_repairs_batch ON ticket_board.test_batch_repairs (batch_id);
REVOKE ALL ON ticket_board.test_batch_repairs FROM PUBLIC;

-- The Detective in a workflow document: `test_batch` belongs to the role named detective, which holds nothing else, owns
-- no stage and makes no move (batch_detective.validate says the same).
CREATE OR REPLACE FUNCTION ticket_board.validate_detective_declaration(cfg jsonb)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE detective jsonb;
BEGIN
    IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'roles') r WHERE r->'capabilities' ? 'test_batch' AND r->>'name' <> 'detective') THEN
        RAISE EXCEPTION 'invalid detective role: test_batch belongs to the role named detective alone'; END IF;
    SELECT r INTO detective FROM jsonb_array_elements(cfg->'roles') r WHERE r->'capabilities' ? 'test_batch';
    IF detective IS NULL THEN
        RETURN;
    END IF;
    IF detective->'capabilities' <> '["test_batch"]'::jsonb OR detective->>'kind' <> 'support' THEN
        RAISE EXCEPTION 'invalid detective role: it is of kind support and its capabilities are exactly test_batch'; END IF;
    IF detective ? 'serial' AND (detective->>'serial')::boolean THEN
        RAISE EXCEPTION 'invalid detective role: detective never holds a serial slot'; END IF;
    IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') s
               WHERE s->'owners' ? 'detective' OR (s->'notify'->>'kind' = 'fixed_role' AND s->'notify'->>'role' = 'detective')) THEN
        RAISE EXCEPTION 'invalid detective role: detective owns no stage'; END IF;
    IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') t
               WHERE t->'actors' ? 'detective' OR t->>'relays_decision_of' = 'detective') THEN
        RAISE EXCEPTION 'invalid detective role: detective makes no move'; END IF;
    IF (detective->>'active')::boolean AND detective->>'target' IS NULL THEN
        RAISE EXCEPTION 'invalid detective role: an active detective needs a runtime and pane target to be told about a batch'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.validate_detective_declaration(jsonb) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.validate_declared_workflow(cfg jsonb)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE r jsonb; s jsonb; tr jsonb; f record; cursor_name text; visited text[];
    names text[]; role_names text[]; active_roles text[]; flag_names text[];
BEGIN
    IF cfg->>'schema' IS DISTINCT FROM 'switchyard.workflow.v1'
       OR jsonb_typeof(cfg->'roles') IS DISTINCT FROM 'array'
       OR jsonb_typeof(cfg->'stages') IS DISTINCT FROM 'array'
       OR jsonb_typeof(cfg->'transitions') IS DISTINCT FROM 'array'
       OR jsonb_typeof(cfg->'flags') IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'invalid workflow document';
    END IF;
    SELECT array_agg(x->>'name') INTO names FROM jsonb_array_elements(cfg->'stages') x;
    SELECT array_agg(x->>'name'), coalesce(array_agg(x->>'name') FILTER (WHERE (x->>'active')::boolean),ARRAY[]::text[])
      INTO role_names, active_roles FROM jsonb_array_elements(cfg->'roles') x;
    SELECT array_agg(key) INTO flag_names FROM jsonb_each(cfg->'flags');
    IF cardinality(names) IS NULL OR cardinality(role_names) IS NULL
       OR cardinality(names) <> (SELECT count(DISTINCT n) FROM unnest(names) n)
       OR cardinality(role_names) <> (SELECT count(DISTINCT n) FROM unnest(role_names) n)
       OR NOT ARRAY['director','user','unassigned']::text[] <@ role_names
       OR NOT coalesce('director' = ANY(active_roles),false) THEN RAISE EXCEPTION 'missing or duplicate identities'; END IF;
    IF NOT EXISTS (SELECT FROM jsonb_array_elements(cfg->'roles') x
        WHERE x->>'name'='director'
          AND x->'capabilities' ?& ticket_board.director_control_capabilities()) THEN
        RAISE EXCEPTION 'director must keep its control capabilities: %',
            (SELECT string_agg(c, ', ' ORDER BY c) FROM unnest(ticket_board.director_control_capabilities()) c
             WHERE NOT EXISTS (SELECT FROM jsonb_array_elements(cfg->'roles') x
                 WHERE x->>'name'='director' AND x->'capabilities' ? c));
    END IF;
    FOR r IN SELECT value FROM jsonb_array_elements(cfg->'roles') LOOP
        IF jsonb_typeof(r->'name') IS DISTINCT FROM 'string' OR jsonb_typeof(r->'label') IS DISTINCT FROM 'string' OR jsonb_typeof(r->'kind') IS DISTINCT FROM 'string' OR jsonb_typeof(r->'active') IS DISTINCT FROM 'boolean' OR jsonb_typeof(r->'capabilities') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'role fields must have explicit types'; END IF;
        IF NOT r ?& ARRAY['name','label','kind','active','capabilities']
           OR (r->>'name') !~ '^[a-z][a-z0-9_-]{0,63}$' OR btrim(r->>'label') = ''
           OR r->>'kind' NOT IN ('system','draft','implementer','reviewer','support','user','router')
           OR jsonb_typeof(r->'active') <> 'boolean' OR jsonb_typeof(r->'capabilities') <> 'array'
           OR EXISTS (SELECT FROM jsonb_array_elements_text(r->'capabilities') c WHERE c NOT IN
               ('create_ticket','file_bug','add_comment','edit_fields','await_role','clear_awaiting_role',
                'set_blockers','set_manually_controlled','crop_attachment','merge','dismiss_notification',
                'reassign','director_edit','request_publication','resolve_publication',
                'recover_stalled_ticket','router_assign','test_batch')) THEN
            RAISE EXCEPTION 'invalid role policy: %', r->>'name';
        END IF;
        IF (r->>'runtime' IS NULL) <> (r->>'target' IS NULL)
           OR (r->>'runtime' IS NOT NULL AND (r->>'runtime' NOT IN ('claude','claude-sdk','claude-glm','codex','agy','hermes','copilot')
               OR r->>'target' !~ '^[a-zA-Z0-9_-]+:[0-9]+\.[0-9]+$')) THEN
            RAISE EXCEPTION 'invalid runtime/target'; END IF;
        -- SYRD-135: absent is false. Only a real boolean may say otherwise, so
        -- a quoted "false" cannot read as a value and behave as its truthiness.
        IF r ? 'ephemeral' AND jsonb_typeof(r->'ephemeral') <> 'boolean' THEN
            RAISE EXCEPTION 'ephemeral must be a boolean: %', r->>'name'; END IF;
        -- SYRD-37: whether this role is handed one ticket at a time in the
        -- stages it owns. Same rule and same reason as `ephemeral`: absent is
        -- "unchanged", and only a real boolean may say otherwise.
        IF r ? 'serial' AND jsonb_typeof(r->'serial') <> 'boolean' THEN
            RAISE EXCEPTION 'serial must be a boolean: %', r->>'name'; END IF;
        -- SYRD-141: what a person reads on this role's pane. Optional; a
        -- non-empty single-line string when present, because a terminal
        -- renders it and a newline in a title is an instruction, not text.
        IF r ? 'presentation_label' AND (jsonb_typeof(r->'presentation_label') <> 'string'
            OR btrim(r->>'presentation_label') = '' OR r->>'presentation_label' LIKE E'%\n%') THEN
            RAISE EXCEPTION 'presentation_label must be non-empty single-line text: %', r->>'name'; END IF;
        -- SYRD-678: a draft role (a designer) may also implement, and nothing
        -- else may be combined; a routing scope names a declared gate flag and
        -- narrows Router's choice of an Implementation owner.
        IF r ? 'additional_kinds' AND (jsonb_typeof(r->'additional_kinds') <> 'array'
            OR jsonb_array_length(r->'additional_kinds') = 0
            OR EXISTS (SELECT FROM jsonb_array_elements(r->'additional_kinds') k WHERE jsonb_typeof(k) <> 'string')
            OR (SELECT count(DISTINCT k) FROM jsonb_array_elements_text(r->'additional_kinds') k) <> jsonb_array_length(r->'additional_kinds')
            OR r->>'kind' <> 'draft' OR r->'additional_kinds' <> '["implementer"]'::jsonb) THEN
            RAISE EXCEPTION 'invalid additional_kinds: only a draft role may also be an implementer: %', r->>'name'; END IF;
        IF r ? 'routing_scope' AND (jsonb_typeof(r->'routing_scope') <> 'object'
            OR (SELECT array_agg(k) FROM jsonb_object_keys(r->'routing_scope') k) <> ARRAY['flag']
            OR jsonb_typeof(r->'routing_scope'->'flag') <> 'string'
            OR cfg->'flags'->(r->'routing_scope'->>'flag')->>'kind' IS DISTINCT FROM 'gate'
            OR NOT ticket_board.role_has_kind(r, 'implementer')) THEN
            RAISE EXCEPTION 'invalid routing_scope: it names a declared gate flag, on a role that implements: %', r->>'name'; END IF;
    END LOOP;
    IF EXISTS (SELECT x->>'slot' FROM jsonb_array_elements(cfg->'roles') x
       WHERE x->>'slot' IS NOT NULL GROUP BY x->>'slot' HAVING count(*) > 1)
       OR EXISTS (SELECT FROM jsonb_array_elements(cfg->'roles') x WHERE x->>'slot' IS NOT NULL
          AND ((x->>'slot')::int NOT BETWEEN 0 AND 5 OR NOT (x->>'active')::boolean OR x->>'target' IS NULL)) THEN
        RAISE EXCEPTION 'invalid or duplicate visible slot'; END IF;
    FOR f IN SELECT * FROM jsonb_each(cfg->'flags') LOOP
        IF EXISTS (SELECT FROM pg_attribute WHERE attrelid='ticket_board.tickets'::regclass AND attname=f.key AND NOT attisdropped) AND f.key NOT IN ('needs_inspection','needs_audit','needs_user_signoff','inspector_signoff','audit_signoff','user_signoff') THEN RAISE EXCEPTION 'flag collides with protected ticket field'; END IF;
        IF jsonb_typeof(f.value->'kind') IS DISTINCT FROM 'string' THEN RAISE EXCEPTION 'flag kind must be explicit'; END IF;
        IF f.key IN ('needs_inspection','needs_audit','needs_user_signoff') AND f.value->>'kind'<>'gate' OR f.key IN ('inspector_signoff','audit_signoff','user_signoff') AND f.value->>'kind'<>'signoff' THEN RAISE EXCEPTION 'cannot change builtin flag kind'; END IF;
        IF f.key !~ '^[a-z][a-z0-9_]{0,63}$' OR f.value->>'kind' NOT IN ('gate','signoff')
           OR jsonb_typeof(f.value->'default') IS DISTINCT FROM 'boolean'
           OR (f.value->>'kind' = 'signoff' AND (f.value->>'default')::boolean) THEN
            RAISE EXCEPTION 'invalid flag policy'; END IF;
    END LOOP;
    IF cfg->'queue' IS NOT NULL AND cfg->'queue'<>'null'::jsonb AND NOT EXISTS (
        SELECT FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name'=cfg->'queue'->>'stage'
        AND x->>'kind' IN ('draft','system') AND x->>'gate' IS NULL AND NOT (x->>'terminal')::boolean
        AND (jsonb_array_length(x->'owners')=0 OR x->'owners' ? (cfg->'queue'->>'assignee'))
        AND (cfg->'queue'->>'assignee'='unassigned' OR cfg->'queue'->>'assignee'=ANY(active_roles))) THEN RAISE EXCEPTION 'invalid configured holding destination'; END IF;
    -- SYRD-276: how long an implementer stays reserved by work it has touched.
    -- Absent is 'review', the behaviour every tenant has always had.
    IF cfg ? 'reservation' AND (jsonb_typeof(cfg->'reservation') IS DISTINCT FROM 'string'
        OR cfg->>'reservation' NOT IN ('review','lifecycle')) THEN
        RAISE EXCEPTION 'invalid reservation policy'; END IF;
    IF (SELECT count(*) FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'kind'='implementation') <> 1 THEN
        RAISE EXCEPTION 'exactly one implementation stage required'; END IF;
    FOR s IN SELECT value FROM jsonb_array_elements(cfg->'stages') LOOP
        IF jsonb_typeof(s->'name') IS DISTINCT FROM 'string' OR jsonb_typeof(s->'label') IS DISTINCT FROM 'string' OR jsonb_typeof(s->'kind') IS DISTINCT FROM 'string' OR jsonb_typeof(s->'terminal') IS DISTINCT FROM 'boolean' OR jsonb_typeof(s->'owners') IS DISTINCT FROM 'array' OR jsonb_typeof(s->'notify') IS DISTINCT FROM 'object' OR jsonb_typeof(s->'notify'->'kind') IS DISTINCT FROM 'string' THEN RAISE EXCEPTION 'stage fields must have explicit types'; END IF;
        IF NOT s ?& ARRAY['name','label','owners','kind','gate','skip_to','signoff','terminal','notify']
           OR s->>'name' !~ '^[a-z][a-z0-9_]{0,63}$' OR btrim(s->>'label') = ''
           OR s->>'kind' NOT IN ('draft','implementation','review','system')
           OR jsonb_typeof(s->'terminal') <> 'boolean' OR jsonb_typeof(s->'owners') <> 'array'
           OR NOT ARRAY(SELECT jsonb_array_elements_text(s->'owners')) <@ active_roles THEN
            RAISE EXCEPTION 'invalid stage/owner policy: %', s->>'name'; END IF;
        IF s->>'gate' IS NOT NULL AND (NOT coalesce(s->>'gate'=ANY(flag_names),false) OR cfg->'flags'->(s->>'gate')->>'kind' <> 'gate')
           OR s->>'signoff' IS NOT NULL AND (NOT coalesce(s->>'signoff'=ANY(flag_names),false) OR cfg->'flags'->(s->>'signoff')->>'kind' <> 'signoff')
           OR (s->>'gate' IS NULL) <> (s->>'skip_to' IS NULL) THEN
            RAISE EXCEPTION 'invalid gate/signoff'; END IF;
        IF s->>'kind'='implementation' AND (jsonb_array_length(s->'owners')=0 OR EXISTS (
            SELECT FROM jsonb_array_elements(cfg->'roles') x WHERE (s->'owners') ? (x->>'name') AND NOT ticket_board.role_has_kind(x, 'implementer'))) THEN
            RAISE EXCEPTION 'implementation owner must be implementer'; END IF;
        IF NOT (s->'notify') ?& ARRAY['kind','role'] OR s->'notify'->>'kind' NOT IN ('none','assignee','fixed_role','stage_owner_fallback')
           OR (s->'notify'->>'kind'='fixed_role' AND NOT coalesce(s->'notify'->>'role'=ANY(active_roles),false))
           OR (s->'notify'->>'kind'<>'fixed_role' AND s->'notify'->>'role' IS NOT NULL) THEN
            RAISE EXCEPTION 'notification routing or silence must be explicit'; END IF;
        IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'roles') x WHERE x->>'target' IS NULL AND
          ((s->'notify'->>'kind'='fixed_role' AND x->>'name'=s->'notify'->>'role') OR
           (s->'notify'->>'kind' IN ('assignee','stage_owner_fallback') AND s->'owners' ? (x->>'name')))) THEN
            RAISE EXCEPTION 'notifying roles require a pane target'; END IF;
        visited := ARRAY[]::text[]; cursor_name := s->>'name';
        LOOP
            IF cursor_name=ANY(visited) OR NOT cursor_name=ANY(names) THEN RAISE EXCEPTION 'gate skip cycle or missing stage'; END IF;
            visited := visited || cursor_name;
            SELECT x->>'skip_to' INTO cursor_name FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name'=cursor_name;
            EXIT WHEN cursor_name IS NULL;
        END LOOP;
    END LOOP;
    FOR tr IN SELECT value FROM jsonb_array_elements(cfg->'transitions') LOOP
        IF EXISTS (SELECT FROM unnest(ARRAY['from','to','action','label','primitive']) k WHERE jsonb_typeof(tr->k) IS DISTINCT FROM 'string') OR EXISTS (SELECT FROM unnest(ARRAY['owner_scoped','require_commit','require_reason','allow_no_code']) k WHERE jsonb_typeof(tr->k) IS DISTINCT FROM 'boolean') OR jsonb_typeof(tr->'clear_signoffs') IS DISTINCT FROM 'array' OR jsonb_typeof(tr->'actors') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'transition fields must have explicit types'; END IF;
        IF NOT tr ?& ARRAY['from','to','action','label','primitive','actors','owner_scoped','require_commit','require_reason','clear_signoffs']
           OR NOT tr->>'from'=ANY(names) OR NOT tr->>'to'=ANY(names) OR tr->>'from'=tr->>'to'
           OR tr->>'action' !~ '^[a-z][a-z0-9_]{0,63}$' OR btrim(tr->>'label')=''
           OR tr->>'primitive' NOT IN ('move','approve','return','reopen')
           OR jsonb_typeof(tr->'actors') <> 'array' OR jsonb_array_length(tr->'actors')=0
           OR NOT ARRAY(SELECT jsonb_array_elements_text(tr->'actors')) <@ active_roles
           OR jsonb_typeof(tr->'owner_scoped') <> 'boolean'
           OR jsonb_typeof(tr->'require_commit') <> 'boolean'
           OR jsonb_typeof(tr->'require_reason') <> 'boolean' THEN RAISE EXCEPTION 'invalid transition policy'; END IF;
        SELECT x INTO s FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name'=tr->>'from';
        IF (s->>'terminal')::boolean AND tr->>'primitive'<>'reopen' THEN RAISE EXCEPTION 'terminal exit requires reopen'; END IF;
        IF tr->>'primitive'='approve' AND s->>'signoff' IS NULL THEN RAISE EXCEPTION 'approval requires signoff'; END IF;
        SELECT x INTO s FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name'=tr->>'to';
        -- SYRD-567: or a review hands work back to the non-review stage that
        -- submits into it (a design review returning a spec to its designer).
        -- workflow_config._review_hands_back is the same rule.
        -- SYRD-719: or Audit returns a documentation-only finding, out of a stage
        -- its kick-back leaves, to the Documentation stage
        -- (documentation_gate.audit_documentation_return is the same rule).
        IF tr->>'primitive'='return' AND s->>'kind'<>'implementation'
           AND NOT (EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name'=tr->>'from' AND x->>'kind'='review')
                    AND s->>'kind'<>'review'
                    AND EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') m
                                WHERE m->>'from'=tr->>'to' AND m->>'to'=tr->>'from' AND m->>'primitive' IN ('move','approve')))
           AND NOT (tr->>'action'='audit_documentation_kick_back' AND tr->>'to'='documentation'
                    AND s->>'kind'='review' AND s->>'gate'='needs_documentation'
                    AND EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') m
                                WHERE m->>'from'=tr->>'from' AND m->>'action'='audit_kick_back' AND m->>'primitive'='return'))
        THEN RAISE EXCEPTION 'return must target implementation'; END IF;
        IF (tr->>'allow_no_code')::boolean AND ((tr->>'require_commit')::boolean OR NOT (tr->>'require_reason')::boolean OR NOT EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name'=tr->>'from' AND x->>'kind'='implementation')) THEN RAISE EXCEPTION 'invalid no-code transition policy'; END IF;
        IF EXISTS (SELECT FROM jsonb_array_elements_text(tr->'clear_signoffs') x
            WHERE cfg->'flags'->x->>'kind' IS DISTINCT FROM 'signoff') THEN RAISE EXCEPTION 'invalid signoff reset'; END IF;
        -- SYRD-214: a transition may record a decision its actor did not make,
        -- for a role that reached its verdict off the board. Absent means the
        -- ordinary case: the actor's own decision, which is every transition
        -- that predates relaying.
        --
        -- SYRD-217 widened this from "returns only". Refusing to relay the
        -- User's acceptance did not stop the acceptance being acted on; it
        -- pushed it into a narrated override, where the destination is
        -- whatever the controller types and no gate is checked at all. The
        -- fence that replaces it is tighter where it matters: a relay must
        -- mirror a move the relayed role can itself make out of this stage --
        -- same primitive, same destination, same sign-off clearing -- so it is
        -- that role's own step under another hand, never a route the role does
        -- not have. An approval additionally names what it accepts and may not
        -- be the move that ends the ticket.
        IF jsonb_typeof(tr->'relays_decision_of') IS NOT NULL
           AND jsonb_typeof(tr->'relays_decision_of') <> 'null' THEN
            IF jsonb_typeof(tr->'relays_decision_of') <> 'string'
               OR NOT coalesce(tr->>'relays_decision_of'=ANY(role_names),false)
               OR tr->>'primitive' NOT IN ('return','approve')
               OR NOT (tr->>'require_reason')::boolean
               OR tr->'actors' ? (tr->>'relays_decision_of')
               OR (tr->>'owner_scoped')::boolean
               OR NOT EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') m
                   WHERE m->>'from'=tr->>'from' AND m->>'primitive'=tr->>'primitive'
                     AND m->'actors' ? (tr->>'relays_decision_of'))
               OR EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') m
                   WHERE m->>'from'=tr->>'from' AND m->>'primitive'=tr->>'primitive'
                     AND m->'actors' ? (tr->>'relays_decision_of')
                     AND (m->>'to' IS DISTINCT FROM tr->>'to'
                          OR ticket_board.signoff_reset_key(m) IS DISTINCT FROM ticket_board.signoff_reset_key(tr)))
               -- An approval is relayed only for a role with no pane of its
               -- own -- a reviewer that can sign off for itself must -- it
               -- names what it accepts, and it may not end the ticket.
               -- Approvals only: applied to returns this would retroactively
               -- invalidate what pgu952 legitimately produced (SYRD-217).
               OR (tr->>'primitive'='approve'
                   AND ((SELECT pane->>'target' FROM jsonb_array_elements(cfg->'roles') pane
                          WHERE pane->>'name'=tr->>'relays_decision_of') IS NOT NULL
                        OR NOT (tr->>'require_commit')::boolean
                        OR coalesce((SELECT (x->>'terminal')::boolean FROM jsonb_array_elements(cfg->'stages') x
                                      WHERE x->>'name'=tr->>'to'),false))) THEN
                RAISE EXCEPTION 'invalid relayed decision policy: %', tr->>'action'; END IF;
        END IF;
    END LOOP;
    IF EXISTS (SELECT x->>'from',x->>'to',x->>'action' FROM jsonb_array_elements(cfg->'transitions') x
        GROUP BY 1,2,3 HAVING count(*)>1) THEN RAISE EXCEPTION 'duplicate transition'; END IF;
    FOR s IN SELECT value FROM jsonb_array_elements(cfg->'stages') LOOP
        IF NOT (s->>'terminal')::boolean THEN
            IF NOT EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') x WHERE x->>'from'=s->>'name')
              OR (s->>'kind'<>'draft' AND NOT EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') x WHERE x->>'to'=s->>'name')) THEN
                RAISE EXCEPTION 'stage lacks entry or exit: %', s->>'name'; END IF;
            IF NOT EXISTS (
                WITH RECURSIVE reachable(n) AS (
                    SELECT s->>'name' UNION
                    SELECT x->>'to' FROM reachable q, jsonb_array_elements(cfg->'transitions') x WHERE x->>'from'=q.n
                ) SELECT FROM reachable q, jsonb_array_elements(cfg->'stages') x WHERE x->>'name'=q.n AND (x->>'terminal')::boolean
            ) THEN RAISE EXCEPTION 'stage cannot reach a terminal: %', s->>'name'; END IF;
        END IF;
    END LOOP;
    -- Queue, defer, cancel and reopen are transitions, and their names belong to
    -- the tenant, so the floor is the shape they must leave behind rather than a
    -- list of actions to look for: a director that cannot leave a stage has lost
    -- control of every ticket sitting in it, whatever the document calls the
    -- move (SYRD-82).
    IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') x
        WHERE NOT (x->>'terminal')::boolean AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(cfg->'transitions') tx
            WHERE tx->>'from'=x->>'name' AND tx->'actors' ? 'director')) THEN
        RAISE EXCEPTION 'director must be able to move work out of every stage: %',
            (SELECT string_agg(x->>'name', ', ' ORDER BY x->>'name')
             FROM jsonb_array_elements(cfg->'stages') x
             WHERE NOT (x->>'terminal')::boolean AND NOT EXISTS (
                 SELECT FROM jsonb_array_elements(cfg->'transitions') tx
                 WHERE tx->>'from'=x->>'name' AND tx->'actors' ? 'director'));
    END IF;
    IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') x
        WHERE (x->>'terminal')::boolean AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(cfg->'transitions') tx
            WHERE tx->>'from'=x->>'name' AND tx->>'primitive'='reopen' AND tx->'actors' ? 'director')) THEN
        RAISE EXCEPTION 'director must be able to reopen every terminal stage: %',
            (SELECT string_agg(x->>'name', ', ' ORDER BY x->>'name')
             FROM jsonb_array_elements(cfg->'stages') x
             WHERE (x->>'terminal')::boolean AND NOT EXISTS (
                 SELECT FROM jsonb_array_elements(cfg->'transitions') tx
                 WHERE tx->>'from'=x->>'name' AND tx->>'primitive'='reopen' AND tx->'actors' ? 'director'));
    END IF;
    -- The half of the floor that is a prohibition. An `approve` transition is
    -- what writes its source stage's sign-off flag, so listing the director
    -- among its actors is how a document would hand the controller the power to
    -- approve the work it directs.
    --
    -- SYRD-217 narrows this by exactly one case, and that is a weakening of
    -- SYRD-82's floor, said plainly. A relayed approval writes somebody else's
    -- sign-off rather than the director's, and the relay fence above has
    -- already required it to mirror a move that role can make from that stage,
    -- to name the commit it accepts, to carry its reason, and to be relayable
    -- only for a role with no way to act for itself. The director still holds
    -- no approval of its own. What this cannot do is make the director
    -- truthful -- but nor could the narrated override it replaces, which
    -- named no commit and checked no gate.
    IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') x
        WHERE x->>'primitive'='approve' AND x->'actors' ? 'director'
          AND x->>'relays_decision_of' IS NULL) THEN
        RAISE EXCEPTION 'director must not be granted sign-off authority: %',
            (SELECT string_agg(x->>'action', ', ' ORDER BY x->>'action')
             FROM jsonb_array_elements(cfg->'transitions') x
             WHERE x->>'primitive'='approve' AND x->'actors' ? 'director'
               AND x->>'relays_decision_of' IS NULL);
    END IF;

    -- Somewhere to put work down, and a way to pick it back up. `cancel` leaves
    -- every stage, so a floor that only asked whether the director could leave
    -- was satisfied by a document that could only end work, never park it
    -- (SYRD-92).
    IF NOT EXISTS (
        SELECT FROM jsonb_array_elements(cfg->'stages') x
        WHERE NOT (x->>'terminal')::boolean
          AND jsonb_array_length(coalesce(x->'owners','[]'::jsonb))=0
          AND x->'notify'->>'kind'='none'
    ) THEN
        RAISE EXCEPTION 'workflow must keep a stage where deferred work can wait';
    END IF;
    IF EXISTS (
        SELECT FROM jsonb_array_elements(cfg->'stages') held
        WHERE NOT (held->>'terminal')::boolean
          AND NOT (jsonb_array_length(coalesce(held->'owners','[]'::jsonb))=0
                   AND held->'notify'->>'kind'='none')
          AND NOT EXISTS (
              SELECT FROM jsonb_array_elements(cfg->'transitions') t
              JOIN LATERAL jsonb_array_elements(cfg->'stages') dest ON dest->>'name'=t->>'to'
              WHERE t->>'from'=held->>'name' AND t->'actors' ? 'director'
                AND NOT (dest->>'terminal')::boolean
                AND jsonb_array_length(coalesce(dest->'owners','[]'::jsonb))=0
                AND dest->'notify'->>'kind'='none')
    ) THEN
        RAISE EXCEPTION 'director must be able to defer work out of every active stage';
    END IF;
    IF EXISTS (
        SELECT FROM jsonb_array_elements(cfg->'stages') parked
        WHERE NOT (parked->>'terminal')::boolean
          AND jsonb_array_length(coalesce(parked->'owners','[]'::jsonb))=0
          AND parked->'notify'->>'kind'='none'
          AND NOT EXISTS (
              SELECT FROM jsonb_array_elements(cfg->'transitions') t
              JOIN LATERAL jsonb_array_elements(cfg->'stages') dest ON dest->>'name'=t->>'to'
              WHERE t->>'from'=parked->>'name' AND t->'actors' ? 'director'
                AND NOT (dest->>'terminal')::boolean
                AND jsonb_array_length(coalesce(dest->'owners','[]'::jsonb))>0)
    ) THEN
        RAISE EXCEPTION 'deferred work must have an ordinary way back';
    END IF;
    -- SYRD-864: every move into done records the commit it closes on. A no-code completion (allow_no_code) and,
    -- on a board that declares the research stage, its close_on_finding close without one by design.
    IF EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') t
               WHERE t->>'to' = 'done' AND NOT (t->>'require_commit')::boolean
                 AND NOT coalesce((t->>'allow_no_code')::boolean, false)
                 AND NOT (t->>'action' = 'close_on_finding'
                          AND EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name' = 'research'))) THEN
        RAISE EXCEPTION 'a move into done must require the commit it closes on (require_commit): %',
            (SELECT string_agg(format('%s (%s -> done)', t->>'action', t->>'from'), ', ')
               FROM jsonb_array_elements(cfg->'transitions') t
              WHERE t->>'to' = 'done' AND NOT (t->>'require_commit')::boolean
                AND NOT coalesce((t->>'allow_no_code')::boolean, false)
                AND NOT (t->>'action' = 'close_on_finding'
                         AND EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'name' = 'research')));
    END IF;
    PERFORM ticket_board.validate_router_declaration(cfg);  -- SYRD-599
    PERFORM ticket_board.validate_detective_declaration(cfg);  -- SYRD-1231
    PERFORM ticket_board.validate_review_scopes(cfg);  -- SYRD-1020
    PERFORM ticket_board.validate_role_fallbacks(cfg);  -- SYRD-1025
END;
$$;

-- The active Detective's name, or NULL.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_detective()
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT r.name FROM ticket_board.workflow_roles r
     WHERE (r.definition->>'active')::boolean AND r.definition->'capabilities' ? 'test_batch' LIMIT 1;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_detective() FROM PUBLIC;

-- Whether it runs, as router_available asks of the Router.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_detective_available()
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.role_runtime_assignments a
                     JOIN ticket_board.workflow_roles r ON r.name = a.role
                    WHERE a.role = ticket_board.test_batch_detective()
                      AND ticket_board.role_allows_runtime(r.definition, a.runtime)
                      AND r.definition->>'target' = a.actual_target);
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_detective_available() FROM PUBLIC;

-- Who writes the record: the Director all of it, the program the run, and the Detective the judgment. A batch's result is
-- the run's while the batch runs, and the judgment's when it is to be judged (finish_test_batch).
CREATE OR REPLACE FUNCTION ticket_board.test_batch_writer(p_part text)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE actor text;
BEGIN
    IF p_part IN ('run', 'result')
       AND coalesce(nullif(nullif(current_setting('role', true), ''), 'none'), session_user) = 'ticket_board_listener' THEN
        RETURN 'the program';
    END IF;
    actor := ticket_board.current_app_actor();
    IF NOT ticket_board.actor_is_director(actor)
       AND NOT coalesce(p_part IN ('judgment', 'result') AND actor = ticket_board.test_batch_detective()
                        AND ticket_board.current_actor_role() = 'ticket_board_service', false) THEN
        RAISE EXCEPTION '% cannot write the % of a test batch: the record is the Director''s',
            coalesce(nullif(actor, ''), 'this caller'), p_part USING ERRCODE = '42501';
    END IF;
    RETURN actor;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_writer(text) FROM PUBLIC;

-- Whether a batch is this writer's to judge now. The Director's always is. The Detective's is only the one it was handed,
-- by its number, while that is to be judged and still its own: a write that comes late must not land on the next batch.
CREATE OR REPLACE FUNCTION ticket_board.require_judge_of_test_batch(p_actor text, p_batch bigint, b ticket_board.test_batches)
RETURNS void LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    IF ticket_board.actor_is_director(p_actor) THEN
        RETURN;
    ELSIF p_batch IS NULL THEN
        RAISE EXCEPTION 'name the test batch you were handed: --batch, with the number in its notice';
    ELSIF b.state = 'running' THEN
        RAISE EXCEPTION 'test batch % still runs: it is judged when it is to be judged', b.id;
    ELSIF b.state <> 'to_judge' THEN
        RAISE EXCEPTION 'test batch % is over: %. Stop: it is no longer yours', b.id,
            CASE b.state WHEN 'replaced' THEN format('batch %s replaced it', b.replaced_by) ELSE b.state END;
    ELSIF b.judge IS DISTINCT FROM p_actor THEN
        RAISE EXCEPTION 'test batch % is the Director''s now. Stop: it is no longer yours', b.id;
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.require_judge_of_test_batch(text, bigint, ticket_board.test_batches) FROM PUBLIC;

-- The tickets for what a batch left over, for the Director's one line: "PGU-7 (app, from PGU-3)".
CREATE OR REPLACE FUNCTION ticket_board.test_batch_repair_line(p_batch bigint)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT string_agg(t.id || ' (' || CASE WHEN t.assignee = 'unassigned' THEN coalesce(nullif(t.queued_for_assignee, ''), 'to route')
                                           ELSE t.assignee END || coalesce(', from ' || r.cause_ticket_id, '') || ')', ', ' ORDER BY t.ticket_number)
      FROM (SELECT DISTINCT f.ticket_id FROM ticket_board.test_batch_failures f
             WHERE f.batch_id = p_batch AND f.ticket_id IS NOT NULL) f
      JOIN ticket_board.tickets t ON t.id = f.ticket_id
      LEFT JOIN ticket_board.test_batch_repairs r ON r.ticket_id = t.id;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_repair_line(bigint) FROM PUBLIC;

-- Tell the Director what came of a batch somebody else finished: one line, of which a pane shows 200 characters.
CREATE OR REPLACE FUNCTION ticket_board.tell_test_batch_result(p_batch bigint)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    b ticket_board.test_batches;
    anchor text := ticket_board.director_notice_anchor();
    covered integer;
    undo text;
    said text;
    repairs text := ticket_board.test_batch_repair_line(p_batch);
BEGIN
    SELECT * INTO b FROM ticket_board.test_batches WHERE id = p_batch;
    IF anchor IS NULL OR b.state NOT IN ('passed', 'failed') THEN
        RETURN NULL;
    END IF;
    IF b.state = 'passed' THEN
        SELECT count(*) INTO covered FROM ticket_board.test_batch_tickets WHERE batch_id = b.id;
        said := format('TEST BATCH PASSED: %s is ready, the version to offer. Batch %s, %s ticket%s. %s',
                       left(b.commit_hash, 12), b.id, covered, CASE WHEN covered = 1 THEN '' ELSE 's' END,
                       CASE WHEN repairs IS NULL THEN 'Nothing to do.'
                            WHEN repairs LIKE '% (to route%' THEN 'Route the repair that has no implementer: ' || repairs
                            ELSE 'Filed: ' || repairs END);
    ELSE
        SELECT string_agg(format('%s of %s', left(r.cause_commit, 12), coalesce(r.cause_ticket_id, 'no ticket')), ', ' ORDER BY r.ticket_id)
          INTO undo FROM ticket_board.test_batch_repairs r WHERE r.batch_id = b.id AND r.undo <> '';
        said := CASE WHEN undo IS NOT NULL
                     THEN format('TEST BATCH FAILED: decide whether to undo %s, as recommended (`ticket-board-read batches`).', undo)
                     WHEN repairs LIKE '% (to route%'
                     THEN 'TEST BATCH FAILED: route the repair that has no implementer.'
                     ELSE 'TEST BATCH FAILED: nothing to do, unless a repair is to go to somebody else.' END
                || format(' Batch %s: %s', b.id, coalesce(repairs, 'no ticket'));
    END IF;
    RETURN ticket_board.enqueue_notification(anchor, 'ticket_update', 'director', left(said, 200),
        jsonb_build_object('kind', 'test_batch_result', 'reason', 'test_batch_result', 'id', anchor, 'target_role', 'director',
                           'batch', b.id, 'result', b.state),
        format('test_batch_result:%s', b.id));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.tell_test_batch_result(bigint) FROM PUBLIC;

-- Hand what a batch left over to who judges it: the Detective where one runs, else the Director, or the Director whatever
-- runs when p_why says why. One notice stands for a batch. The Director who recorded the batch is not told of it.
CREATE OR REPLACE FUNCTION ticket_board.hand_over_test_batch(p_batch bigint, p_by text, p_why text)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    who text := CASE WHEN p_why IS NULL AND ticket_board.test_batch_detective_available()
                     THEN ticket_board.test_batch_detective() ELSE 'director' END;
    b ticket_board.test_batches;
    anchor text := ticket_board.director_notice_anchor();
    names text[];
    notice bigint;
BEGIN
    UPDATE ticket_board.test_batches
       SET handed_at = CASE WHEN judge IS DISTINCT FROM who OR hand_offs = 0 THEN clock_timestamp() ELSE handed_at END,
           hand_offs = CASE WHEN judge IS DISTINCT FROM who THEN 0 ELSE hand_offs END + (anchor IS NOT NULL)::integer, judge = who
     WHERE id = p_batch AND state = 'to_judge' RETURNING * INTO b;
    IF b.id IS NULL OR anchor IS NULL OR (who = 'director' AND ticket_board.actor_is_director(p_by)) THEN
        RETURN who;
    END IF;
    SELECT array_agg(f.suite ORDER BY f.suite) INTO names FROM ticket_board.test_batch_failures f
     WHERE f.batch_id = b.id AND f.fault IS NULL;
    IF who = 'director' THEN
        PERFORM ticket_board.enqueue_notification(anchor, 'ticket_update', 'director',
            left('TEST BATCH TO JUDGE: ' || coalesce(p_why || '. ', '')
                 || format('batch-judge what batch %s left over, batch-ticket for each cause, then batch-result (`ticket-board-read batches`). %s on %s: %s',
                           b.id, coalesce(cardinality(names), 0), left(b.commit_hash, 12), coalesce(array_to_string(names, ', '), 'all judged')), 200),
            jsonb_build_object('kind', 'test_batch_result', 'reason', 'test_batch_result', 'id', anchor,
                               'target_role', 'director', 'batch', b.id, 'result', 'to_judge'),
            format('test_batch_result:%s', b.id));
    ELSE
        notice := ticket_board.enqueue_notification(anchor, 'ticket_update', who,
            format('TEST BATCH TO JUDGE: batch %s on %s left over %s. Not judged yet: %s. Read `ticket-board-read batches`, judge each '
                   'with batch-judge, file one ticket for each cause with batch-ticket, then record the result with batch-result, '
                   'each with --batch %s.%s',
                   b.id, left(b.commit_hash, 12), (SELECT count(*) FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id),
                   coalesce(array_to_string(names, ', '), 'none, only the result is missing'), b.id,
                   CASE WHEN b.hand_offs > 1 THEN ' It was handed to you before: what the record says is judged or filed is done.' ELSE '' END),
            jsonb_build_object('kind', 'test_batch_judge', 'reason', 'test_batch_judge', 'id', anchor,
                               'target_role', who, 'batch', b.id, 'result', 'to_judge'),
            format('test_batch_judge:%s', b.id));
        UPDATE ticket_board.test_batches SET judge_notice = notice WHERE id = b.id;
    END IF;
    RETURN who;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.hand_over_test_batch(bigint, text, text) FROM PUBLIC;

-- The listener's look at a batch the Detective has, on every pass; p_idle_since is when its pane last ended a turn, NULL
-- while it works. Handed over again: its process is newer than the hand-off (a fallback, a restart), the notice was lost,
-- or its turn ended minutes ago with the batch not finished. To the Director: the role was turned off, four hand-offs
-- did not finish it, or three hours have passed, paused time not counted. So no batch is stuck with it.
CREATE OR REPLACE FUNCTION ticket_board.check_test_batch_hand_off(p_idle_since timestamptz)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    b ticket_board.test_batches;
    now_at timestamptz := clock_timestamp();
    sent timestamptz;
    why text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('check_test_batch_hand_off');
    SELECT * INTO b FROM ticket_board.test_batches WHERE state = 'to_judge' AND judge <> 'director';
    IF b.id IS NULL OR EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL)
       OR ticket_board.director_notice_anchor() IS NULL THEN  -- a notice hangs on a ticket: on a board with none it waits
        RETURN NULL;
    END IF;
    PERFORM FROM ticket_board.test_batch_state FOR UPDATE;
    SELECT * INTO b FROM ticket_board.test_batches WHERE id = b.id AND state = 'to_judge' AND judge <> 'director' FOR UPDATE;
    IF b.id IS NULL THEN
        RETURN NULL;
    END IF;
    IF ticket_board.test_batch_detective() IS DISTINCT FROM b.judge THEN
        why := 'the Detective is turned off';
    ELSIF b.hand_offs > 0 AND ticket_board.unpaused_since(b.handed_at, now_at) < now_at - interval '3 hours' THEN
        why := 'the Detective did not finish in 3 hours';
    ELSIF EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                   WHERE q.id = b.judge_notice AND q.dead_lettered_at IS NULL) THEN
        RETURN NULL;
    ELSE
        SELECT max(tr.ts) INTO sent FROM ticket_board.notification_trace tr
         WHERE tr.notification_id = b.judge_notice AND tr.event IN ('send', 'send_unconfirmed');
        IF sent IS NOT NULL
           AND NOT EXISTS (SELECT FROM ticket_board.role_runtime_assignments a WHERE a.role = b.judge AND a.registered_at > sent)
           AND NOT coalesce(p_idle_since > sent AND ticket_board.unpaused_since(p_idle_since, now_at) < now_at - interval '5 minutes', false) THEN
            RETURN NULL;
        END IF;
        IF b.hand_offs >= 4 THEN
            why := 'the Detective did not finish it';
        END IF;
    END IF;
    RETURN ticket_board.hand_over_test_batch(b.id, NULL, why);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.check_test_batch_hand_off(timestamptz) FROM PUBLIC;

-- File the ticket for one cause of what a batch left over. The suites are judged first, to one and the same commit; from
-- it the board finds the ticket that broke them, and gives the repair to the implementer of that one, before what else
-- waits for them. The finished ticket stays as it is. A cause with no ticket, or whose implementer is gone, goes where a new
-- ticket goes. p_undo: why the Director should undo the commit rather than wait for the repair.
CREATE OR REPLACE FUNCTION ticket_board.file_test_batch_ticket(p_batch bigint, p_suites text[], p_title text, p_body text,
    p_cause text, p_undo text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('judgment');
    b ticket_board.test_batches;
    suites text[] := ARRAY(SELECT DISTINCT btrim(s) FROM unnest(p_suites) s WHERE btrim(coalesce(s, '')) <> '' ORDER BY 1);
    cause text := nullif(upper(btrim(p_cause)), '');
    undo_reason text := coalesce(left(btrim(p_undo), 1000), '');
    title text := btrim(coalesce(p_title, ''));
    wrong text;
    broke text;
    found_cause text;
    owner text := '';
    pull text := ticket_board.declared_scheduling()->>'ready_stage';
    new_state text := 'analysis';
    new_id text;
    text_body text;
    now_at timestamptz;
BEGIN
    PERFORM FROM ticket_board.test_batch_state FOR UPDATE;
    SELECT * INTO b FROM ticket_board.test_batches WHERE CASE WHEN p_batch IS NULL THEN state <> 'replaced' ELSE id = p_batch END
     ORDER BY id DESC LIMIT 1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'there is no such test batch to file a ticket for'; END IF;
    PERFORM ticket_board.require_judge_of_test_batch(actor, p_batch, b);
    IF b.state IN ('passed', 'replaced') THEN
        RAISE EXCEPTION 'test batch % is over: %', b.id, b.state;
    END IF;
    IF title = '' OR btrim(coalesce(p_body, '')) = '' THEN
        RAISE EXCEPTION 'a repair ticket needs a title, and a text that says what is broken';
    END IF;
    IF cardinality(suites) = 0 THEN
        RAISE EXCEPTION 'name the suites this cause broke';
    END IF;
    PERFORM FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id ORDER BY f.suite FOR UPDATE;
    SELECT string_agg(s, ', ') INTO wrong FROM unnest(suites) s
     WHERE NOT EXISTS (SELECT FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id AND f.suite = s);
    IF wrong IS NOT NULL THEN RAISE EXCEPTION 'test batch % has no failure of %', b.id, wrong; END IF;
    SELECT string_agg(f.suite, ', ' ORDER BY f.suite) INTO wrong FROM ticket_board.test_batch_failures f
     WHERE f.batch_id = b.id AND f.suite = ANY (suites) AND f.fault IS NULL;
    IF wrong IS NOT NULL THEN RAISE EXCEPTION 'judge what is at fault first (batch-judge): %', wrong; END IF;
    SELECT string_agg(f.suite, ', ' ORDER BY f.suite) INTO wrong FROM ticket_board.test_batch_failures f
     WHERE f.batch_id = b.id AND f.suite = ANY (suites) AND f.fault = 'surroundings';
    IF wrong IS NOT NULL THEN RAISE EXCEPTION 'the surroundings were judged to be at fault, so there is nothing to repair here: %', wrong; END IF;
    SELECT string_agg(format('%s has %s', f.suite, f.ticket_id), ', ' ORDER BY f.suite) INTO wrong FROM ticket_board.test_batch_failures f
     WHERE f.batch_id = b.id AND f.suite = ANY (suites) AND f.ticket_id IS NOT NULL;
    IF wrong IS NOT NULL THEN RAISE EXCEPTION 'one ticket for each cause: %', wrong; END IF;
    IF (SELECT count(DISTINCT coalesce(f.judged_commit, '')) FROM ticket_board.test_batch_failures f
         WHERE f.batch_id = b.id AND f.suite = ANY (suites)) > 1 THEN
        RAISE EXCEPTION 'these suites were judged to be broken by different commits: file a ticket for each';
    END IF;
    SELECT max(f.judged_commit) INTO broke FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id AND f.suite = ANY (suites);
    IF broke IS NULL AND undo_reason <> '' THEN
        RAISE EXCEPTION 'no commit was judged to have broken this, so there is none to undo';
    END IF;

    -- The ticket behind the commit: one this batch covers, else the last one that records it.
    SELECT x.id INTO found_cause FROM (
        SELECT c.ticket_id AS id, 0 AS far, c.done_at AS at FROM ticket_board.test_batch_tickets c
         WHERE c.batch_id = b.id AND (starts_with(c.commit_hash, broke) OR starts_with(broke, c.commit_hash))
        UNION ALL
        SELECT t.id, 1, t.updated_at FROM ticket_board.tickets t
         WHERE length(coalesce(t.commit_hash, '')) >= 7
           AND (starts_with(lower(t.commit_hash), broke) OR starts_with(broke, lower(t.commit_hash)))) x
     ORDER BY x.far, x.at DESC NULLS LAST LIMIT 1;
    IF cause IS NOT NULL AND NOT EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = cause) THEN
        RAISE EXCEPTION 'ticket not found: %', cause;
    ELSIF cause IS NOT NULL AND found_cause <> cause THEN
        RAISE EXCEPTION '% is the commit of %, not of %', left(broke, 12), found_cause, cause;
    END IF;
    cause := coalesce(cause, found_cause);
    SELECT ns.last_implementer_assignee INTO owner FROM ticket_board.ticket_notification_state ns
     WHERE ns.ticket_id = cause AND ticket_board.ticket_is_implementer_assignee(ns.last_implementer_assignee);
    owner := coalesce(owner, '');
    IF owner <> '' THEN
        new_state := coalesce(pull, (SELECT s->>'name' FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') s
                                      WHERE s->>'kind' = 'implementation' LIMIT 1), 'in_progress');
    END IF;

    SELECT format(E'Found by test batch %s on %s%s.\n%s\n\n%s\n\nWhat the batch found:\n', b.id, b.commit_hash,
                  coalesce(', compared with ' || b.base_commit, ''),
                  CASE WHEN cause IS NOT NULL THEN format('Caused by %s%s.', cause, coalesce(', commit ' || broke, ''))
                       WHEN broke IS NOT NULL THEN format('Caused by commit %s, which no ticket records.', broke)
                       ELSE 'No commit is known to have caused it.' END, btrim(p_body))
           || string_agg(format('- %s: %s at fault%s%s', f.suite, f.fault,
                  coalesce('; runs: ' || (SELECT string_agg(format('%s@%s', r->>'outcome', left(r->>'commit', 12)), ', ' ORDER BY n)
                                            FROM jsonb_array_elements(f.runs) WITH ORDINALITY a(r, n)), ''),
                  CASE WHEN f.log <> '' THEN '; log: ' || f.log ELSE '' END), E'\n' ORDER BY f.suite)
      INTO text_body FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id AND f.suite = ANY (suites);
    IF undo_reason <> '' THEN
        text_body := text_body || format(E'\n\nUndoing the commit was recommended to the Director: %s', undo_reason);
    END IF;

    PERFORM ticket_board.lock_board_for_new_ticket(ARRAY[]::text[], CASE WHEN pull IS NULL THEN owner ELSE '' END);
    new_id := ticket_board.next_ticket_id();
    now_at := clock_timestamp();
    PERFORM set_config('ticket_board.new_ticket_placement', CASE WHEN owner = '' THEN 'default' ELSE '' END, true);
    INSERT INTO ticket_board.tickets (id, title, body, state, assignee, queued_for_assignee, needs_audit, created_text, updated_text,
                                      created_at, updated_at, source_json, source_file_name)
    VALUES (new_id, left(title, 300), text_body, new_state, CASE WHEN owner = '' OR pull IS NOT NULL THEN 'unassigned' ELSE owner END,
            CASE WHEN pull IS NOT NULL THEN owner ELSE '' END, true, ticket_board.utc_text(now_at), ticket_board.utc_text(now_at),
            now_at, now_at, jsonb_build_object('id', new_id, 'title', left(title, 300), 'state', new_state, 'assignee', owner, 'body', text_body,
                                               'comments', '[]'::jsonb, 'created', ticket_board.utc_text(now_at),
                                               'updated', ticket_board.utc_text(now_at)), new_id || '.json');  -- written anew below
    INSERT INTO ticket_board.first_in_queue (ticket_id, placed_by) VALUES (new_id, actor);
    INSERT INTO ticket_board.test_batch_repairs (ticket_id, batch_id, cause_ticket_id, cause_commit, undo, filed_by)
    VALUES (new_id, b.id, cause, broke, undo_reason, actor);
    UPDATE ticket_board.test_batch_failures SET ticket_id = new_id WHERE batch_id = b.id AND suite = ANY (suites);
    IF ticket_board.plan_policy() IS NOT NULL THEN
        INSERT INTO ticket_board.ticket_deliverables (ticket_id, unplanned_reason, set_by)
        VALUES (new_id, format('It repairs what test batch %s found%s.', b.id, coalesce(', caused by ' || cause, '')), actor)
        ON CONFLICT (ticket_id) DO NOTHING;
    END IF;
    PERFORM ticket_board.refresh_ticket_source_json(new_id);
    RETURN jsonb_build_object('ticket', new_id, 'batch', b.id);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text) FROM PUBLIC;

-- The open batch's result. Passed is refused while a failure is not judged, and when one is the fault of the product or
-- of a test: then it failed, and a later batch passes. A test that only fails now and then does not hold a batch back.
CREATE OR REPLACE FUNCTION ticket_board.finish_test_batch(p_batch bigint, p_state text, p_note text, p_log text)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('result');
    b ticket_board.test_batches := ticket_board.open_test_batch(p_batch);
    unjudged text;
    faulty text;
    untold text;
    judges boolean := coalesce(actor = ticket_board.test_batch_detective(), false);
BEGIN
    IF judges THEN
        PERFORM ticket_board.require_judge_of_test_batch(actor, p_batch, b);
    END IF;
    IF judges AND p_state = 'to_judge' THEN
        RAISE EXCEPTION '% records the result of a batch that is to be judged, and nothing else of a run', actor USING ERRCODE = '42501';
    END IF;
    IF p_state IS NULL OR p_state NOT IN ('passed', 'to_judge', 'failed') THEN
        RAISE EXCEPTION 'a test batch ends as passed, to_judge or failed';
    END IF;
    SELECT string_agg(suite, ', ' ORDER BY suite) FILTER (WHERE fault IS NULL),
           string_agg(suite, ', ' ORDER BY suite) FILTER (WHERE fault = 'product' OR (fault = 'test' AND NOT by_chance)),
           string_agg(suite, ', ' ORDER BY suite) FILTER (WHERE fault IN ('product', 'test') AND ticket_id IS NULL)
      INTO unjudged, faulty, untold FROM ticket_board.test_batch_failures WHERE batch_id = b.id;
    IF p_state = 'passed' AND unjudged IS NOT NULL THEN
        RAISE EXCEPTION 'test batch % cannot be recorded as passed: not judged: %', b.id, unjudged;
    ELSIF p_state = 'passed' AND faulty IS NOT NULL THEN
        RAISE EXCEPTION 'test batch % cannot be recorded as passed: the product or a test is at fault: %', b.id, faulty;
    ELSIF p_state = 'to_judge' AND unjudged IS NULL THEN
        RAISE EXCEPTION 'test batch % has no failure left to judge: record it as passed or failed', b.id;
    ELSIF judges AND unjudged IS NOT NULL THEN  -- the Director may give up on a batch; the Detective judges all of it
        RAISE EXCEPTION 'test batch % is not judged yet: %', b.id, unjudged;
    ELSIF judges AND untold IS NOT NULL THEN
        RAISE EXCEPTION 'test batch % has faults with no ticket (batch-ticket): %', b.id, untold;
    ELSIF judges AND p_state = 'failed' AND faulty IS NULL THEN
        RAISE EXCEPTION 'nothing test batch % left over is a fault that holds it back: record it as passed', b.id;
    END IF;
    UPDATE ticket_board.test_batches
       SET state = p_state, recorded_by = actor,
           finished_at = CASE WHEN p_state <> 'to_judge' THEN clock_timestamp() END,
           note = coalesce(nullif(left(btrim(p_note), 1000), ''), note), log = coalesce(nullif(left(btrim(p_log), 500), ''), log)
     WHERE id = b.id;
    IF p_state = 'to_judge' THEN
        PERFORM ticket_board.hand_over_test_batch(b.id, actor, NULL);
    ELSIF judges THEN
        PERFORM ticket_board.tell_test_batch_result(b.id);
    END IF;
    RETURN b.id;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.finish_test_batch(bigint, text, text, text) FROM PUBLIC;

-- What was judged of a failure. Once its ticket is filed the Detective changes neither the fault, the commit nor the
-- ticket: the ticket says what was judged, and is in the queue of who it names. The Director may correct it later.
-- What was judged of one failure: whose fault, whether the blamed commit is right, the ticket filed for it. p_commit is
-- 'same' (the blamed one), 'none', or the right one. A later call changes only what it gives, so the ticket can follow.
-- With no batch named, the latest that was not replaced; one that failed can still be judged, one that passed cannot.
CREATE OR REPLACE FUNCTION ticket_board.judge_test_batch_failure(p_batch bigint, p_suite text, p_fault text,
    p_commit text, p_by_chance boolean, p_ticket text, p_note text)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('judgment');
    b ticket_board.test_batches;
    f ticket_board.test_batch_failures;
    v_commit text := nullif(lower(btrim(p_commit)), '');
    v_ticket text := nullif(upper(btrim(p_ticket)), '');
    was ticket_board.test_batch_failures;
BEGIN
    PERFORM FROM ticket_board.test_batch_state FOR UPDATE;
    SELECT * INTO b FROM ticket_board.test_batches WHERE CASE WHEN p_batch IS NULL THEN state <> 'replaced' ELSE id = p_batch END
     ORDER BY id DESC LIMIT 1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'there is no such test batch to judge'; END IF;
    PERFORM ticket_board.require_judge_of_test_batch(actor, p_batch, b);
    IF b.state IN ('passed', 'replaced') THEN
        RAISE EXCEPTION 'test batch % is over: %', b.id, b.state;
    END IF;
    SELECT * INTO f FROM ticket_board.test_batch_failures WHERE batch_id = b.id AND suite = btrim(p_suite) FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'test batch % has no failure of %', b.id, p_suite; END IF;
    was := f;
    f.fault := coalesce(p_fault, f.fault);
    IF f.fault IS NULL THEN
        RAISE EXCEPTION 'say whose fault it is: product, test or surroundings';
    END IF;
    IF v_commit = 'same' AND f.blamed_commit IS NULL THEN
        RAISE EXCEPTION 'no commit was blamed for %: name one, or none', f.suite;
    ELSIF v_commit IS NULL AND f.commit_verdict IS NULL AND f.fault <> 'surroundings' AND f.blamed_commit IS NOT NULL THEN
        RAISE EXCEPTION '% was blamed for %: say whether that is right (same), another commit, or none',
            left(f.blamed_commit, 12), f.suite;
    END IF;
    IF v_commit IS NOT NULL OR f.commit_verdict IS NULL THEN
        f.judged_commit := CASE WHEN v_commit = 'same' THEN f.blamed_commit WHEN v_commit <> 'none' THEN v_commit END;
        f.commit_verdict := CASE WHEN f.judged_commit IS NULL THEN 'none'
                                 WHEN f.judged_commit = f.blamed_commit THEN 'confirmed' ELSE 'corrected' END;
    END IF;
    IF v_ticket IS NOT NULL AND NOT EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = v_ticket) THEN
        RAISE EXCEPTION 'ticket not found: %', v_ticket;
    END IF;
    IF was.ticket_id IS NOT NULL AND NOT ticket_board.actor_is_director(actor)
       AND (f.fault IS DISTINCT FROM was.fault OR f.judged_commit IS DISTINCT FROM was.judged_commit OR v_ticket <> was.ticket_id) THEN
        RAISE EXCEPTION '% has its ticket, %: only the Director changes what was judged now. Say what you found in the note',
            f.suite, was.ticket_id;
    END IF;
    UPDATE ticket_board.test_batch_failures
       SET fault = f.fault, commit_verdict = f.commit_verdict, judged_commit = f.judged_commit,
           by_chance = f.by_chance OR coalesce(p_by_chance, false), ticket_id = coalesce(v_ticket, f.ticket_id),
           judgment = coalesce(nullif(left(btrim(p_note), 1000), ''), f.judgment),
           judged_by = actor, judged_at = clock_timestamp()
     WHERE batch_id = b.id AND suite = f.suite;
    RETURN b.id;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.judge_test_batch_failure(bigint, text, text, text, boolean, text, text) FROM PUBLIC;

-- What the job of a batch found, all of it at once, and the one line the Director gets. Only a result that says it is
-- complete, with nothing left over, passes. A job that ended without one was cut short: that batch failed, and the same
-- commit is run once more, after the resume when work is paused. Cut short again, it is to be judged.
CREATE OR REPLACE FUNCTION ticket_board.record_test_batch_run(p_batch bigint, p_result jsonb)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    b ticket_board.test_batches;
    left_over jsonb := coalesce(nullif(p_result->'failures', 'null'::jsonb), '[]'::jsonb);
    complete boolean := coalesce(p_result->'complete' = 'true'::jsonb, false);
    names text[];
    f jsonb;
    ended text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_test_batch_run');
    b := ticket_board.open_test_batch(p_batch);
    IF NOT b.by_program OR b.state <> 'running' THEN
        RAISE EXCEPTION 'test batch % is not one the program runs now', b.id;
    END IF;
    IF NOT complete THEN
        IF NOT coalesce((SELECT p.cut_short AND p.commit_hash = b.commit_hash FROM ticket_board.test_batches p
                          WHERE p.id < b.id ORDER BY p.id DESC LIMIT 1), false) THEN
            PERFORM ticket_board.finish_test_batch(b.id, 'failed', p_result->>'note', p_result->>'log');
            UPDATE ticket_board.test_batches SET cut_short = true WHERE id = b.id;
            UPDATE ticket_board.test_batch_state
               SET asked_at = clock_timestamp(), asked_by = 'the program', asked_commit = b.commit_hash, asked_reason = b.reason,
                   asked_told_at = NULL
             WHERE asked_at IS NULL AND ticket_board.test_batch_runs(ticket_board.declared_workflow());
            RETURN 'cut_short';
        END IF;
        UPDATE ticket_board.test_batches SET cut_short = true WHERE id = b.id;
        left_over := jsonb_build_array(jsonb_build_object('suite', 'the whole run', 'finding', 'no_result',
            'log', p_result->'log', 'runs', jsonb_build_array(jsonb_build_object('commit', b.commit_hash, 'outcome', 'none'))));
    END IF;
    FOR f IN SELECT * FROM jsonb_array_elements(left_over) LOOP
        PERFORM ticket_board.record_test_batch_failure(b.id, f->>'suite', f->'runs', (f->>'by_chance')::boolean,
                                                       f->>'blamed', f->>'log');
        UPDATE ticket_board.test_batch_failures SET finding = f->>'finding', judgment = left(coalesce(f->>'why', ''), 1000)
         WHERE batch_id = b.id AND suite = btrim(f->>'suite');
        names := names || btrim(f->>'suite');
    END LOOP;
    UPDATE ticket_board.test_batches SET noise = coalesce(nullif(p_result->'noise', 'null'::jsonb), '[]'::jsonb) WHERE id = b.id;
    ended := CASE WHEN names IS NULL THEN 'passed' ELSE 'to_judge' END;
    PERFORM ticket_board.finish_test_batch(b.id, ended, p_result->>'note', p_result->>'log');
    IF ended = 'passed' THEN  -- one to be judged was handed over with its result
        PERFORM ticket_board.tell_test_batch_result(b.id);
    END IF;
    RETURN ended;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_test_batch_run(bigint, jsonb) FROM PUBLIC;

-- Whether a notice about a batch may still be delivered. One that is due: no batch was started since, and batch testing
-- is still on. A result: it still stands, and for one that passed no later one did. A run that cannot start: it still
-- waits, and still cannot. An offer of batch testing: it is still off.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN p_payload->>'reason' = 'test_batch_offer'
                THEN ticket_board.test_batch_every(ticket_board.declared_workflow()) IS NULL
                WHEN p_payload->>'reason' = 'test_batch_cannot'
                THEN EXISTS (SELECT FROM ticket_board.test_batch_state
                              WHERE asked_told_at = (p_payload->>'told_at')::timestamptz AND cannot IS NOT NULL)
                WHEN p_payload->>'result' = 'passed'
                THEN coalesce((ticket_board.last_passed_test_batch()).id = (p_payload->>'batch')::bigint, false)
                WHEN p_payload ? 'batch'
                THEN EXISTS (SELECT FROM ticket_board.test_batches
                              WHERE id = (p_payload->>'batch')::bigint AND state = p_payload->>'result'
                                AND (state <> 'to_judge' OR coalesce(judge, 'director') = p_payload->>'target_role'))
                ELSE EXISTS (SELECT FROM ticket_board.test_batch_state WHERE due_told_at = (p_payload->>'told_at')::timestamptz) END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_notice_is_current(jsonb) FROM PUBLIC;

-- One batch, with its tickets, its failures and the noise it sorted out.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_facts(b ticket_board.test_batches)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN b.id IS NOT NULL THEN jsonb_build_object(
        'id', b.id, 'commit', b.commit_hash, 'base', b.base_commit, 'reason', b.reason, 'state', b.state,
        'started_by', b.started_by, 'started_at', b.started_at, 'recorded_by', b.recorded_by,
        'finished_at', b.finished_at, 'note', b.note, 'log', b.log, 'replaced_by', b.replaced_by,
        'judge', b.judge, 'handed_at', b.handed_at, 'by_program', b.by_program, 'cut_short', b.cut_short, 'noise', b.noise,
        'tickets', coalesce((SELECT jsonb_agg(jsonb_build_object('id', c.ticket_id, 'commit', c.commit_hash,
                                                                 'done_at', c.done_at) ORDER BY c.done_at, c.ticket_id)
                               FROM ticket_board.test_batch_tickets c WHERE c.batch_id = b.id), '[]'::jsonb),
        'repairs', coalesce((SELECT jsonb_agg(jsonb_build_object(
                                 'ticket', r.ticket_id, 'title', t.title, 'state', t.state, 'assignee', t.assignee,
                                 'cause', r.cause_ticket_id, 'commit', r.cause_commit, 'undo', r.undo, 'filed_by', r.filed_by)
                                 ORDER BY t.ticket_number)
                               FROM ticket_board.test_batch_repairs r JOIN ticket_board.tickets t ON t.id = r.ticket_id
                              WHERE r.batch_id = b.id), '[]'::jsonb),
        'failures', coalesce((SELECT jsonb_agg(jsonb_build_object(
                                 'suite', f.suite, 'runs', f.runs, 'by_chance', f.by_chance, 'blamed', f.blamed_commit,
                                 'log', f.log, 'recorded_by', f.recorded_by, 'recorded_at', f.recorded_at,
                                 'finding', f.finding,
                                 'fault', f.fault, 'commit_verdict', f.commit_verdict, 'commit', f.judged_commit,
                                 'ticket', f.ticket_id, 'judgment', f.judgment, 'judged_by', f.judged_by,
                                 'judged_at', f.judged_at) ORDER BY f.suite)
                                FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id), '[]'::jsonb)) END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_facts(ticket_board.test_batches) FROM PUBLIC;

-- What the record knows of a suite before a batch: how it was judged in the batches before, and how often it was noise.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_suite_history(p_batch bigint, p_suite text)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce(jsonb_agg(h.was ORDER BY h.id DESC), '[]'::jsonb) FROM (
        SELECT b.id, jsonb_build_object('batch', b.id, 'commit', b.commit_hash, 'by_chance', f.by_chance, 'fault', f.fault,
                   'broke', f.judged_commit, 'ticket', f.ticket_id, 'ticket_state', t.state, 'judgment', f.judgment, 'noise', n.why) AS was
          FROM ticket_board.test_batches b
          LEFT JOIN ticket_board.test_batch_failures f ON f.batch_id = b.id AND f.suite = p_suite
          LEFT JOIN ticket_board.tickets t ON t.id = f.ticket_id
          LEFT JOIN LATERAL (SELECT x->>'why' AS why FROM jsonb_array_elements(b.noise) x WHERE x->>'suite' = p_suite LIMIT 1) n ON true
         WHERE b.id < p_batch AND (f.suite IS NOT NULL OR n.why IS NOT NULL)
         ORDER BY b.id DESC LIMIT 5) h;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_suite_history(bigint, text) FROM PUBLIC;

-- GET /api/test-batches: whether batch testing is on, whether a program runs the batches and why it cannot, a run that was
-- asked for, what is due, the open batch, the last that passed, what the next one would cover, every batch from the latest, and the
-- suites known to fail by chance.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_status()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT jsonb_build_object(
        'every', e.every, 'on_since', s.on_since, 'due_told_at', s.due_told_at,
        'runs', ticket_board.test_batch_runs(ticket_board.declared_workflow()), 'cannot', s.cannot,
        'asked', CASE WHEN s.asked_at IS NOT NULL THEN jsonb_build_object('commit', s.asked_commit, 'reason', s.asked_reason,
                                                                          'by', s.asked_by, 'at', s.asked_at) END,
        'due', coalesce(jsonb_array_length(w.started) >= e.every, false),
        'since_started', w.started, 'since_passed', w.passed,
        'last_passed', ticket_board.test_batch_facts(ticket_board.last_passed_test_batch()),
        'known', coalesce((SELECT jsonb_object_agg(f.suite, ticket_board.test_batch_suite_history(f.batch_id, f.suite))
                             FROM ticket_board.test_batches b JOIN ticket_board.test_batch_failures f ON f.batch_id = b.id
                            WHERE b.state IN ('running', 'to_judge')), '{}'::jsonb),
        'open', (SELECT ticket_board.test_batch_facts(b) FROM ticket_board.test_batches b
                  WHERE b.state IN ('running', 'to_judge')),
        'batches', coalesce((SELECT jsonb_agg(ticket_board.test_batch_facts(b) ORDER BY b.id DESC)
                               FROM (SELECT * FROM ticket_board.test_batches ORDER BY id DESC LIMIT 30) l
                               JOIN ticket_board.test_batches b ON b.id = l.id), '[]'::jsonb),
        'by_chance', coalesce((SELECT jsonb_agg(jsonb_build_object(
                                   'suite', c.suite, 'times', c.times, 'batch', c.batch_id, 'fault', c.fault,
                                   'ticket', c.ticket_id, 'ticket_state', t.state) ORDER BY c.suite)
                                 FROM (SELECT DISTINCT ON (f.suite) f.*, count(*) OVER (PARTITION BY f.suite) AS times
                                         FROM ticket_board.test_batch_failures f WHERE f.by_chance
                                        ORDER BY f.suite, f.batch_id DESC) c
                                 LEFT JOIN ticket_board.tickets t ON t.id = c.ticket_id), '[]'::jsonb))
      FROM ticket_board.test_batch_state s
      CROSS JOIN (SELECT ticket_board.test_batch_every(ticket_board.declared_workflow()) AS every) e
      CROSS JOIN (SELECT coalesce((SELECT jsonb_agg(p.ticket_id) FROM ticket_board.test_batch_pending('started') p),
                                  '[]'::jsonb) AS started,
                         coalesce((SELECT jsonb_agg(p.ticket_id) FROM ticket_board.test_batch_pending('passed') p),
                                  '[]'::jsonb) AS passed) w;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_status() FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT SELECT ON ticket_board.first_in_queue TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT SELECT ON ticket_board.first_in_queue TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION ticket_board.check_test_batch_hand_off(timestamptz) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
