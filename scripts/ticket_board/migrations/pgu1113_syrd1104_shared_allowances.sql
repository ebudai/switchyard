-- SYRD-1104: projects on one host share the monthly API credits and OpenRouter's free daily requests, so a ticket's share
-- is asked of the host before it starts.
--
--   * shared_allowance_asks: what this board asked for, and the answer;
--   * shared_allowance_host: what the host's root service last said, and what the listener last read for it;
--   * provider_target_hold_until keeps its signature, and also knows a refusal another project met.
-- Until the service first answers, no row is written and nothing changes. schema.sql carries the same.

BEGIN;

-- What this board asks of an allowance that several projects share, one row for each ticket, role and allowance. The
-- host's service answers (scripts/shared_allowances.py); `started` is a ticket that runs whatever the answer is, and is
-- only counted. Need and use are requests (openrouter_free) or dollars (anthropic_api_credits).
CREATE TABLE IF NOT EXISTS ticket_board.shared_allowance_asks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    allowance text NOT NULL CHECK (allowance IN ('openrouter_free', 'anthropic_api_credits')),
    ticket_id text NOT NULL REFERENCES ticket_board.tickets(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (btrim(role) <> ''),
    need numeric NOT NULL CHECK (need > 0),
    started boolean NOT NULL DEFAULT false,
    answer text NOT NULL DEFAULT '' CHECK (answer IN ('', 'granted', 'refused')),
    why text NOT NULL DEFAULT '',
    asked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    answered_at timestamptz,
    ended_at timestamptz,
    end_reason text NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS shared_allowance_asks_open_uidx
    ON ticket_board.shared_allowance_asks (allowance, ticket_id, role) WHERE ended_at IS NULL;

-- What the host's service last said (`answer`, `heard_at`), and what this board's listener last read for it.
CREATE TABLE IF NOT EXISTS ticket_board.shared_allowance_host (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    heard_at timestamptz,
    answer jsonb NOT NULL DEFAULT '{}'::jsonb,
    reading jsonb NOT NULL DEFAULT '{}'::jsonb,
    read_at timestamptz
);
INSERT INTO ticket_board.shared_allowance_host (singleton) VALUES (true) ON CONFLICT (singleton) DO NOTHING;
REVOKE ALL ON ticket_board.shared_allowance_asks, ticket_board.shared_allowance_host FROM PUBLIC;

-- Everything the listener and the service need at once. `over` says why a ticket needs its share no more; `used` is what
-- its rounds on this provider took, NULL while none is counted; `dollars_a_call` is what this board's own calls cost.
CREATE OR REPLACE FUNCTION ticket_board.shared_allowance_state()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT jsonb_build_object(
        'heard_at', extract(epoch FROM h.heard_at),
        'heard_seconds', extract(epoch FROM clock_timestamp() - h.heard_at),
        'answer', h.answer, 'reading', h.reading,
        'read_seconds', extract(epoch FROM clock_timestamp() - h.read_at),
        'dollars_a_call', (
            SELECT sum(u.cost_usd) / sum(u.model_calls) FROM ticket_board.ticket_token_usage u
             WHERE u.runtime = 'claude-sdk' AND u.cost_usd > 0 AND u.model_calls > 0
               AND u.updated_at > clock_timestamp() - interval '45 days'
            HAVING sum(u.model_calls) >= 20),
        'refused', coalesce((
            SELECT jsonb_object_agg(x.allowance, jsonb_build_object(
                       'at', extract(epoch FROM q.evidence_at), 'until', extract(epoch FROM q.deadline)))
              FROM (VALUES ('hermes', 'openrouter_free'), ('claude-sdk', 'anthropic_api_credits')) x(runtime, allowance)
             CROSS JOIN LATERAL ticket_board.provider_target_hold_until(x.runtime, x.allowance, clock_timestamp()) t(hold)
              JOIN ticket_board.provider_quota_holds q ON q.id = (t.hold->>'hold_id')::bigint
             WHERE t.hold->>'kind' = 'quota'), '{}'::jsonb),
        'asks', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                       'id', a.id, 'allowance', a.allowance, 'ticket_id', a.ticket_id, 'role', a.role, 'need', a.need,
                       'started', a.started, 'answer', a.answer, 'why', a.why, 'ended', a.ended_at IS NOT NULL,
                       'asked_at', extract(epoch FROM a.asked_at),
                       'age', extract(epoch FROM clock_timestamp() - a.asked_at),
                       'answered_age', extract(epoch FROM clock_timestamp() - a.answered_at),
                       'used', (SELECT CASE a.allowance WHEN 'openrouter_free' THEN sum(u.model_calls) ELSE sum(u.cost_usd) END
                                  FROM ticket_board.ticket_token_usage u
                                 WHERE u.ticket_id = a.ticket_id AND u.role = a.role
                                   AND u.runtime = CASE a.allowance WHEN 'openrouter_free' THEN 'hermes' ELSE 'claude-sdk' END),
                       'over', CASE WHEN s.is_terminal AND t.state = 'cancelled' THEN 'cancelled'
                                    WHEN s.is_terminal THEN 'done'
                                    WHEN t.manually_controlled
                                         OR (t.assignee <> a.role AND coalesce(ticket_board.declared_stage_kind(t.state), '') = 'draft')
                                         OR EXISTS (SELECT FROM ticket_board.ticket_blockers b
                                                     WHERE b.ticket_id = t.id AND NOT b.resolved) THEN 'held'
                                    ELSE '' END) ORDER BY a.asked_at, a.id)
              FROM ticket_board.shared_allowance_asks a
              JOIN ticket_board.tickets t ON t.id = a.ticket_id
              LEFT JOIN ticket_board.workflow_stages s ON s.name = t.state
             WHERE a.ended_at IS NULL OR a.ended_at > clock_timestamp() - interval '1 hour'), '[]'::jsonb))
      FROM ticket_board.shared_allowance_host h WHERE h.singleton;
