-- SYRD-1254: after a cause is corrected, the advice to undo still names the commit it was given for. schema.sql carries
-- the same column and functions.
BEGIN;

-- SYRD-1254: the commit an undo was recommended for. It stays when the cause is corrected or cleared.
ALTER TABLE ticket_board.test_batch_repairs
    ADD COLUMN IF NOT EXISTS undo_commit text CHECK (undo_commit ~ '^[0-9a-f]{7,40}$');

-- Recommendations made before: the commit filing recorded as the cause, else the one judged for its suites, else (filed
-- before causes were recorded, and judged anew since) the one its record names.
UPDATE ticket_board.test_batch_repairs r SET undo_commit = coalesce(
    (SELECT a.new_value->>'commit' FROM ticket_board.ticket_field_audit a
      WHERE a.ticket_id = r.ticket_id AND a.field = 'caused_by' AND a.reason LIKE 'Filed by test batch %'
      ORDER BY a.id LIMIT 1),
    (SELECT max(f.judged_commit) FROM ticket_board.test_batch_failures f
      WHERE f.batch_id = r.batch_id AND f.ticket_id = r.ticket_id),
    r.cause_commit)
 WHERE r.undo <> '' AND r.undo_commit IS NULL;

CREATE OR REPLACE FUNCTION ticket_board.test_batch_facts(b ticket_board.test_batches)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN b.id IS NOT NULL THEN jsonb_build_object(
        'id', b.id, 'commit', b.commit_hash, 'base', b.base_commit, 'reason', b.reason, 'state', b.state,
        'started_by', b.started_by, 'started_at', b.started_at, 'recorded_by', b.recorded_by,
        'finished_at', b.finished_at, 'note', b.note, 'log', b.log, 'replaced_by', b.replaced_by,
        'judge', b.judge, 'handed_at', b.handed_at, 'by_program', b.by_program, 'cut_short', b.cut_short, 'noise', b.noise,
        'long_told_at', b.long_told_at, 'long_about', b.long_about,
        'tickets', coalesce((SELECT jsonb_agg(jsonb_build_object('id', c.ticket_id, 'commit', c.commit_hash,
                                                                 'done_at', c.done_at) ORDER BY c.done_at, c.ticket_id)
                               FROM ticket_board.test_batch_tickets c WHERE c.batch_id = b.id), '[]'::jsonb),
        'repairs', coalesce((SELECT jsonb_agg(jsonb_build_object(
                                 'ticket', r.ticket_id, 'title', t.title, 'state', t.state, 'assignee', t.assignee,
                                 'cause', r.cause_ticket_id, 'commit', r.cause_commit, 'undo', r.undo, 'undo_commit', r.undo_commit,
                                 'filed_by', r.filed_by)
                                 ORDER BY t.ticket_number)
                               FROM ticket_board.test_batch_repairs r JOIN ticket_board.tickets t ON t.id = r.ticket_id
                              WHERE r.batch_id = b.id), '[]'::jsonb),
        'failures', coalesce((SELECT jsonb_agg(jsonb_build_object(
                                 'suite', f.suite, 'runs', f.runs, 'by_chance', f.by_chance, 'blamed', f.blamed_commit,
                                 'log', f.log, 'recorded_by', f.recorded_by, 'recorded_at', f.recorded_at,
                                 'finding', f.finding,
                                 'fault', f.fault, 'commit_verdict', f.commit_verdict, 'commit', f.judged_commit,
                                 'ticket', f.ticket_id, 'judgment', f.judgment, 'judged_by', f.judged_by,
                                 'judged_at', f.judged_at, 'ticket_state', t.state, 'ticket_commit', lower(btrim(t.commit_hash)),
                                 -- A fault an earlier batch passed with: that last one, or any whose ticket is open still.
                                 'known_before', (SELECT jsonb_build_object('batch', p.id, 'ticket', k.ticket_id)
                                                    FROM ticket_board.test_batches p
                                                    JOIN ticket_board.test_batch_failures k ON k.batch_id = p.id
                                                     AND k.suite = f.suite AND k.fault IN ('product', 'test')
                                                    LEFT JOIN ticket_board.tickets o ON o.id = k.ticket_id
                                                   WHERE p.state = 'passed' AND p.id < b.id
                                                     AND (o.state NOT IN ('done', 'cancelled') OR p.id = (
                                                          SELECT max(q.id) FROM ticket_board.test_batches q
                                                           WHERE q.state = 'passed' AND q.id < b.id))
                                                   ORDER BY p.id DESC LIMIT 1)) ORDER BY f.suite)
                                FROM ticket_board.test_batch_failures f
                                LEFT JOIN ticket_board.tickets t ON t.id = f.ticket_id WHERE f.batch_id = b.id), '[]'::jsonb),
        -- What a batch passed with although the product or a test is at fault for it (SYRD-1265).
        'known_faults', coalesce((SELECT jsonb_agg(jsonb_build_object('suite', f.suite, 'fault', f.fault, 'ticket', f.ticket_id)
                                                   ORDER BY f.suite)
                                    FROM ticket_board.test_batch_failures f
                                   WHERE b.state = 'passed' AND f.batch_id = b.id AND f.fault IN ('product', 'test')),
                                 '[]'::jsonb)) END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_facts(ticket_board.test_batches) FROM PUBLIC;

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
    at_commit text;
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
REVOKE ALL ON FUNCTION ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.tell_test_batch_result(p_batch bigint)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    b ticket_board.test_batches;
    anchor text := ticket_board.director_notice_anchor();
    covered integer;
    undo text;
    said text;
    repairs text := ticket_board.test_batch_repair_line(p_batch);
    known text[];
    waiting text[];
    head text;
    shown integer;
    changed boolean;
