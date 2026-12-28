-- SYRD-1248: a test batch that runs long is told of once, logs of old batches are removed, and the note of a ticket main
-- does not have is renewed until main has it. schema.sql carries the same objects.
BEGIN;

-- SYRD-1248: how long the job of a batch ran, and when the Director was told that one runs long, with what was said then.
ALTER TABLE ticket_board.test_batches
    ADD COLUMN IF NOT EXISTS ran_seconds double precision,
    ADD COLUMN IF NOT EXISTS long_told_at timestamptz,
    ADD COLUMN IF NOT EXISTS long_about text NOT NULL DEFAULT '';
-- A batch the program passed by itself ended when its job did; one judged later ended when it was judged.
UPDATE ticket_board.test_batches SET ran_seconds = extract(epoch FROM finished_at - started_at)
 WHERE ran_seconds IS NULL AND by_program AND state = 'passed' AND recorded_by = 'the program';

-- SYRD-1248: whether a batch has run so long that the Director is to be told, once: three times as long as the longest
-- one that passed, or six hours while none has. Not while work is paused. Nothing is stopped either way.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_runs_long(p_batch bigint)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM ticket_board.test_batches b
         WHERE b.id = p_batch AND b.state = 'running' AND b.by_program AND b.long_told_at IS NULL
           AND clock_timestamp() - b.started_at > make_interval(secs => coalesce(
                   (SELECT 3 * max(p.ran_seconds) FROM ticket_board.test_batches p WHERE p.state = 'passed'), 6 * 3600))
           AND NOT EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL));
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_runs_long(bigint) FROM PUBLIC;

-- The listener says what a batch that runs long is doing: {age, command, line, log, short_log, quiet}. The record keeps all
-- of it (`batches`); the Director's pane is typed only the first 200 characters, so how to end it comes first.
CREATE OR REPLACE FUNCTION ticket_board.note_test_batch_long(p_batch bigint, p_about jsonb)
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    anchor text := ticket_board.director_notice_anchor();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_test_batch_long');
    PERFORM FROM ticket_board.test_batches WHERE id = p_batch FOR UPDATE;
    IF anchor IS NULL OR NOT ticket_board.test_batch_runs_long(p_batch) THEN
        RETURN NULL;
    END IF;
    UPDATE ticket_board.test_batches
       SET long_told_at = clock_timestamp(),
           long_about = left(format('after %s, `%s` had written no new line for %s. It runs `%s` and writes %s. To end the '
                                    'batch: `ticket-board-write batch-result failed`. Nothing was stopped.',
                                    p_about->>'age', p_about->>'command', p_about->>'quiet', p_about->>'line',
                                    p_about->>'log'), 2000)
     WHERE id = p_batch;
    RETURN ticket_board.enqueue_notification(anchor, 'ticket_update', 'director',
        format('TEST BATCH %s RUNS LONG (%s). To end it: `ticket-board-write batch-result failed`. Log: `ticket-board-read '
               'batches`. No new line for %s in `%s`: %s',
               p_batch, p_about->>'age', p_about->>'quiet', left(p_about->>'command', 45), p_about->>'short_log'),
        jsonb_build_object('kind', 'test_batch_long', 'reason', 'test_batch_long', 'id', anchor, 'target_role', 'director',
                           'batch', p_batch),
        format('test_batch_long:%s', p_batch));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_test_batch_long(bigint, jsonb) FROM PUBLIC;

