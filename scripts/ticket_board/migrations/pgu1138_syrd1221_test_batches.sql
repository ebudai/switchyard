-- SYRD-1221: the board keeps the record of test batches, and tells the Director once when one is due.
BEGIN;

-- A batch is one complete test run of main, for several tickets at once. A project tests in batches when its declared
-- workflow says so: `"batch_testing": {"every": 5}`. The record works with or without that; only the count and the
-- notice need it. schema.sql carries the same objects; rbac.sql grants the listener and the board service.

-- How many finished tickets make a batch in this document, or NULL where batch testing is off. workflow_config checks
-- the value; one it would refuse is read as the default, never as a reason to stop.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_every(p_document jsonb)
RETURNS integer LANGUAGE sql IMMUTABLE SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN jsonb_typeof(p_document->'batch_testing') = 'object' THEN
                CASE WHEN p_document->'batch_testing'->>'every' ~ '^[1-9][0-9]?$'
                     THEN (p_document->'batch_testing'->>'every')::integer ELSE 5 END END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_every(jsonb) FROM PUBLIC;

-- One row: from when finished tickets count, since when batch testing is on, and whether the Director was told that
-- the next batch is due.
CREATE TABLE IF NOT EXISTS ticket_board.test_batch_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    counting_since timestamptz NOT NULL DEFAULT clock_timestamp(),
    on_since timestamptz,
    due_told_at timestamptz
);
INSERT INTO ticket_board.test_batch_state (singleton) VALUES (true) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS ticket_board.test_batches (
    id bigserial PRIMARY KEY,
    commit_hash text NOT NULL CHECK (commit_hash ~ '^[0-9a-f]{7,40}$'),
    base_commit text,  -- the last batch that had passed when this one was started: what it is compared with
    reason text NOT NULL CHECK (reason IN ('due', 'release', 'by_hand')),
    state text NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'passed', 'to_judge', 'failed', 'replaced')),
    started_by text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    recorded_by text,
    finished_at timestamptz,
    note text NOT NULL DEFAULT '',
    log text NOT NULL DEFAULT '',
    replaced_by bigint REFERENCES ticket_board.test_batches(id) DEFERRABLE INITIALLY DEFERRED,
    CHECK ((state = 'replaced') = (replaced_by IS NOT NULL)),
    CHECK ((state IN ('running', 'to_judge')) = (finished_at IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS test_batches_open
    ON ticket_board.test_batches ((true)) WHERE state IN ('running', 'to_judge');

-- What each batch covers, as it stood when the batch was started. done_at tells one close of a ticket from a later one.
CREATE TABLE IF NOT EXISTS ticket_board.test_batch_tickets (
    batch_id bigint NOT NULL REFERENCES ticket_board.test_batches(id) ON DELETE CASCADE,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    commit_hash text NOT NULL,
    done_at timestamptz NOT NULL,
    PRIMARY KEY (batch_id, ticket_id)
);
CREATE INDEX IF NOT EXISTS test_batch_tickets_ticket ON ticket_board.test_batch_tickets (ticket_id);

-- Each failure a batch left over: what the run found, and what was judged of it.
CREATE TABLE IF NOT EXISTS ticket_board.test_batch_failures (
    batch_id bigint NOT NULL REFERENCES ticket_board.test_batches(id) ON DELETE CASCADE,
    suite text NOT NULL CHECK (btrim(suite) <> '' AND length(suite) <= 300),
    runs jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(runs) = 'array'),  -- [{commit, outcome}], in order
    by_chance boolean NOT NULL DEFAULT false,  -- it fails now and then on one and the same commit
    blamed_commit text CHECK (blamed_commit ~ '^[0-9a-f]{7,40}$'),
    log text NOT NULL DEFAULT '',
    recorded_by text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    fault text CHECK (fault IN ('product', 'test', 'surroundings')),
    commit_verdict text CHECK (commit_verdict IN ('confirmed', 'corrected', 'none')),
    judged_commit text CHECK (judged_commit ~ '^[0-9a-f]{7,40}$'),
    ticket_id text REFERENCES ticket_board.tickets(id) ON DELETE SET NULL,
    judgment text NOT NULL DEFAULT '',
    judged_by text,
    judged_at timestamptz,
    PRIMARY KEY (batch_id, suite),
    CHECK ((fault IS NULL) = (judged_at IS NULL) AND (fault IS NULL) = (commit_verdict IS NULL)),
    CHECK ((judged_commit IS NOT NULL) = (commit_verdict IS NOT NULL AND commit_verdict <> 'none'))
);
REVOKE ALL ON ticket_board.test_batch_state, ticket_board.test_batches, ticket_board.test_batch_tickets,
    ticket_board.test_batch_failures FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.test_batches_id_seq FROM PUBLIC;

-- Batch testing turned on or off by a change of the workflow document. On: finished tickets count towards the next
-- batch from now, and on a board with no batch yet towards what that batch covers too, so an old project is not told
-- of every ticket it ever finished. A changed number restarts nothing.
CREATE OR REPLACE FUNCTION ticket_board.note_batch_testing_declared()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE now_at timestamptz := clock_timestamp();
BEGIN
    IF ticket_board.test_batch_every(NEW.document) IS NULL THEN
        UPDATE ticket_board.test_batch_state SET on_since = NULL, due_told_at = NULL WHERE on_since IS NOT NULL;
    ELSE
        UPDATE ticket_board.test_batch_state
           SET on_since = now_at, due_told_at = NULL,
               counting_since = CASE WHEN EXISTS (SELECT FROM ticket_board.test_batches) THEN counting_since ELSE now_at END
         WHERE on_since IS NULL;
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_batch_testing_declared() FROM PUBLIC;
DROP TRIGGER IF EXISTS workflow_configuration_batch_testing ON ticket_board.workflow_configuration;
CREATE TRIGGER workflow_configuration_batch_testing AFTER INSERT OR UPDATE ON ticket_board.workflow_configuration
    FOR EACH ROW EXECUTE FUNCTION ticket_board.note_batch_testing_declared();

-- Root's provisioning packet, run again on a board that already runs a workflow, keeps what the board decides itself:
-- its stall threshold (SYRD-724), and whether it tests in batches.
CREATE OR REPLACE FUNCTION ticket_board.provisioned_workflow(p_document jsonb)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN d IS NULL THEN p_document
                ELSE (p_document - 'board_stall' - 'batch_testing')
                     || CASE WHEN ticket_board.declared_board_stall_seconds() IS NULL THEN '{}'::jsonb
                             ELSE jsonb_build_object('board_stall', jsonb_build_object(
                                      'threshold_seconds', ticket_board.declared_board_stall_seconds())) END
                     || CASE WHEN ticket_board.test_batch_every(d) IS NULL THEN '{}'::jsonb
                             WHEN d->'batch_testing' ? 'every' THEN jsonb_build_object('batch_testing',
                                      jsonb_build_object('every', ticket_board.test_batch_every(d)))
                             ELSE '{"batch_testing": {}}'::jsonb END
           END
      FROM (SELECT ticket_board.declared_workflow() AS d) w;
$$;

-- The finished tickets no batch answers for yet, oldest first. p_since 'passed': in no batch that passed -- what the
-- next batch covers. 'started': in no batch at all, finished since batch testing is on -- what makes the next one due.
-- A ticket with no commit never counts. One that is reopened and closed again counts once; after a batch it counts
-- again only when it was closed with another commit, which that batch did not test. Asked of the tickets a batch
-- lists and not of its time, so a close that was under way when a batch started is not lost.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_pending(p_since text)
RETURNS TABLE (ticket_id text, commit_hash text, done_at timestamptz) LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = ticket_board, pg_temp AS $$
    SELECT t.id, lower(t.commit_hash), n.entered_current_state_at
      FROM ticket_board.test_batch_state s
      JOIN ticket_board.ticket_notification_state n ON n.entered_current_state_at >= s.counting_since
      JOIN ticket_board.tickets t ON t.id = n.ticket_id AND t.state = 'done' AND btrim(t.commit_hash) <> ''
     WHERE (p_since = 'passed' OR n.entered_current_state_at >= s.on_since)
       AND NOT EXISTS (
           SELECT FROM ticket_board.test_batch_tickets c JOIN ticket_board.test_batches b ON b.id = c.batch_id
            WHERE c.ticket_id = t.id AND (p_since = 'started' OR b.state = 'passed')
              AND (c.done_at = n.entered_current_state_at OR c.commit_hash = lower(t.commit_hash)))
     ORDER BY n.entered_current_state_at, t.ticket_number;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_pending(text) FROM PUBLIC;

-- The last batch that passed: the base of the next one, and the version to offer.
CREATE OR REPLACE FUNCTION ticket_board.last_passed_test_batch()
RETURNS ticket_board.test_batches LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT * FROM ticket_board.test_batches WHERE state = 'passed' ORDER BY id DESC LIMIT 1;
$$;
REVOKE ALL ON FUNCTION ticket_board.last_passed_test_batch() FROM PUBLIC;

-- Who may write which part of the record: 'run' is the batch, its failures and its result, 'judgment' what was judged
-- of a failure. The Director writes both. A program that runs batches, or a role that judges them, is admitted here,
-- to its own part. Returns the caller, which is recorded.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_writer(p_part text)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE actor text := ticket_board.current_app_actor();
BEGIN
    IF NOT ticket_board.actor_is_director(actor) THEN
        RAISE EXCEPTION '% cannot write the % of a test batch: the record is the Director''s',
            coalesce(nullif(actor, ''), 'this caller'), p_part USING ERRCODE = '42501';
    END IF;
    RETURN actor;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_writer(text) FROM PUBLIC;

-- The batch a write is about, locked: the one named, or the open one. One that has ended takes no more of its run.
CREATE OR REPLACE FUNCTION ticket_board.open_test_batch(p_batch bigint)
RETURNS ticket_board.test_batches LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE b ticket_board.test_batches;
BEGIN
    PERFORM FROM ticket_board.test_batch_state FOR UPDATE;
    SELECT * INTO b FROM ticket_board.test_batches
     WHERE CASE WHEN p_batch IS NULL THEN state IN ('running', 'to_judge') ELSE id = p_batch END FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION '%', CASE WHEN p_batch IS NULL THEN 'no test batch is open: start one first'
                                  ELSE format('there is no test batch %s', p_batch) END;
    END IF;
    IF b.state NOT IN ('running', 'to_judge') THEN
        RAISE EXCEPTION 'test batch % is over: %', b.id,
            CASE b.state WHEN 'replaced' THEN format('batch %s replaced it', b.replaced_by) ELSE b.state END;
    END IF;
    RETURN b;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.open_test_batch(bigint) FROM PUBLIC;

-- Start a batch on a commit. It covers the finished tickets no passed batch covers, those of a failed one among them;
-- p_covers narrows that to the tickets the board service found not to come after the commit. An open batch is
-- replaced, and never counts as passed. With no reason given it is 'due' when the Director was told so.
CREATE OR REPLACE FUNCTION ticket_board.start_test_batch(p_commit text, p_reason text, p_covers text[])
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('run');
    st ticket_board.test_batch_state;
    was bigint;
    new_id bigint := nextval('ticket_board.test_batches_id_seq');
BEGIN
    SELECT * INTO st FROM ticket_board.test_batch_state FOR UPDATE;
    SELECT id INTO was FROM ticket_board.test_batches WHERE state IN ('running', 'to_judge') FOR UPDATE;
    IF was IS NOT NULL THEN  -- first, since only one batch may be open
        UPDATE ticket_board.test_batches
           SET state = 'replaced', replaced_by = new_id, finished_at = clock_timestamp(), recorded_by = actor WHERE id = was;
    END IF;
    INSERT INTO ticket_board.test_batches (id, commit_hash, base_commit, reason, started_by)
    VALUES (new_id, lower(btrim(p_commit)), (ticket_board.last_passed_test_batch()).commit_hash,
            coalesce(p_reason, CASE WHEN st.due_told_at IS NULL THEN 'by_hand' ELSE 'due' END), actor);
    INSERT INTO ticket_board.test_batch_tickets (batch_id, ticket_id, commit_hash, done_at)
    SELECT new_id, p.ticket_id, p.commit_hash, p.done_at FROM ticket_board.test_batch_pending('passed') p
     WHERE p_covers IS NULL OR p.ticket_id = ANY (p_covers);
    UPDATE ticket_board.test_batch_state SET due_told_at = NULL;
    RETURN new_id;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.start_test_batch(text, text, text[]) FROM PUBLIC;

-- One failure the open batch left over. The same suite again adds its runs to what is there, and is to be judged again:
-- what was judged of the earlier runs says nothing of these, and stays only as text. Red and green on one commit is a
-- test that fails now and then, whoever says otherwise.
CREATE OR REPLACE FUNCTION ticket_board.record_test_batch_failure(p_batch bigint, p_suite text, p_runs jsonb,
    p_by_chance boolean, p_blamed text, p_log text)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('run');
    b ticket_board.test_batches := ticket_board.open_test_batch(p_batch);
    found jsonb := coalesce(p_runs, '[]'::jsonb);
BEGIN
    IF jsonb_typeof(found) <> 'array' OR EXISTS (
            SELECT FROM jsonb_array_elements(found) r
             WHERE coalesce(r->>'commit', '') !~ '^[0-9a-f]{7,40}$'
                OR coalesce(r->>'outcome', '') NOT IN ('red', 'green', 'none')) THEN
        RAISE EXCEPTION 'a run is a commit and red, green or none (it came to no result)';
    END IF;
    INSERT INTO ticket_board.test_batch_failures AS f (batch_id, suite, runs, by_chance, blamed_commit, log, recorded_by)
    VALUES (b.id, btrim(p_suite), found, coalesce(p_by_chance, false), nullif(lower(btrim(p_blamed)), ''),
            left(coalesce(p_log, ''), 500), actor)
    ON CONFLICT (batch_id, suite) DO UPDATE
       SET runs = f.runs || EXCLUDED.runs, by_chance = f.by_chance OR EXCLUDED.by_chance,
           blamed_commit = coalesce(EXCLUDED.blamed_commit, f.blamed_commit),
           log = coalesce(nullif(EXCLUDED.log, ''), f.log),
           judgment = CASE WHEN f.fault IS NULL THEN f.judgment ELSE left(format('the earlier runs were judged by %s: %s at fault, commit %s%s%s',
               f.judged_by, f.fault, coalesce(left(f.judged_commit, 12), 'none'), ', ticket ' || f.ticket_id,
               ' -- ' || nullif(f.judgment, '')), 1000) END,
           fault = NULL, commit_verdict = NULL, judged_commit = NULL, ticket_id = NULL, judged_by = NULL, judged_at = NULL;
    UPDATE ticket_board.test_batch_failures f SET by_chance = true
     WHERE f.batch_id = b.id AND f.suite = btrim(p_suite) AND NOT f.by_chance AND EXISTS (
           SELECT FROM jsonb_array_elements(f.runs) r WHERE r->>'outcome' IN ('red', 'green')
            GROUP BY r->>'commit' HAVING count(DISTINCT r->>'outcome') = 2);
    RETURN b.id;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_test_batch_failure(bigint, text, jsonb, boolean, text, text) FROM PUBLIC;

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
BEGIN
    PERFORM FROM ticket_board.test_batch_state FOR UPDATE;
    SELECT * INTO b FROM ticket_board.test_batches WHERE CASE WHEN p_batch IS NULL THEN state <> 'replaced' ELSE id = p_batch END
     ORDER BY id DESC LIMIT 1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'there is no such test batch to judge'; END IF;
    IF b.state IN ('passed', 'replaced') THEN
        RAISE EXCEPTION 'test batch % is over: %', b.id, b.state;
    END IF;
    SELECT * INTO f FROM ticket_board.test_batch_failures WHERE batch_id = b.id AND suite = btrim(p_suite) FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'test batch % has no failure of %', b.id, p_suite; END IF;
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

-- The open batch's result. Passed is refused while a failure is not judged, and when one is the fault of the product or
-- of a test: then it failed, and a later batch passes. A test that only fails now and then does not hold a batch back.
CREATE OR REPLACE FUNCTION ticket_board.finish_test_batch(p_batch bigint, p_state text, p_note text, p_log text)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('run');
    b ticket_board.test_batches := ticket_board.open_test_batch(p_batch);
    unjudged text;
    faulty text;
BEGIN
    IF p_state IS NULL OR p_state NOT IN ('passed', 'to_judge', 'failed') THEN
        RAISE EXCEPTION 'a test batch ends as passed, to_judge or failed';
    END IF;
    SELECT string_agg(suite, ', ' ORDER BY suite) FILTER (WHERE fault IS NULL),
           string_agg(suite, ', ' ORDER BY suite) FILTER (WHERE fault = 'product' OR (fault = 'test' AND NOT by_chance))
      INTO unjudged, faulty FROM ticket_board.test_batch_failures WHERE batch_id = b.id;
    IF p_state = 'passed' AND unjudged IS NOT NULL THEN
        RAISE EXCEPTION 'test batch % cannot be recorded as passed: not judged: %', b.id, unjudged;
    ELSIF p_state = 'passed' AND faulty IS NOT NULL THEN
        RAISE EXCEPTION 'test batch % cannot be recorded as passed: the product or a test is at fault: %', b.id, faulty;
    ELSIF p_state = 'to_judge' AND unjudged IS NULL THEN
        RAISE EXCEPTION 'test batch % has no failure left to judge: record it as passed or failed', b.id;
    END IF;
    UPDATE ticket_board.test_batches
       SET state = p_state, recorded_by = actor,
           finished_at = CASE WHEN p_state <> 'to_judge' THEN clock_timestamp() END,
           note = coalesce(nullif(left(btrim(p_note), 1000), ''), note), log = coalesce(nullif(left(btrim(p_log), 500), ''), log)
     WHERE id = b.id;
    RETURN b.id;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.finish_test_batch(bigint, text, text, text) FROM PUBLIC;

-- The listener asks on every pass: the first time enough tickets are finished since the last batch was started, the
-- Director is told, once, with the tickets and the base. Not while work is paused: the first pass after the resume
-- tells it. What to do comes first, since the Director's pane is typed only a notice's first 200 characters.
CREATE OR REPLACE FUNCTION ticket_board.note_test_batch_due()
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    every integer := ticket_board.test_batch_every(ticket_board.declared_workflow());
    st ticket_board.test_batch_state;
    ids text[];
    covered integer;
    base text;
    anchor text;
    told timestamptz := clock_timestamp();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_test_batch_due');
    SELECT * INTO st FROM ticket_board.test_batch_state;
    IF every IS NULL OR st.on_since IS NULL OR st.due_told_at IS NOT NULL
       OR (SELECT count(*) FROM ticket_board.test_batch_pending('started')) < every
       OR EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL) THEN
        RETURN NULL;
    END IF;
    -- Enough: now with the row held, against a batch that is being started.
    SELECT * INTO st FROM ticket_board.test_batch_state FOR UPDATE;
    SELECT array_agg(p.ticket_id) INTO ids FROM ticket_board.test_batch_pending('started') p;
    anchor := ticket_board.director_notice_anchor();
    IF st.on_since IS NULL OR st.due_told_at IS NOT NULL OR coalesce(cardinality(ids), 0) < every OR anchor IS NULL THEN
        RETURN NULL;
    END IF;
    base := left((ticket_board.last_passed_test_batch()).commit_hash, 12);
    SELECT count(*) INTO covered FROM ticket_board.test_batch_pending('passed');
    UPDATE ticket_board.test_batch_state SET due_told_at = told;
    RETURN ticket_board.enqueue_notification(anchor, 'ticket_update', 'director',
        format('TEST BATCH DUE: run it on main, %s (`ticket-board-read batches`). %s Done: %s%s%s.',
               coalesce('compared with ' || base, 'the first one here: no base yet'), cardinality(ids),
               array_to_string(ids[1:8], ', '),
               CASE WHEN cardinality(ids) > 8 THEN format(' and %s more', cardinality(ids) - 8) ELSE '' END,
               CASE WHEN covered > cardinality(ids)
                    THEN format('; with %s of earlier batches that did not pass', covered - cardinality(ids)) ELSE '' END),
        jsonb_build_object('kind', 'test_batch_due', 'reason', 'test_batch_due', 'id', anchor, 'target_role', 'director',
                           'told_at', told, 'tickets', to_jsonb(ids), 'base', (ticket_board.last_passed_test_batch()).commit_hash),
        'test_batch_due:' || extract(epoch FROM told));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_test_batch_due() FROM PUBLIC;

