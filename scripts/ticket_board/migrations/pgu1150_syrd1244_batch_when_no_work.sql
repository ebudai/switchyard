-- SYRD-1244: a test batch is also due when nothing is left to work on.
BEGIN;

-- SYRD-1244: since when no ticket is left that somebody could work on, as the listener's passes see it, and why the
-- Director was told that a batch is due. `ahead`: the finished tickets a batch of main would leave out, each with its commit,
-- as the listener last found (note_test_batch_ahead).
ALTER TABLE ticket_board.test_batch_state
    ADD COLUMN IF NOT EXISTS idle_since timestamptz,
    ADD COLUMN IF NOT EXISTS due_told_reason text,
    ADD COLUMN IF NOT EXISTS ahead jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(ahead) = 'object');
ALTER TABLE ticket_board.test_batches DROP CONSTRAINT IF EXISTS test_batches_reason_check;
ALTER TABLE ticket_board.test_batches
    ADD CONSTRAINT test_batches_reason_check CHECK (reason IN ('due', 'no_work', 'release', 'by_hand'));

-- Whether a ticket is left that somebody could work on now: in a stage of work (project_stage_is_work, SYRD-924) that is no
-- draft, and not blocked, held by the Director, parked, or the User's to move: assigned to the User, or with a wait on the
-- User. The board stall alert passes the same over (board_stall_runnable). A blocker that can be worked on counts by itself,
-- so a chain of blocked tickets counts exactly when something at its end does. A ticket whose role waits for another role,
-- or for its provider, is still work. The stages are asked once each, not once for every ticket ever closed.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_work_left()
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH work AS MATERIALIZED (
        SELECT s.state FROM (SELECT DISTINCT t.state FROM ticket_board.tickets t) s
         WHERE ticket_board.project_stage_is_work(s.state)
           AND coalesce(ticket_board.declared_stage_kind(s.state), s.state) <> 'draft')
    SELECT EXISTS (
        SELECT FROM ticket_board.tickets t JOIN work w ON w.state = t.state
          LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
         WHERE NOT t.manually_controlled AND NOT t.parked
           AND NOT ticket_board.ticket_has_unresolved_blockers(t.id)
           AND NOT EXISTS (SELECT FROM ticket_board.workflow_roles r
                            WHERE r.definition->>'kind' = 'user' AND r.name IN (t.assignee, n.awaiting_role)));
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_work_left() FROM PUBLIC;

-- The finished tickets that make the next batch due. Not one whose commit comes after main as the board's copy of the
-- repository has it: a batch of main would leave it out, so it would make the next one due as soon as that was over, without
-- end. It counts when main has its commit, or when it is closed with another one.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_counted()
RETURNS TABLE (ticket_id text, commit_hash text, done_at timestamptz) LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = ticket_board, pg_temp AS $$
    SELECT p.ticket_id, p.commit_hash, p.done_at
      FROM ticket_board.test_batch_state s CROSS JOIN ticket_board.test_batch_pending('started') p
     WHERE s.ahead->>p.ticket_id IS DISTINCT FROM p.commit_hash
     ORDER BY p.done_at, p.ticket_id;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_counted() FROM PUBLIC;

-- Which finished tickets a batch of main would leave out, {ticket: commit}: the listener reads the repository, the
-- database cannot.
CREATE OR REPLACE FUNCTION ticket_board.note_test_batch_ahead(p_ahead jsonb)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_test_batch_ahead');
    UPDATE ticket_board.test_batch_state SET ahead = p_ahead WHERE ahead IS DISTINCT FROM p_ahead;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_test_batch_ahead(jsonb) FROM PUBLIC;

