-- SYRD-1091: a Hermes role on a free OpenRouter model has an allowance of its own.
--
-- OpenRouter's free models share one number of requests a day per account. A Hermes role on one is held when they are
-- spent; a Hermes role on a local or a paid model is not on that allowance.
--   * provider_allowance names it `openrouter_free`, as the listener does;
--   * provider_target_hold_until asks a Hermes target only for holds on its own allowance;
--   * end_provider_holds_on_account ends holds on it when the account answers a request again.
-- All three keep their signatures and grants. schema.sql carries the same.

BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.provider_allowance(p_runtime text, p_model text, p_billing text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN lower(btrim(coalesce(p_runtime, ''))) = 'claude' THEN ''
        WHEN lower(btrim(coalesce(p_billing, ''))) = 'api_credits'
             OR lower(btrim(coalesce(p_runtime, ''))) = 'claude-sdk' THEN 'anthropic_api_credits'
        WHEN lower(btrim(coalesce(p_runtime, ''))) = 'agy' THEN
            CASE
                WHEN lower(coalesce(p_model, '')) LIKE '%claude%' THEN 'claude'
                WHEN lower(coalesce(p_model, '')) LIKE '%gemini%'
                     OR lower(coalesce(p_model, '')) LIKE '%orchestrator%' THEN 'gemini'
                ELSE ''
            END
        -- SYRD-1091: a free OpenRouter model's requests are the account's own daily allowance.
        WHEN lower(btrim(coalesce(p_runtime, ''))) = 'hermes'
             AND lower(btrim(coalesce(p_model, ''))) LIKE '%/%:free' THEN 'openrouter_free'
        ELSE ''
    END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.provider_target_hold_until(
    p_runtime text, p_allowance text, p_now timestamptz)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_acct bigint;
    v_quota record;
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
         WHERE h.deadline > p_now
           AND (
               h.state = 'held'
               OR (h.state = 'ended' AND h.end_reason = 'fallback_switched')
           )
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
    RETURN jsonb_build_object('held', false);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.end_provider_holds_on_account(
    p_account text, p_turn_started timestamptz, p_role text, p_model text, p_idle_roles text[])
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    hold ticket_board.provider_quota_holds;
    v_reason text := 'account_answered';
    v_model text := lower(coalesce(p_model, ''));
    v_now timestamptz := clock_timestamp();
    v_ids bigint[];
    v_newest timestamptz;
    v_ended jsonb := '[]'::jsonb;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('end_provider_holds_on_account');
    IF coalesce(p_account, '') = '' OR p_turn_started IS NULL THEN RETURN v_ended; END IF;
    SELECT array_agg(h.id ORDER BY h.id), max(h.evidence_at) INTO v_ids, v_newest
      FROM ticket_board.provider_quota_holds h
     WHERE h.evidence->>'account' = p_account
       AND (h.state IN ('held', 'released')
            OR (h.state = 'ended' AND h.end_reason = 'fallback_switched' AND h.deadline > v_now))
       AND (lower(coalesce(h.evidence->>'limit', '')) IN ('', 'five_hour', 'seven_day', 'openrouter_free')
            OR EXISTS (SELECT FROM unnest(ARRAY['opus', 'sonnet', 'haiku', 'fable']) family
                       WHERE strpos(lower(h.evidence->>'limit'), family) > 0 AND strpos(v_model, family) > 0));
    IF v_ids IS NULL OR v_newest >= p_turn_started THEN RETURN v_ended; END IF;
    FOR hold IN SELECT * FROM ticket_board.provider_quota_holds h WHERE h.id = ANY (v_ids) ORDER BY h.id FOR UPDATE LOOP
        IF hold.state IN ('held', 'released') THEN
            -- Its waiting notices are due now; with none waiting, an idle role is told once to continue.
            PERFORM ticket_board.end_provider_hold_recovered(hold.id, v_reason, hold.role = ANY (coalesce(p_idle_roles, '{}')));
        ELSIF hold.end_reason = 'fallback_switched' THEN
            -- The role works on its fallback; this only lets it return at its next fresh session.
            UPDATE ticket_board.provider_quota_holds h
               SET end_reason = v_reason,
                   history = h.history || jsonb_build_array(jsonb_build_object('at', v_now, 'event', 'account_answered',
                                                                               'reason', v_reason, 'by', p_role))
             WHERE h.id = hold.id;
        ELSE
            CONTINUE;
        END IF;
        v_ended := v_ended || jsonb_build_object('hold', hold.id, 'role', hold.role);
    END LOOP;
    RETURN v_ended;
END;
$$;

COMMIT;
