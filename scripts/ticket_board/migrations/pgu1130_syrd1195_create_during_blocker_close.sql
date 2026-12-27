-- SYRD-1195: a ticket created (or a bug filed) while the blocker it names is being closed is handed over once.
--
-- create_ticket and file_bug set ticket_board.suppress_create_notify = 'on' whenever blocker_count > 0, even after
-- lock_board_for_new_ticket waited for every named blocker's close to commit. The INSERT trigger then skipped the
-- hand-over notice while apply_blockers inserted the blocker already resolved, leaving the new ticket active and
-- unannounced.
--
-- Both functions now check, after lock_board_for_new_ticket holds the table and blocker locks, whether at least one
-- named blocker will still be unresolved (an external ref or a local ticket not in done/cancelled). Only then is the
-- creation notice suppressed. schema.sql carries the same functions.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.create_ticket(
    title text,
    body text,
    initial_state text,
    assignee text,
    blocked_by text[],
    blocked_reason text,
    needs_user_signoff boolean,
    needs_audit boolean
)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    actor text;
    ticket_id text;
    normalized_state text := btrim(coalesce(initial_state, 'analysis'));
    normalized_assignee text := btrim(coalesce(assignee, 'unassigned'));
    normalized_parked boolean := false;
    blocker_count integer;
    created_at_value timestamptz := clock_timestamp();
    created_text_value text := ticket_board.utc_text(created_at_value);
BEGIN
    actor := ticket_board.require_actor(ARRAY['director', 'user'], 'create_ticket');
    IF normalized_assignee = '' THEN
        normalized_assignee := 'unassigned';
    END IF;
    IF NOT coalesce(needs_audit, true) AND ticket_board.current_app_actor() <> 'director' THEN
        RAISE EXCEPTION 'needs_audit can only be set to false by director' USING ERRCODE = '42501';
    END IF;
    IF btrim(coalesce(title, '')) = '' THEN
        RAISE EXCEPTION 'title must be non-empty';
    END IF;
    IF normalized_state = '' THEN
        normalized_state := 'analysis';
    END IF;
    IF normalized_state NOT IN ('draft', 'analysis', 'backlog') THEN
        RAISE EXCEPTION 'invalid create state: %; allowed: draft, analysis, backlog', normalized_state;
    END IF;
    IF NOT ticket_board.ticket_valid_assignee(normalized_assignee) THEN
        RAISE EXCEPTION 'invalid assignee: %', normalized_assignee;
    END IF;
    IF normalized_state = 'draft' AND normalized_assignee <> 'unassigned' THEN
        RAISE EXCEPTION 'draft tickets cannot be created with an assignee; release and route the draft instead';
    END IF;
    IF normalized_state = 'backlog' AND normalized_assignee = 'unassigned' THEN
        normalized_parked := true;
    END IF;
    SELECT count(*)
    INTO blocker_count
    FROM unnest(coalesce(blocked_by, ARRAY[]::text[])) AS raw_id;

    PERFORM ticket_board.lock_board_for_new_ticket(blocked_by, normalized_assignee);
    ticket_id := ticket_board.next_ticket_id();
    -- SYRD-1195: lock_board_for_new_ticket waited for any closing blocker to commit. Suppress the
    -- creation notice only when at least one named blocker will still be unresolved after apply_blockers.
    IF blocker_count > 0 AND EXISTS (
        SELECT 1
        FROM unnest(coalesce(blocked_by, ARRAY[]::text[])) AS raw_id
        LEFT JOIN ticket_board.tickets blocker
          ON blocker.id = ticket_board.normalize_blocker_ref(raw_id)
        WHERE blocker.id IS NULL
           OR blocker.state NOT IN ('done', 'cancelled')
    ) THEN
        PERFORM set_config('ticket_board.suppress_create_notify', 'on', true);
    END IF;
    INSERT INTO ticket_board.tickets (
        id,
        title,
        body,
        state,
        assignee,
        parked,
        needs_audit,
        needs_user_signoff,
        created_text,
        updated_text,
        created_at,
        updated_at,
        source_json,
        source_file_name
    ) VALUES (
        ticket_id,
        btrim(title),
        coalesce(body, ''),
        normalized_state,
        normalized_assignee,
        normalized_parked,
        coalesce(needs_audit, true),
        coalesce(needs_user_signoff, false),
        created_text_value,
        created_text_value,
        created_at_value,
        created_at_value,
        jsonb_build_object(
            'id', ticket_id,
            'title', btrim(title),
            'body', coalesce(body, ''),
            'state', normalized_state,
            'assignee', normalized_assignee,
            'parked', normalized_parked,
            'needs_audit', coalesce(needs_audit, true),
            'needs_user_signoff', coalesce(needs_user_signoff, false),
            'comments', '[]'::jsonb,
            'created', created_text_value,
            'updated', created_text_value
        ),
        ticket_id || '.json'
    );
    IF blocker_count > 0 THEN
        PERFORM ticket_board.apply_blockers(ticket_id, blocked_by, blocked_reason);
    END IF;
    PERFORM ticket_board.refresh_ticket_source_json(ticket_id);
    RETURN ticket_id;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.file_bug(
    title text,
    body text,
    source_ticket_id text,
    assignee text,
    blocked_by text[],
    blocked_reason text,
    needs_audit boolean
)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    actor text;
    ticket_id text;
    source_id text := upper(btrim(coalesce(source_ticket_id, '')));
    target_assignee text := btrim(coalesce(assignee, 'unassigned'));
    blocker_count integer;
    created_at_value timestamptz := clock_timestamp();
    created_text_value text := ticket_board.utc_text(created_at_value);
