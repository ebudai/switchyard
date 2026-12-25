-- SYRD-1127: batch testing -- a ticket's test time, and one notice to the Director past the limit.
BEGIN;

-- SYRD-1127: the clock time a ticket spent testing, and the Director's one notice when it passes the project's limit.
--
-- A test run is a command under an implementer's or Audit's pane that declared itself to the board
-- (switchyard-bounded, tests/sweep.py). The listener's lease pass records each one here, since the leases
-- themselves are deleted after a week. A ticket's test time is the union of its runs: overlapping runs count once.
-- schema.sql carries the same objects; rbac.sql grants the listener and the board service.

CREATE TABLE IF NOT EXISTS ticket_board.ticket_test_runs (
    lease_id bigint NOT NULL,  -- execution_leases.id; no reference, since leases are pruned
    declared_at timestamptz NOT NULL,  -- tells one session's declarations apart: each is its own run
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    role text NOT NULL,
    command text NOT NULL DEFAULT '',
    label text NOT NULL DEFAULT '',
    started_at timestamptz NOT NULL,
    seen_at timestamptz NOT NULL,  -- the last look that found it declared
    PRIMARY KEY (lease_id, declared_at),
    CHECK (seen_at >= started_at)
);
CREATE INDEX IF NOT EXISTS ticket_test_runs_ticket_idx ON ticket_board.ticket_test_runs (ticket_id);

-- The Director is told once for a ticket, whatever round it is in after.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_test_notices (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    total_seconds integer NOT NULL,
    noticed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON ticket_board.ticket_test_runs, ticket_board.ticket_test_notices FROM PUBLIC;

-- Whose runs count: an implementer's, or Audit's, the owner of a review stage that Audit signs off.
CREATE OR REPLACE FUNCTION ticket_board.test_run_counts(p_role text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE
        WHEN ticket_board.declared_workflow() IS NULL THEN
            lower(btrim(coalesce(p_role, ''))) = 'audit' OR ticket_board.ticket_usage_is_implementer(p_role, '')
        ELSE ticket_board.ticket_usage_is_implementer(p_role, '') OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') s,
                          jsonb_array_elements_text(coalesce(s->'owners', '[]'::jsonb)) o(owner_name)
             WHERE lower(btrim(o.owner_name)) = lower(btrim(coalesce(p_role, '')))
               AND s->>'kind' = 'review' AND ticket_board.review_measure_stage(s->>'name') = 'review')
    END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_run_counts(text) FROM PUBLIC;

-- A ticket's test time: the union of its runs, how many there were, and the longest three.
CREATE OR REPLACE FUNCTION ticket_board.ticket_test_time(p_ticket text)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN count(*) = 0 THEN NULL ELSE jsonb_build_object(
        'seconds', (SELECT round(coalesce(sum(extract(epoch FROM upper(span) - lower(span))), 0))::bigint
                      FROM unnest((SELECT range_agg(tstzrange(started_at, seen_at))
                                     FROM ticket_board.ticket_test_runs WHERE ticket_id = p_ticket)) span),
        'runs', count(*),
        'longest', (SELECT jsonb_agg(jsonb_build_object('role', role, 'seconds',
                        round(extract(epoch FROM seen_at - started_at))::bigint, 'command', command, 'label', label)
                        ORDER BY seen_at - started_at DESC, lease_id, declared_at)
                      FROM (SELECT * FROM ticket_board.ticket_test_runs WHERE ticket_id = p_ticket
                             ORDER BY seen_at - started_at DESC, lease_id, declared_at LIMIT 3) longest)) END
      FROM ticket_board.ticket_test_runs WHERE ticket_id = p_ticket;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_test_time(text) FROM PUBLIC;

-- The listener's record of one look at a declared run. A lease is one shell session, which may declare one command
-- after another, so a run is one declaration. The first look keeps when it started, held to the session leader's own
-- start and to now; later looks move only its end. Returns the ticket's time and whether it was told already,
-- or NULL for a run that counts for no ticket.
CREATE OR REPLACE FUNCTION ticket_board.record_ticket_test_run(p_lease bigint, p_declared_at timestamptz,
    p_command text, p_label text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    l ticket_board.execution_leases%ROWTYPE;
    looked timestamptz := clock_timestamp();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_ticket_test_run');
    SELECT * INTO l FROM ticket_board.execution_leases WHERE id = p_lease;
    IF NOT FOUND OR l.ticket_id IS NULL OR NOT ticket_board.test_run_counts(l.role) THEN
        RETURN NULL;
    END IF;
    INSERT INTO ticket_board.ticket_test_runs AS r
        (lease_id, declared_at, ticket_id, role, command, label, started_at, seen_at)
    VALUES (l.id, coalesce(p_declared_at, l.started_at), l.ticket_id, l.role,
            left(coalesce(nullif(p_command, ''), l.command), 240), left(coalesce(p_label, ''), 120),
            least(greatest(coalesce(p_declared_at, l.started_at), l.started_at), looked), looked)
    ON CONFLICT (lease_id, declared_at) DO UPDATE SET seen_at = greatest(r.seen_at, looked);
    RETURN jsonb_build_object('ticket', l.ticket_id,
        'seconds', ticket_board.ticket_test_time(l.ticket_id)->'seconds',
        'told', EXISTS (SELECT FROM ticket_board.ticket_test_notices n WHERE n.ticket_id = l.ticket_id));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_test_run(bigint, timestamptz, text, text) FROM PUBLIC;

-- The one notice. It stops nothing and goes to the Director alone.
CREATE OR REPLACE FUNCTION ticket_board.note_ticket_test_time(p_ticket text, p_seconds integer, p_what text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_ticket_test_time');
    IF btrim(coalesce(p_what, '')) = '' THEN
        RETURN false;
    END IF;
    INSERT INTO ticket_board.ticket_test_notices (ticket_id, total_seconds)
    SELECT t.id, p_seconds FROM ticket_board.tickets t WHERE t.id = p_ticket
    ON CONFLICT (ticket_id) DO NOTHING;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    PERFORM ticket_board.enqueue_notification(
        p_ticket, 'ticket_update', 'director', p_what,
        jsonb_build_object('kind', 'test_time', 'id', p_ticket, 'target_role', 'director', 'message', p_what),
        'test_time:' || p_ticket);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_ticket_test_time(text, integer, text) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.ticket_test_time(text),
            ticket_board.record_ticket_test_run(bigint, timestamptz, text, text),
            ticket_board.note_ticket_test_time(text, integer, text) TO ticket_board_listener;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT SELECT ON ticket_board.ticket_test_runs TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION ticket_board.ticket_test_time(text) TO ticket_board_service;
    END IF;
END $$;

COMMIT;
