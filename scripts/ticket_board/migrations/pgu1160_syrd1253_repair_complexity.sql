-- SYRD-1253: a repair the Detective files has a complexity. schema.sql carries the same functions.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.file_test_batch_ticket(p_batch bigint, p_suites text[], p_title text, p_body text,
    p_cause text, p_undo text, p_complexity integer, p_complexity_reason text)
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
    at_commit text;
    owner text := '';
    pull text := ticket_board.declared_scheduling()->>'ready_stage';
    new_state text := 'analysis';
    new_id text;
    text_body text;
    now_at timestamptz;
    level integer := p_complexity;
    level_reason text := btrim(coalesce(p_complexity_reason, ''));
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
    IF level IS NULL AND level_reason <> '' THEN
        RAISE EXCEPTION 'a complexity reason needs a complexity (1, 2 or 3)';
    END IF;
    level_reason := ticket_board.validate_complexity_input(level, level_reason);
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
    -- SYRD-1253: a repair filed without a level takes that of the ticket that caused it, so the role that repairs it
    -- starts on the model of that level. A project that rates no ticket has none to take.
    IF level IS NULL AND cause IS NOT NULL THEN
        SELECT c.complexity INTO level FROM ticket_board.ticket_complexity c WHERE c.ticket_id = cause;
        IF level IS NOT NULL THEN
            level_reason := format('No level was given, so it is that of %s, which caused it.', cause);
        END IF;
    END IF;
    -- The cause's commit: the judged one, else the one that ticket records. Where neither is known the cause stands
    -- without a commit, and the repair's cost counts with that ticket all the same.
    at_commit := coalesce(broke, (SELECT lower(btrim(t.commit_hash)) FROM ticket_board.tickets t
                                   WHERE t.id = cause AND lower(btrim(t.commit_hash)) ~ '^[0-9a-f]{7,40}$'));
    SELECT ns.last_implementer_assignee INTO owner FROM ticket_board.ticket_notification_state ns
     WHERE ns.ticket_id = cause AND ticket_board.ticket_is_implementer_assignee(ns.last_implementer_assignee);
    owner := coalesce(owner, '');
    IF owner <> '' THEN
        new_state := coalesce(pull, (SELECT s->>'name' FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') s
                                      WHERE s->>'kind' = 'implementation' LIMIT 1), 'in_progress');
    END IF;

    SELECT format(E'Found by test batch %s on %s%s.\n%s\n\n%s\n\nWhat the batch found:\n', b.id, b.commit_hash,
                  coalesce(', compared with ' || b.base_commit, ''),
                  CASE WHEN cause IS NOT NULL THEN format('At filing the batch traced it to %s%s. `Caused by` on this ticket is the record.',
                                                          cause, coalesce(', commit ' || broke, ''))
                       WHEN broke IS NOT NULL THEN format('At filing the batch traced it to commit %s, which no ticket records.', broke)
                       ELSE 'At filing no commit was known to have caused it.' END, btrim(p_body))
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
    IF level IS NOT NULL THEN  -- for this new ticket and no other: the Detective may rate nothing else
        INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by)
        VALUES (new_id, level, level_reason, actor);
        INSERT INTO ticket_board.ticket_complexity_history (ticket_id, complexity, reason, actor, source)
        VALUES (new_id, level, level_reason, actor, 'create');
        INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value)
        VALUES (new_id, actor, level_reason, 'complexity', NULL,
                jsonb_build_object('level', level, 'reason', level_reason, 'allow_fable', false));
        PERFORM ticket_board.append_ticket_comment(new_id, actor, format('Set complexity to %s: %s', level, level_reason));
    END IF;
    INSERT INTO ticket_board.test_batch_repairs (ticket_id, batch_id, cause_ticket_id, cause_commit, undo, undo_commit, filed_by)
    VALUES (new_id, b.id, cause, at_commit, undo_reason, CASE WHEN undo_reason <> '' THEN broke END, actor);
    IF cause IS NOT NULL THEN  -- so that its cost counts with that ticket; the Director corrects it (set-caused-by)
        INSERT INTO ticket_board.ticket_causes (ticket_id, cause_ticket_id, cause_commit, set_by)
        VALUES (new_id, cause, at_commit, actor);
        INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value)
        VALUES (new_id, actor, format('Filed by test batch %s', b.id), 'caused_by', 'null'::jsonb,
                jsonb_build_object('ticket', cause, 'commit', at_commit));
    END IF;
    UPDATE ticket_board.test_batch_failures SET ticket_id = new_id WHERE batch_id = b.id AND suite = ANY (suites);
    IF ticket_board.plan_policy() IS NOT NULL THEN
        INSERT INTO ticket_board.ticket_deliverables (ticket_id, unplanned_reason, set_by)
        VALUES (new_id, format('It repairs what test batch %s found.', b.id), actor)
        ON CONFLICT (ticket_id) DO NOTHING;
    END IF;
    PERFORM ticket_board.refresh_ticket_source_json(new_id);
    RETURN jsonb_build_object('ticket', new_id, 'batch', b.id);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text, integer, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.file_test_batch_ticket(p_batch bigint, p_suites text[], p_title text, p_body text,
    p_cause text, p_undo text)
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    -- The call of an older release, and of a filing with no level of its own.
    SELECT ticket_board.file_test_batch_ticket(p_batch, p_suites, p_title, p_body, p_cause, p_undo, NULL, '');
$$;
REVOKE ALL ON FUNCTION ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text),
            ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text, integer, text) TO ticket_board_service;
    END IF;
END $$;

COMMIT;