BEGIN
    IF target_assignee = '' THEN
        target_assignee := 'unassigned';
    END IF;
    actor := ticket_board.current_actor_role();
    IF actor = 'ticket_board_service' THEN
        PERFORM ticket_board.require_actor(ARRAY['main', 'app', 'ops', 'perf', 'research', 'audit'], 'file_bug');
        actor := ticket_board.current_app_actor();
    END IF;
    IF NOT coalesce(needs_audit, true) AND actor <> 'director' THEN
        RAISE EXCEPTION 'needs_audit can only be set to false by director' USING ERRCODE = '42501';
    END IF;
    IF actor <> 'ticket_board_service'
       AND actor <> 'audit'
       AND NOT ticket_board.ticket_is_implementer_assignee(actor) THEN
        RAISE EXCEPTION 'role % cannot call file_bug', actor
            USING ERRCODE = '42501';
    END IF;
    IF btrim(coalesce(title, '')) = '' THEN
        RAISE EXCEPTION 'title must be non-empty';
    END IF;
    IF source_id !~ ticket_board.ticket_id_pattern() THEN
        RAISE EXCEPTION 'source_ticket_id must look like PREFIX-N';
    END IF;
    IF NOT ticket_board.ticket_valid_assignee(target_assignee) THEN
        RAISE EXCEPTION 'invalid assignee: %', target_assignee;
    END IF;
    IF NOT (
        target_assignee = 'unassigned' OR EXISTS (
        SELECT 1
        FROM ticket_board.workflow_stages ws
        WHERE ws.name = 'analysis'
          AND target_assignee = ANY(ws.owner_roles)
        )
    ) THEN
        target_assignee := 'unassigned';
    END IF;
    SELECT count(*)
    INTO blocker_count
    FROM unnest(coalesce(blocked_by, ARRAY[]::text[])) AS raw_id;
    PERFORM 1 FROM ticket_board.tickets WHERE id = source_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'source_ticket_id ticket not found: %', source_id;
    END IF;

    PERFORM ticket_board.lock_board_for_new_ticket(blocked_by, target_assignee);
    ticket_id := ticket_board.next_ticket_id();
    -- SYRD-1195: lock_board_for_new_ticket waited for any closing blocker to commit. Suppress the
    -- creation notice only when at least one named blocker will still be unresolved after apply_blockers.
    IF blocker_count > 0 AND EXISTS (
        SELECT 1
        FROM unnest(coalesce(blocked_by, ARRAY[]::text[])) AS raw_id
        LEFT JOIN ticket_board.tickets blocker
          ON blocker.id = ticket_board.normalize_blocker_ref(raw_id)
        WHERE blocker.id IS NULL
           OR blocker.state NOT IN ('done', 'cancelled')
    ) THEN
        PERFORM set_config('ticket_board.suppress_create_notify', 'on', true);
    END IF;
    INSERT INTO ticket_board.tickets (
        id,
        title,
        body,
        state,
        assignee,
        parent_id,
        needs_audit,
        created_text,
        updated_text,
        created_at,
        updated_at,
        source_json,
        source_file_name
    ) VALUES (
        ticket_id,
        btrim(title),
        coalesce(body, ''),
        'analysis',
        target_assignee,
        source_id,
        coalesce(needs_audit, true),
        created_text_value,
        created_text_value,
        created_at_value,
        created_at_value,
        jsonb_build_object(
            'id', ticket_id,
            'title', btrim(title),
            'body', coalesce(body, ''),
            'state', 'analysis',
            'assignee', target_assignee,
            'needs_audit', coalesce(needs_audit, true),
            'comments', '[]'::jsonb,
            'created', created_text_value,
            'updated', created_text_value
        ),
        ticket_id || '.json'
    );
    IF blocker_count > 0 THEN
        PERFORM ticket_board.apply_blockers(ticket_id, blocked_by, blocked_reason);
    END IF;
    IF actor <> 'ticket_board_service' THEN
        PERFORM ticket_board.append_ticket_comment(ticket_id, actor, 'Filed bug against ' || source_id || '.');
    END IF;
    PERFORM ticket_board.refresh_ticket_source_json(ticket_id);
    RETURN ticket_id;
END;
$$;

COMMIT;
