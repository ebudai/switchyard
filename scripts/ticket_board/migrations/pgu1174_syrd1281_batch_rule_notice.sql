-- SYRD-1281: turning batch testing on or off (or changing its commands) tells each role holding handed-over work in
-- Implementation or a review once, right away, re-renders for another handed-over ticket if the named one leaves
-- before delivery, and drops any queued rule notice overtaken by a later change or when no handed-over work remains.
-- schema.sql carries the same functions.
BEGIN;

-- Format the immediate rule notice for one role's ticket (SYRD-1281).
CREATE OR REPLACE FUNCTION ticket_board.test_batch_rule_message(
    p_ticket_id text,
    p_part text,
    p_was_on boolean,
    p_now_on boolean,
    p_is_full boolean,
    p_is_partial boolean,
    p_pick text,
    p_run text
)
RETURNS text LANGUAGE plpgsql IMMUTABLE SET search_path = ticket_board, pg_temp AS $$
DECLARE
    prefix text;
BEGIN
    IF p_now_on THEN
        prefix := CASE WHEN p_was_on THEN 'Batch testing updated' ELSE 'Batch testing is now on' END;
        IF p_part = 'implementation' THEN
            IF p_is_full THEN
                RETURN format('%s (%s, test tier full): run every test for this ticket%s.',
                              prefix, p_ticket_id,
                              CASE WHEN p_run IS NOT NULL THEN format(': `%s`', p_run) ELSE '' END);
            END IF;
            RETURN format('%s (%s): run only the tests this ticket touches%s and record them.',
                          prefix, p_ticket_id,
                          CASE WHEN p_pick IS NOT NULL THEN format(', picked with `%s`,', p_pick) ELSE '' END);
        END IF;
        IF p_is_full THEN
            RETURN format('%s (%s, test tier full): check that a run of every test is recorded for this ticket, and add focused checks.',
                          prefix, p_ticket_id);
        END IF;
        RETURN format('%s (%s): review the recorded test runs and add focused checks; do not run every test.',
                      prefix, p_ticket_id);
    END IF;
    IF p_part = 'implementation' THEN
        IF p_is_partial THEN
            RETURN format('Batch testing is now off (%s, test tier partial): keep this ticket''s partial test tier; run only the tests it touches.',
                          p_ticket_id);
        END IF;
        RETURN format('Batch testing is now off (%s): run the full test suite for this ticket, not only the tests it touches.',
                      p_ticket_id);
    END IF;
    IF p_is_partial THEN
        RETURN format('Batch testing is now off (%s, test tier partial): keep this ticket''s partial test tier; review the recorded partial runs and add focused checks.',
                      p_ticket_id);
    END IF;
    RETURN format('Batch testing is now off (%s): check that a full test run is recorded for this ticket, not only the tests it touches.',
                  p_ticket_id);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_rule_message(text, text, boolean, boolean, boolean, boolean, text, text) FROM PUBLIC;

-- Choose the best currently eligible handed-over ticket per active non-director role (or for one role / one ticket)
-- for immediate batch-testing rule notices (SYRD-1281).
CREATE OR REPLACE FUNCTION ticket_board.test_batch_rule_targets(
    p_document jsonb,
    p_role text DEFAULT NULL,
    p_ticket_id text DEFAULT NULL
)
RETURNS TABLE(role_name text, ticket_id text, part text, is_full boolean, is_partial boolean)
LANGUAGE sql STABLE SET search_path = ticket_board, pg_temp AS $$
    SELECT DISTINCT ON (r->>'name')
           r->>'name' AS role_name,
           t.id AS ticket_id,
           CASE s->>'kind' WHEN 'implementation' THEN 'implementation' ELSE 'review' END AS part,
           coalesce(t.workflow_flags->>'test_tier' = 'full', false) AS is_full,
           coalesce(t.workflow_flags->>'test_tier' = 'partial', false) AS is_partial
      FROM ticket_board.tickets t
      JOIN jsonb_array_elements(p_document->'stages') s ON s->>'name' = t.state
      JOIN jsonb_array_elements(p_document->'roles') r ON r->>'name' = t.assignee
     WHERE p_document IS NOT NULL
       AND (p_role IS NULL OR r->>'name' = p_role)
       AND (p_ticket_id IS NULL OR t.id = p_ticket_id)
       AND coalesce((r->>'active')::boolean, true)
       AND r->>'name' <> 'director'
       AND t.state <> 'research_review'
       AND NOT ticket_board.plan_ticket(t)
       AND ticket_board.ticket_active_handed_at(t.id, r->>'name') IS NOT NULL
       AND ((s->>'kind' = 'implementation' AND ticket_board.role_has_kind(r, 'implementer'))
            OR (s->>'kind' = 'review' AND ticket_board.role_has_kind(r, 'reviewer')
                AND coalesce(s->>'gate', '') NOT IN ('needs_documentation', 'needs_inspection')))
     ORDER BY r->>'name',
              (NOT t.manually_controlled
               AND NOT EXISTS (SELECT FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved)) DESC,
              (t.id = ticket_board.ticket_current_reserved_ticket(r->>'name')) DESC NULLS LAST,
              ticket_board.ticket_active_handed_at(t.id, r->>'name') DESC,
              t.ticket_number DESC;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_rule_targets(jsonb, text, text) FROM PUBLIC;

