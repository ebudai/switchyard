-- SYRD-1149: creating a ticket while a notice was being delivered stalled, and failed the listener's pass.
--
-- The delivery holds the notice's ticket row on a second connection (hold_for_delivery, pgu1005). next_ticket_id locked
-- the whole table against row locks, so a creation waited for that hold, and the listener's own trace of the send, whose
-- foreign key locks a ticket row, queued behind the creation: the listener waited for itself until lock_timeout.
--
-- The table is now locked against writes only, and create_ticket and file_bug take what else they need together with it
-- (lock_board_for_new_ticket).
-- schema.sql carries the same functions.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.next_ticket_id()
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    next_number integer;
BEGIN
    -- SYRD-1149: every transaction that has changed a ticket is waited for, and kept out until this one ends, so the
    -- insert's triggers see a settled board. Not EXCLUSIVE: that also waited for the row lock a notice's delivery holds,
    -- and the listener's trace of that delivery, which locks a ticket row too, then queued behind the creation.
    LOCK TABLE ticket_board.tickets IN SHARE ROW EXCLUSIVE MODE;
    SELECT COALESCE(max(ticket_number), 0) + 1
    INTO next_number
    FROM ticket_board.tickets;
    RETURN ticket_board.ticket_prefix() || '-' || next_number::text;
END;
$$;

-- SYRD-1149: everything a creation can wait for, taken together or not at all: the table (as next_ticket_id), the
-- tickets it is to wait on, and its implementer's assignment lock. A write locks its ticket's row before it changes
-- anything, and some lock the implementer then too. A creation that held the table and waited for either would
-- deadlock with it: that write goes on to change a ticket. One that held one blocker and waited for a second would
-- deadlock with the second's close, which updates the first when that waits on it. So whatever is taken is waited for
-- with nothing held, and then all of it is tried again.
CREATE OR REPLACE FUNCTION ticket_board.lock_board_for_new_ticket(p_blocker_ids text[], p_assignee text)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    v_blockers text[] := ARRAY(SELECT DISTINCT ticket_board.normalize_blocker_ref(raw_id)
                               FROM unnest(coalesce(p_blocker_ids, ARRAY[]::text[])) AS raw_id ORDER BY 1);
    v_assignment bigint := CASE WHEN ticket_board.ticket_is_implementer_assignee(p_assignee)
                                THEN ticket_board.implementer_assignment_lock_key(p_assignee) END;
    v_blocker text;
    v_table_held boolean;
BEGIN
    LOOP
        v_table_held := false;
        BEGIN
            LOCK TABLE ticket_board.tickets IN SHARE ROW EXCLUSIVE MODE;
            v_table_held := true;
            FOREACH v_blocker IN ARRAY v_blockers LOOP
                -- As the blocker's foreign key locks it.
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_blocker FOR KEY SHARE NOWAIT;
            END LOOP;
            v_blocker := NULL;
            IF v_assignment IS NULL OR pg_try_advisory_xact_lock(v_assignment) THEN
                RETURN;
            END IF;
            RAISE lock_not_available;
        EXCEPTION WHEN lock_not_available THEN  -- which lets go of all of it
            IF NOT v_table_held THEN
                RAISE;  -- the caller's own lock_timeout, on the table
            END IF;
        END;
        BEGIN
            IF v_blocker IS NOT NULL THEN
                PERFORM 1 FROM ticket_board.tickets t WHERE t.id = v_blocker FOR KEY SHARE;
            ELSE
                PERFORM pg_advisory_xact_lock(v_assignment);
            END IF;
            RAISE EXCEPTION USING ERRCODE = 'SY149', MESSAGE = 'free again';
        EXCEPTION WHEN SQLSTATE 'SY149' THEN  -- it is free: let go of it, and try for all of them
            NULL;
        END;
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.lock_board_for_new_ticket(text[], text) FROM PUBLIC;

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
    IF blocker_count > 0 THEN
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
    IF blocker_count > 0 THEN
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
