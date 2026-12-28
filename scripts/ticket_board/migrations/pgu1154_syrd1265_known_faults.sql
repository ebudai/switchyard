-- SYRD-1265: a test batch may pass with known faults that fail now and then and are not its own. schema.sql carries the
-- same functions.
BEGIN;

-- One batch, with its tickets, its failures and the noise it sorted out.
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

CREATE OR REPLACE FUNCTION ticket_board.finish_test_batch(p_batch bigint, p_state text, p_note text, p_log text)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('result');
    b ticket_board.test_batches := ticket_board.open_test_batch(p_batch);
    unjudged text;
    faulty text;
    why text;
    untold text;
    judges boolean := coalesce(actor = ticket_board.test_batch_detective(), false);
    git jsonb := coalesce(nullif(current_setting('ticket_board.known_fault_commits', true), ''), '{}')::jsonb;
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
           string_agg(suite, ', ' ORDER BY suite) FILTER (WHERE fault IN ('product', 'test') AND ticket_id IS NULL)
      INTO unjudged, untold FROM ticket_board.test_batch_failures WHERE batch_id = b.id;
    -- The open batch's result. Passed is refused while a failure is not judged, and when one is the fault of the product
    -- or of a test (then it failed, and a later batch passes), unless it is a known fault that is not the batch's own
    -- (SYRD-1265): red and green on the tested commit, nothing of what the batch covers to blame, and a ticket that is
    -- open, or Done with a commit the tested one does not have. What only git knows of that, the board service says in
    -- the setting ticket_board.known_fault_commits: {"lacked": [commits of those tickets the tested one lacks],
    -- "older": [blamed commits the base has]}. Here: each fault that is not a known one, and why not.
    SELECT string_agg(w.suite, ', ' ORDER BY w.suite), string_agg(w.suite || ': ' || w.why, '; ' ORDER BY w.suite)
      INTO faulty, why
      FROM (SELECT f.suite, concat_ws(', ',
               CASE WHEN NOT seen.red THEN 'no red run of the tested commit'
                    WHEN NOT seen.green THEN 'red every time on the tested commit' END,
               CASE WHEN EXISTS (SELECT FROM ticket_board.test_batch_tickets c WHERE c.batch_id = b.id
                                    AND (starts_with(c.commit_hash, f.judged_commit) OR starts_with(f.judged_commit, c.commit_hash)
                                         OR c.ticket_id = f.ticket_id
                                         OR EXISTS (SELECT FROM ticket_board.ticket_causes k
                                                     WHERE k.ticket_id = f.ticket_id AND k.cause_ticket_id = c.ticket_id)))
                      THEN 'it is of what the batch covers'
                    WHEN f.judged_commit IS NOT NULL AND b.base_commit IS NOT NULL
                         AND NOT coalesce(git->'older' ? f.judged_commit, false)
                      THEN format('it blames %s, which the last version that passed is not known to have', left(f.judged_commit, 12)) END,
               CASE WHEN f.ticket_id IS NULL THEN 'no ticket'
                    WHEN t.state = 'cancelled' THEN format('its ticket %s is cancelled', t.id)
                    WHEN t.state = 'done' AND NOT coalesce(git->'lacked' ? lower(btrim(t.commit_hash)), false)
                      THEN format('%s is Done, and the tested commit is not known to lack its commit', t.id) END) AS why
              FROM ticket_board.test_batch_failures f
              LEFT JOIN ticket_board.tickets t ON t.id = f.ticket_id
              CROSS JOIN LATERAL (
                   SELECT coalesce(bool_or(r->>'outcome' = 'red'), false) AS red,
                          coalesce(bool_or(r->>'outcome' = 'green'), false) AS green
                     FROM jsonb_array_elements(f.runs) r
                    WHERE starts_with(r->>'commit', b.commit_hash) OR starts_with(b.commit_hash, r->>'commit')) seen
             WHERE f.batch_id = b.id AND f.fault IN ('product', 'test')) w
     WHERE w.why <> '';
    IF p_state = 'passed' AND unjudged IS NOT NULL THEN
        RAISE EXCEPTION 'test batch % cannot be recorded as passed: not judged: %', b.id, unjudged;
    ELSIF p_state = 'passed' AND faulty IS NOT NULL AND NOT (judges AND untold IS NOT NULL) THEN  -- for the Detective, filing comes first
        RAISE EXCEPTION 'test batch % cannot be recorded as passed: the product or a test is at fault: %. It passes only with a known fault: red and green on the tested commit, nothing of what the batch covers to blame, and a ticket that is open or whose fix the tested commit does not have. %', b.id, faulty, why;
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
    known text[];
    waiting text[];
    head text;
    shown integer;
BEGIN
    SELECT * INTO b FROM ticket_board.test_batches WHERE id = p_batch;
    IF anchor IS NULL OR b.state NOT IN ('passed', 'failed') THEN
        RETURN NULL;
    END IF;
    SELECT string_agg(format('%s of %s', left(r.cause_commit, 12), coalesce(r.cause_ticket_id, 'no ticket')), ', ' ORDER BY r.ticket_id),
           count(*)
      INTO undo, shown FROM ticket_board.test_batch_repairs r
     WHERE r.batch_id = b.id AND r.undo <> '' AND r.cause_commit IS NOT NULL;  -- cleared: nothing to undo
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
                                 CASE WHEN shown > 1 THEN shown || ' commits' ELSE undo END) END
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
    -- One an earlier batch passed with is not new, and says its ticket: as `batches` reads it.
    SELECT array_agg((x->>'suite') || CASE WHEN jsonb_typeof(x->'known_before') = 'object'
                         THEN format(' (known, not new: %s)', coalesce(x->'known_before'->>'ticket', 'no ticket')) ELSE '' END
                     ORDER BY x->>'suite')
      INTO names FROM jsonb_array_elements(ticket_board.test_batch_facts(b)->'failures') x WHERE x->>'fault' IS NULL;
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

COMMIT;
