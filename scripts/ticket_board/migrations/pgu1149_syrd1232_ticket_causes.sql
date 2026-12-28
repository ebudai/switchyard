-- SYRD-1232: a ticket says what caused it, and the repair's cost counts with that ticket.
--
--   * ticket_causes holds `caused by`: the ticket that broke something and the commit, on the ticket that repairs it.
--     The Director sets, corrects and clears it (set_ticket_cause). A circle is refused;
--   * a chain counts through to the first ticket (ticket_first_cause). The figures per model are worked out in Python
--     (ticket_causes.py), from repair_causes() beside what they already read;
--   * the facts functions of model-results and model-tries also say the causes, and the tries the finished repairs of
--     the tickets they look at. schema.sql carries the same.

BEGIN;

CREATE TABLE IF NOT EXISTS ticket_board.ticket_causes (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    cause_ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    cause_commit text CHECK (cause_commit ~ '^[0-9a-f]{7,40}$'),  -- none: a batch filed it and no commit is known
    set_by text NOT NULL,
    set_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (cause_ticket_id <> ticket_id)
);
CREATE INDEX IF NOT EXISTS ticket_causes_cause ON ticket_board.ticket_causes (cause_ticket_id);
REVOKE ALL ON ticket_board.ticket_causes FROM PUBLIC;

-- The repairs test batches filed before this: carried over. One cleared since is not brought back, because clearing
-- empties the batch's record of it too (set_ticket_cause).
INSERT INTO ticket_board.ticket_causes (ticket_id, cause_ticket_id, cause_commit, set_by, set_at)
SELECT r.ticket_id, r.cause_ticket_id,
       coalesce(r.cause_commit, CASE WHEN lower(btrim(t.commit_hash)) ~ '^[0-9a-f]{7,40}$' THEN lower(btrim(t.commit_hash)) END),
       r.filed_by, r.filed_at
  FROM ticket_board.test_batch_repairs r JOIN ticket_board.tickets t ON t.id = r.cause_ticket_id
    ON CONFLICT (ticket_id) DO NOTHING;
UPDATE ticket_board.test_batch_repairs r SET cause_commit = c.cause_commit FROM ticket_board.ticket_causes c
 WHERE c.ticket_id = r.ticket_id AND r.cause_commit IS NULL AND c.cause_commit IS NOT NULL;

-- The first ticket of a chain of causes; p_ticket itself where it has none. Circles are refused when a cause is set,
-- and the depth is bounded all the same.
CREATE OR REPLACE FUNCTION ticket_board.ticket_first_cause(p_ticket text)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH RECURSIVE chain(id, depth) AS (
        SELECT p_ticket, 0
        UNION ALL
        SELECT c.cause_ticket_id, h.depth + 1 FROM chain h JOIN ticket_board.ticket_causes c ON c.ticket_id = h.id
         WHERE h.depth < 1000
    )
    SELECT id FROM chain ORDER BY depth DESC LIMIT 1;
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_first_cause(text) FROM PUBLIC;

-- Every ticket that has a cause: its first ticket and where it stands. For the figures.
CREATE OR REPLACE FUNCTION ticket_board.repair_causes()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce(jsonb_agg(jsonb_build_object(
               'id', c.ticket_id, 'first', ticket_board.ticket_first_cause(c.ticket_id), 'state', t.state)
               ORDER BY t.ticket_number), '[]'::jsonb)
      FROM ticket_board.ticket_causes c JOIN ticket_board.tickets t ON t.id = c.ticket_id;
$$;
REVOKE ALL ON FUNCTION ticket_board.repair_causes() FROM PUBLIC;

-- One ticket's causes in both directions, as the ticket shows them. NULL where there are none.
CREATE OR REPLACE FUNCTION ticket_board.ticket_cause_status(p_ticket text)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT nullif(jsonb_strip_nulls(jsonb_build_object(
        'caused_by', (SELECT jsonb_build_object(
                          'ticket', c.cause_ticket_id, 'commit', c.cause_commit, 'set_by', c.set_by,
                          'first', ticket_board.ticket_first_cause(c.ticket_id))
                        FROM ticket_board.ticket_causes c WHERE c.ticket_id = p_ticket),
        'caused', (SELECT jsonb_agg(jsonb_build_object('id', c.ticket_id, 'commit', c.cause_commit, 'state', t.state)
                                    ORDER BY t.ticket_number)
                     FROM ticket_board.ticket_causes c JOIN ticket_board.tickets t ON t.id = c.ticket_id
                    WHERE c.cause_ticket_id = p_ticket))), '{}'::jsonb);
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_cause_status(text) FROM PUBLIC;

