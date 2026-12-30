-- SYRD-1301: a ticket closed after a batch starts whose commit is already in that batch's commit is covered by it,
-- and a due batch never runs on a commit a finished batch has already judged.
BEGIN;

-- Exact-commit coverage on ticket close (SYRD-1301): when a ticket enters done (or updates its commit while done) with
-- the exact commit of an existing non-replaced batch, attach it to that batch immediately so the batch record and
-- pending counters agree without waiting for a listener pass. Prefers a passed batch, then an open batch, then failed.
CREATE OR REPLACE FUNCTION ticket_board.note_ticket_covered_by_test_batch()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_commit text := lower(btrim(coalesce(NEW.commit_hash, '')));
    v_done_at timestamptz;
    v_batch bigint;
BEGIN
    IF NEW.state <> 'done' OR length(v_commit) < 7 THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.state = 'done' AND lower(btrim(coalesce(OLD.commit_hash, ''))) = v_commit THEN
        RETURN NULL;
    END IF;
    SELECT n.entered_current_state_at INTO v_done_at
      FROM ticket_board.ticket_notification_state n
      CROSS JOIN ticket_board.test_batch_state s
     WHERE n.ticket_id = NEW.id AND n.entered_current_state_at >= s.counting_since;
    IF v_done_at IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT b.id INTO v_batch
      FROM ticket_board.test_batches b
     WHERE b.state <> 'replaced'
       AND (starts_with(b.commit_hash, v_commit) OR starts_with(v_commit, b.commit_hash))
     ORDER BY CASE b.state WHEN 'passed' THEN 0 WHEN 'running' THEN 1 WHEN 'to_judge' THEN 2 ELSE 3 END,
              b.id DESC
     LIMIT 1;
    IF v_batch IS NOT NULL THEN
        INSERT INTO ticket_board.test_batch_tickets (batch_id, ticket_id, commit_hash, done_at)
        VALUES (v_batch, NEW.id, v_commit, v_done_at)
        ON CONFLICT (batch_id, ticket_id) DO UPDATE
           SET commit_hash = EXCLUDED.commit_hash, done_at = EXCLUDED.done_at;
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_ticket_covered_by_test_batch() FROM PUBLIC;
DROP TRIGGER IF EXISTS tickets_zzz_test_batch_cover ON ticket_board.tickets;
CREATE TRIGGER tickets_zzz_test_batch_cover AFTER INSERT OR UPDATE OF state, commit_hash ON ticket_board.tickets
    FOR EACH ROW EXECUTE FUNCTION ticket_board.note_ticket_covered_by_test_batch();

-- Ancestor-commit coverage reported by the listener (SYRD-1301): {ticket: {"batch": id, "commit": hash}}. The listener
-- checks git ancestry against existing batches and records tickets whose commit is already contained in a batch's commit.
CREATE OR REPLACE FUNCTION ticket_board.note_test_batch_covered(p_covered jsonb)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_test_batch_covered');
    IF p_covered IS NULL OR jsonb_typeof(p_covered) <> 'object' THEN
        RAISE EXCEPTION 'covered tickets must be a JSON object';
    END IF;
    INSERT INTO ticket_board.test_batch_tickets (batch_id, ticket_id, commit_hash, done_at)
    SELECT b.id, t.id, lower(btrim(t.commit_hash)), n.entered_current_state_at
      FROM jsonb_each(p_covered) e(ticket_id, info)
      JOIN ticket_board.test_batch_state s ON true
      JOIN ticket_board.tickets t ON t.id = e.ticket_id AND t.state = 'done'
       AND jsonb_typeof(e.info) = 'object'
       AND lower(btrim(t.commit_hash)) = lower(btrim(coalesce(e.info->>'commit', '')))
       AND btrim(t.commit_hash) <> ''
      JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
       AND n.entered_current_state_at >= s.counting_since
      JOIN ticket_board.test_batches b ON b.id = (e.info->>'batch')::bigint
       AND b.state <> 'replaced'
    ON CONFLICT (batch_id, ticket_id) DO UPDATE
       SET commit_hash = EXCLUDED.commit_hash, done_at = EXCLUDED.done_at;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_test_batch_covered(jsonb) FROM PUBLIC;