-- Why a batch is due, or NULL. 'due': enough tickets are finished since the last one was started. 'no_work': at least
-- one is, and for ten minutes nothing was left to work on. Ten minutes since the last of them was finished too, for a
-- ticket that came and went while no listener looked. Time while work is paused does not count. Not beside a batch that
-- runs or is still to be judged: starting one would take its place. What is left is asked again here, against a ticket that
-- came since the last pass. With p_all, as if main had every commit: whether it is worth looking which it has.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_due_reason(p_all boolean DEFAULT false)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE
        WHEN e.every IS NULL OR s.on_since IS NULL OR p.finished = 0 THEN NULL
        WHEN p.finished >= e.every THEN 'due'
        WHEN s.idle_since IS NOT NULL
             AND ticket_board.unpaused_since(greatest(s.idle_since, p.latest), clock_timestamp()) <= clock_timestamp() - interval '10 minutes'
             AND NOT EXISTS (SELECT FROM ticket_board.test_batches b WHERE b.state IN ('running', 'to_judge'))
             AND NOT ticket_board.test_batch_work_left() THEN 'no_work' END
      FROM ticket_board.test_batch_state s
      CROSS JOIN (SELECT ticket_board.test_batch_every(ticket_board.declared_workflow()) AS every) e
      CROSS JOIN LATERAL (SELECT count(*) AS finished, max(c.done_at) AS latest FROM (
                             SELECT a.done_at FROM ticket_board.test_batch_pending('started') a WHERE p_all
                             UNION ALL SELECT b.done_at FROM ticket_board.test_batch_counted() b WHERE NOT p_all) c) p;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_due_reason(boolean) FROM PUBLIC;

-- Start a batch on a commit. It covers the finished tickets no passed batch covers, those of a failed one among them;
-- p_covers narrows that to the tickets the board service found not to come after the commit. An open batch is
-- replaced, and never counts as passed. With no reason given it is the one the Director was told, else by_hand.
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
            coalesce(p_reason, CASE WHEN st.due_told_at IS NULL THEN 'by_hand' ELSE coalesce(st.due_told_reason, 'due') END), actor);
    INSERT INTO ticket_board.test_batch_tickets (batch_id, ticket_id, commit_hash, done_at)
    SELECT new_id, p.ticket_id, p.commit_hash, p.done_at FROM ticket_board.test_batch_pending('passed') p
     WHERE p_covers IS NULL OR p.ticket_id = ANY (p_covers);
    UPDATE ticket_board.test_batch_state SET due_told_at = NULL, due_told_reason = NULL;
    RETURN new_id;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.start_test_batch(text, text, text[]) FROM PUBLIC;

-- The listener asks on every pass: the first time a batch is due (test_batch_due_reason) since the last one was started,
-- the Director is told, once, with why, the tickets and the base. Not while work is paused: the first pass after the resume
-- tells it. What to do comes first, since the Director's pane is typed only a notice's first 200 characters. A project
-- that does not test in batches is offered it here instead, once (SYRD-1223).
CREATE OR REPLACE FUNCTION ticket_board.note_test_batch_due()
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    every integer := ticket_board.test_batch_every(ticket_board.declared_workflow());
    st ticket_board.test_batch_state;
    why text;
    ids text[];
    covered integer;
    base text;
    anchor text;
    told timestamptz := clock_timestamp();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_test_batch_due');
    IF every IS NULL THEN
        RETURN ticket_board.offer_batch_testing();
    END IF;
    SELECT * INTO st FROM ticket_board.test_batch_state;
    IF st.on_since IS NULL OR st.due_told_at IS NOT NULL
       OR ticket_board.test_batch_due_reason() IS NULL
       OR EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL) THEN
        RETURN NULL;
    END IF;
    -- Due: now with the row held, against a batch that is being started.
    SELECT * INTO st FROM ticket_board.test_batch_state FOR UPDATE;
    why := ticket_board.test_batch_due_reason();
    SELECT array_agg(c.ticket_id) INTO ids FROM ticket_board.test_batch_counted() c;
    anchor := ticket_board.director_notice_anchor();
    IF st.on_since IS NULL OR st.due_told_at IS NOT NULL OR why IS NULL OR anchor IS NULL THEN
        RETURN NULL;
    END IF;
    base := left((ticket_board.last_passed_test_batch()).commit_hash, 12);
    SELECT count(*) INTO covered FROM ticket_board.test_batch_pending('passed') p
     WHERE st.ahead->>p.ticket_id IS DISTINCT FROM p.commit_hash;
    UPDATE ticket_board.test_batch_state SET due_told_at = told, due_told_reason = why;
    RETURN ticket_board.enqueue_notification(anchor, 'ticket_update', 'director',
        format('TEST BATCH DUE: run it on main, %s (`ticket-board-read batches`). %s: %s%s%s.',
               coalesce('compared with ' || base, 'the first one here: no base yet'),
               CASE why WHEN 'no_work' THEN 'Nothing left to work on; Done' ELSE cardinality(ids) || ' Done' END,
               array_to_string(ids[1:8], ', '),
               CASE WHEN cardinality(ids) > 8 THEN format(' and %s more', cardinality(ids) - 8) ELSE '' END,
               CASE WHEN covered > cardinality(ids)
                    THEN format('; with %s of earlier batches that did not pass', covered - cardinality(ids)) ELSE '' END),
        jsonb_build_object('kind', 'test_batch_due', 'reason', 'test_batch_due', 'id', anchor, 'target_role', 'director',
                           'told_at', told, 'why', why, 'tickets', to_jsonb(ids), 'base', (ticket_board.last_passed_test_batch()).commit_hash),
        'test_batch_due:' || extract(epoch FROM told));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_test_batch_due() FROM PUBLIC;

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
        WHEN w.due IS NOT NULL AND NOT EXISTS (SELECT FROM ticket_board.test_batches WHERE state = 'to_judge')
             THEN jsonb_build_object('reason', w.due, 'commit', NULL) END
      FROM ticket_board.test_batch_state s,
           (SELECT ticket_board.declared_workflow() AS d, ticket_board.test_batch_due_reason() AS due) w;
