-- SYRD-1018 (pgu1078): per-notice delivery status from the host phone bridge, visible to the tenant Director.
--
-- When `switchyard-user-notify` polls a tenant board (host unit or project VM), it reports back the bridge's poll
-- timestamp, non-secret status, and each `director_ad_hoc` event's outbox state (`pending`, `sent`, `dead`,
-- `suppressed`, `drained`, redacted reason, attempt count, receipt, finished time) via root-only
-- `POST /api/user-events/delivery`. `GET /api/user-notices` and `ticket-board-read user-notices` join `director_notices`
-- with those records so the Director can see whether a recorded `notify-user` notice was delivered, is still pending,
-- was suppressed/dead-lettered, or was never polled by any bridge.
BEGIN;

CREATE TABLE IF NOT EXISTS ticket_board.user_notify_bridge_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    last_poll_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    bridge_enabled boolean NOT NULL DEFAULT false,
    bridge_problem text NOT NULL DEFAULT '' CHECK (char_length(bridge_problem) <= 300 AND bridge_problem !~ '[[:cntrl:]]'),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS ticket_board.user_notice_deliveries (
    event_id bigint PRIMARY KEY REFERENCES ticket_board.user_events(id) ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('pending', 'sent', 'dead', 'suppressed', 'drained')),
    reason text NOT NULL DEFAULT '' CHECK (char_length(reason) <= 300 AND reason !~ '[[:cntrl:]]'),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    receipt text NOT NULL DEFAULT '' CHECK (char_length(receipt) <= 128 AND receipt !~ '[[:cntrl:]]'),
    finished_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION ticket_board.record_user_notice_status(
    p_bridge_enabled boolean,
    p_bridge_problem text,
    p_statuses jsonb
)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_now timestamptz := clock_timestamp();
    v_problem text := left(btrim(regexp_replace(coalesce(p_bridge_problem, ''), '[[:cntrl:]]+', ' ', 'g')), 300);
    v_item jsonb;
    v_event_id bigint;
    v_state text;
    v_reason text;
    v_attempts integer;
    v_receipt text;
    v_finished timestamptz;
    v_recorded integer := 0;
