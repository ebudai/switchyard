-- SYRD-1082: the board measures how much review each ticket needed, the same way for every ticket, and the
-- Director compares the tickets of a role on trial with the rest.
--
-- Nothing here is in the ticket document, its notices, its comments or its field audit, and no board role may read
-- these tables: rbac.sql takes back the general SELECT, and the functions the Director's command uses check who asks
-- before anything else. The two triggers write only these tables.

-- When the measuring began. A ticket that was already here then has a ticket_measure_past row: what is known of it.
CREATE TABLE IF NOT EXISTS ticket_board.review_measure_start (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Each stay of a ticket in a stage that is measured, with one owner. handed_at is when that owner was first handed it,
-- so time spent waiting in a queue is not time worked; left_to is the stage it went to (the same one: another owner).
CREATE TABLE IF NOT EXISTS ticket_board.ticket_stage_periods (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    stage text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('implementation', 'review', 'final')),
    role text NOT NULL,
    entered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    handed_at timestamptz,
    left_at timestamptz,
    left_to text,
    CHECK ((left_at IS NULL) = (left_to IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ticket_stage_periods_open
    ON ticket_board.ticket_stage_periods (ticket_id) WHERE left_at IS NULL;
CREATE INDEX IF NOT EXISTS ticket_stage_periods_ticket ON ticket_board.ticket_stage_periods (ticket_id, id);

-- Each verdict's answers: Audit's (problems to fix, effort), and the Director's on a return from Final Sign-Off (missed).
-- The commit it was about and its base on main tell a rebase from other work.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_review_answers (
    id bigserial PRIMARY KEY,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    action text NOT NULL,
    actor text NOT NULL,
    problems integer CHECK (problems BETWEEN 0 AND 999),
    effort text CHECK (effort IN ('less', 'normal', 'more')),
    missed integer CHECK (missed BETWEEN 0 AND 999),
    commit_hash text NOT NULL DEFAULT '',
    base_commit text,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((missed IS NULL) = (problems IS NOT NULL) AND (problems IS NULL) = (effort IS NULL))
);
CREATE INDEX IF NOT EXISTS ticket_review_answers_ticket ON ticket_board.ticket_review_answers (ticket_id, id);

-- What the board already knew of a ticket when the measuring began; NULL is not known, never a guess.
CREATE TABLE IF NOT EXISTS ticket_board.ticket_measure_past (
    ticket_id text PRIMARY KEY REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    reviews integer CHECK (reviews >= 0),
    implementation_seconds bigint CHECK (implementation_seconds >= 0)
);

-- A role on trial. runtime and model are what the trial is of; an empty model means any model of that runtime's family.
CREATE TABLE IF NOT EXISTS ticket_board.review_trials (
    id bigserial PRIMARY KEY,
    name text NOT NULL UNIQUE CHECK (name ~ '^[a-z0-9][a-z0-9._-]{0,39}$'),
    role text NOT NULL,
    runtime text NOT NULL,
    model text NOT NULL DEFAULT '',
    by_hand boolean NOT NULL DEFAULT false,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    stopped_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS review_trials_one_per_role
    ON ticket_board.review_trials (role) WHERE stopped_at IS NULL AND NOT by_hand;

-- A ticket's mark. One taken off by hand stays off: removed_at keeps the role's flag from putting it back.
CREATE TABLE IF NOT EXISTS ticket_board.review_trial_tickets (
    trial_id bigint NOT NULL REFERENCES ticket_board.review_trials(id) ON DELETE CASCADE,
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    by_hand boolean NOT NULL,
    marked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    removed_at timestamptz,
    PRIMARY KEY (trial_id, ticket_id)
);
REVOKE ALL ON ticket_board.review_measure_start, ticket_board.ticket_stage_periods, ticket_board.ticket_review_answers,
    ticket_board.ticket_measure_past, ticket_board.review_trials, ticket_board.review_trial_tickets FROM PUBLIC;

-- What a stage is to the measuring: 'implementation'; 'review', the stage Audit signs off; 'final', the review stage
-- that closes a ticket; NULL for every other.
CREATE OR REPLACE FUNCTION ticket_board.review_measure_stage(p_stage text)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE
        WHEN ticket_board.declared_workflow() IS NULL THEN
            CASE p_stage WHEN 'in_progress' THEN 'implementation' WHEN 'audit' THEN 'review'
                         WHEN 'director_review' THEN 'final' END
        WHEN ticket_board.declared_stage_kind(p_stage) = 'implementation' THEN 'implementation'
        WHEN ticket_board.declared_stage_kind(p_stage) = 'review' THEN (
            SELECT CASE WHEN bool_or(x->>'action' = 'audit_sign_off') THEN 'review'
                        WHEN bool_or(x->>'action' = 'mark_done') THEN 'final' END
              FROM jsonb_array_elements(ticket_board.declared_workflow()->'transitions') x
             WHERE x->>'from' = p_stage)
    END;
$$;
REVOKE ALL ON FUNCTION ticket_board.review_measure_stage(text) FROM PUBLIC;

-- A ticket given to a role whose flag is on is marked, once, whatever happens to the flag after.
CREATE OR REPLACE FUNCTION ticket_board.mark_given_ticket(p_ticket text, p_role text)
RETURNS void LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    INSERT INTO ticket_board.review_trial_tickets (trial_id, ticket_id, by_hand)
    SELECT r.id, p_ticket, false FROM ticket_board.review_trials r
     WHERE r.role = p_role AND r.stopped_at IS NULL AND NOT r.by_hand
    ON CONFLICT (trial_id, ticket_id) DO NOTHING;
$$;
REVOKE ALL ON FUNCTION ticket_board.mark_given_ticket(text, text) FROM PUBLIC;

-- Keep the open period in step with the ticket. It reads the ticket as it is now, not the row that fired: another
-- trigger of the same statement may already have moved it on.
CREATE OR REPLACE FUNCTION ticket_board.note_stage_period()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_state text;
    v_role text;
    v_kind text;
    v_open ticket_board.ticket_stage_periods%ROWTYPE;
BEGIN
    SELECT t.state, t.assignee INTO v_state, v_role FROM ticket_board.tickets t WHERE t.id = NEW.id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    SELECT * INTO v_open FROM ticket_board.ticket_stage_periods p WHERE p.ticket_id = NEW.id AND p.left_at IS NULL;
    IF FOUND THEN
        IF v_open.stage = v_state AND v_open.role = v_role THEN
            RETURN NULL;
        END IF;
        UPDATE ticket_board.ticket_stage_periods SET left_at = clock_timestamp(), left_to = v_state WHERE id = v_open.id;
    END IF;
    v_kind := ticket_board.review_measure_stage(v_state);
    IF v_kind IS NULL
       OR (v_kind = 'implementation' AND NOT ticket_board.ticket_usage_is_implementer(v_role, 'in_progress')) THEN
        RETURN NULL;
    END IF;
    INSERT INTO ticket_board.ticket_stage_periods (ticket_id, stage, kind, role) VALUES (NEW.id, v_state, v_kind, v_role);
    IF v_kind = 'implementation' THEN
        PERFORM ticket_board.mark_given_ticket(NEW.id, v_role);
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_stage_period() FROM PUBLIC;
DROP TRIGGER IF EXISTS tickets_zz_stage_period ON ticket_board.tickets;
CREATE TRIGGER tickets_zz_stage_period AFTER INSERT OR UPDATE OF state, assignee ON ticket_board.tickets
    FOR EACH ROW EXECUTE FUNCTION ticket_board.note_stage_period();

-- The listener records a role's session when it hands the role a ticket: that is when its work on it starts. A row the
-- board service writes is a commit being recorded, not a hand-over.
CREATE OR REPLACE FUNCTION ticket_board.note_stage_handed()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_kind text;
BEGIN
    IF ticket_board.current_actor_role() IS DISTINCT FROM 'ticket_board_listener' THEN
        RETURN NULL;
    END IF;
    UPDATE ticket_board.ticket_stage_periods SET handed_at = clock_timestamp()
     WHERE ticket_id = NEW.ticket_id AND role = NEW.role AND left_at IS NULL AND handed_at IS NULL
    RETURNING kind INTO v_kind;
    IF v_kind = 'implementation' THEN
        PERFORM ticket_board.mark_given_ticket(NEW.ticket_id, NEW.role);  -- one that was already in its queue
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_stage_handed() FROM PUBLIC;
DROP TRIGGER IF EXISTS ticket_role_sessions_stage_handed ON ticket_board.ticket_role_sessions;
CREATE TRIGGER ticket_role_sessions_stage_handed AFTER INSERT OR UPDATE ON ticket_board.ticket_role_sessions
    FOR EACH ROW EXECUTE FUNCTION ticket_board.note_stage_handed();

-- One verdict's answers, in the transaction that takes the verdict. p_missed is the Director's, the other two Audit's.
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
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_review_answers(text, text, integer, text, integer, text, text) FROM PUBLIC;

-- The Director, or a refusal that is the same whatever these tables hold.
CREATE OR REPLACE FUNCTION ticket_board.require_review_trial_actor()
RETURNS void LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.current_app_actor();
BEGIN
    IF NOT ticket_board.actor_is_director(v_actor) THEN
        RAISE EXCEPTION '% cannot call review_trial', v_actor USING ERRCODE = '42501';
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.require_review_trial_actor() FROM PUBLIC;

-- Turn a role's flag on. The same name again turns it back on, and may correct what the trial is of.
CREATE OR REPLACE FUNCTION ticket_board.start_review_trial(
    p_name text, p_role text, p_runtime text, p_model text, p_by_hand boolean)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_name text := lower(btrim(coalesce(p_name, '')));
    v_role text := lower(btrim(coalesce(p_role, '')));
    v_runtime text := lower(btrim(coalesce(p_runtime, '')));
    v_model text := btrim(coalesce(p_model, ''));
    v_was ticket_board.review_trials%ROWTYPE;
    v_other text;
    v_row ticket_board.review_trials%ROWTYPE;
BEGIN
    PERFORM ticket_board.require_review_trial_actor();
    IF v_name !~ '^[a-z0-9][a-z0-9._-]{0,39}$' THEN
        RAISE EXCEPTION 'a trial''s name is 1 to 40 of a-z, 0-9, dot, dash and underscore, starting with a letter or digit';
    END IF;
    IF NOT ticket_board.ticket_usage_is_implementer(v_role, 'in_progress') THEN
        RAISE EXCEPTION '% is not a role that implements tickets', coalesce(nullif(v_role, ''), 'an empty name');
    END IF;
    LOCK TABLE ticket_board.review_trials IN SHARE ROW EXCLUSIVE MODE;
    SELECT * INTO v_was FROM ticket_board.review_trials WHERE name = v_name;
    IF FOUND AND v_was.role <> v_role THEN
        RAISE EXCEPTION 'trial % is of %; give this one another name', v_name, v_was.role;
    END IF;
    SELECT name INTO v_other FROM ticket_board.review_trials
     WHERE role = v_role AND stopped_at IS NULL AND NOT by_hand AND name <> v_name;
    IF v_other IS NOT NULL AND NOT coalesce(p_by_hand, false) THEN
        RAISE EXCEPTION '% is already on trial %; stop that one first', v_role, v_other;
    END IF;
    IF v_runtime = '' THEN
        v_runtime := coalesce(nullif(v_was.runtime, ''),
            (SELECT a.runtime FROM ticket_board.role_runtime_assignments a WHERE a.role = v_role
              AND NOT EXISTS (SELECT FROM ticket_board.role_provider_fallbacks f WHERE f.role = v_role AND f.ended_at IS NULL)),
            (SELECT r.definition->>'runtime' FROM ticket_board.workflow_roles r WHERE r.name = v_role), '');
        v_model := coalesce(nullif(v_model, ''), v_was.model, '');
    END IF;
    IF v_runtime = '' THEN
        RAISE EXCEPTION 'the board does not know the runtime of %; name it', v_role;
    END IF;
    INSERT INTO ticket_board.review_trials AS r (name, role, runtime, model, by_hand)
    VALUES (v_name, v_role, v_runtime, v_model, coalesce(p_by_hand, false))
    ON CONFLICT (name) DO UPDATE SET runtime = EXCLUDED.runtime, model = EXCLUDED.model, by_hand = EXCLUDED.by_hand,
                                     stopped_at = NULL
    RETURNING * INTO v_row;
    RETURN to_jsonb(v_row) - 'id';
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.start_review_trial(text, text, text, text, boolean) FROM PUBLIC;

-- Turn the flag off. Every mark stays.
CREATE OR REPLACE FUNCTION ticket_board.stop_review_trial(p_name text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_row ticket_board.review_trials%ROWTYPE;
BEGIN
    PERFORM ticket_board.require_review_trial_actor();
    UPDATE ticket_board.review_trials SET stopped_at = coalesce(stopped_at, clock_timestamp())
     WHERE name = lower(btrim(coalesce(p_name, ''))) RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no trial named %', coalesce(p_name, '');
    END IF;
    RETURN to_jsonb(v_row) - 'id';
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.stop_review_trial(text) FROM PUBLIC;

-- Mark one ticket by hand, or take its mark off.
CREATE OR REPLACE FUNCTION ticket_board.mark_review_trial_ticket(p_ticket text, p_name text, p_marked boolean)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_trial bigint;
    v_name text := lower(btrim(coalesce(p_name, '')));
BEGIN
    PERFORM ticket_board.require_review_trial_actor();
    SELECT id INTO v_trial FROM ticket_board.review_trials WHERE name = v_name;
    IF v_trial IS NULL THEN
        RAISE EXCEPTION 'no trial named %', v_name;
    END IF;
    IF NOT EXISTS (SELECT FROM ticket_board.tickets t WHERE t.id = p_ticket) THEN
        RAISE EXCEPTION 'ticket % not found', p_ticket;
    END IF;
    IF p_marked THEN
        INSERT INTO ticket_board.review_trial_tickets AS m (trial_id, ticket_id, by_hand) VALUES (v_trial, p_ticket, true)
        ON CONFLICT (trial_id, ticket_id) DO UPDATE SET removed_at = NULL, by_hand = m.by_hand OR m.removed_at IS NOT NULL;
    ELSE
        INSERT INTO ticket_board.review_trial_tickets (trial_id, ticket_id, by_hand, removed_at)
        VALUES (v_trial, p_ticket, true, clock_timestamp())
        ON CONFLICT (trial_id, ticket_id) DO UPDATE SET removed_at = clock_timestamp();
    END IF;
    RETURN jsonb_build_object('ticket', p_ticket, 'trial', v_name, 'marked', p_marked);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.mark_review_trial_ticket(text, text, boolean) FROM PUBLIC;

-- What the comparison is worked out from (review_comparison.py): every trial, and one record of each finished or marked
-- ticket. A figure the board does not know is NULL.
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
    ), answers AS (
        SELECT a.ticket_id,
               jsonb_agg(jsonb_build_object('action', a.action, 'problems', a.problems, 'effort', a.effort,
                                            'base', a.base_commit) ORDER BY a.id)
                   FILTER (WHERE a.problems IS NOT NULL) AS reviews,
               count(*) FILTER (WHERE a.missed IS NOT NULL) AS missed_answers, sum(a.missed) AS missed
          FROM ticket_board.ticket_review_answers a GROUP BY a.ticket_id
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
REVOKE ALL ON FUNCTION ticket_board.review_trial_facts() FROM PUBLIC;

-- Once, when the measuring begins: what the board's own record of its notices says of the tickets already here. That
-- record keeps every notice queued and sent. A ticket older than the record has no known history. `reviews` is how
-- often the ticket went to Audit and left again; it cannot say which of those were only for a rebase.
DO $$
DECLARE
    v_record_since timestamptz;
BEGIN
    INSERT INTO ticket_board.review_measure_start DEFAULT VALUES ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    SELECT min(ts) INTO v_record_since FROM ticket_board.notification_trace;
    WITH moves AS (
        SELECT n.ticket_id, n.detail->>'dedupe_key' AS move, min(n.ts) AS at, min(n.id) AS id,
               ticket_board.review_measure_stage(min(n.detail->'payload'->>'old_state')) AS from_kind,
               ticket_board.review_measure_stage(min(n.detail->'payload'->>'new_state')) AS to_kind
          FROM ticket_board.notification_trace n
         WHERE n.event = 'enqueue' AND n.kind = 'transition'
           AND n.detail->'payload'->>'old_state' <> n.detail->'payload'->>'new_state'
         GROUP BY n.ticket_id, n.detail->>'dedupe_key'
    ), reviews AS (
        SELECT ticket_id, count(*) AS entered FROM moves WHERE to_kind = 'review' GROUP BY ticket_id
    ), stays AS (
        SELECT m.ticket_id, m.at AS left_at,
               coalesce(lag(m.at) OVER (PARTITION BY m.ticket_id ORDER BY m.id), '-infinity') AS after
          FROM moves m WHERE m.from_kind = 'implementation' AND m.to_kind IS DISTINCT FROM 'implementation'
    ), worked AS (
        SELECT s.ticket_id, CASE WHEN bool_and(h.at IS NOT NULL)
                                 THEN sum(extract(epoch FROM s.left_at - h.at))::bigint END AS seconds
          FROM stays s
          LEFT JOIN LATERAL (
              SELECT min(n.ts) AS at FROM ticket_board.notification_trace n
               WHERE n.ticket_id = s.ticket_id AND n.event = 'send' AND n.kind = 'transition'
                 AND n.target_role = n.ticket_assignee_at_event AND n.ts > s.after AND n.ts < s.left_at
                 AND ticket_board.review_measure_stage(n.ticket_state_at_event) = 'implementation') h ON true
         GROUP BY s.ticket_id
    )
    INSERT INTO ticket_board.ticket_measure_past (ticket_id, reviews, implementation_seconds)
    SELECT t.id,
           CASE WHEN t.created_at >= v_record_since
                 -- An approval, or a returned commit, that the record does not show says the record is not whole.
                 AND coalesce(r.entered, 0) >= (t.audit_signoff)::int + (coalesce(t.last_rejected_commit, '') <> ''
                                                                         AND t.audit_signoff)::int
                THEN greatest(coalesce(r.entered, 0)
                              - (ticket_board.review_measure_stage(t.state) IS NOT DISTINCT FROM 'review')::int, 0) END,
           CASE WHEN t.created_at >= v_record_since THEN
               CASE WHEN w.ticket_id IS NOT NULL THEN w.seconds
                    -- Nothing worked yet: in its first implementation, or never handed to an implementer.
                    WHEN r.ticket_id IS NULL AND btrim(t.commit_hash) = '' AND t.state NOT IN ('done', 'cancelled')
                         AND (ticket_board.review_measure_stage(t.state) IS NOT DISTINCT FROM 'implementation'
                              OR NOT EXISTS (SELECT FROM ticket_board.ticket_role_sessions s
                                              WHERE s.ticket_id = t.id
                                                AND ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')))
                    THEN 0 END END
      FROM ticket_board.tickets t
      LEFT JOIN reviews r ON r.ticket_id = t.id
      LEFT JOIN worked w ON w.ticket_id = t.id
    ON CONFLICT DO NOTHING;
    -- A ticket under way is measured from here on, and its owner already has it.
    INSERT INTO ticket_board.ticket_stage_periods (ticket_id, stage, kind, role, entered_at, handed_at)
    SELECT t.id, t.state, k.kind, t.assignee, coalesce(n.current_assignment_at, clock_timestamp()), h.at
      FROM ticket_board.tickets t
      LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
      CROSS JOIN LATERAL (SELECT ticket_board.review_measure_stage(t.state) AS kind) k
      LEFT JOIN LATERAL (
          SELECT min(e.ts) AS at FROM ticket_board.notification_trace e
           WHERE e.ticket_id = t.id AND e.event = 'send' AND e.kind = 'transition' AND e.target_role = t.assignee
             AND e.ticket_state_at_event = t.state AND e.ts >= n.current_assignment_at) h ON true
     WHERE k.kind IS NOT NULL
       AND (k.kind <> 'implementation' OR ticket_board.ticket_usage_is_implementer(t.assignee, 'in_progress'))
    ON CONFLICT DO NOTHING;
END;
$$;