-- Batch testing turned on or off by a change of the workflow document. On: finished tickets count towards the next
-- batch from now, and on a board with no batch yet towards what that batch covers too, so an old project is not told
-- of every ticket it ever finished. A changed number restarts nothing. A run asked for goes with the test command.
-- A project that chose it once is not offered it again when it turns it off (SYRD-1223).
-- Turning it on or off, or changing the commands a role's rule names, tells each role currently holding handed-over work
-- in Implementation or a review once, right away (SYRD-1281).
CREATE OR REPLACE FUNCTION ticket_board.note_batch_testing_declared()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    now_at timestamptz := clock_timestamp();
    was_on boolean;
    now_on boolean;
    old_pick text;
    new_pick text;
    old_run text;
    new_run text;
    msg text;
    target record;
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
    IF TG_OP = 'UPDATE' THEN
        was_on := ticket_board.test_batch_every(OLD.document) IS NOT NULL;
        now_on := ticket_board.test_batch_every(NEW.document) IS NOT NULL;
        old_pick := OLD.document->'batch_testing'->>'pick';
        new_pick := NEW.document->'batch_testing'->>'pick';
        old_run := OLD.document->'batch_testing'->>'run';
        new_run := NEW.document->'batch_testing'->>'run';
        IF was_on <> now_on OR (now_on AND (old_pick IS DISTINCT FROM new_pick OR old_run IS DISTINCT FROM new_run)) THEN
            FOR target IN SELECT * FROM ticket_board.test_batch_rule_targets(NEW.document)
            LOOP
                IF was_on AND now_on THEN
                    CONTINUE WHEN target.part <> 'implementation';
                    CONTINUE WHEN NOT target.is_full AND old_pick IS NOT DISTINCT FROM new_pick;
                    CONTINUE WHEN target.is_full AND old_run IS NOT DISTINCT FROM new_run;
                END IF;
                msg := ticket_board.test_batch_rule_message(
                    target.ticket_id, target.part, was_on, now_on, target.is_full, target.is_partial, new_pick, new_run
                );
                DELETE FROM ticket_board.ticket_notification_queue
                 WHERE target_role = target.role_name
                   AND payload->>'reason' = 'test_batch_rule';
                PERFORM ticket_board.enqueue_notification(
                    target.ticket_id,
                    'ticket_update',
                    target.role_name,
                    msg,
                    jsonb_build_object(
                        'kind', 'test_batch_rule',
                        'reason', 'test_batch_rule',
                        'id', target.ticket_id,
                        'target_role', target.role_name,
                        'part', target.part,
                        'was_on', was_on,
                        'on', now_on,
                        'full', target.is_full,
                        'partial', target.is_partial,
                        'pick', new_pick,
                        'run', new_run,
                        'revision', NEW.revision
                    ),
                    format('test_batch_rule:%s:%s', target.role_name, NEW.revision)
                );
            END LOOP;
        END IF;
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_batch_testing_declared() FROM PUBLIC;

