-- SYRD-1126: a turn answered on a provider account ends every role's hold on that account.
--
-- On 2026-12-24 Claude's weekly limit ran out, the User used a limit reset, and Claude answered again; the holds stood
-- until the Director cleared them by hand, since only a role's own turn ended its hold early, and a held or switched
-- role takes none. Now:
--   * note_provider_quota keeps the (hashed) account the evidence names;
--   * end_provider_holds_on_account, called by the listener, ends the holds on an account that answered since.
-- A hold recorded before this migration names no account and ends as before. schema.sql carries the same.

BEGIN;

-- The listener's evidence that a role's provider refused it for quota. Begins,
-- repeats or renews the role's hold; ignores evidence that is not from the
-- registered process (its pid and start time: a reused pid is another
-- process), or not newer than what the hold already used: a quota
-- message already there before the last attempt cannot renew it.
CREATE OR REPLACE FUNCTION ticket_board.note_provider_quota(p_role text, p_evidence jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    reg ticket_board.role_runtime_assignments;
    cur ticket_board.provider_quota_holds;
    last_end timestamptz;
    v_observed timestamptz := (p_evidence->>'observed_at')::timestamptz;
    v_turn text := coalesce(p_evidence->>'turn', '');
    v_reset timestamptz := nullif(p_evidence->>'reset_at', '')::timestamptz;
    grace interval := make_interval(secs => least(greatest(coalesce((p_evidence->>'grace_seconds')::numeric, 120), 0), 3600));
    recheck interval := make_interval(secs => least(greatest(coalesce((p_evidence->>'recheck_seconds')::numeric, 1800), 1), 86400));
    v_deadline timestamptz;
    v_evidence jsonb;
    sibling ticket_board.provider_quota_holds;
    anchor text;
    new_id bigint;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_provider_quota');
    IF v_observed IS NULL THEN RAISE EXCEPTION 'quota evidence needs the time it was observed'; END IF;
    SELECT * INTO reg FROM ticket_board.role_runtime_assignments a WHERE a.role = p_role;
    IF reg.role IS NULL OR reg.runtime IS DISTINCT FROM p_evidence->>'runtime'
       OR reg.generation IS DISTINCT FROM (p_evidence->>'generation')::bigint
       OR reg.process_pid IS DISTINCT FROM (p_evidence->>'pid')::integer
       OR reg.process_start_time IS DISTINCT FROM (p_evidence->>'start_time')::bigint THEN
        RETURN jsonb_build_object('ignored', 'not from the registered provider process');
    END IF;
    -- A reset already past is no reset: the deadline is a recheck from now.
    v_deadline := CASE WHEN v_reset IS NOT NULL AND v_reset + grace > clock_timestamp() THEN v_reset + grace
                     ELSE greatest(v_observed, clock_timestamp()) + recheck END;
    v_evidence := jsonb_build_object('source', p_evidence->>'source', 'observed_at', v_observed, 'turn', v_turn,
                                   'limit', coalesce(p_evidence->>'limit', ''),
                                   'message', left(coalesce(p_evidence->>'message', ''), 240),
                                   'reset_given', v_reset IS NOT NULL)
                  -- SYRD-1126: which account refused, so that account's next answered turn ends this hold too.
                  || CASE WHEN coalesce(p_evidence->>'account', '') <> ''
                          THEN jsonb_build_object('account', left(p_evidence->>'account', 64)) ELSE '{}'::jsonb END
                  || CASE WHEN p_evidence ? 'count' THEN jsonb_build_object('count', (p_evidence->>'count')::int)
                          ELSE '{}'::jsonb END;
    SELECT * INTO cur FROM ticket_board.provider_quota_holds h
    WHERE h.role = p_role AND h.state IN ('held', 'released') FOR UPDATE;
    IF cur.id IS NOT NULL AND (cur.generation <> reg.generation OR cur.pid IS DISTINCT FROM reg.process_pid
                               OR cur.process_start IS DISTINCT FROM reg.process_start_time) THEN
        -- SYRD-1038: mark replacement of a stale hold before recording a new quota failure
        -- so end_provider_hold does not treat it as quota recovery.
        PERFORM set_config('ticket_board.in_note_provider_quota', 'on', true);
        PERFORM ticket_board.end_provider_hold(cur.id, 'replaced');
        PERFORM set_config('ticket_board.in_note_provider_quota', '', true);
        cur := NULL;
    END IF;
    -- Past its deadline it is released, whether or not a pass has said so yet:
    -- the attempt that follows may already have gone, and its answer is new.
    IF cur.id IS NOT NULL AND cur.state = 'held' AND cur.deadline <= clock_timestamp() THEN
        PERFORM ticket_board.release_provider_hold(cur.id, cur.deadline);
        cur.state := 'released';
        cur.released_at := cur.deadline;
    END IF;
    IF cur.id IS NOT NULL THEN
        -- Each turn is named by its evidence time, so newer is a new turn. A
        -- screen's evidence must also have grown: one more quota line than the
        -- hold last saw, since a turn id can move before the screen is redrawn.
        IF v_observed <= cur.evidence_at
           OR (p_evidence ? 'count' AND cur.evidence ? 'count'
               AND (p_evidence->>'count')::int <= (cur.evidence->>'count')::int)
           OR (cur.state = 'released' AND v_observed <= cur.released_at) THEN
            RETURN jsonb_build_object('hold', cur.id, 'stale', true);
        END IF;
        UPDATE ticket_board.provider_quota_holds h
        SET state = 'held', evidence = v_evidence, evidence_at = v_observed, evidence_turn = v_turn,
            reset_at = v_reset, deadline = v_deadline,
            provider_session = coalesce(nullif(p_evidence->>'session', ''), h.provider_session),
            renewals = h.renewals + CASE WHEN cur.state = 'released' THEN 1 ELSE 0 END,
            history = h.history || jsonb_build_array(jsonb_build_object(
                'at', clock_timestamp(), 'event', CASE WHEN cur.state = 'released' THEN 'renewed' ELSE 'repeated' END,
                'observed_at', v_observed, 'turn', v_turn, 'deadline', v_deadline))
        WHERE h.id = cur.id;
        RETURN jsonb_build_object('hold', cur.id, CASE WHEN cur.state = 'released' THEN 'renewed' ELSE 'repeated' END, true);
    END IF;
    -- Nothing older than the role's last ended hold: evidence from before an
    -- invalidation or a clear is what that ending already answered.
    SELECT max(h.ended_at) INTO last_end FROM ticket_board.provider_quota_holds h WHERE h.role = p_role;
    IF last_end IS NOT NULL AND v_observed <= last_end THEN
        RETURN jsonb_build_object('stale', true, 'reason', 'older than the role''s last ended hold');
    END IF;
    -- Siblings on one account: a hold on the same runtime and reset window is
    -- already the Director's news.
    SELECT * INTO sibling FROM ticket_board.provider_quota_holds h
    WHERE h.state = 'held' AND h.runtime = reg.runtime AND h.role <> p_role AND h.notified
      AND coalesce(h.evidence->>'limit', '') = coalesce(p_evidence->>'limit', '')
      AND (
          (h.reset_at IS NOT NULL AND v_reset IS NOT NULL AND abs(extract(epoch FROM h.reset_at - v_reset)) < 60)
          OR (h.reset_at IS NULL AND v_reset IS NULL AND abs(extract(epoch FROM h.deadline - v_deadline)) < 600)
      )
    ORDER BY h.id LIMIT 1;
    INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, pid, process_start, provider_session, target,
                                                   state, evidence, evidence_at, evidence_turn, reset_at, deadline,
                                                   joined_hold, history)
    VALUES (p_role, reg.runtime, reg.generation, reg.process_pid, reg.process_start_time,
            coalesce(p_evidence->>'session', ''), coalesce(p_evidence->>'target', reg.actual_target, ''), 'held',
            v_evidence, v_observed, v_turn, v_reset, v_deadline, sibling.id,
            jsonb_build_array(jsonb_build_object('at', clock_timestamp(), 'event', 'began', 'observed_at', v_observed,
                                                 'turn', v_turn, 'deadline', v_deadline)))
    RETURNING id INTO new_id;
    anchor := ticket_board.provider_hold_anchor(p_role);
    IF sibling.id IS NULL AND anchor IS NOT NULL THEN
        PERFORM ticket_board.enqueue_notification(
            anchor, 'escalation', 'director',
            format('%s''s %s account is out of quota%s: "%s". Its deliveries and nudges, and alerts about it, wait '
                   'until %s%s; then it gets one fresh try. Its tickets, reservations and context are untouched. '
                   'Clear early with: ticket-board-write clear-provider-hold %s --reason-file PATH',
                   p_role, reg.runtime, CASE WHEN p_evidence->>'limit' <> '' THEN ' (' || (p_evidence->>'limit') || ')' ELSE '' END,
                   left(coalesce(p_evidence->>'message', ''), 240), to_char(v_deadline AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI "UTC"'),
                   CASE WHEN v_reset IS NULL THEN ' (the provider gave no reset time; this is a recheck)' ELSE ' (its reset, plus a grace)' END,
                   p_role),
            -- Its own kind, as the Director's other alerts: an open stall episode
            -- lets only its own escalation through (SYRD-595), and this is news
            -- of a different kind about the same role.
            jsonb_build_object('kind', 'provider_quota_hold', 'reason', 'provider_quota_hold', 'id', anchor, 'role', p_role,
                               'owner_role', p_role, 'runtime', reg.runtime, 'hold', new_id, 'deadline', v_deadline,
                               'reset_at', v_reset, 'target_role', 'director'),
            format('provider-quota-hold:%s', new_id));
        UPDATE ticket_board.provider_quota_holds SET notified = true WHERE id = new_id;
    END IF;
    RETURN jsonb_build_object('hold', new_id, 'began', true, 'joined', sibling.id, 'notified', sibling.id IS NULL AND anchor IS NOT NULL);
END;
$$;

-- SYRD-1126 (pgu1102): a turn answered on a provider account ends every hold on that account, whoever's it is: the
-- holds still standing, and those a fallback switch ended but that still keep their role off its primary. Only holds
-- whose refusal is older than the turn's start, and not while a newer refusal of the same account stands. A limit
-- that is one model family's is answered only by that family. Returns the holds ended.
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
       AND (lower(coalesce(h.evidence->>'limit', '')) IN ('', 'five_hour', 'seven_day')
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
REVOKE ALL ON FUNCTION ticket_board.end_provider_holds_on_account(text, timestamptz, text, text, text[]) FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.end_provider_holds_on_account(text, timestamptz, text, text, text[])
            TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