-- Of the batches whose logs the listener found, {id: started_at} for those that may go: run by the program and over, not
-- among the last ten, not the last that passed, and with no failure left unjudged.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_logs_old(p_ids bigint[])
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('test_batch_logs_old');
    RETURN coalesce((SELECT jsonb_object_agg(b.id, extract(epoch FROM b.started_at)::text)
                       FROM ticket_board.test_batches b
                      WHERE b.id = ANY (p_ids) AND b.by_program AND b.state NOT IN ('running', 'to_judge')
                        AND b.id NOT IN (SELECT l.id FROM ticket_board.test_batches l ORDER BY l.id DESC LIMIT 10)
                        AND b.id IS DISTINCT FROM (ticket_board.last_passed_test_batch()).id
                        AND NOT EXISTS (SELECT FROM ticket_board.test_batch_failures f
                                         WHERE f.batch_id = b.id AND f.fault IS NULL)), '{}'::jsonb);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_logs_old(bigint[]) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.test_batch_run_state()
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    d jsonb := ticket_board.declared_workflow();
    idle boolean := ticket_board.test_batch_every(d) IS NOT NULL AND NOT ticket_board.test_batch_work_left();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('test_batch_run_state');
    UPDATE ticket_board.test_batch_state SET idle_since = CASE WHEN idle THEN clock_timestamp() END
     WHERE (idle_since IS NOT NULL) <> idle;
    RETURN jsonb_build_object(
        'declared', CASE WHEN ticket_board.test_batch_runs(d) THEN d->'batch_testing' END,
        'next', ticket_board.next_test_batch_run(),
        -- The finished tickets, when they would make a batch due if main had them all: which it has is the listener's to say.
        -- And while some were found that main does not have: the note goes, and the count is right, soon after main
        -- has them, whatever else is on the board (SYRD-1248).
        'finished', CASE WHEN ticket_board.test_batch_due_reason(true) IS NOT NULL
                              AND NOT EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL)
                              OR EXISTS (SELECT FROM ticket_board.test_batch_state s WHERE s.ahead <> '{}'::jsonb)
                         THEN (SELECT jsonb_object_agg(p.ticket_id, p.commit_hash) FROM ticket_board.test_batch_pending('started') p) END,
        'ahead', (SELECT s.ahead FROM ticket_board.test_batch_state s),
        'cannot', (SELECT s.cannot FROM ticket_board.test_batch_state s),
        'untold', (SELECT s.asked_at IS NOT NULL AND s.asked_told_at IS NULL FROM ticket_board.test_batch_state s),
        -- A run that was asked for waits to be started, also while nothing may start it, such as through a pause.
        'asked', (SELECT s.asked_at IS NOT NULL FROM ticket_board.test_batch_state s),
        'running', (SELECT jsonb_build_object('id', b.id, 'commit', b.commit_hash, 'base', b.base_commit,
                                              'started_at', extract(epoch FROM b.started_at)::text,
                                              'age', extract(epoch FROM clock_timestamp() - b.started_at),
                                              'long', ticket_board.test_batch_runs_long(b.id))
                      FROM ticket_board.test_batches b WHERE b.state = 'running' AND b.by_program),
        'over', coalesce((SELECT jsonb_agg(o.id) FROM (SELECT b.id FROM ticket_board.test_batches b
                           WHERE b.by_program AND b.state <> 'running' ORDER BY b.id DESC LIMIT 10) o), '[]'::jsonb));
END;
$$;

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
    UPDATE ticket_board.test_batches
       SET noise = coalesce(nullif(p_result->'noise', 'null'::jsonb), '[]'::jsonb),
           -- The job's own time: the result may wait for a listener that was away (SYRD-1248).
           ran_seconds = coalesce((p_result->>'seconds')::double precision, extract(epoch FROM clock_timestamp() - b.started_at))
     WHERE id = b.id;
    ended := CASE WHEN names IS NULL THEN 'passed' ELSE 'to_judge' END;
    PERFORM ticket_board.finish_test_batch(b.id, ended, p_result->>'note', p_result->>'log');
    IF ended = 'passed' THEN  -- one to be judged was handed over with its result
        PERFORM ticket_board.tell_test_batch_result(b.id);
    END IF;
    RETURN ended;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.test_batch_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN p_payload->>'reason' = 'test_batch_offer'
                THEN ticket_board.test_batch_every(ticket_board.declared_workflow()) IS NULL
                WHEN p_payload->>'reason' = 'test_batch_cannot'
                THEN EXISTS (SELECT FROM ticket_board.test_batch_state
                              WHERE asked_told_at = (p_payload->>'told_at')::timestamptz AND cannot IS NOT NULL)
                WHEN p_payload->>'reason' = 'test_batch_long'
                THEN EXISTS (SELECT FROM ticket_board.test_batches WHERE id = (p_payload->>'batch')::bigint AND state = 'running')
                WHEN p_payload->>'result' = 'passed'
                THEN coalesce((ticket_board.last_passed_test_batch()).id = (p_payload->>'batch')::bigint, false)
                WHEN p_payload ? 'batch'
                THEN EXISTS (SELECT FROM ticket_board.test_batches
                              WHERE id = (p_payload->>'batch')::bigint AND state = p_payload->>'result'
                                AND (state <> 'to_judge' OR coalesce(judge, 'director') = p_payload->>'target_role'))
                ELSE EXISTS (SELECT FROM ticket_board.test_batch_state WHERE due_told_at = (p_payload->>'told_at')::timestamptz) END;
$$;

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
                                 'judged_at', f.judged_at) ORDER BY f.suite)
                                FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id), '[]'::jsonb)) END;
$$;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_test_batch_long(bigint, jsonb),
            ticket_board.test_batch_logs_old(bigint[]) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
