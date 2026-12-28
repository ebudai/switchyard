-- SYRD-1230: a program runs each test batch and records the result, with no model when all passes.
BEGIN;

-- A project that declares a test command (`batch_testing.run` in its workflow document) has its batches run by its own
-- account: the listener starts the job, and writes here what it found. schema.sql carries the same objects.
ALTER TABLE ticket_board.test_batches
    ADD COLUMN IF NOT EXISTS by_program boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS cut_short boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS noise jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(noise) = 'array');
ALTER TABLE ticket_board.test_batch_failures
    ADD COLUMN IF NOT EXISTS finding text CHECK (finding IN ('break', 'by_chance', 'red_before', 'no_result', 'not_run'));
ALTER TABLE ticket_board.test_batch_state
    ADD COLUMN IF NOT EXISTS asked_at timestamptz,
    ADD COLUMN IF NOT EXISTS asked_by text,
    ADD COLUMN IF NOT EXISTS asked_commit text,
    ADD COLUMN IF NOT EXISTS asked_reason text,
    ADD COLUMN IF NOT EXISTS asked_told_at timestamptz,  -- when the Director was told that this run cannot start
    ADD COLUMN IF NOT EXISTS cannot text;  -- why the listener cannot run a batch here, as it last found

-- Whether this project has a test command a program can run.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_runs(p_document jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce(btrim(p_document->'batch_testing'->>'run') <> '', false);
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_runs(jsonb) FROM PUBLIC;

-- Batch testing turned on or off by a change of the workflow document. On: finished tickets count towards the next
-- batch from now, and on a board with no batch yet towards what that batch covers too, so an old project is not told
-- of every ticket it ever finished. A changed number restarts nothing. A run asked for goes with the test command.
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
    IF NOT ticket_board.test_batch_runs(NEW.document) THEN
        UPDATE ticket_board.test_batch_state
           SET asked_at = NULL, asked_by = NULL, asked_commit = NULL, asked_reason = NULL, asked_told_at = NULL, cannot = NULL
         WHERE asked_at IS NOT NULL OR cannot IS NOT NULL;
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_batch_testing_declared() FROM PUBLIC;

-- Root's provisioning packet, run again on a board that already runs a workflow, keeps what the board decides itself:
-- its stall threshold (SYRD-724), and how it tests in batches, its test commands with it.
CREATE OR REPLACE FUNCTION ticket_board.provisioned_workflow(p_document jsonb)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN d IS NULL THEN p_document
                ELSE (p_document - 'board_stall' - 'batch_testing')
                     || CASE WHEN ticket_board.declared_board_stall_seconds() IS NULL THEN '{}'::jsonb
                             ELSE jsonb_build_object('board_stall', jsonb_build_object(
                                      'threshold_seconds', ticket_board.declared_board_stall_seconds())) END
                     || CASE WHEN ticket_board.test_batch_every(d) IS NULL THEN '{}'::jsonb
                             ELSE jsonb_build_object('batch_testing', d->'batch_testing') END
           END
      FROM (SELECT ticket_board.declared_workflow() AS d) w;
$$;

-- Who may write which part of the record: 'run' is the batch, its failures and its result, 'judgment' what was judged
-- of a failure. The Director writes both. The listener writes the run of the batches the program runs, only through
-- the functions made for that. A role that judges is admitted here, to its own part. Returns who is recorded.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_writer(p_part text)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE actor text;
BEGIN
    IF p_part = 'run' AND coalesce(nullif(nullif(current_setting('role', true), ''), 'none'), session_user) = 'ticket_board_listener' THEN
        RETURN 'the program';
    END IF;
    actor := ticket_board.current_app_actor();
    IF NOT ticket_board.actor_is_director(actor) THEN
        RAISE EXCEPTION '% cannot write the % of a test batch: the record is the Director''s',
            coalesce(nullif(actor, ''), 'this caller'), p_part USING ERRCODE = '42501';
    END IF;
    RETURN actor;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_writer(text) FROM PUBLIC;

-- What the program should start now, or NULL: a run that was asked for, or the batch that is due. Nothing while work
-- is paused or a batch runs. One still to be judged is not replaced by the next that is due: what it left over would
-- be lost. A run that was asked for does replace it.
CREATE OR REPLACE FUNCTION ticket_board.next_test_batch_run()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE
        WHEN NOT ticket_board.test_batch_runs(d)
             OR EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL)
             OR EXISTS (SELECT FROM ticket_board.test_batches WHERE state = 'running') THEN NULL
        WHEN s.asked_at IS NOT NULL THEN jsonb_build_object('reason', s.asked_reason, 'commit', s.asked_commit)
        WHEN s.on_since IS NOT NULL
             AND NOT EXISTS (SELECT FROM ticket_board.test_batches WHERE state = 'to_judge')
             AND (SELECT count(*) FROM ticket_board.test_batch_pending('started')) >= ticket_board.test_batch_every(d)
             THEN jsonb_build_object('reason', 'due', 'commit', NULL) END
      FROM ticket_board.test_batch_state s, (SELECT ticket_board.declared_workflow() AS d) w;
