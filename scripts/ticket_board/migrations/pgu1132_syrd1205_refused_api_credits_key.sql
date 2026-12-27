-- SYRD-1205: the Director is told when the API credits key is refused.
--
-- A refill probe answered 401 or 403 was recorded as credits_probe_exhausted and nobody was told, so a revoked key left
-- its role on a fallback and looked like credits that had not come back. refuse_api_credits_hold records it as
-- credits_probe_refused and queues one Director notice per refused key. The hold and the probe's timing are unchanged.
-- schema.sql carries the same.

BEGIN;

-- SYRD-1205: what one refill probe's answer writes to every hold it speaks for: the next check, the history event, and
-- the wait of a fallback from the credits. The roles of the holds written, one per hold.
CREATE OR REPLACE FUNCTION ticket_board.record_api_credits_probe(p_next_check timestamptz, p_event jsonb)
RETURNS text[] LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_now timestamptz := clock_timestamp();
    v_next timestamptz := greatest(coalesce(p_next_check, v_now + interval '4 hours'), v_now + interval '1 minute');
    v_roles text[];
BEGIN
    WITH written AS (
        UPDATE ticket_board.provider_quota_holds h
           SET deadline = greatest(h.deadline, v_next),
               history = h.history || jsonb_build_array(
                   p_event || jsonb_build_object('at', v_now, 'next_check', v_next))
         WHERE lower(coalesce(h.evidence->>'limit', '')) = 'anthropic_api_credits'
           AND (
               h.state IN ('held', 'released')
               OR ticket_board.hold_outlives_switch(h, v_now - interval '1 day')
           )
        RETURNING h.role)
    SELECT coalesce(array_agg(w.role), '{}') INTO v_roles FROM written w;
    UPDATE ticket_board.role_provider_fallbacks fb
       SET primary_hold_until = greatest(coalesce(fb.primary_hold_until, v_next), v_next)
     WHERE fb.ended_at IS NULL
       AND fb.primary_allowance = 'anthropic_api_credits';
    RETURN v_roles;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.record_api_credits_probe(timestamptz, jsonb) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.defer_api_credits_hold(p_next_check timestamptz, p_detail text)
RETURNS integer LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('defer_api_credits_hold');
    RETURN cardinality(ticket_board.record_api_credits_probe(p_next_check, jsonb_build_object(
        'event', 'credits_probe_exhausted', 'detail', left(btrim(coalesce(p_detail, '')), 240))));
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.defer_api_credits_hold(timestamptz, text) FROM PUBLIC;

-- SYRD-1205: the probe's key was refused (401/403). The hold waits as for any unanswered probe, its history says the key
-- was refused, and the Director is told once per refused key: again only after the probe has answered something else,
-- or from a changed key file (p_key_stamp). The holds' histories remember it, so a restarted listener tells nobody
-- again. One key serves every role, so the last answer is read over every hold of the credits. True when told now.
CREATE OR REPLACE FUNCTION ticket_board.refuse_api_credits_hold(
    p_next_check timestamptz, p_detail text, p_key_file text, p_key_stamp text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_stamp text := coalesce(p_key_stamp, '');
    v_last jsonb;
    v_told boolean;
    v_roles text[];
    v_names text;
    v_anchor text;
    v_msg text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('refuse_api_credits_hold');
    SELECT e.entry INTO v_last
      FROM ticket_board.provider_quota_holds h, jsonb_array_elements(h.history) AS e(entry)
     WHERE lower(coalesce(h.evidence->>'limit', '')) = 'anthropic_api_credits'
       AND e.entry->>'event' IN ('credits_probe_exhausted', 'credits_probe_refused', 'credits_refilled')
     ORDER BY (e.entry->>'at')::timestamptz DESC
     LIMIT 1;
    v_told := coalesce(v_last->>'event' = 'credits_probe_refused' AND v_last->>'key_stamp' = v_stamp
                       AND (v_last->>'told')::boolean, false);
    v_anchor := ticket_board.director_notice_anchor();
    v_roles := ticket_board.record_api_credits_probe(p_next_check, jsonb_build_object(
        'event', 'credits_probe_refused', 'detail', left(btrim(coalesce(p_detail, '')), 240),
        'key_stamp', v_stamp, 'told', v_told OR v_anchor IS NOT NULL));
    IF v_told OR v_anchor IS NULL OR cardinality(v_roles) = 0 THEN
        RETURN false;
    END IF;
    SELECT string_agg(DISTINCT r.role, ', ' ORDER BY r.role) INTO v_names FROM unnest(v_roles) AS r(role);
    -- What to do comes first: the Director's pane is typed only a notice's first 200 characters.
    v_msg := format('API CREDITS KEY REFUSED (%s): the User has to put a valid key in %s. The credits are not '
                    'what is missing; the hold stands until the key is accepted.', v_names, p_key_file);
    PERFORM ticket_board.enqueue_notification(
        v_anchor, 'ticket_update', 'director', v_msg,
        jsonb_build_object('kind', 'api_credits_key_refused', 'id', v_anchor, 'target_role', 'director',
                           'roles', to_jsonb(v_roles), 'message', v_msg),
        'api-credits-key-refused');
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.refuse_api_credits_hold(timestamptz, text, text, text) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.defer_api_credits_hold(timestamptz, text),
            ticket_board.refuse_api_credits_hold(timestamptz, text, text, text) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
