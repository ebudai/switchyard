-- SYRD-1303: a test batch is told of as running long after ten minutes at the least, not after three times the longest
-- that passed when that is under ten minutes. schema.sql carries the same function.
BEGIN;

-- SYRD-1248: whether a batch has run so long that the Director is to be told, once: three times as long as the longest
-- one that passed or six hours while none has, never under ten minutes (SYRD-1303). Not while paused; nothing is stopped.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_runs_long(p_batch bigint)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM ticket_board.test_batches b
         WHERE b.id = p_batch AND b.state = 'running' AND b.by_program AND b.long_told_at IS NULL
           AND clock_timestamp() - b.started_at > make_interval(secs => greatest(600, coalesce(
                   (SELECT 3 * max(p.ran_seconds) FROM ticket_board.test_batches p WHERE p.state = 'passed'), 6 * 3600)))
           AND NOT EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL));
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_runs_long(bigint) FROM PUBLIC;

COMMIT;