$$;
REVOKE ALL ON FUNCTION ticket_board.next_test_batch_run() FROM PUBLIC;

-- What the listener asks on every pass: the declared commands, what to start, the batch that runs, and the latest ones
-- the program ran, whose jobs and clones it takes away once they are over.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_run_state()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE d jsonb := ticket_board.declared_workflow();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('test_batch_run_state');
    RETURN jsonb_build_object(
        'declared', CASE WHEN ticket_board.test_batch_runs(d) THEN d->'batch_testing' END,
        'next', ticket_board.next_test_batch_run(),
        'cannot', (SELECT s.cannot FROM ticket_board.test_batch_state s),
        'untold', (SELECT s.asked_at IS NOT NULL AND s.asked_told_at IS NULL FROM ticket_board.test_batch_state s),
        'running', (SELECT jsonb_build_object('id', b.id, 'commit', b.commit_hash, 'base', b.base_commit,
                                              'started_at', extract(epoch FROM b.started_at)::text,
                                              'age', extract(epoch FROM clock_timestamp() - b.started_at))
                      FROM ticket_board.test_batches b WHERE b.state = 'running' AND b.by_program),
        'over', coalesce((SELECT jsonb_agg(o.id) FROM (SELECT b.id FROM ticket_board.test_batches b
                           WHERE b.by_program AND b.state <> 'running' ORDER BY b.id DESC LIMIT 10) o), '[]'::jsonb));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_run_state() FROM PUBLIC;

-- The listener found that it cannot run a batch here, and why, or (NULL) that it can. When a run was asked for, which
-- would now wait for good, the Director is told once; while work is paused, after the resume.
CREATE OR REPLACE FUNCTION ticket_board.note_test_batch_cannot(p_why text)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    why text := nullif(left(btrim(coalesce(p_why, '')), 300), '');
    st ticket_board.test_batch_state;
    anchor text := ticket_board.director_notice_anchor();
    told timestamptz := clock_timestamp();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_test_batch_cannot');
    SELECT * INTO st FROM ticket_board.test_batch_state FOR UPDATE;
    UPDATE ticket_board.test_batch_state SET cannot = why WHERE cannot IS DISTINCT FROM why;
    IF why IS NULL OR anchor IS NULL OR st.asked_at IS NULL OR st.asked_told_at IS NOT NULL
       OR ticket_board.next_test_batch_run() IS NULL THEN
        RETURN NULL;
    END IF;
    UPDATE ticket_board.test_batch_state SET asked_told_at = told;
    RETURN ticket_board.enqueue_notification(anchor, 'ticket_update', 'director',
        left(format('TEST BATCH CANNOT START: put this right and it starts by itself, or run it yourself: %s', why), 200),
        jsonb_build_object('kind', 'test_batch_cannot', 'reason', 'test_batch_cannot', 'id', anchor, 'target_role', 'director',
                           'told_at', told),
        'test_batch_cannot:' || extract(epoch FROM told));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_test_batch_cannot(text) FROM PUBLIC;