$$;
REVOKE ALL ON FUNCTION ticket_board.next_test_batch_run() FROM PUBLIC;

-- What the listener asks on every pass: the declared commands, what to start, the batch that runs, and the latest ones
-- the program ran, whose jobs and clones it takes away once they are over. Being what every pass asks first, it also notes
-- since when nothing is left to work on (test_batch_due_reason); written only when that changes.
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
        'finished', CASE WHEN ticket_board.test_batch_due_reason(true) IS NOT NULL
                              AND NOT EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL)
                         THEN (SELECT jsonb_object_agg(p.ticket_id, p.commit_hash) FROM ticket_board.test_batch_pending('started') p) END,
        'ahead', (SELECT s.ahead FROM ticket_board.test_batch_state s),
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

-- GET /api/test-batches: whether batch testing is on, whether a program runs the batches and why it cannot, a run that was
-- asked for, what is due and why, the open batch, the last that passed, what the next one would cover, every batch from the latest, and the
-- suites known to fail by chance.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_status()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT jsonb_build_object(
        'every', e.every, 'on_since', s.on_since, 'due_told_at', s.due_told_at,
        'runs', ticket_board.test_batch_runs(ticket_board.declared_workflow()), 'cannot', s.cannot,
        'asked', CASE WHEN s.asked_at IS NOT NULL THEN jsonb_build_object('commit', s.asked_commit, 'reason', s.asked_reason,
                                                                          'by', s.asked_by, 'at', s.asked_at) END,
        'due', r.reason IS NOT NULL, 'due_reason', r.reason, 'idle_since', s.idle_since,
        'ahead', (SELECT coalesce(jsonb_agg(t.id ORDER BY t.n), '[]'::jsonb) FROM jsonb_array_elements_text(w.started) WITH ORDINALITY t(id, n)
                   WHERE NOT EXISTS (SELECT FROM ticket_board.test_batch_counted() c WHERE c.ticket_id = t.id)),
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
      CROSS JOIN (SELECT ticket_board.test_batch_due_reason() AS reason) r
      CROSS JOIN (SELECT coalesce((SELECT jsonb_agg(p.ticket_id) FROM ticket_board.test_batch_pending('started') p),
                                  '[]'::jsonb) AS started,
                         coalesce((SELECT jsonb_agg(p.ticket_id) FROM ticket_board.test_batch_pending('passed') p),
                                  '[]'::jsonb) AS passed) w;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_status() FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_test_batch_ahead(jsonb) TO ticket_board_listener;
    END IF;
END;
$$;

COMMIT;
