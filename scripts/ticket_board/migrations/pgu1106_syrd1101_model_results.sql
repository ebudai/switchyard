-- SYRD-1101: how each model's finished tickets did, for the Director alone.
--
--   * ticket_token_usage names every model that answered in a round, so that a switch in the middle of a conversation
--     is not credited to the last one;
--   * model_results_facts() gives the Director's command what the board recorded. It works nothing out: which model
--     built a ticket, and every figure, is model_results.py's.
-- schema.sql carries the same.

BEGIN;

-- Every model and effort that answered in the round, in order: [{"model": ..., "effort": ...}]. NULL is not read yet,
-- and an empty list is a round without a model call.
ALTER TABLE ticket_board.ticket_token_usage
    ADD COLUMN IF NOT EXISTS models jsonb CHECK (models IS NULL OR jsonb_typeof(models) = 'array');

CREATE OR REPLACE FUNCTION ticket_board.record_ticket_round_models(
    p_ticket text, p_role text, p_round integer, p_models jsonb)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_ticket_round_models');
    UPDATE ticket_board.ticket_token_usage SET models = p_models
     WHERE ticket_id = p_ticket AND role = lower(btrim(coalesce(p_role, ''))) AND round = greatest(coalesce(p_round, 1), 1);
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_round_models(text, text, integer, jsonb) FROM PUBLIC;