$$;
REVOKE ALL ON FUNCTION ticket_board.shared_allowance_state() FROM PUBLIC;

-- The listener asks for a ticket's share, or finds the ask it already made. `p_started` only ever becomes true.
CREATE OR REPLACE FUNCTION ticket_board.ask_shared_allowance(
    p_allowance text, p_ticket text, p_role text, p_need numeric, p_started boolean)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('ask_shared_allowance');
    DELETE FROM ticket_board.shared_allowance_asks WHERE ended_at < clock_timestamp() - interval '30 days';
    INSERT INTO ticket_board.shared_allowance_asks AS a (allowance, ticket_id, role, need, started)
    VALUES (p_allowance, p_ticket, p_role, p_need, p_started)
    ON CONFLICT (allowance, ticket_id, role) WHERE ended_at IS NULL DO UPDATE
       SET started = a.started OR EXCLUDED.started,
           need = CASE WHEN a.answer = '' THEN EXCLUDED.need ELSE a.need END;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.ask_shared_allowance(text, text, text, numeric, boolean) FROM PUBLIC;

-- The ticket needs its share no more. Or, with no reason, it starts on a refused one, since its role has nothing else.
CREATE OR REPLACE FUNCTION ticket_board.end_shared_allowance_ask(p_id uuid, p_reason text)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('end_shared_allowance_ask');
    IF btrim(coalesce(p_reason, '')) = '' THEN
        UPDATE ticket_board.shared_allowance_asks SET started = true, answer = 'granted', why = 'the role has nothing else to start on'
         WHERE id = p_id AND ended_at IS NULL;
    ELSE
        UPDATE ticket_board.shared_allowance_asks SET ended_at = clock_timestamp(), end_reason = left(p_reason, 200)
         WHERE id = p_id AND ended_at IS NULL;
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.end_shared_allowance_ask(uuid, text) FROM PUBLIC;

-- What the listener read beside the board: the credits' dollars, OpenRouter's counter, which allowances its roles use.
CREATE OR REPLACE FUNCTION ticket_board.note_shared_allowance_reading(p_reading jsonb)
RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_shared_allowance_reading');
    UPDATE ticket_board.shared_allowance_host SET reading = p_reading, read_at = clock_timestamp() WHERE singleton;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_shared_allowance_reading(jsonb) FROM PUBLIC;