BEGIN
    INSERT INTO ticket_board.user_notify_bridge_state (singleton, last_poll_at, bridge_enabled, bridge_problem, updated_at)
    VALUES (true, v_now, coalesce(p_bridge_enabled, false), v_problem, v_now)
    ON CONFLICT (singleton) DO UPDATE
    SET last_poll_at = EXCLUDED.last_poll_at,
        bridge_enabled = EXCLUDED.bridge_enabled,
        bridge_problem = EXCLUDED.bridge_problem,
        updated_at = EXCLUDED.updated_at;

    IF p_statuses IS NOT NULL AND jsonb_typeof(p_statuses) = 'array' THEN
        FOR v_item IN SELECT value FROM jsonb_array_elements(p_statuses) LOOP
            IF jsonb_typeof(v_item) <> 'object' THEN
                CONTINUE;
            END IF;
            BEGIN
                v_event_id := (v_item->>'event_id')::bigint;
            EXCEPTION WHEN OTHERS THEN
                CONTINUE;
            END;
            v_state := btrim(coalesce(v_item->>'state', ''));
            IF v_event_id IS NULL OR v_event_id <= 0
               OR v_state NOT IN ('pending', 'sent', 'dead', 'suppressed', 'drained') THEN
                CONTINUE;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM ticket_board.user_events WHERE id = v_event_id) THEN
                CONTINUE;
            END IF;
            v_reason := left(btrim(regexp_replace(coalesce(v_item->>'reason', ''), '[[:cntrl:]]+', ' ', 'g')), 300);
            BEGIN
                v_attempts := greatest(coalesce((v_item->>'attempts')::integer, 0), 0);
            EXCEPTION WHEN OTHERS THEN
                v_attempts := 0;
            END;
            v_receipt := left(btrim(regexp_replace(coalesce(v_item->>'receipt', ''), '[[:cntrl:]]+', ' ', 'g')), 128);
            BEGIN
                v_finished := CASE
                    WHEN v_item ? 'finished_at' AND v_item->>'finished_at' IS NOT NULL
                         AND btrim(v_item->>'finished_at') <> ''
                    THEN (v_item->>'finished_at')::timestamptz
                    ELSE NULL
                END;
            EXCEPTION WHEN OTHERS THEN
                v_finished := NULL;
            END;
            INSERT INTO ticket_board.user_notice_deliveries (
                event_id, state, reason, attempts, receipt, finished_at, updated_at
            ) VALUES (
                v_event_id, v_state, v_reason, v_attempts, v_receipt, v_finished, v_now
            )
            ON CONFLICT (event_id) DO UPDATE
            SET state = EXCLUDED.state,
                reason = EXCLUDED.reason,
                attempts = EXCLUDED.attempts,
                receipt = EXCLUDED.receipt,
                finished_at = EXCLUDED.finished_at,
                updated_at = EXCLUDED.updated_at;
            v_recorded := v_recorded + 1;
        END LOOP;
    END IF;

    RETURN jsonb_build_object('recorded', v_recorded, 'last_poll_at', v_now);
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.director_notices_status(p_limit integer DEFAULT 20)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH bridge AS (
        SELECT last_poll_at, bridge_enabled, bridge_problem
        FROM ticket_board.user_notify_bridge_state
        WHERE singleton = true
    ),
    recent AS (
        SELECT n.id AS notice_id,
               e.id AS event_id,
               n.at,
               n.title,
               coalesce(n.ticket_id, '') AS ticket_id,
               n.urgent,
               n.reason AS urgent_reason,
               n.requester_role,
               d.state AS d_state,
               d.reason AS d_reason,
               d.attempts AS d_attempts,
               d.receipt AS d_receipt,
               d.finished_at AS d_finished_at,
               d.updated_at AS d_updated_at
        FROM ticket_board.director_notices n
        LEFT JOIN ticket_board.user_events e ON e.notice_id = n.id
        LEFT JOIN ticket_board.user_notice_deliveries d ON d.event_id = e.id
        ORDER BY n.id DESC
        LIMIT least(greatest(coalesce(p_limit, 20), 1), 50)
    )
    SELECT jsonb_build_object(
        'bridge', jsonb_build_object(
            'seen', EXISTS (SELECT 1 FROM bridge),
            'last_poll_at', (SELECT last_poll_at FROM bridge),
            'enabled', (SELECT bridge_enabled FROM bridge),
            'problem', coalesce((SELECT bridge_problem FROM bridge), '')
        ),
        'notices', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'notice', r.notice_id,
                'event', r.event_id,
                'at', r.at,
                'title', r.title,
                'ticket', r.ticket_id,
                'urgent', r.urgent,
                'requester_role', r.requester_role,
                'delivery', jsonb_build_object(
                    'state', CASE
                        WHEN r.d_state IS NOT NULL THEN r.d_state
                        WHEN (SELECT last_poll_at FROM bridge) IS NULL THEN 'unpolled'
                        WHEN r.at > (SELECT last_poll_at FROM bridge) THEN 'queued'
                        ELSE 'unreported'
                    END,
                    'reason', CASE
                        WHEN r.d_state IS NOT NULL THEN r.d_reason
                        WHEN (SELECT last_poll_at FROM bridge) IS NULL
                            THEN 'not yet read by the host notification bridge'
                        WHEN r.at > (SELECT last_poll_at FROM bridge)
                            THEN 'recorded after the host bridge''s last poll; awaiting next pass'
                        WHEN coalesce((SELECT bridge_problem FROM bridge), '') <> ''
                            THEN (SELECT bridge_problem FROM bridge)
                        ELSE 'host bridge polled since this notice was recorded, without reporting its status'
                    END,
                    'attempts', coalesce(r.d_attempts, 0),
                    'receipt', coalesce(r.d_receipt, ''),
                    'finished_at', r.d_finished_at,
                    'updated_at', r.d_updated_at
                )
            ) ORDER BY r.notice_id DESC)
            FROM recent r
        ), '[]'::jsonb)
    );
$$;

REVOKE ALL ON ticket_board.user_notify_bridge_state, ticket_board.user_notice_deliveries FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.record_user_notice_status(boolean, text, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.director_notices_status(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.record_user_notice_status(boolean, text, jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.director_notices_status(integer) TO ticket_board_service;

COMMIT;