-- Who may say what caused a ticket. A role that finds causes is admitted here.
CREATE OR REPLACE FUNCTION ticket_board.cause_writer()
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE actor text := ticket_board.current_app_actor();
BEGIN
    IF NOT ticket_board.actor_is_director(actor) THEN
        RAISE EXCEPTION '% cannot say what caused a ticket: the Director does',
            coalesce(nullif(actor, ''), 'this caller') USING ERRCODE = '42501';
    END IF;
    RETURN actor;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.cause_writer() FROM PUBLIC;

-- Say, correct or clear (p_cause NULL) what caused a ticket. With no p_commit, the commit the causing ticket records.
CREATE OR REPLACE FUNCTION ticket_board.set_ticket_cause(p_ticket text, p_cause text, p_commit text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.cause_writer();
    v_cause text := nullif(upper(btrim(coalesce(p_cause, ''))), '');
    v_commit text := nullif(lower(btrim(coalesce(p_commit, ''))), '');
    v_old ticket_board.ticket_causes%ROWTYPE;
    v_said text;
BEGIN
    -- One change of a cause at a time, so two cannot close a circle between them.
    LOCK TABLE ticket_board.ticket_causes IN SHARE ROW EXCLUSIVE MODE;
    IF NOT EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = p_ticket) THEN
        RAISE EXCEPTION 'ticket not found: %', p_ticket;
    END IF;
    SELECT * INTO v_old FROM ticket_board.ticket_causes c WHERE c.ticket_id = p_ticket;
    IF v_cause IS NULL THEN
        IF v_old.ticket_id IS NULL THEN
            RETURN ticket_board.ticket_cause_status(p_ticket);
        END IF;
        DELETE FROM ticket_board.ticket_causes c WHERE c.ticket_id = p_ticket;
        v_said := 'Cleared caused by (was ' || v_old.cause_ticket_id || ')';
    ELSE
        IF NOT EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = v_cause) THEN
            RAISE EXCEPTION 'ticket not found: %', v_cause;
        END IF;
        IF v_cause = p_ticket OR EXISTS (
                WITH RECURSIVE chain(id, depth) AS (
                    SELECT v_cause, 0
                    UNION ALL
                    SELECT c.cause_ticket_id, h.depth + 1
                      FROM chain h JOIN ticket_board.ticket_causes c ON c.ticket_id = h.id WHERE h.depth < 1000
                )
                SELECT FROM chain WHERE id = p_ticket) THEN
            RAISE EXCEPTION '% cannot be caused by %: that is a circle', p_ticket, v_cause;
        END IF;
        IF v_commit IS NULL THEN
            SELECT nullif(lower(btrim(t.commit_hash)), '') INTO v_commit FROM ticket_board.tickets t WHERE t.id = v_cause;
        END IF;
        IF v_commit IS NULL OR v_commit !~ '^[0-9a-f]{7,40}$' THEN
            RAISE EXCEPTION 'name the commit that broke it: % records none', v_cause;
        END IF;
        INSERT INTO ticket_board.ticket_causes (ticket_id, cause_ticket_id, cause_commit, set_by)
        VALUES (p_ticket, v_cause, v_commit, v_actor)
        ON CONFLICT (ticket_id) DO UPDATE
           SET cause_ticket_id = EXCLUDED.cause_ticket_id, cause_commit = EXCLUDED.cause_commit,
               set_by = EXCLUDED.set_by, set_at = clock_timestamp();
        v_said := 'Set caused by ' || v_cause || ' at ' || left(v_commit, 12)
               || coalesce(' (was ' || v_old.cause_ticket_id || coalesce(' at ' || left(v_old.cause_commit, 12), '') || ')', '');
    END IF;
    -- A test batch's record of its repair keeps a copy of this for the batches' views: the same after every change.
    UPDATE ticket_board.test_batch_repairs
       SET cause_ticket_id = v_cause, cause_commit = CASE WHEN v_cause IS NOT NULL THEN v_commit END
     WHERE ticket_id = p_ticket;
    INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value)
    VALUES (p_ticket, v_actor, v_said, 'caused_by',
            CASE WHEN v_old.ticket_id IS NULL THEN 'null'::jsonb
                 ELSE jsonb_build_object('ticket', v_old.cause_ticket_id, 'commit', v_old.cause_commit) END,
            CASE WHEN v_cause IS NULL THEN 'null'::jsonb
                 ELSE jsonb_build_object('ticket', v_cause, 'commit', v_commit) END);
    PERFORM ticket_board.append_ticket_comment(p_ticket, v_actor, v_said || '.');
    RETURN ticket_board.ticket_cause_status(p_ticket);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.set_ticket_cause(text, text, text) FROM PUBLIC;

