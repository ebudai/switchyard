-- SYRD-1223: batch testing is offered once to a project that does not use it, its hand-offs say how to test, and the
-- Director is told of the guides an upgrade left because they were edited.
BEGIN;

-- When batch testing was offered to this project's Director, or chosen without that: it is offered once.
ALTER TABLE ticket_board.test_batch_state ADD COLUMN IF NOT EXISTS offered_at timestamptz;
UPDATE ticket_board.test_batch_state SET offered_at = on_since WHERE on_since IS NOT NULL AND offered_at IS NULL;
-- A board with neither a workflow nor a ticket is being made now, not upgraded: `switchyard new` declares batch testing
-- itself, so there is nothing to offer.
UPDATE ticket_board.test_batch_state SET offered_at = clock_timestamp()
 WHERE offered_at IS NULL AND NOT EXISTS (SELECT FROM ticket_board.workflow_configuration)
   AND NOT EXISTS (SELECT FROM ticket_board.tickets);

-- Batch testing turned on or off by a change of the workflow document. On: finished tickets count towards the next
-- batch from now, and on a board with no batch yet towards what that batch covers too, so an old project is not told
-- of every ticket it ever finished. A changed number restarts nothing. A run asked for goes with the test command.
-- A project that chose it once is not offered it again when it turns it off (SYRD-1223).
CREATE OR REPLACE FUNCTION ticket_board.note_batch_testing_declared()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE now_at timestamptz := clock_timestamp();
BEGIN
    IF ticket_board.test_batch_every(NEW.document) IS NULL THEN
        UPDATE ticket_board.test_batch_state SET on_since = NULL, due_told_at = NULL WHERE on_since IS NOT NULL;
    ELSE
        UPDATE ticket_board.test_batch_state
           SET on_since = now_at, due_told_at = NULL, offered_at = coalesce(offered_at, now_at),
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

-- A project that does not test in batches: its Director is told once what that is, that it is recommended, and the
-- command that turns it on. Nothing changes by itself. While work is paused, or while the board has no ticket to carry
-- a notice, it waits.
CREATE OR REPLACE FUNCTION ticket_board.offer_batch_testing()
RETURNS bigint LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    anchor text;
    told timestamptz := clock_timestamp();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('offer_batch_testing');
    IF NOT EXISTS (SELECT FROM ticket_board.test_batch_state WHERE offered_at IS NULL)
       OR EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL) THEN
        RETURN NULL;
    END IF;
    anchor := ticket_board.director_notice_anchor();
    IF anchor IS NULL THEN
        RETURN NULL;
    END IF;
    UPDATE ticket_board.test_batch_state SET offered_at = told WHERE offered_at IS NULL;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    RETURN ticket_board.enqueue_notification(anchor, 'ticket_update', 'director',
        'RECOMMENDED: test in batches. A ticket runs only the tests it touches. Main is tested whole once per 5 tickets. '
        'Turn it on: `ticket-board-write batch-testing on` (--dry-run shows it)',
        jsonb_build_object('kind', 'test_batch_offer', 'reason', 'test_batch_offer', 'id', anchor, 'target_role', 'director',
                           'told_at', told),
        'test_batch_offer');
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.offer_batch_testing() FROM PUBLIC;

-- The listener asks on every pass: the first time enough tickets are finished since the last batch was started, the
-- Director is told, once, with the tickets and the base. Not while work is paused: the first pass after the resume
-- tells it. What to do comes first, since the Director's pane is typed only a notice's first 200 characters. A project
-- that does not test in batches is offered it here instead, once (SYRD-1223).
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
    IF every IS NULL THEN
        RETURN ticket_board.offer_batch_testing();
    END IF;
    SELECT * INTO st FROM ticket_board.test_batch_state;
    IF st.on_since IS NULL OR st.due_told_at IS NOT NULL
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

-- Whether a notice about a batch may still be delivered. One that is due: no batch was started since, and batch testing
-- is still on. A result: it still stands, and for one that passed no later one did. A run that cannot start: it still
-- waits, and still cannot. An offer of batch testing: it is still off.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN p_payload->>'reason' = 'test_batch_offer'
                THEN ticket_board.test_batch_every(ticket_board.declared_workflow()) IS NULL
                WHEN p_payload->>'reason' = 'test_batch_cannot'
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