-- The Director asks for a run: of a commit, or of main as it is when the run starts. It waits while work is paused.
CREATE OR REPLACE FUNCTION ticket_board.request_test_batch_run(p_commit text, p_reason text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('run');
    b ticket_board.test_batches;
BEGIN
    PERFORM FROM ticket_board.test_batch_state FOR UPDATE;
    IF NOT ticket_board.test_batch_runs(ticket_board.declared_workflow()) THEN
        RAISE EXCEPTION 'this project declares no test command (batch_testing.run in its workflow document): run the batch yourself and record it with batch-start';
    END IF;
    SELECT * INTO b FROM ticket_board.test_batches WHERE state = 'running';
    IF FOUND THEN
        RAISE EXCEPTION 'test batch % is running on %, and one runs at a time: wait for it, or end it with batch-result failed',
            b.id, left(b.commit_hash, 12);
    END IF;
    UPDATE ticket_board.test_batch_state
       SET asked_at = clock_timestamp(), asked_by = actor, asked_commit = nullif(lower(btrim(p_commit)), ''),
           asked_reason = coalesce(p_reason, 'by_hand'), asked_told_at = NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.request_test_batch_run(text, text) FROM PUBLIC;

-- The listener starts what next_test_batch_run says, asked again with the row held: NULL when that changed meanwhile.
CREATE OR REPLACE FUNCTION ticket_board.start_test_batch_run(p_commit text, p_covers text[])
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    wanted jsonb;
    new_id bigint;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('start_test_batch_run');
    PERFORM FROM ticket_board.test_batch_state FOR UPDATE;
    wanted := ticket_board.next_test_batch_run();
    IF wanted IS NULL OR coalesce(wanted->>'commit', p_commit) <> p_commit THEN
        RETURN NULL;
    END IF;
    new_id := ticket_board.start_test_batch(p_commit, wanted->>'reason', p_covers);
    UPDATE ticket_board.test_batches SET by_program = true WHERE id = new_id;
    UPDATE ticket_board.test_batch_state
       SET asked_at = NULL, asked_by = NULL, asked_commit = NULL, asked_reason = NULL, asked_told_at = NULL, cannot = NULL;
    RETURN new_id;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.start_test_batch_run(text, text[]) FROM PUBLIC;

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
    anchor text;
    covered integer;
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
    anchor := ticket_board.director_notice_anchor();
    IF anchor IS NOT NULL THEN
        SELECT count(*) INTO covered FROM ticket_board.test_batch_tickets WHERE batch_id = b.id;
        PERFORM ticket_board.enqueue_notification(anchor, 'ticket_update', 'director',
            CASE WHEN ended = 'passed'
                 THEN format('TEST BATCH PASSED: %s is ready, the version to offer. Batch %s, %s ticket%s. Nothing to do.',
                             left(b.commit_hash, 12), b.id, covered, CASE WHEN covered = 1 THEN '' ELSE 's' END)
                 ELSE left(format('TEST BATCH TO JUDGE: batch-judge what batch %s left over, then batch-result (`ticket-board-read batches`). %s on %s: %s',
                             b.id, cardinality(names), left(b.commit_hash, 12), array_to_string(names, ', ')), 200) END,
            jsonb_build_object('kind', 'test_batch_result', 'reason', 'test_batch_result', 'id', anchor,
                               'target_role', 'director', 'batch', b.id, 'result', ended),
            format('test_batch_result:%s', b.id));
    END IF;
    RETURN ended;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_test_batch_run(bigint, jsonb) FROM PUBLIC;

-- Whether a notice about a batch may still be delivered. One that is due: no batch was started since, and batch testing
-- is still on. A result: it still stands, and for one that passed no later one did. A run that cannot start: it still
-- waits, and still cannot.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN p_payload->>'reason' = 'test_batch_cannot'
                THEN EXISTS (SELECT FROM ticket_board.test_batch_state
                              WHERE asked_told_at = (p_payload->>'told_at')::timestamptz AND cannot IS NOT NULL)
                WHEN p_payload->>'result' = 'passed'
                THEN coalesce((ticket_board.last_passed_test_batch()).id = (p_payload->>'batch')::bigint, false)
                WHEN p_payload ? 'batch'
                THEN EXISTS (SELECT FROM ticket_board.test_batches
                              WHERE id = (p_payload->>'batch')::bigint AND state = p_payload->>'result')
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
        'by_program', b.by_program, 'cut_short', b.cut_short, 'noise', b.noise,
        'tickets', coalesce((SELECT jsonb_agg(jsonb_build_object('id', c.ticket_id, 'commit', c.commit_hash,
                                                                 'done_at', c.done_at) ORDER BY c.done_at, c.ticket_id)
                               FROM ticket_board.test_batch_tickets c WHERE c.batch_id = b.id), '[]'::jsonb),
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
        GRANT EXECUTE ON FUNCTION ticket_board.test_batch_run_state(), ticket_board.test_batch_pending(text),
            ticket_board.note_test_batch_cannot(text),
            ticket_board.start_test_batch_run(text, text[]),
            ticket_board.record_test_batch_run(bigint, jsonb) TO ticket_board_listener;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.request_test_batch_run(text, text) TO ticket_board_service;
    END IF;
END $$;

COMMIT;