-- The figures read the causes beside what they read (model_results.py, model_outcomes.py). Both keep their answers and
-- gain keys that an older release does not read.
CREATE OR REPLACE FUNCTION ticket_board.model_results_facts()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.current_app_actor();
BEGIN
    IF NOT ticket_board.actor_is_director(v_actor) THEN
        RAISE EXCEPTION '% cannot call model_results', v_actor USING ERRCODE = '42501';
    END IF;
    RETURN jsonb_build_object(
        'tickets', ticket_board.model_results_tickets(NULL),
        'causes', ticket_board.repair_causes(),
        'finished', (SELECT count(*) FROM ticket_board.tickets t WHERE t.state = 'done'),
        'cancelled', (SELECT count(*) FROM ticket_board.tickets t WHERE t.state = 'cancelled'));
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.model_try_facts()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    IF ticket_board.current_actor_role() = 'ticket_board_service' THEN
        IF NOT ticket_board.actor_is_director(ticket_board.current_app_actor()) THEN
            RAISE EXCEPTION '% cannot call model_tries', ticket_board.current_app_actor() USING ERRCODE = '42501';
        END IF;
    ELSE
        PERFORM ticket_board.require_ticket_board_listener('model_try_facts');
    END IF;
    RETURN jsonb_build_object(
        'settings', coalesce((SELECT to_jsonb(s) - 'singleton' FROM ticket_board.model_try_settings s),
                             '{"enabled": false, "one_in": 5, "pinned": []}'::jsonb),
        'mappings', coalesce((SELECT m.mappings FROM ticket_board.project_complexity_config m WHERE m.singleton), '{}'::jsonb),
        'levels', (SELECT coalesce(jsonb_object_agg(l.level, to_jsonb(l) - 'level'), '{}'::jsonb) FROM ticket_board.model_try_levels l),
        'decisions', (SELECT coalesce(jsonb_agg(to_jsonb(y) || jsonb_build_object(
                          'decided_at', extract(epoch FROM y.decided_at), 'counted_at', extract(epoch FROM y.counted_at), 'state', t.state)
                          ORDER BY y.decided_at, y.ticket_id), '[]'::jsonb)
                        FROM ticket_board.model_try_tickets y JOIN ticket_board.tickets t ON t.id = y.ticket_id),
        'tickets', ticket_board.model_results_tickets(ARRAY(
            SELECT y.ticket_id FROM ticket_board.model_try_tickets y WHERE y.decided_at > clock_timestamp() - interval '180 days')),
        'causes', ticket_board.repair_causes(),
        'repairs', ticket_board.model_results_tickets(ARRAY(
            SELECT c.ticket_id FROM ticket_board.ticket_causes c
             WHERE ticket_board.ticket_first_cause(c.ticket_id) IN (
                   SELECT y.ticket_id FROM ticket_board.model_try_tickets y
                    WHERE y.decided_at > clock_timestamp() - interval '180 days'))));
END;
$$;

