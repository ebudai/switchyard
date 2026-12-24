-- SYRD-1137: the Publisher moves an approved change onto a main that went on without it, instead of sending it back.
--
--   * publication_attempts.published and publisher_finish record both commits, and the ticket takes the published one
--     with every sign-off and everything recorded of the approved one;
--   * a return for main having moved, and for nothing about the work, is recorded as that (ticket_parent_returns), and
--     the complexity outcomes and the trials leave it out;
--   * the gate before User Review reads which commit was published.
-- schema.sql carries the same.

BEGIN;

-- The commit main carries, when it is not the approved candidate itself: the Publisher moved it onto a main that had
-- gone on (facts.moved has both, the patch-id and the main it was moved onto), or main held the same change already.
ALTER TABLE ticket_board.publication_attempts ADD COLUMN IF NOT EXISTS published text NOT NULL DEFAULT ''
    CHECK (published = '' OR published ~ '^[0-9a-f]{40}$');

-- A ticket sent back only because main had moved. It says nothing about the work, so no figure counts it as a kick-back.
-- answer_id is Audit's verdict; the Publisher's returns have none.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_parent_returns (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    action text NOT NULL,
    actor text NOT NULL,
    answer_id bigint UNIQUE REFERENCES ticket_board.ticket_review_answers(id) ON DELETE CASCADE,
    commit_hash text NOT NULL DEFAULT '',
    base_commit text,
    returned_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS ticket_parent_returns_ticket ON ticket_board.ticket_parent_returns (ticket_id, returned_at);
REVOKE ALL ON ticket_board.ticket_parent_returns FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_parent_returns_id_seq FROM PUBLIC;

-- Audit's kick-backs for the parent alone, known once the next verdict is: nothing had to be fixed, and the work came
-- back on another base (review_comparison.rebase_only is the same rule). Each is recorded once, and taken off the count
-- of the ticket's kick-backs, which the move itself had added to. NULL settles every ticket.
CREATE OR REPLACE FUNCTION ticket_board.settle_parent_returns(p_ticket text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT v.* FROM (
            SELECT a.*, lead(a.base_commit) OVER (PARTITION BY a.ticket_id ORDER BY a.id) AS next_base
              FROM ticket_board.ticket_review_answers a
             WHERE a.problems IS NOT NULL AND (p_ticket IS NULL OR a.ticket_id = p_ticket)) v
         WHERE v.action = 'audit_kick_back' AND v.problems = 0 AND v.next_base <> v.base_commit
           AND NOT EXISTS (SELECT FROM ticket_board.ticket_parent_returns p WHERE p.answer_id = v.id)
         ORDER BY v.id
    LOOP
        INSERT INTO ticket_board.ticket_parent_returns (ticket_id, action, actor, answer_id, commit_hash, base_commit, returned_at)
        VALUES (r.ticket_id, r.action, r.actor, r.id, r.commit_hash, r.base_commit, r.recorded_at);
        -- Only one that was counted: where work is pulled, a return can go to a queue, and those are not.
        UPDATE ticket_board.ticket_complexity_reworks w SET audit_kickbacks = w.audit_kickbacks - 1
         WHERE w.ticket_id = r.ticket_id AND w.audit_kickbacks > 0
           AND EXISTS (SELECT FROM ticket_board.ticket_stage_periods p
                        WHERE p.ticket_id = r.ticket_id AND p.kind = 'review'
                          AND p.left_at BETWEEN r.recorded_at - interval '1 minute' AND r.recorded_at
                          AND ticket_board.review_measure_stage(p.left_to) = 'implementation');
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.settle_parent_returns(text) FROM PUBLIC;

-- The ticket takes the commit main carries in place of the approved one. It is the same change by the same people, so
-- everything the board recorded of the approved commits -- who produced it, its documentation layer, the User's steps --
-- is of the new ones from here. Within publisher_finish only: its window is open, and no sign-off or stage moves.
CREATE OR REPLACE FUNCTION ticket_board.adopt_moved_candidate(p_ticket text, p_moved jsonb)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE became jsonb;
BEGIN
    SELECT jsonb_object_agg(c->>'approved', c->>'published') INTO became FROM jsonb_array_elements(p_moved->'commits') c;
    PERFORM set_config('ticket_board.workflow_actor', 'publisher', true);
    PERFORM set_config('ticket_board.moved_candidate', p_ticket, true);
    UPDATE ticket_board.tickets SET commit_hash = p_moved->>'published' WHERE id = p_ticket;
    PERFORM set_config('ticket_board.moved_candidate', '', true);
    PERFORM set_config('ticket_board.workflow_actor', '', true);
    UPDATE ticket_board.ticket_audit_returns r
       SET producer_commit = coalesce(became->>r.producer_commit, r.producer_commit),
           documentation_commit = coalesce(became->>r.documentation_commit, r.documentation_commit),
           base_commit = coalesce(became->>r.base_commit, r.base_commit),
           entry_commit = coalesce(became->>r.entry_commit, r.entry_commit)
     WHERE r.ticket_id = p_ticket;
    UPDATE ticket_board.ticket_documentation_layers l
       SET commit_hash = coalesce(became->>l.commit_hash, l.commit_hash),
           parent_commit = coalesce(became->>l.parent_commit, l.parent_commit)
     WHERE l.ticket_id = p_ticket;
    UPDATE ticket_board.ticket_uat_instructions u SET for_commit = became->>u.for_commit
     WHERE u.ticket_id = p_ticket AND became ? u.for_commit;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.adopt_moved_candidate(text, jsonb) FROM PUBLIC;

-- Those two records follow from who changed the commit. A move is nobody's revision: adopt_moved_candidate keeps them.
DROP TRIGGER IF EXISTS tickets_z_audit_return ON ticket_board.tickets;
CREATE TRIGGER tickets_z_audit_return AFTER UPDATE ON ticket_board.tickets
    FOR EACH ROW WHEN (current_setting('ticket_board.moved_candidate', true) IS DISTINCT FROM NEW.id)
    EXECUTE FUNCTION ticket_board.record_audit_return();
DROP TRIGGER IF EXISTS tickets_z_documentation_layer ON ticket_board.tickets;
CREATE TRIGGER tickets_z_documentation_layer AFTER UPDATE ON ticket_board.tickets
    FOR EACH ROW WHEN (current_setting('ticket_board.moved_candidate', true) IS DISTINCT FROM NEW.id)
    EXECUTE FUNCTION ticket_board.record_documentation_layer();

CREATE OR REPLACE FUNCTION ticket_board.uat_missing_gates(cfg jsonb, doc jsonb, p_stage text)
RETURNS text[] LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE onward text[]; reached text[] := ARRAY[p_stage]; grown boolean := true; missing text[] := ARRAY[]::text[];
    s jsonb; publisher boolean := ticket_board.publisher_declared(cfg);
BEGIN
    SELECT coalesce(array_agg(x->>'name'), ARRAY[]::text[]) INTO onward
      FROM jsonb_array_elements(cfg->'stages') x WHERE x->>'kind' = 'implementation';
    WHILE grown LOOP
        grown := false;
        FOR s IN SELECT x FROM jsonb_array_elements(cfg->'stages') x
                 WHERE x->>'name' <> p_stage AND NOT (x->>'name' = ANY(onward))
                   AND NOT ticket_board.declared_parking_stage(x->>'name')
                   AND (EXISTS (SELECT FROM jsonb_array_elements(cfg->'stages') f
                                WHERE f->>'name' = ANY(onward) AND f->>'skip_to' = x->>'name')
                        OR EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') t
                                   WHERE t->>'from' = ANY(onward) AND t->>'to' = x->>'name'
                                     AND t->>'primitive' IN ('approve', 'move')))
        LOOP
            onward := onward || (s->>'name');
            grown := true;
        END LOOP;
    END LOOP;
    grown := true;
    WHILE grown LOOP
        grown := false;
        FOR s IN SELECT x FROM jsonb_array_elements(cfg->'stages') x
                 WHERE x->>'name' = ANY(onward) AND x->>'kind' <> 'implementation'
                   AND NOT (x->>'name' = ANY(reached))
                   AND (x->>'skip_to' = ANY(reached)
                        OR EXISTS (SELECT FROM jsonb_array_elements(cfg->'transitions') t
                                   WHERE t->>'from' = x->>'name' AND t->>'to' = ANY(reached)
                                     AND t->>'primitive' IN ('approve', 'move')))
        LOOP
            reached := reached || (s->>'name');
            grown := true;
            IF s->>'signoff' IS NOT NULL
               AND (s->>'gate' IS NULL OR ticket_board.workflow_flag(doc, s->>'gate', cfg))
               AND NOT ticket_board.workflow_flag(doc, s->>'signoff', cfg) THEN
                missing := missing || (s->>'signoff');
            END IF;
        END LOOP;
    END LOOP;
    IF publisher AND 'publication' = ANY(reached) AND NOT EXISTS (
        SELECT FROM ticket_board.publication_attempts a
         WHERE a.ticket_id = doc->>'id' AND a.state = 'published'
           AND coalesce(nullif(a.published, ''), a.candidate) = coalesce(doc->>'commit_hash', '')) THEN
        missing := missing || 'publication'::text;
    END IF;
    RETURN (SELECT coalesce(array_agg(m ORDER BY m), ARRAY[]::text[]) FROM unnest(missing) m);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.publisher_finish(
    p_attempt bigint, p_outcome text, p_text text, p_facts jsonb, p_repairs jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE cfg jsonb := ticket_board.declared_workflow(); attempt ticket_board.publication_attempts;
    t ticket_board.tickets; action_name text; tr jsonb; problem text; missing text[]; verified text;
    moved jsonb; published_as text := ''; candidate text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('publisher_finish');
    action_name := CASE p_outcome WHEN 'published' THEN 'publication_published' WHEN 'returned' THEN 'publication_return'
                                  WHEN 'escalated' THEN 'publication_escalate' END;
    IF action_name IS NULL OR btrim(coalesce(p_text, '')) = '' THEN
        RAISE EXCEPTION 'publisher_finish needs an outcome (published, returned or escalated) and its text'
            USING ERRCODE = '22023';
    END IF;
    IF NOT ticket_board.publisher_declared(cfg) THEN
        RAISE EXCEPTION 'this board''s workflow does not declare the Publisher' USING ERRCODE = '42501';
    END IF;
    attempt := ticket_board.publication_attempt_current(p_attempt);
    IF attempt.id IS NULL THEN
        SELECT * INTO attempt FROM ticket_board.publication_attempts WHERE id = p_attempt;
        IF FOUND AND p_outcome = 'published' AND attempt.state = 'superseded' THEN
            PERFORM ticket_board.append_ticket_comment(attempt.ticket_id, 'publisher',
                'The ticket left publication before this could be recorded, so it was not moved. ' || p_text);
        END IF;
        RETURN jsonb_build_object('recorded', false, 'superseded', true);
    END IF;
    SELECT * INTO t FROM ticket_board.tickets WHERE id = attempt.ticket_id;
    IF NOT ticket_board.publication_ready(t) THEN
        RAISE EXCEPTION '% is not ready for the Publisher (held, parked or blocked); nothing was recorded', t.id
            USING ERRCODE = '55000';
    END IF;
    -- SYRD-849: a finding the Director accepted for publication takes the finding's moves: on to done when
    -- published, back to its researcher when returned.
    IF ticket_board.publication_is_finding(t.id) THEN
        action_name := CASE p_outcome WHEN 'published' THEN 'finding_published'
                                      WHEN 'returned' THEN 'finding_publication_return' ELSE action_name END;
    END IF;
    SELECT x INTO tr FROM jsonb_array_elements(cfg->'transitions') x
     WHERE x->>'from' = 'publication' AND x->>'action' = action_name AND x->'actors' = '["publisher"]'::jsonb;
    IF tr IS NULL THEN
        RAISE EXCEPTION 'this board''s workflow does not declare %', action_name USING ERRCODE = '42501';
    END IF;
    IF p_outcome = 'published' THEN
        -- Recorded only for what was verified: the journal reached `verified`
        -- for this commit, or there is no commit to publish at all.
        IF NOT (attempt.step = 'verified' OR (t.commit_exempt AND btrim(coalesce(t.commit_hash, '')) = '')) THEN
            RAISE EXCEPTION 'publication of % is not verified (journal step %); nothing was recorded', t.id, attempt.step
                USING ERRCODE = '55000';
        END IF;
        verified := lower(coalesce(nullif(coalesce(p_facts, '{}'::jsonb)->>'candidate_full', ''),
                                   nullif(attempt.facts->>'candidate_full', ''), ''));
        IF btrim(coalesce(t.commit_hash, '')) <> '' AND NOT (verified ~ '^[0-9a-f]{40}$'
                                                            AND left(verified, length(t.commit_hash)) = lower(t.commit_hash)) THEN
            RAISE EXCEPTION 'the verified commit % is not %''s recorded candidate %; nothing was recorded',
                coalesce(nullif(verified, ''), 'none'), t.id, t.commit_hash USING ERRCODE = '42501';
        END IF;
        missing := ticket_board.publication_missing_signoffs(cfg, to_jsonb(t));
        IF cardinality(missing) > 0 THEN
            RAISE EXCEPTION '% is missing sign-off %; the Publisher does not waive a gate', t.id,
                array_to_string(missing, ', ') USING ERRCODE = '42501';
        END IF;
        problem := ticket_board.publication_size_problem(t.id, nullif(verified, ''));
        IF problem <> '' THEN
            RAISE EXCEPTION '%', problem USING ERRCODE = '42501';
        END IF;
        -- SYRD-1137: main carries the approved change as another commit. Only the move that the journal verified, of
        -- this candidate, and with every commit of it named.
        moved := coalesce(p_facts, '{}'::jsonb)->'moved';
        IF jsonb_typeof(moved) = 'object' THEN
            published_as := lower(coalesce(moved->>'published', ''));
            IF published_as !~ '^[0-9a-f]{40}$' OR published_as = verified OR moved->>'approved' IS DISTINCT FROM verified
               OR moved->'commits'->-1->>'approved' IS DISTINCT FROM verified
               OR moved->'commits'->-1->>'published' IS DISTINCT FROM published_as
               OR moved IS DISTINCT FROM attempt.facts->'moved' THEN
                RAISE EXCEPTION 'the journal did not verify % as %''s candidate % moved; nothing was recorded',
                    coalesce(nullif(published_as, ''), 'no commit'), t.id, verified USING ERRCODE = '42501';
            END IF;
        END IF;
    END IF;
    candidate := t.commit_hash;
    PERFORM ticket_board.append_ticket_comment(t.id, 'publisher', p_text);
    PERFORM set_config('ticket_board.publisher_ticket', t.id, true);
    IF published_as <> '' THEN
        PERFORM ticket_board.adopt_moved_candidate(t.id, moved);
    END IF;
    PERFORM set_config('ticket_board.workflow_action', action_name, true);
    PERFORM set_config('ticket_board.workflow_actor', 'publisher', true);
    UPDATE ticket_board.tickets SET state = tr->>'to' WHERE id = t.id;
    PERFORM set_config('ticket_board.workflow_action', '', true);
    PERFORM set_config('ticket_board.workflow_actor', '', true);
    PERFORM set_config('ticket_board.publisher_ticket', '', true);
    SELECT * INTO t FROM ticket_board.tickets WHERE id = t.id;
    IF t.state = 'publication' THEN
        RAISE EXCEPTION '% did not leave publication', t.id USING ERRCODE = '55000';
    END IF;
    UPDATE ticket_board.publication_attempts
       SET state = CASE p_outcome WHEN 'published' THEN 'published' WHEN 'returned' THEN 'returned' ELSE 'escalated' END,
           facts = facts || coalesce(p_facts, '{}'::jsonb), repairs = coalesce(p_repairs, repairs),
           published = published_as,
           detail = left(p_text, 4000), finished_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = attempt.id;
    IF p_outcome = 'returned' AND coalesce(p_facts, '{}'::jsonb)->'parent_only' = 'true'::jsonb THEN
        INSERT INTO ticket_board.ticket_parent_returns (ticket_id, action, actor, commit_hash, base_commit)
        VALUES (t.id, action_name, 'publisher', candidate, p_facts->'parents'->>0);
    END IF;
    RETURN jsonb_build_object('recorded', true, 'state', t.state, 'assignee', t.assignee);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.record_review_answers(
    p_ticket text, p_action text, p_problems integer, p_effort text, p_missed integer,
    p_commit text, p_base text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.current_app_actor();
BEGIN
    IF ticket_board.current_actor_role() <> 'ticket_board_service'
       OR NOT (CASE WHEN p_missed IS NOT NULL THEN ticket_board.actor_is_director(v_actor)
                   WHEN ticket_board.declared_workflow() IS NULL THEN v_actor = 'audit'
                   ELSE EXISTS (SELECT FROM ticket_board.workflow_roles r
                                 WHERE r.name = v_actor AND (r.definition->>'active')::boolean
                                   AND ticket_board.role_has_kind(r.definition, 'reviewer')) END) THEN
        RAISE EXCEPTION '% cannot record the answers of %', v_actor, p_action USING ERRCODE = '42501';
    END IF;
    INSERT INTO ticket_board.ticket_review_answers (ticket_id, action, actor, problems, effort, missed, commit_hash,
                                                    base_commit)
    VALUES (p_ticket, p_action, v_actor, p_problems, p_effort, p_missed, coalesce(p_commit, ''),
            nullif(p_base, ''));
    PERFORM ticket_board.settle_parent_returns(p_ticket);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.review_trial_facts()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_auditors text[];
    v_tokens_since timestamptz;
    v_trials jsonb;
    v_tickets jsonb;
BEGIN
    PERFORM ticket_board.require_review_trial_actor();
    SELECT coalesce(array_agg(DISTINCT o.name), ARRAY['audit']) INTO v_auditors
      FROM jsonb_array_elements(coalesce(ticket_board.declared_workflow()->'stages', '[]'::jsonb)) s,
           jsonb_array_elements_text(coalesce(s->'owners', '[]'::jsonb)) o(name)
     WHERE ticket_board.review_measure_stage(s->>'name') = 'review';
    SELECT c.tracking_since INTO v_tokens_since FROM ticket_board.project_complexity_config c;
    SELECT coalesce(jsonb_agg(to_jsonb(r) || jsonb_build_object('family', ticket_board.model_family(r.runtime, r.model),
                                                               'started_at', extract(epoch FROM r.started_at),
                                                               'stopped_at', extract(epoch FROM r.stopped_at))
                              ORDER BY r.id), '[]'::jsonb)
      INTO v_trials FROM ticket_board.review_trials r;
    WITH marks AS (
        SELECT m.ticket_id, jsonb_object_agg(m.trial_id::text, m.by_hand) AS trials
          FROM ticket_board.review_trial_tickets m WHERE m.removed_at IS NULL GROUP BY m.ticket_id
    ), sessions AS (
        SELECT s.*, row_number() OVER (PARTITION BY s.ticket_id, s.role ORDER BY s.id) AS round_no,
               ticket_board.ticket_usage_is_implementer(s.role, 'in_progress') AS implements
          FROM ticket_board.ticket_role_sessions s
    ), tokens AS (
        -- Known only when every session of that side has a number: a part of a ticket's tokens is not its tokens.
        SELECT s.ticket_id, s.implements,
               CASE WHEN bool_and(u.total_tokens IS NOT NULL) THEN sum(u.total_tokens) END AS total
          FROM sessions s
          LEFT JOIN ticket_board.ticket_token_usage u
                 ON u.ticket_id = s.ticket_id AND u.role = s.role AND u.round = s.round_no
         WHERE s.implements OR s.role = ANY (v_auditors)
         GROUP BY s.ticket_id, s.implements
    ), work AS (
        SELECT s.ticket_id, min(s.recorded_at) AS first_at,
               jsonb_agg(jsonb_build_object('role', s.role, 'runtime', s.runtime, 'model', s.model,
                                            'family', s.model_family, 'fallback', s.provider_mode = 'fallback')
                         ORDER BY s.id) AS sessions
          FROM sessions s WHERE s.implements GROUP BY s.ticket_id
    ), periods AS (
        -- A stay that ended with another owner before this one was handed the ticket was only waiting. One that was
        -- worked, and has no hand-over recorded, has no known length, and neither has the ticket.
        SELECT p.ticket_id, p.kind, min(p.handed_at) AS first_at,
               CASE WHEN bool_and(p.handed_at IS NOT NULL OR p.left_to = p.stage)
                    THEN sum(extract(epoch FROM p.left_at - p.handed_at)) END AS seconds,
               count(*) FILTER (WHERE ticket_board.review_measure_stage(p.left_to) = 'implementation') AS returned
          FROM ticket_board.ticket_stage_periods p WHERE p.left_at IS NOT NULL GROUP BY p.ticket_id, p.kind
    ), verdicts AS (
        -- SYRD-1137: whether what ended a verdict's stay was a return for main having moved alone, before the next one.
        SELECT a.*, a.problems IS NOT NULL AND EXISTS (
                   SELECT FROM ticket_board.ticket_parent_returns p
                    WHERE p.ticket_id = a.ticket_id AND p.returned_at >= a.recorded_at
                      AND (a.next_at IS NULL OR p.returned_at < a.next_at)) AS parent_return
          FROM (SELECT x.*, lead(x.recorded_at) OVER (PARTITION BY x.ticket_id, x.problems IS NULL ORDER BY x.id) AS next_at
                  FROM ticket_board.ticket_review_answers x) a
    ), answers AS (
        SELECT a.ticket_id,
               jsonb_agg(jsonb_build_object('action', a.action, 'problems', a.problems, 'effort', a.effort,
                                            'base', a.base_commit, 'parent_return', a.parent_return) ORDER BY a.id)
                   FILTER (WHERE a.problems IS NOT NULL) AS reviews,
               count(*) FILTER (WHERE a.missed IS NOT NULL) AS missed_answers, sum(a.missed) AS missed
          FROM verdicts a GROUP BY a.ticket_id
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object(
               'id', t.id, 'done', t.state = 'done', 'closed', t.state IN ('done', 'cancelled'),
               'commit', btrim(t.commit_hash) <> '', 'done_at', extract(epoch FROM n.entered_current_state_at),
               'level', c.complexity, 'level_verdict', v.verdict,
               'role', coalesce(CASE WHEN ticket_board.ticket_usage_is_implementer(ar.producer_assignee, 'in_progress')
                                     THEN ar.producer_assignee END, nullif(n.last_implementer_assignee, '')),
               'trials', coalesce(m.trials, '{}'::jsonb), 'sessions', coalesce(w.sessions, '[]'::jsonb),
               'first_work_at', extract(epoch FROM least(w.first_at, pi.first_at)),
               'past', CASE WHEN h.ticket_id IS NOT NULL THEN jsonb_build_object(
                   'reviews', h.reviews, 'implementation_seconds', h.implementation_seconds) END,
               'reviews', coalesce(a.reviews, '[]'::jsonb),
               'final_returns', coalesce(pf.returned, 0), 'missed_answers', coalesce(a.missed_answers, 0),
               'missed', coalesce(a.missed, 0),
               'implementation_seconds', pi.seconds, 'implementation_periods', pi.ticket_id IS NOT NULL,
               'review_seconds', pr.seconds,
               'implementer_tokens', CASE WHEN h.ticket_id IS NULL OR t.created_at >= v_tokens_since THEN ti.total END,
               'audit_tokens', CASE WHEN h.ticket_id IS NULL OR t.created_at >= v_tokens_since THEN ta.total END)
               ORDER BY t.ticket_number), '[]'::jsonb)
      INTO v_tickets
      FROM ticket_board.tickets t
      LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
      LEFT JOIN ticket_board.ticket_audit_returns ar ON ar.ticket_id = t.id
      LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
      LEFT JOIN LATERAL (SELECT cv.verdict FROM ticket_board.ticket_complexity_verdicts cv
                          WHERE cv.ticket_id = t.id ORDER BY cv.id DESC LIMIT 1) v ON true
      LEFT JOIN ticket_board.ticket_measure_past h ON h.ticket_id = t.id
      LEFT JOIN marks m ON m.ticket_id = t.id
      LEFT JOIN work w ON w.ticket_id = t.id
      LEFT JOIN answers a ON a.ticket_id = t.id
      LEFT JOIN periods pi ON pi.ticket_id = t.id AND pi.kind = 'implementation'
      LEFT JOIN periods pr ON pr.ticket_id = t.id AND pr.kind = 'review'
      LEFT JOIN periods pf ON pf.ticket_id = t.id AND pf.kind = 'final'
      LEFT JOIN tokens ti ON ti.ticket_id = t.id AND ti.implements
      LEFT JOIN tokens ta ON ta.ticket_id = t.id AND NOT ta.implements
     WHERE t.state = 'done' OR m.ticket_id IS NOT NULL;
    RETURN jsonb_build_object('trials', v_trials, 'tickets', v_tickets,
                              'since', (SELECT extract(epoch FROM m.started_at) FROM ticket_board.review_measure_start m));
END;
$$;

-- What Audit sent back for the parent alone since it has answered how many problems it found.
SELECT ticket_board.settle_parent_returns(NULL);

COMMIT;