-- What the listener asks on every pass: the declared commands, what to start, the batch that runs, and the latest ones
-- the program ran, whose jobs and clones it takes away once they are over. Being what every pass asks first, it also notes
-- since when nothing is left to work on (test_batch_due_reason); written only when that changes.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_run_state()
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    d jsonb := ticket_board.declared_workflow();
    idle boolean := ticket_board.test_batch_every(d) IS NOT NULL AND NOT ticket_board.test_batch_work_left();
    open_id bigint := (SELECT b.id FROM ticket_board.test_batches b WHERE b.state IN ('running', 'to_judge') LIMIT 1);
    cover jsonb;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('test_batch_run_state');
    UPDATE ticket_board.test_batch_state SET idle_since = CASE WHEN idle THEN clock_timestamp() END
     WHERE (idle_since IS NOT NULL) <> idle;
    -- SYRD-1301: the batches whose commit may already contain a ticket closed after they started, in priority order:
    -- the last batch that passed, the open batch, and (when none is open) the last that failed.
    SELECT coalesce(jsonb_agg(jsonb_build_object('id', c.id, 'commit', c.commit_hash, 'state', c.state) ORDER BY c.prio), '[]'::jsonb)
      INTO cover
      FROM (
          SELECT p.id, p.commit_hash, p.state, 0 AS prio
            FROM (SELECT * FROM ticket_board.test_batches WHERE state = 'passed' ORDER BY id DESC LIMIT 1) p
          UNION ALL
          SELECT o.id, o.commit_hash, o.state, 1 AS prio
            FROM ticket_board.test_batches o WHERE o.id = open_id
          UNION ALL
          SELECT f.id, f.commit_hash, f.state, 2 AS prio
            FROM (SELECT * FROM ticket_board.test_batches WHERE open_id IS NULL AND state = 'failed' ORDER BY id DESC LIMIT 1) f
      ) c;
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
        -- SYRD-1301: finished tickets not yet recorded in the open batch (or in any batch when none is open), to check
        -- whether an existing batch's commit already contains theirs.
        'pending', CASE WHEN cover <> '[]'::jsonb THEN (
                       SELECT jsonb_object_agg(p.ticket_id, p.commit_hash)
                         FROM ticket_board.test_batch_pending(CASE WHEN open_id IS NOT NULL THEN 'passed' ELSE 'started' END) p
                        WHERE open_id IS NULL OR NOT EXISTS (
                              SELECT FROM ticket_board.test_batch_tickets c
                               WHERE c.batch_id = open_id AND c.ticket_id = p.ticket_id
                                 AND (c.done_at = p.done_at OR c.commit_hash = p.commit_hash))) END,
        'cover_batches', cover,
        'judged', coalesce((SELECT jsonb_agg(DISTINCT b.commit_hash) FROM ticket_board.test_batches b
                             WHERE b.state IN ('passed', 'failed') AND NOT b.cut_short), '[]'::jsonb),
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
REVOKE ALL ON FUNCTION ticket_board.test_batch_run_state() FROM PUBLIC;

-- The listener starts what next_test_batch_run says, asked again with the row held: NULL when that changed meanwhile,
-- or when a due batch would run on a commit a finished batch has already judged (SYRD-1301).
CREATE OR REPLACE FUNCTION ticket_board.start_test_batch_run(p_commit text, p_covers text[])
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    st ticket_board.test_batch_state;
    wanted jsonb;
    new_id bigint;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('start_test_batch_run');
    SELECT * INTO st FROM ticket_board.test_batch_state FOR UPDATE;
    wanted := ticket_board.next_test_batch_run();
    IF wanted IS NULL OR coalesce(wanted->>'commit', p_commit) <> p_commit THEN
        RETURN NULL;
    END IF;
    IF st.asked_at IS NULL AND EXISTS (
        SELECT FROM ticket_board.test_batches b
         WHERE b.commit_hash = lower(btrim(p_commit))
           AND b.state IN ('passed', 'failed') AND NOT b.cut_short) THEN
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

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_test_batch_covered(jsonb) TO ticket_board_listener;
    END IF;
END;
$$;

COMMIT;