-- What a stage is to the results: 'implementation', 'review' (Audit's) and 'final' as review_measure_stage says, 'documentation',
-- and any other by its declared kind.
CREATE OR REPLACE FUNCTION ticket_board.model_results_stage(p_stage text)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT CASE WHEN p_stage = 'documentation' THEN 'documentation'
                ELSE coalesce(ticket_board.review_measure_stage(p_stage), 'stage:' || ticket_board.declared_stage_kind(p_stage), '') END;
$$;
REVOKE ALL ON FUNCTION ticket_board.model_results_stage(text) FROM PUBLIC;

-- What the board recorded of every finished ticket an implementer's session is known for, and how many it left out.
-- A value the board does not know is NULL. `history` is only for a ticket that was already there when the measuring
-- began (ticket_measure_past): what the board's record of its own notices says of it, or NULL where that is not whole.
CREATE OR REPLACE FUNCTION ticket_board.model_results_facts()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_actor text := ticket_board.current_app_actor();
    v_auditors text[];
    v_tickets jsonb;
BEGIN
    IF NOT ticket_board.actor_is_director(v_actor) THEN
        RAISE EXCEPTION '% cannot call model_results', v_actor USING ERRCODE = '42501';
    END IF;
    SELECT coalesce(array_agg(DISTINCT o.name), ARRAY['audit']) INTO v_auditors
      FROM jsonb_array_elements(coalesce(ticket_board.declared_workflow()->'stages', '[]'::jsonb)) s,
           jsonb_array_elements_text(coalesce(s->'owners', '[]'::jsonb)) o(name)
     WHERE ticket_board.review_measure_stage(s->>'name') = 'review';
    WITH numbered AS (
        SELECT s.*, row_number() OVER (PARTITION BY s.ticket_id, s.role ORDER BY s.id) AS round_no
          FROM ticket_board.ticket_role_sessions s
          JOIN ticket_board.tickets t ON t.id = s.ticket_id AND t.state = 'done'
    ), rounds AS (
        SELECT s.ticket_id, bool_or(ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')) AS built,
               jsonb_agg(jsonb_build_object(
                   'role', s.role, 'audits', s.role = ANY (v_auditors), 'runtime', s.runtime, 'model', s.model,
                   'effort', s.effort, 'family', s.model_family, 'fallback', s.provider_mode = 'fallback',
                   'at', extract(epoch FROM s.recorded_at),
                   -- A row the commit record added by itself (complexity_usage.COMMIT_ONLY).
                   'commit_only', s.session_id = '' AND s.commit_hash IS NOT NULL AND s.effort = '' AND s.complexity IS NULL
                                  AND s.updated_at < s.recorded_at + interval '1 second',
                   'partial', u.usage_source IS NOT DISTINCT FROM 'partial',  -- in a second conversation too: no count
                   'models', u.models, 'calls', u.model_calls, 'counted_model', u.model, 'counted_effort', u.effort,
                   'tokens', u.total_tokens, 'cost_usd', u.cost_usd) ORDER BY s.id) AS list
          FROM numbered s
          LEFT JOIN ticket_board.ticket_token_usage u
                 ON u.ticket_id = s.ticket_id AND u.role = s.role AND u.round = s.round_no
         WHERE s.role = ANY (v_auditors) OR ticket_board.ticket_usage_is_implementer(s.role, 'in_progress')
         GROUP BY s.ticket_id
    ), stays AS (
        SELECT p.ticket_id, jsonb_agg(jsonb_build_object(
                   'kind', p.kind, 'role', p.role, 'handed', extract(epoch FROM p.handed_at),
                   'left', extract(epoch FROM p.left_at),
                   'to', ticket_board.model_results_stage(p.left_to))
                   ORDER BY p.id) AS list
          FROM ticket_board.ticket_stage_periods p WHERE p.left_at IS NOT NULL GROUP BY p.ticket_id
    ), answers AS (
        SELECT a.ticket_id, jsonb_agg(jsonb_build_object(
                   'action', a.action, 'at', extract(epoch FROM a.recorded_at),
                   'problems', a.problems, 'missed', a.missed, 'base', a.base_commit) ORDER BY a.id) AS list
          FROM ticket_board.ticket_review_answers a GROUP BY a.ticket_id
    ), published AS (
        SELECT p.ticket_id, jsonb_agg(extract(epoch FROM p.finished_at) ORDER BY p.id) AS returns
          FROM ticket_board.publication_attempts p WHERE p.state = 'returned' GROUP BY p.ticket_id
    ), moves AS (
        SELECT n.ticket_id, min(n.id) AS id, min(n.ts) AS at,
               min(n.detail->'payload'->>'old_state') AS was, min(n.detail->'payload'->>'new_state') AS now
          FROM ticket_board.notification_trace n
          JOIN ticket_board.ticket_measure_past h ON h.ticket_id = n.ticket_id AND h.reviews IS NOT NULL
         WHERE n.event = 'enqueue' AND n.kind = 'transition'
           AND n.detail->'payload'->>'old_state' <> n.detail->'payload'->>'new_state'
         GROUP BY n.ticket_id, n.detail->>'dedupe_key'
    ), moved AS (
        SELECT m.ticket_id, jsonb_agg(jsonb_build_object(
                   'at', extract(epoch FROM m.at),
                   'from', ticket_board.model_results_stage(m.was),
                   'to', ticket_board.model_results_stage(m.now))
                   ORDER BY m.id) AS list
          FROM moves m GROUP BY m.ticket_id
    ), handed AS (
        SELECT n.ticket_id, jsonb_agg(jsonb_build_object('at', extract(epoch FROM n.ts), 'role', n.target_role) ORDER BY n.id) AS list
          FROM ticket_board.notification_trace n
          JOIN ticket_board.ticket_measure_past h ON h.ticket_id = n.ticket_id AND h.reviews IS NOT NULL
         WHERE n.event = 'send' AND n.kind = 'transition' AND n.target_role = n.ticket_assignee_at_event
           AND ticket_board.review_measure_stage(n.ticket_state_at_event) = 'implementation'
         GROUP BY n.ticket_id
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object(
               'id', t.id, 'commit', btrim(coalesce(t.commit_hash, '')) <> '',
               'done_at', extract(epoch FROM n.entered_current_state_at),
               -- As it was first rated or corrected: what Audit raised after a kick-back is not the level it was built at.
               'level', CASE WHEN lv.found THEN lv.complexity ELSE c.complexity END,
               'ratings', coalesce(rt.list, '[]'::jsonb),
               'rounds', r.list, 'stays', coalesce(s.list, '[]'::jsonb), 'answers', coalesce(a.list, '[]'::jsonb),
               'measured', h.ticket_id IS NULL OR (h.reviews = 0 AND h.implementation_seconds = 0),
               'publisher_returns', coalesce(p.returns, '[]'::jsonb),
               'history', CASE WHEN h.reviews IS NOT NULL THEN jsonb_build_object(
                   'moves', coalesce(m.list, '[]'::jsonb), 'handed', coalesce(d.list, '[]'::jsonb)) END)
               ORDER BY t.ticket_number), '[]'::jsonb)
      INTO v_tickets
      FROM ticket_board.tickets t
      JOIN rounds r ON r.ticket_id = t.id AND r.built
      LEFT JOIN ticket_board.ticket_notification_state n ON n.ticket_id = t.id
      LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = t.id
      LEFT JOIN LATERAL (SELECT true AS found, y.complexity FROM ticket_board.ticket_complexity_history y
                          WHERE y.ticket_id = t.id AND y.source <> 'audit_raise' ORDER BY y.id DESC LIMIT 1) lv ON true
      LEFT JOIN LATERAL (SELECT jsonb_agg(jsonb_build_object(
                             'rated', v.rated_complexity, 'verdict', v.verdict, 'action', v.action,
                             'at', extract(epoch FROM v.ts)) ORDER BY v.id) AS list
                           FROM ticket_board.ticket_complexity_verdicts v WHERE v.ticket_id = t.id) rt ON true
      LEFT JOIN ticket_board.ticket_measure_past h ON h.ticket_id = t.id
      LEFT JOIN published p ON p.ticket_id = t.id
      LEFT JOIN stays s ON s.ticket_id = t.id
      LEFT JOIN answers a ON a.ticket_id = t.id
      LEFT JOIN moved m ON m.ticket_id = t.id
      LEFT JOIN handed d ON d.ticket_id = t.id
     WHERE t.state = 'done';
    RETURN jsonb_build_object(
        'tickets', v_tickets,
        'finished', (SELECT count(*) FROM ticket_board.tickets t WHERE t.state = 'done'),
        'cancelled', (SELECT count(*) FROM ticket_board.tickets t WHERE t.state = 'cancelled'));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.model_results_facts() FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.record_ticket_round_models(text, text, integer, jsonb) TO ticket_board_listener;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.model_results_facts() TO ticket_board_service;
    END IF;
END $$;

COMMIT;