-- Whether that notice may still be delivered: no batch was started since, and batch testing is still on.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.test_batch_state WHERE due_told_at = (p_payload->>'told_at')::timestamptz);
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_notice_is_current(jsonb) FROM PUBLIC;

-- One batch, with its tickets and failures.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_facts(b ticket_board.test_batches)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN b.id IS NOT NULL THEN jsonb_build_object(
        'id', b.id, 'commit', b.commit_hash, 'base', b.base_commit, 'reason', b.reason, 'state', b.state,
        'started_by', b.started_by, 'started_at', b.started_at, 'recorded_by', b.recorded_by,
        'finished_at', b.finished_at, 'note', b.note, 'log', b.log, 'replaced_by', b.replaced_by,
        'tickets', coalesce((SELECT jsonb_agg(jsonb_build_object('id', c.ticket_id, 'commit', c.commit_hash,
                                                                 'done_at', c.done_at) ORDER BY c.done_at, c.ticket_id)
                               FROM ticket_board.test_batch_tickets c WHERE c.batch_id = b.id), '[]'::jsonb),
        'failures', coalesce((SELECT jsonb_agg(jsonb_build_object(
                                 'suite', f.suite, 'runs', f.runs, 'by_chance', f.by_chance, 'blamed', f.blamed_commit,
                                 'log', f.log, 'recorded_by', f.recorded_by, 'recorded_at', f.recorded_at,
                                 'fault', f.fault, 'commit_verdict', f.commit_verdict, 'commit', f.judged_commit,
                                 'ticket', f.ticket_id, 'judgment', f.judgment, 'judged_by', f.judged_by,
                                 'judged_at', f.judged_at) ORDER BY f.suite)
                                FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id), '[]'::jsonb)) END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_facts(ticket_board.test_batches) FROM PUBLIC;

