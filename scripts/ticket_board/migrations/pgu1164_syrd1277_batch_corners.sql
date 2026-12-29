-- SYRD-1277: three corners of a test batch's record and notice. Same signatures. schema.sql carries the same functions.
--   judge_test_batch_failure  a blamed commit nobody ruled on is asked about after a judgment of the surroundings too
--   test_batch_facts          a recommendation to undo stands only while a judgment still blames the commit
--   tell_test_batch_result    the same, and what is asked gives way before `ticket-board-read batches` is cut

BEGIN;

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
    -- A judgment of the surroundings rules on no commit, so the next one that blames the product or a test is asked as
    -- the first would have been (SYRD-1277): the "no commit" it left on the record is nobody's ruling.
    ELSIF v_commit IS NULL AND f.fault <> 'surroundings' AND f.blamed_commit IS NOT NULL
          AND (f.commit_verdict IS NULL OR (was.fault = 'surroundings' AND was.commit_verdict = 'none')) THEN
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
                                 'cause', r.cause_ticket_id, 'commit', r.cause_commit, 'undo_commit', r.undo_commit,
                                 -- The advice stands while a judgment of the batch still blames its commit (SYRD-1277).
                                 'undo', CASE WHEN r.undo_commit IS NULL OR EXISTS (
                                                   SELECT FROM ticket_board.test_batch_failures u
                                                    WHERE u.batch_id = r.batch_id AND u.fault IN ('product', 'test')
                                                      AND (starts_with(u.judged_commit, r.undo_commit)
                                                           OR starts_with(r.undo_commit, u.judged_commit)))
                                              THEN r.undo ELSE '' END,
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
    one_commit text;
    everything text;
    counted text;
    brief integer := 0;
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
           count(*), bool_or(w.same IS NOT TRUE), min(left(w.undo_commit, 12))
      INTO undo, shown, changed, one_commit
      FROM (SELECT r.ticket_id, r.undo_commit, r.cause_commit, r.cause_ticket_id,
                   starts_with(r.cause_commit, r.undo_commit) OR starts_with(r.undo_commit, r.cause_commit) AS same
              FROM ticket_board.test_batch_repairs r
             WHERE r.batch_id = b.id AND r.undo <> '' AND r.undo_commit IS NOT NULL
               AND EXISTS (SELECT FROM ticket_board.test_batch_failures u  -- some judgment blames it still (SYRD-1277)
                            WHERE u.batch_id = r.batch_id AND u.fault IN ('product', 'test')
                              AND (starts_with(u.judged_commit, r.undo_commit) OR starts_with(r.undo_commit, u.judged_commit)))) w;
    SELECT array_agg(format('%s (%s)', f.suite, coalesce(f.ticket_id, 'no ticket')) ORDER BY f.suite) INTO known
      FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id AND f.fault IN ('product', 'test');
    IF b.state = 'passed' AND known IS NOT NULL THEN
        -- One line (SYRD-1265): what is asked of the Director first, then each suite with its ticket.
        SELECT array_agg(t.id ORDER BY t.ticket_number) INTO waiting FROM ticket_board.tickets t
         WHERE t.id IN (SELECT f.ticket_id FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id)
           AND t.assignee = 'unassigned' AND coalesce(t.queued_for_assignee, '') = ''
           AND t.state NOT IN ('done', 'cancelled', 'backlog');  -- finished or parked: nothing to route
        -- A pane shows 200 characters. Where what is asked leaves no room to say where the whole stands, it is said
        -- shorter (SYRD-1277): first the tickets to route are counted, then one commit to undo loses what is beside it.
        everything := array_to_string(known, ', ');
        counted := format('%s suite%s, see `ticket-board-read batches`', cardinality(known),
                          CASE WHEN cardinality(known) = 1 THEN '' ELSE 's' END);
        LOOP
            head := 'TEST BATCH PASSED, WITH KNOWN FAULTS: '
                 || CASE WHEN undo IS NULL THEN ''
                         ELSE format('decide whether to undo %s (recommended). ',
                                     CASE WHEN shown > 1 THEN shown || ' commits' || CASE WHEN changed THEN ', a cause changed since' ELSE '' END
                                          WHEN brief > 1 THEN one_commit || CASE WHEN changed THEN ', cause changed since' ELSE '' END
                                          ELSE undo END) END
                 || format('Offer %s. ', left(b.commit_hash, 12))
                 || CASE WHEN waiting IS NULL THEN ''
                         WHEN cardinality(waiting) > 2 OR brief > 0
                         THEN format('Route %s repair%s. ', cardinality(waiting), CASE WHEN cardinality(waiting) = 1 THEN '' ELSE 's' END)
                         ELSE format('Route %s. ', array_to_string(waiting, ', ')) END
                 || format('Batch %s: ', b.id);
            EXIT WHEN brief = 2 OR length(head) + least(length(everything), length(counted)) <= 200;
            brief := brief + 1;
        END LOOP;
        -- As many suites as fit, each whole, and how many more there are.
        shown := cardinality(known);
        said := head || everything;
        WHILE length(said) > 200 AND shown > 0 LOOP
            shown := shown - 1;
            said := head || CASE WHEN shown > 0
                                 THEN format('%s and %s more', array_to_string(known[1:shown], ', '), cardinality(known) - shown)
                                        || ', see `ticket-board-read batches`'
                                 ELSE counted END;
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