-- How the role a ticket is handed to is to test it, on a project that tests in batches; NULL for any other project, stage
-- or role. `part` is 'implementation' for an implementer in an implementation stage, and 'review' for a reviewer who
-- reviews the work itself, which neither the documentation nor the inspection gate does. A research finding and a plan are
-- documents: there are no tests to run for them, and no recorded runs to review.
CREATE OR REPLACE FUNCTION ticket_board.ticket_test_rule(p_ticket text, p_role text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE d jsonb := ticket_board.declared_workflow();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('ticket_test_rule');
    IF ticket_board.test_batch_every(d) IS NULL THEN
        RETURN NULL;
    END IF;
    RETURN (
        SELECT jsonb_build_object(
                   'part', CASE s->>'kind' WHEN 'implementation' THEN 'implementation' ELSE 'review' END,
                   'full', coalesce(t.workflow_flags->>'test_tier' = 'full', false),
                   'run', d->'batch_testing'->>'run', 'pick', d->'batch_testing'->>'pick')
          FROM ticket_board.tickets t
          JOIN jsonb_array_elements(d->'stages') s ON s->>'name' = t.state
          JOIN jsonb_array_elements(d->'roles') r ON r->>'name' = p_role
         WHERE t.id = p_ticket AND t.assignee = p_role AND t.state <> 'research_review' AND NOT ticket_board.plan_ticket(t)
           AND ((s->>'kind' = 'implementation' AND ticket_board.role_has_kind(r, 'implementer'))
                OR (s->>'kind' = 'review' AND ticket_board.role_has_kind(r, 'reviewer')
                    AND coalesce(s->>'gate', '') NOT IN ('needs_documentation', 'needs_inspection'))));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_test_rule(text, text) FROM PUBLIC;

-- Which guides an upgrade left as they are, edited here or not known to be unedited, and the Director was told of: a guide is
-- told of again only when a later release has other text for it.
CREATE TABLE IF NOT EXISTS ticket_board.guides_left_told (
    name text NOT NULL CHECK (btrim(name) <> '' AND length(name) <= 200),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),  -- of the text the release has
    told_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (name, digest)
);
REVOKE ALL ON ticket_board.guides_left_told FROM PUBLIC;

-- The listener found these guides left by an upgrade: [{"name", "digest"}]. 'told' when the Director is told now, 'known'
-- when there is nothing new to say, 'later' while work is paused or the board has no ticket to carry a notice.
CREATE OR REPLACE FUNCTION ticket_board.note_guides_left(p_guides jsonb, p_message text)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    anchor text;
    fresh text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_guides_left');
    IF btrim(coalesce(p_message, '')) = '' OR length(p_message) > 1000 THEN
        RAISE EXCEPTION 'a notice about guides carries a message of 1 to 1000 characters';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('ticket_board.guides_left_told'));
    SELECT string_agg(g->>'digest', '' ORDER BY g->>'name') INTO fresh FROM jsonb_array_elements(p_guides) g
     WHERE NOT EXISTS (SELECT FROM ticket_board.guides_left_told l WHERE l.name = g->>'name' AND l.digest = g->>'digest');
    IF fresh IS NULL THEN
        RETURN 'known';
    END IF;
    anchor := ticket_board.director_notice_anchor();
    IF anchor IS NULL OR EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL) THEN
        RETURN 'later';
    END IF;
    INSERT INTO ticket_board.guides_left_told (name, digest)
    SELECT DISTINCT g->>'name', g->>'digest' FROM jsonb_array_elements(p_guides) g ON CONFLICT DO NOTHING;
    PERFORM ticket_board.enqueue_notification(anchor, 'ticket_update', 'director', p_message,
        jsonb_build_object('kind', 'guides_left', 'reason', 'guides_left', 'id', anchor, 'target_role', 'director'),
        'guides_left:' || md5(fresh));
    RETURN 'told';
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_guides_left(jsonb, text) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.ticket_test_rule(text, text), ticket_board.note_guides_left(jsonb, text)
            TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