-- When a queued test_batch_rule notice's named ticket left before delivery, re-render the notice for another
-- handed-over ticket the role still holds (SYRD-1281). Returns NULL when the named ticket still stands (keep the
-- queued text) or when no handed-over ticket remains.
CREATE OR REPLACE FUNCTION ticket_board.test_batch_rule_delivered_text(p_payload jsonb)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    d jsonb := ticket_board.declared_workflow();
    role_name text := p_payload->>'target_role';
    fb record;
BEGIN
    IF d IS NULL OR coalesce(role_name, '') = '' THEN
        RETURN NULL;
    END IF;
    IF EXISTS (SELECT FROM ticket_board.test_batch_rule_targets(d, role_name, coalesce(p_payload->>'id', ''))) THEN
        RETURN NULL;
    END IF;
    SELECT * INTO fb FROM ticket_board.test_batch_rule_targets(d, role_name);
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    RETURN ticket_board.test_batch_rule_message(
        fb.ticket_id, fb.part, coalesce((p_payload->>'was_on')::boolean, false),
        (p_payload->>'on')::boolean, fb.is_full, fb.is_partial,
        d->'batch_testing'->>'pick', d->'batch_testing'->>'run'
    );
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.test_batch_rule_delivered_text(jsonb) FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.test_batch_rule_delivered_text(jsonb) TO ticket_board_listener;
    END IF;
END $$;

-- Whether a notice about a batch may still be delivered. One that is due: no batch was started since, and batch testing
-- is still on. A result: it still stands, and for one that passed no later one did. A run that cannot start: it still
-- waits, and still cannot. An offer of batch testing: it is still off. A rule notice (SYRD-1281): the rule it carries
-- still matches the workflow and the role still holds the named handed-over ticket (or another handed-over eligible
-- ticket if the named one left before delivery).
CREATE OR REPLACE FUNCTION ticket_board.test_batch_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN p_payload->>'reason' = 'test_batch_offer'
                THEN ticket_board.test_batch_every(ticket_board.declared_workflow()) IS NULL
                WHEN p_payload->>'reason' = 'test_batch_rule'
                THEN EXISTS (
                    WITH w AS (SELECT ticket_board.declared_workflow() AS d),
                         named AS (
                             SELECT n.*
                               FROM w, ticket_board.test_batch_rule_targets(
                                   w.d, coalesce(p_payload->>'target_role', ''), coalesce(p_payload->>'id', '')
                               ) n
                              WHERE w.d IS NOT NULL
                                AND (ticket_board.test_batch_every(w.d) IS NOT NULL) = (p_payload->>'on')::boolean
                         ),
                         fallback AS (
                             SELECT fb.*
                               FROM w, ticket_board.test_batch_rule_targets(
                                   w.d, coalesce(p_payload->>'target_role', '')
                               ) fb
                              WHERE w.d IS NOT NULL
                                AND (ticket_board.test_batch_every(w.d) IS NOT NULL) = (p_payload->>'on')::boolean
                                AND NOT EXISTS (SELECT FROM named)
                         )
                    SELECT 1 FROM w, named n
                     WHERE CASE WHEN (p_payload->>'on')::boolean
                                THEN n.is_full = coalesce((p_payload->>'full')::boolean, false)
                                     AND CASE WHEN p_payload->>'part' = 'implementation' AND n.is_full
                                              THEN (w.d->'batch_testing'->>'run') IS NOT DISTINCT FROM (p_payload->>'run')
                                              WHEN p_payload->>'part' = 'implementation'
                                              THEN (w.d->'batch_testing'->>'pick') IS NOT DISTINCT FROM (p_payload->>'pick')
                                              ELSE true END
                                ELSE n.is_partial = coalesce((p_payload->>'partial')::boolean, false)
                           END
                    UNION ALL
                    SELECT 1 FROM fallback fb
                     WHERE NOT coalesce((p_payload->>'was_on')::boolean, false)
                        OR NOT (p_payload->>'on')::boolean
                        OR fb.part = 'implementation')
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
REVOKE ALL ON FUNCTION ticket_board.test_batch_notice_is_current(jsonb) FROM PUBLIC;

COMMIT;