-- SYRD-1231's filing records the cause too, and its one line names no commit of a cause that was cleared.
-- File the ticket for one cause of what a batch left over. The suites are judged first, to one and the same commit; from
-- it the board finds the ticket that broke them, and gives the repair to the implementer of that one, before what else
-- waits for them. The finished ticket stays as it is. A cause with no ticket, or whose implementer is gone, goes where a new
-- ticket goes. p_undo: why the Director should undo the commit rather than wait for the repair.
CREATE OR REPLACE FUNCTION ticket_board.file_test_batch_ticket(p_batch bigint, p_suites text[], p_title text, p_body text,
    p_cause text, p_undo text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    actor text := ticket_board.test_batch_writer('judgment');
    b ticket_board.test_batches;
    suites text[] := ARRAY(SELECT DISTINCT btrim(s) FROM unnest(p_suites) s WHERE btrim(coalesce(s, '')) <> '' ORDER BY 1);
    cause text := nullif(upper(btrim(p_cause)), '');
    undo_reason text := coalesce(left(btrim(p_undo), 1000), '');
    title text := btrim(coalesce(p_title, ''));
    wrong text;
    broke text;
    found_cause text;
    at_commit text;
    owner text := '';
    pull text := ticket_board.declared_scheduling()->>'ready_stage';
    new_state text := 'analysis';
    new_id text;
    text_body text;
    now_at timestamptz;
BEGIN
    PERFORM FROM ticket_board.test_batch_state FOR UPDATE;
    SELECT * INTO b FROM ticket_board.test_batches WHERE CASE WHEN p_batch IS NULL THEN state <> 'replaced' ELSE id = p_batch END
     ORDER BY id DESC LIMIT 1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'there is no such test batch to file a ticket for'; END IF;
    PERFORM ticket_board.require_judge_of_test_batch(actor, p_batch, b);
    IF b.state IN ('passed', 'replaced') THEN
        RAISE EXCEPTION 'test batch % is over: %', b.id, b.state;
    END IF;
    IF title = '' OR btrim(coalesce(p_body, '')) = '' THEN
        RAISE EXCEPTION 'a repair ticket needs a title, and a text that says what is broken';
    END IF;
    IF cardinality(suites) = 0 THEN
        RAISE EXCEPTION 'name the suites this cause broke';
    END IF;
    PERFORM FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id ORDER BY f.suite FOR UPDATE;
    SELECT string_agg(s, ', ') INTO wrong FROM unnest(suites) s
     WHERE NOT EXISTS (SELECT FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id AND f.suite = s);
    IF wrong IS NOT NULL THEN RAISE EXCEPTION 'test batch % has no failure of %', b.id, wrong; END IF;
    SELECT string_agg(f.suite, ', ' ORDER BY f.suite) INTO wrong FROM ticket_board.test_batch_failures f
     WHERE f.batch_id = b.id AND f.suite = ANY (suites) AND f.fault IS NULL;
    IF wrong IS NOT NULL THEN RAISE EXCEPTION 'judge what is at fault first (batch-judge): %', wrong; END IF;
    SELECT string_agg(f.suite, ', ' ORDER BY f.suite) INTO wrong FROM ticket_board.test_batch_failures f
     WHERE f.batch_id = b.id AND f.suite = ANY (suites) AND f.fault = 'surroundings';
    IF wrong IS NOT NULL THEN RAISE EXCEPTION 'the surroundings were judged to be at fault, so there is nothing to repair here: %', wrong; END IF;
    SELECT string_agg(format('%s has %s', f.suite, f.ticket_id), ', ' ORDER BY f.suite) INTO wrong FROM ticket_board.test_batch_failures f
     WHERE f.batch_id = b.id AND f.suite = ANY (suites) AND f.ticket_id IS NOT NULL;
    IF wrong IS NOT NULL THEN RAISE EXCEPTION 'one ticket for each cause: %', wrong; END IF;
    IF (SELECT count(DISTINCT coalesce(f.judged_commit, '')) FROM ticket_board.test_batch_failures f
         WHERE f.batch_id = b.id AND f.suite = ANY (suites)) > 1 THEN
        RAISE EXCEPTION 'these suites were judged to be broken by different commits: file a ticket for each';
    END IF;
    SELECT max(f.judged_commit) INTO broke FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id AND f.suite = ANY (suites);
    IF broke IS NULL AND undo_reason <> '' THEN
        RAISE EXCEPTION 'no commit was judged to have broken this, so there is none to undo';
    END IF;

    -- The ticket behind the commit: one this batch covers, else the last one that records it.
    SELECT x.id INTO found_cause FROM (
        SELECT c.ticket_id AS id, 0 AS far, c.done_at AS at FROM ticket_board.test_batch_tickets c
         WHERE c.batch_id = b.id AND (starts_with(c.commit_hash, broke) OR starts_with(broke, c.commit_hash))
        UNION ALL
        SELECT t.id, 1, t.updated_at FROM ticket_board.tickets t
         WHERE length(coalesce(t.commit_hash, '')) >= 7
           AND (starts_with(lower(t.commit_hash), broke) OR starts_with(broke, lower(t.commit_hash)))) x
     ORDER BY x.far, x.at DESC NULLS LAST LIMIT 1;
    IF cause IS NOT NULL AND NOT EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = cause) THEN
        RAISE EXCEPTION 'ticket not found: %', cause;
    ELSIF cause IS NOT NULL AND found_cause <> cause THEN
        RAISE EXCEPTION '% is the commit of %, not of %', left(broke, 12), found_cause, cause;
    END IF;
    cause := coalesce(cause, found_cause);
    -- The cause's commit: the judged one, else the one that ticket records. Where neither is known the cause stands
    -- without a commit, and the repair's cost counts with that ticket all the same.
    at_commit := coalesce(broke, (SELECT lower(btrim(t.commit_hash)) FROM ticket_board.tickets t
                                   WHERE t.id = cause AND lower(btrim(t.commit_hash)) ~ '^[0-9a-f]{7,40}$'));
    SELECT ns.last_implementer_assignee INTO owner FROM ticket_board.ticket_notification_state ns
     WHERE ns.ticket_id = cause AND ticket_board.ticket_is_implementer_assignee(ns.last_implementer_assignee);
    owner := coalesce(owner, '');
    IF owner <> '' THEN
        new_state := coalesce(pull, (SELECT s->>'name' FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') s
                                      WHERE s->>'kind' = 'implementation' LIMIT 1), 'in_progress');
    END IF;

    SELECT format(E'Found by test batch %s on %s%s.\n%s\n\n%s\n\nWhat the batch found:\n', b.id, b.commit_hash,
                  coalesce(', compared with ' || b.base_commit, ''),
                  CASE WHEN cause IS NOT NULL THEN format('At filing the batch traced it to %s%s. `Caused by` on this ticket is the record.',
                                                          cause, coalesce(', commit ' || broke, ''))
                       WHEN broke IS NOT NULL THEN format('At filing the batch traced it to commit %s, which no ticket records.', broke)
                       ELSE 'At filing no commit was known to have caused it.' END, btrim(p_body))
           || string_agg(format('- %s: %s at fault%s%s', f.suite, f.fault,
                  coalesce('; runs: ' || (SELECT string_agg(format('%s@%s', r->>'outcome', left(r->>'commit', 12)), ', ' ORDER BY n)
                                            FROM jsonb_array_elements(f.runs) WITH ORDINALITY a(r, n)), ''),
                  CASE WHEN f.log <> '' THEN '; log: ' || f.log ELSE '' END), E'\n' ORDER BY f.suite)
      INTO text_body FROM ticket_board.test_batch_failures f WHERE f.batch_id = b.id AND f.suite = ANY (suites);
    IF undo_reason <> '' THEN
        text_body := text_body || format(E'\n\nUndoing the commit was recommended to the Director: %s', undo_reason);
    END IF;

    PERFORM ticket_board.lock_board_for_new_ticket(ARRAY[]::text[], CASE WHEN pull IS NULL THEN owner ELSE '' END);
    new_id := ticket_board.next_ticket_id();
    now_at := clock_timestamp();
    PERFORM set_config('ticket_board.new_ticket_placement', CASE WHEN owner = '' THEN 'default' ELSE '' END, true);
    INSERT INTO ticket_board.tickets (id, title, body, state, assignee, queued_for_assignee, needs_audit, created_text, updated_text,
                                      created_at, updated_at, source_json, source_file_name)
    VALUES (new_id, left(title, 300), text_body, new_state, CASE WHEN owner = '' OR pull IS NOT NULL THEN 'unassigned' ELSE owner END,
            CASE WHEN pull IS NOT NULL THEN owner ELSE '' END, true, ticket_board.utc_text(now_at), ticket_board.utc_text(now_at),
            now_at, now_at, jsonb_build_object('id', new_id, 'title', left(title, 300), 'state', new_state, 'assignee', owner, 'body', text_body,
                                               'comments', '[]'::jsonb, 'created', ticket_board.utc_text(now_at),
                                               'updated', ticket_board.utc_text(now_at)), new_id || '.json');  -- written anew below
    INSERT INTO ticket_board.first_in_queue (ticket_id, placed_by) VALUES (new_id, actor);
    INSERT INTO ticket_board.test_batch_repairs (ticket_id, batch_id, cause_ticket_id, cause_commit, undo, filed_by)
    VALUES (new_id, b.id, cause, at_commit, undo_reason, actor);
    IF cause IS NOT NULL THEN  -- so that its cost counts with that ticket; the Director corrects it (set-caused-by)
        INSERT INTO ticket_board.ticket_causes (ticket_id, cause_ticket_id, cause_commit, set_by)
        VALUES (new_id, cause, at_commit, actor);
        INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, reason, field, old_value, new_value)
        VALUES (new_id, actor, format('Filed by test batch %s', b.id), 'caused_by', 'null'::jsonb,
                jsonb_build_object('ticket', cause, 'commit', at_commit));
    END IF;
    UPDATE ticket_board.test_batch_failures SET ticket_id = new_id WHERE batch_id = b.id AND suite = ANY (suites);
    IF ticket_board.plan_policy() IS NOT NULL THEN
        INSERT INTO ticket_board.ticket_deliverables (ticket_id, unplanned_reason, set_by)
        VALUES (new_id, format('It repairs what test batch %s found.', b.id), actor)
        ON CONFLICT (ticket_id) DO NOTHING;
    END IF;
    PERFORM ticket_board.refresh_ticket_source_json(new_id);
    RETURN jsonb_build_object('ticket', new_id, 'batch', b.id);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text) FROM PUBLIC;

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
BEGIN
    SELECT * INTO b FROM ticket_board.test_batches WHERE id = p_batch;
    IF anchor IS NULL OR b.state NOT IN ('passed', 'failed') THEN
        RETURN NULL;
    END IF;
    IF b.state = 'passed' THEN
        SELECT count(*) INTO covered FROM ticket_board.test_batch_tickets WHERE batch_id = b.id;
        said := format('TEST BATCH PASSED: %s is ready, the version to offer. Batch %s, %s ticket%s. %s',
                       left(b.commit_hash, 12), b.id, covered, CASE WHEN covered = 1 THEN '' ELSE 's' END,
                       CASE WHEN repairs IS NULL THEN 'Nothing to do.'
                            WHEN repairs LIKE '% (to route%' THEN 'Route the repair that has no implementer: ' || repairs
                            ELSE 'Filed: ' || repairs END);
    ELSE
        SELECT string_agg(format('%s of %s', left(r.cause_commit, 12), coalesce(r.cause_ticket_id, 'no ticket')), ', ' ORDER BY r.ticket_id)
          INTO undo FROM ticket_board.test_batch_repairs r
         WHERE r.batch_id = b.id AND r.undo <> '' AND r.cause_commit IS NOT NULL;  -- cleared: nothing to undo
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

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT SELECT ON ticket_board.ticket_causes TO ticket_board_service;
        GRANT EXECUTE ON FUNCTION ticket_board.set_ticket_cause(text, text, text), ticket_board.repair_causes(),
            ticket_board.ticket_cause_status(text) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT SELECT ON ticket_board.ticket_causes TO ticket_board_listener;
        GRANT EXECUTE ON FUNCTION ticket_board.ticket_cause_status(text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