BEGIN
    SELECT * INTO b FROM ticket_board.test_batches WHERE id = p_batch;
    IF anchor IS NULL OR b.state NOT IN ('passed', 'failed') THEN
        RETURN NULL;
    END IF;
    -- The commit the recommendation was given for (SYRD-1254), whatever was done to the cause since: where the cause
    -- names that one still, with its ticket; else it is called the earlier one, and no other is named as recommended.
    SELECT string_agg(CASE WHEN w.same THEN format('%s of %s', left(w.undo_commit, 12), coalesce(w.cause_ticket_id, 'no ticket'))
                           ELSE format('%s (the earlier commit; cause now %s)', left(w.undo_commit, 12),
                                       coalesce(left(w.cause_commit, 12), 'names none')) END, ', ' ORDER BY w.ticket_id),
           count(*), bool_or(w.same IS NOT TRUE)
      INTO undo, shown, changed
      FROM (SELECT r.ticket_id, r.undo_commit, r.cause_commit, r.cause_ticket_id,
                   starts_with(r.cause_commit, r.undo_commit) OR starts_with(r.undo_commit, r.cause_commit) AS same
              FROM ticket_board.test_batch_repairs r
             WHERE r.batch_id = b.id AND r.undo <> '' AND r.undo_commit IS NOT NULL) w;
    SELECT array_agg(format('%s (%s)', f.suite, coalesce(f.ticket_id, 'no ticket')) ORDER BY f.suite) INTO known
      FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id AND f.fault IN ('product', 'test');
    IF b.state = 'passed' AND known IS NOT NULL THEN
        -- One line (SYRD-1265): what is asked of the Director first, then each suite with its ticket.
        SELECT array_agg(t.id ORDER BY t.ticket_number) INTO waiting FROM ticket_board.tickets t
         WHERE t.id IN (SELECT f.ticket_id FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id)
           AND t.assignee = 'unassigned' AND coalesce(t.queued_for_assignee, '') = ''
           AND t.state NOT IN ('done', 'cancelled', 'backlog');  -- finished or parked: nothing to route
        head := 'TEST BATCH PASSED, WITH KNOWN FAULTS: '
             || CASE WHEN undo IS NULL THEN ''
                     ELSE format('decide whether to undo %s (recommended). ',
                                 CASE WHEN shown = 1 THEN undo
                                      WHEN changed THEN shown || ' commits, a cause changed since'
                                      ELSE shown || ' commits' END) END
             || format('Offer %s. ', left(b.commit_hash, 12))
             || CASE WHEN waiting IS NULL THEN ''
                     ELSE format('Route %s. ', CASE WHEN cardinality(waiting) > 2 THEN cardinality(waiting) || ' repairs'
                                                    ELSE array_to_string(waiting, ', ') END) END
             || format('Batch %s: ', b.id);
        -- A pane shows 200 characters: as many suites as fit, each whole, and how many more there are.
        shown := cardinality(known);
        said := head || array_to_string(known, ', ');
        WHILE length(said) > 200 AND shown > 0 LOOP
            shown := shown - 1;
            said := head || CASE WHEN shown > 0
                                 THEN format('%s and %s more', array_to_string(known[1:shown], ', '), cardinality(known) - shown)
                                 ELSE format('%s suite%s', cardinality(known), CASE WHEN cardinality(known) = 1 THEN '' ELSE 's' END) END
                         || ', see `ticket-board-read batches`';
        END LOOP;
    ELSIF b.state = 'passed' THEN
        SELECT count(*) INTO covered FROM ticket_board.test_batch_tickets WHERE batch_id = b.id;
        said := format('TEST BATCH PASSED: %s is ready, the version to offer. Batch %s, %s ticket%s. %s',
                       left(b.commit_hash, 12), b.id, covered, CASE WHEN covered = 1 THEN '' ELSE 's' END,
                       CASE WHEN repairs IS NULL THEN 'Nothing to do.'
                            WHEN repairs LIKE '% (to route%' THEN 'Route the repair that has no implementer: ' || repairs
                            ELSE 'Filed: ' || repairs END);
    ELSE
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

COMMIT;