-- What the host's service says. An ask is answered once: a late or repeated answer changes nothing. The board service
-- lets only root on this machine, or the VM's root lane, get here (shared_allowance_ops.py).
CREATE OR REPLACE FUNCTION ticket_board.answer_shared_allowance(p_answer jsonb, p_asks jsonb)
RETURNS integer LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_count integer;
BEGIN
    UPDATE ticket_board.shared_allowance_host SET answer = p_answer, heard_at = clock_timestamp() WHERE singleton;
    UPDATE ticket_board.shared_allowance_asks a
       SET answer = x.value->>'answer', why = left(coalesce(x.value->>'why', ''), 200), answered_at = clock_timestamp()
      FROM jsonb_each(p_asks) x
     WHERE a.id::text = x.key AND a.answer = '' AND a.ended_at IS NULL;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    IF v_count > 0 THEN
        UPDATE ticket_board.ticket_notification_queue q SET next_attempt_at = clock_timestamp()
         WHERE q.dead_lettered_at IS NULL AND q.last_error LIKE 'shared_allowance%';
        PERFORM pg_notify('ticket_board_state_transition', '{"kind": "shared_allowance"}');
    END IF;
    RETURN v_count;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.answer_shared_allowance(jsonb, jsonb) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.provider_target_hold_until(
    p_runtime text, p_allowance text, p_now timestamptz)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_acct bigint;
    v_quota record;
    v_shared jsonb;
    v_rt text := lower(btrim(coalesce(p_runtime, '')));
    v_al text := lower(btrim(coalesce(p_allowance, '')));
BEGIN
    IF v_rt <> '' THEN
        SELECT h.id INTO v_acct
          FROM ticket_board.provider_account_holds h
         WHERE h.cleared_at IS NULL AND h.runtime = v_rt
         ORDER BY h.id DESC LIMIT 1;
        IF v_acct IS NOT NULL THEN
            RETURN jsonb_build_object('held', true, 'kind', 'account', 'hold_id', v_acct, 'until', NULL);
        END IF;
    END IF;
    IF v_al = 'anthropic_api_credits' THEN
        SELECT h.id, h.deadline, h.reset_at, coalesce(h.evidence->>'message', '') AS message INTO v_quota
          FROM ticket_board.provider_quota_holds h
         WHERE ((h.state = 'held' AND h.deadline > p_now) OR ticket_board.hold_outlives_switch(h, p_now))
           AND lower(coalesce(h.evidence->>'limit', '')) = 'anthropic_api_credits'
         ORDER BY h.deadline DESC, h.id DESC
         LIMIT 1;
    ELSE
        SELECT h.id, h.deadline, h.reset_at, coalesce(h.evidence->>'message', '') AS message INTO v_quota
          FROM ticket_board.provider_quota_holds h
         WHERE h.runtime = v_rt
           AND h.deadline > p_now
           AND (
               h.state = 'held'
               OR (h.state = 'ended' AND h.end_reason = 'fallback_switched')
           )
           AND lower(coalesce(h.evidence->>'limit', '')) <> 'anthropic_api_credits'
           AND (
               v_rt <> 'agy'
               OR v_al = ''
               OR lower(coalesce(h.evidence->>'limit', '')) = ''
               OR lower(coalesce(h.evidence->>'limit', '')) = v_al
           )
           -- SYRD-1091: spent free OpenRouter requests hold neither a local nor a paid Hermes model.
           AND (v_rt <> 'hermes' OR lower(coalesce(h.evidence->>'limit', '')) = v_al)
         ORDER BY h.deadline DESC, h.id DESC
         LIMIT 1;
    END IF;
    IF v_quota.id IS NOT NULL THEN
        RETURN jsonb_build_object('held', true, 'kind', 'quota', 'hold_id', v_quota.id,
                                  'until', v_quota.deadline, 'reset_at', v_quota.reset_at,
                                  'reason', nullif(v_quota.message, ''));
    END IF;
    -- SYRD-1104: refused to another project on the same account, as the host's service says while it is running.
    SELECT h.answer->'refused'->v_al INTO v_shared FROM ticket_board.shared_allowance_host h
     WHERE h.singleton AND h.heard_at > p_now - interval '10 minutes';
    IF (v_shared->>'until')::double precision > extract(epoch FROM p_now) THEN
        RETURN jsonb_build_object('held', true, 'kind', 'shared', 'hold_id', NULL,
                                  'until', to_timestamp((v_shared->>'until')::double precision),
                                  'reason', 'the provider refused ' || coalesce(v_shared->>'project', 'another project'));
    END IF;
    RETURN jsonb_build_object('held', false);
END;
$$;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.shared_allowance_state(),
            ticket_board.ask_shared_allowance(text, text, text, numeric, boolean),
            ticket_board.end_shared_allowance_ask(uuid, text),
            ticket_board.note_shared_allowance_reading(jsonb) TO ticket_board_listener;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION
            ticket_board.shared_allowance_state(),
            ticket_board.answer_shared_allowance(jsonb, jsonb) TO ticket_board_service;
    END IF;
END $$;

COMMIT;