-- One batch by its number, however old: what a write of it answers.
CREATE OR REPLACE FUNCTION ticket_board.test_batch(p_batch bigint)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.test_batch_facts(b) FROM ticket_board.test_batches b WHERE b.id = p_batch;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch(bigint) FROM PUBLIC;

-- GET /api/test-batches: whether batch testing is on, what is due, the open batch, the last that passed, what the next
-- one would cover, every batch from the latest, and the suites known to fail by chance.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_status()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT jsonb_build_object(
        'every', e.every, 'on_since', s.on_since, 'due_told_at', s.due_told_at,
        'due', coalesce(jsonb_array_length(w.started) >= e.every, false),
        'since_started', w.started, 'since_passed', w.passed,
        'last_passed', ticket_board.test_batch_facts(ticket_board.last_passed_test_batch()),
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
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_test_batch_due(),
            ticket_board.test_batch_notice_is_current(jsonb) TO ticket_board_listener;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.test_batch_pending(text), ticket_board.test_batch_status(),
            ticket_board.test_batch(bigint),
            ticket_board.start_test_batch(text, text, text[]),
            ticket_board.record_test_batch_failure(bigint, text, jsonb, boolean, text, text),
            ticket_board.judge_test_batch_failure(bigint, text, text, text, boolean, text, text),
            ticket_board.finish_test_batch(bigint, text, text, text) TO ticket_board_service;
    END IF;
END $$;

COMMIT;
