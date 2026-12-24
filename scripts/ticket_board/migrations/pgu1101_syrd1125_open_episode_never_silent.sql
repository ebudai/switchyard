-- SYRD-1125: an open stall episode always has something further to come (SYRD-595).
--
-- Since SYRD-1105 the owner of an open episode gets no idle nudge, so the episode itself must end in somebody being
-- told. A prompted turn that ended at once, and a Director's hand-back that started no turn, were followed by nothing:
-- a new prompt needed a new turn end, reported once. Now note_role_stall, with nothing to explain the silence:
--   * prompts an idle owner again a grace after anything last happened, up to the attempts a phase allows;
--   * tells the Director when it cannot: a prompt whose pane was gone, a pane busy and still without a turn of this
--     work or with a question open, a pane whose state cannot be read;
--   * sends again, once a grace, an escalation the Director's missing pane never got;
--   * does not call the last prompt's turn unresolved while that turn is still going.
-- role_stall_escalation_stale_reason reads an idle pane's state written again as no activity for every escalation.
-- schema.sql carries the same.

CREATE OR REPLACE FUNCTION ticket_board.note_role_stall(
    p_report jsonb,
    p_max_attempts integer,
    p_grace interval,
    p_now timestamptz DEFAULT clock_timestamp(),
    p_busy_threshold interval DEFAULT NULL
)
RETURNS integer
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    item record;
    ep ticket_board.role_stall_episodes%ROWTYPE;
    cur record;
    hook_state text;
    hook_updated timestamptz;
    turn_started timestamptz;
    busy_still boolean;
    condition_text text;
    attempts jsonb;
    sent integer;
    last_sent timestamptz;
    handed_at timestamptz;
    handed_enqueued timestamptz;
    rearm_at timestamptz;
    why text;
    message text;
    notice_id bigint;
    generation_now bigint;
    runtime_now text;
    reached text;
    history_text text;
    replaced_from text;
    counted_from timestamptz;
    queued integer := 0;
    clock timestamptz;
    stale text;
    prompted_from timestamptz;
    no_turn boolean;
    -- Why the pane cannot be given anything though its hook does not say idle (SYRD-1125): 'still' or 'question'.
    held text;
    unreadable timestamptz;
    undelivered timestamptz;
    choices text[];
    -- How long the pane may say busy with nothing moving: the board's configured stall threshold, never less
    -- than the grace (SYRD-675). The listener passes the one it is configured with, so the first pass after
    -- a start or a change uses it too; a caller that does not falls back to what the board stall pass recorded.
    busy_threshold interval := greatest(p_grace, coalesce(p_busy_threshold, make_interval(secs => coalesce(
        (SELECT s.threshold_seconds FROM ticket_board.board_stall_state s WHERE s.id), 1800))));
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('note_role_stall');
    IF jsonb_typeof(p_report) IS DISTINCT FROM 'object' OR coalesce(p_max_attempts, 0) < 1 THEN
        RETURN 0;
    END IF;

    FOR item IN
        SELECT r.key AS role, r.value AS v FROM jsonb_each(p_report) r
        -- The Director's own pane is not escalated about: the alert would wait there too (SYRD-570).
        WHERE r.key <> 'director' AND jsonb_typeof(r.value) = 'object'
        ORDER BY r.key
    LOOP
        BEGIN
            hook_state := item.v->>'state';
            hook_updated := nullif(item.v->>'updated_at', '')::timestamptz;
            turn_started := nullif(item.v->>'turn_started_at', '')::timestamptz;
            busy_still := coalesce((item.v->>'busy_still')::boolean, false);
            held := CASE WHEN hook_state = 'busy' THEN coalesce(item.v->>'held', CASE WHEN busy_still THEN 'still' END) END;
            unreadable := nullif(item.v->>'unreadable_since', '')::timestamptz;
        EXCEPTION WHEN others THEN
            CONTINUE;
        END;
        condition_text := left(nullif(btrim(coalesce(item.v->>'condition', '')), ''), 300);

        -- The role's current work, selected as redeliver_replaced_work selects it.
        WITH waiting AS MATERIALIZED (
            SELECT q.ticket_id FROM ticket_board.serial_queue() q GROUP BY q.ticket_id HAVING NOT bool_or(q.active)
        )
        SELECT t.id, t.title, t.state, t.assignee, ns.current_assignment_at AS round_at
        INTO cur
        FROM ticket_board.tickets t
        LEFT JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
        WHERE ticket_board.transition_target_role(t.state, t.assignee) = item.role
          AND NOT t.manually_controlled
          AND coalesce(ns.awaiting_role, '') = ''
          AND coalesce(t.queued_for_assignee, '') = ''
          AND coalesce(t.queued_behind_ticket, '') = ''
          AND NOT coalesce((SELECT s.is_terminal FROM ticket_board.workflow_stages s WHERE s.name = t.state), false)
          AND NOT EXISTS (SELECT FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved)
          AND NOT EXISTS (SELECT FROM waiting w WHERE w.ticket_id = t.id)
        ORDER BY ns.entered_current_state_at NULLS LAST, t.ticket_number
        LIMIT 1;

        -- Every open episode of this role that is not about its current round is over.
        FOR ep IN
            SELECT * FROM ticket_board.role_stall_episodes e
            WHERE e.owner_role = item.role AND e.closed_at IS NULL
              AND (cur.id IS NULL OR (e.ticket_id, e.ticket_state, e.ticket_assignee, e.round_at)
                   IS DISTINCT FROM (cur.id, cur.state, cur.assignee, cur.round_at))
            FOR UPDATE
        LOOP
            PERFORM ticket_board.close_role_stall(ep.id, 'moved');
        END LOOP;
        IF cur.id IS NULL THEN
            CONTINUE;
        END IF;

        SELECT * INTO ep FROM ticket_board.role_stall_episodes e
        WHERE e.ticket_id = cur.id AND e.closed_at IS NULL FOR UPDATE;
        SELECT a.generation, a.runtime INTO generation_now, runtime_now
        FROM ticket_board.role_runtime_assignments a WHERE a.role = item.role;

        -- Resolved for now by one of the legitimate means (a snooze, a lease, its own notice on its way): nothing
        -- to decide on this pass. The episode stays: none of those is the owner working it.
        IF ticket_board.ticket_turn_is_resolved(cur.id, p_now) THEN
            CONTINUE;
        END IF;
        -- The owner wrote on it: not stalled.
        IF ep.id IS NOT NULL AND EXISTS (
            SELECT FROM ticket_board.ticket_comments c
            WHERE c.ticket_id = cur.id AND lower(c.who) = item.role AND c.ts >= ep.phase_started_at
        ) THEN
            PERFORM ticket_board.close_role_stall(ep.id, 'progress');
            CONTINUE;
        END IF;

        -- The owner's repair prompts in this phase that reached its pane: the attempts. A new episode counts
        -- from the round's start, or from when the last episode of it closed.
        counted_from := coalesce(ep.phase_started_at, greatest(cur.round_at, (
            SELECT max(done.closed_at) FROM ticket_board.role_stall_episodes done
            WHERE done.ticket_id = cur.id AND done.closed_at IS NOT NULL)));
        SELECT coalesce(jsonb_agg(jsonb_build_object(
                   'notification_id', a.notification_id, 'sent_at', a.sent_at,
                   'generation', ticket_board.role_generation_at(item.role, a.sent_at)) ORDER BY a.sent_at), '[]'::jsonb),
               count(*), max(a.sent_at)
        INTO attempts, sent, last_sent
        FROM (
            SELECT tr.notification_id, min(tr.ts) AS sent_at
            FROM ticket_board.notification_trace tr
            WHERE tr.ticket_id = cur.id
              AND tr.target_role = item.role
              AND tr.kind = 'unresolved_turn_repair'
              AND tr.event IN ('send', 'send_unconfirmed')
              AND (counted_from IS NULL OR tr.ts >= counted_from)
            GROUP BY tr.notification_id
        ) a;

        -- SYRD-1123: whether no turn has started since the last prompt reached the pane. Counted from that prompt's
        -- claim, the last thing recorded before it was typed, so a turn the typing started counts however long its
        -- receipt took.
        no_turn := false;
        IF sent > 0 THEN
            SELECT max(c.ts) INTO prompted_from
            FROM ticket_board.notification_trace s
            JOIN ticket_board.notification_trace c
              ON c.notification_id = s.notification_id AND c.event = 'listener_claim' AND c.ts <= s.ts
            WHERE s.ticket_id = cur.id AND s.target_role = item.role AND s.kind = 'unresolved_turn_repair'
              AND s.event IN ('send', 'send_unconfirmed') AND s.ts = last_sent;
            no_turn := turn_started IS NULL
                       OR turn_started < coalesce(prompted_from, last_sent - interval '5 seconds');
        END IF;

        IF ep.id IS NULL THEN
            -- Nothing to bound until the owner has been prompted, or its pane took the work and stopped moving.
            -- A prompt on its way counts: a listener back after downtime queues it, and the Director's notices,
            -- on the same pass, and this pass runs before any is delivered.
            IF sent = 0 AND NOT busy_still AND NOT EXISTS (
                SELECT FROM ticket_board.ticket_notification_queue q
                WHERE q.ticket_id = cur.id AND q.target_role = item.role AND q.kind = 'unresolved_turn_repair'
                  AND q.dead_lettered_at IS NULL
                  -- Queued in this round: one left over from an earlier round is never delivered (SYRD-527).
                  AND (cur.round_at IS NULL OR q.created_at >= cur.round_at)) THEN
                CONTINUE;
            END IF;
            INSERT INTO ticket_board.role_stall_episodes
                (ticket_id, owner_role, ticket_state, ticket_assignee, round_at, phase, phase_no, phase_started_at,
                 phase_generation, max_attempts, phases, opened_at)
            VALUES (cur.id, item.role, cur.state, cur.assignee, cur.round_at, 'role', 1,
                    coalesce(counted_from, p_now), generation_now, p_max_attempts,
                    jsonb_build_array(jsonb_build_object('phase_no', 1, 'recipient', item.role,
                                                         'started_at', coalesce(counted_from, p_now))),
                    p_now)
            RETURNING * INTO ep;
        END IF;

        IF generation_now IS NOT NULL AND ep.phase_generation IS DISTINCT FROM generation_now THEN
            IF ep.phase_generation IS NOT NULL THEN
                -- The owner's runtime was replaced: the provider running now starts a phase of its own, and an
                -- escalation about the old one not sent yet is withdrawn -- the replacement was the answer to it.
                PERFORM ticket_board.record_notification_trace(
                    q.ticket_id, q.id, q.target_role, q.kind, 'discard', NULL, 'role_stall_runtime_replaced', NULL,
                    jsonb_build_object('reason', 'role_stall_runtime_replaced', 'episode', ep.id))
                FROM ticket_board.ticket_notification_queue q
                WHERE q.id = ep.escalation_notification_id AND q.dead_lettered_at IS NULL;
                DELETE FROM ticket_board.ticket_notification_queue
                WHERE id = ep.escalation_notification_id AND dead_lettered_at IS NULL;
                UPDATE ticket_board.role_stall_episodes
                SET phase = 'role', phase_no = phase_no + 1, phase_started_at = p_now, phase_generation = generation_now,
                    escalated_at = NULL, escalation_notification_id = NULL,
                    phases = phases || jsonb_build_array(jsonb_build_object(
                        'phase_no', phase_no + 1, 'recipient', item.role, 'started_at', p_now,
                        'reason', 'runtime_replaced', 'generation', generation_now, 'from_generation', ep.phase_generation))
                WHERE id = ep.id
                RETURNING * INTO ep;
                CONTINUE;
            END IF;
            UPDATE ticket_board.role_stall_episodes SET phase_generation = generation_now WHERE id = ep.id
            RETURNING * INTO ep;
        END IF;
        -- Opened on a prompt that then never went (dropped, or withdrawn unsent): no attempt was made, and the
        -- episode is not left holding anyone's notices.
        -- Not while its pane is held by a question, gone or unreadable: it has not moved on (SYRD-1125).
        IF ep.phase = 'role' AND ep.phase_no = 1 AND sent = 0 AND held IS NULL AND unreadable IS NULL AND NOT EXISTS (
            SELECT FROM ticket_board.ticket_notification_queue q
            WHERE q.ticket_id = cur.id AND q.target_role = item.role AND q.kind = 'unresolved_turn_repair'
              AND q.dead_lettered_at IS NULL AND (cur.round_at IS NULL OR q.created_at >= cur.round_at)) THEN
            PERFORM ticket_board.close_role_stall(ep.id, 'withdrawn');
            CONTINUE;
        END IF;
        IF ep.max_attempts IS DISTINCT FROM p_max_attempts THEN
            UPDATE ticket_board.role_stall_episodes SET max_attempts = p_max_attempts WHERE id = ep.id
            RETURNING * INTO ep;
        END IF;

        IF ep.phase = 'director' THEN
            -- SYRD-1125: the Director's pane was gone when it was due, so nobody has read it: the same message again,
            -- once per grace. Delivery still drops it if it no longer holds.
            PERFORM ticket_board.enqueue_notification(q.ticket_id, q.kind, q.target_role, q.message, q.payload, q.dedupe_key)
            FROM ticket_board.ticket_notification_queue q
            WHERE q.id = ep.escalation_notification_id AND q.dead_lettered_at <= p_now - p_grace;
            -- Not delivered yet: asked again, as delivery asks (SYRD-675). Progress since what it saw, or a drop at
            -- delivery, ends the episode, so the owner is not left without its prompts by an alert nobody read.
            IF NOT EXISTS (SELECT FROM ticket_board.notification_trace tr
                           WHERE tr.notification_id = ep.escalation_notification_id
                             AND tr.event IN ('send', 'send_unconfirmed')) THEN
                SELECT ticket_board.role_stall_escalation_stale_reason(
                           q.payload || jsonb_build_object('owner_hook', item.v), p_now)
                INTO stale
                FROM ticket_board.ticket_notification_queue q
                WHERE q.id = ep.escalation_notification_id AND q.dead_lettered_at IS NULL;
                IF stale IS NOT NULL THEN
                    PERFORM ticket_board.record_notification_trace(
                        q.ticket_id, q.id, q.target_role, q.kind, 'discard', NULL, 'stall_premise_' || stale, NULL,
                        jsonb_build_object('reason', 'stall_premise_' || stale, 'episode', ep.id,
                                           'progress_at', q.payload->'progress_at'))
                    FROM ticket_board.ticket_notification_queue q WHERE q.id = ep.escalation_notification_id;
                    DELETE FROM ticket_board.ticket_notification_queue WHERE id = ep.escalation_notification_id;
                END IF;
                IF stale IS NOT NULL OR NOT EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                                                    WHERE q.id = ep.escalation_notification_id) THEN
                    -- SYRD-1123: never read, and still no turn since the prompt. Closing would forget the prompt,
                    -- and nothing would be sent again: the phase goes back to the owner's, and is escalated once
                    -- nothing explains the silence.
                    IF no_turn THEN
                        UPDATE ticket_board.role_stall_episodes
                        SET phase = 'role', escalated_at = NULL, escalation_notification_id = NULL,
                            phases = phases || jsonb_build_array(jsonb_build_object(
                                'phase_no', phase_no, 'recipient', item.role, 'started_at', p_now,
                                'reason', 'escalation_unsent'))
                        WHERE id = ep.id;
                    ELSE
                        PERFORM ticket_board.close_role_stall(ep.id, 'progress');
                    END IF;
                    CONTINUE;
                END IF;
            END IF;
            -- Handed back: a Director comment since the escalation starts a new phase for the owner.
            SELECT max(c.ts) INTO rearm_at FROM ticket_board.ticket_comments c
            WHERE c.ticket_id = cur.id AND lower(c.who) = 'director' AND c.ts > ep.escalated_at;
            IF rearm_at IS NOT NULL THEN
                UPDATE ticket_board.role_stall_episodes
                SET phase = 'role', phase_no = phase_no + 1, phase_started_at = rearm_at,
                    escalated_at = NULL, escalation_notification_id = NULL,
                    phases = phases || jsonb_build_array(jsonb_build_object(
                        'phase_no', phase_no + 1, 'recipient', item.role, 'started_at', rearm_at,
                        'reason', 'director_comment'))
                WHERE id = ep.id;
            END IF;
            CONTINUE;
        END IF;

        -- When the work last reached the pane: the latest notice for this ticket sent to it in this round. Not
        -- only in this phase: an episode the owner's checkpoint closed opens again later, and the work it was
        -- handed is still the work (SYRD-675); a later phase restarts the clock below instead.
        SELECT max(tr.ts) INTO handed_at FROM ticket_board.notification_trace tr
        WHERE tr.ticket_id = cur.id AND tr.target_role = item.role
          AND tr.event IN ('send', 'send_unconfirmed') AND tr.ts >= coalesce(cur.round_at, ep.phase_started_at);
        SELECT min(en.ts) INTO handed_enqueued FROM ticket_board.notification_trace sent_tr
        JOIN ticket_board.notification_trace en ON en.notification_id = sent_tr.notification_id AND en.event = 'enqueue'
        WHERE sent_tr.ticket_id = cur.id AND sent_tr.target_role = item.role
          AND sent_tr.event IN ('send', 'send_unconfirmed') AND sent_tr.ts = handed_at;

        -- The one progress clock (SYRD-675), with the hand-over and the hook's own word: the latest of them is
        -- what an escalation is bound to, and delivery drops it once anything is later.
        -- A later phase -- the Director's hand-back, a replaced runtime -- is a recovery, and starts it again.
        -- SYRD-756: time the Director paused work for is not time without progress.
        clock := ticket_board.unpaused_since(greatest(handed_at, hook_updated, ticket_board.role_progress_at(cur.id, item.role, p_now),
                          CASE WHEN ep.phase_no > 1 THEN ep.phase_started_at END), p_now);
        why := NULL;
        IF busy_still AND hook_state IS DISTINCT FROM 'idle' AND handed_at IS NOT NULL
           AND turn_started IS NOT NULL AND turn_started >= coalesce(handed_enqueued, handed_at)
           AND p_now >= clock + busy_threshold THEN
            -- It took the work and has said busy since, with nothing moving and no progress for the board's stall
            -- threshold: it cannot be prompted again.
            why := 'busy_no_progress';
        ELSIF no_turn
              -- SYRD-1123: a prompt that started no turn is followed by no other, so this is the Director's now,
              -- however many went. Not while the pane is working, while another prompt is still on its way, or
              -- while the owner holds a continuation; progress and bounded commands move the clock.
              AND (hook_state = 'idle' OR busy_still)
              AND p_now >= clock + p_grace
              AND NOT EXISTS (
                  SELECT FROM ticket_board.ticket_notification_queue q
                  WHERE q.ticket_id = cur.id AND q.target_role = item.role AND q.kind = 'unresolved_turn_repair'
                    AND q.dead_lettered_at IS NULL AND (cur.round_at IS NULL OR q.created_at >= cur.round_at))
              AND NOT EXISTS (
                  SELECT FROM ticket_board.turn_continuation_lease l
                  WHERE l.ticket_id = cur.id AND l.owner_role = item.role
                    AND l.consumed_at IS NULL AND l.expires_at > p_now) THEN
            why := 'prompt_unanswered';
        ELSIF sent >= p_max_attempts AND (
                  (hook_state = 'idle' AND turn_started IS NOT NULL AND turn_started >= last_sent - interval '5 seconds'
                   AND hook_updated > last_sent)
                  -- SYRD-1125: not while the turn after the last prompt is still going.
                  OR ((hook_state = 'idle' OR busy_still)
                      AND p_now >= ticket_board.unpaused_since(last_sent, p_now) + p_grace)) THEN
            -- Every prompt went, and the turn after the last one ended unresolved too (or never came).
            why := 'attempts_exhausted';
        ELSE
            -- SYRD-1125: nothing else would follow from here, so an open episode ends its silence itself. What
            -- explains it is left alone: a pane that is working or blocked (a blocked pane has its own alert), a
            -- notice on its way, a continuation; what resolves the ticket for now never gets this far.
            SELECT max(q.dead_lettered_at) INTO undelivered FROM ticket_board.ticket_notification_queue q
            WHERE q.ticket_id = cur.id AND q.target_role = item.role AND q.kind = 'unresolved_turn_repair'
              AND q.created_at >= ep.phase_started_at AND (last_sent IS NULL OR q.dead_lettered_at > last_sent);
            IF undelivered IS NOT NULL THEN
                why := 'prompt_undeliverable';
            ELSIF held IS NOT NULL AND p_now >= clock + busy_threshold THEN
                why := CASE held WHEN 'question' THEN 'question_open' ELSE 'busy_no_turn' END;
            ELSIF hook_state IS NULL AND unreadable IS NOT NULL
                  AND p_now >= greatest(clock, ticket_board.unpaused_since(unreadable, p_now)) + p_grace THEN
                why := 'pane_unreadable';
            ELSIF hook_state = 'idle' AND p_now >= clock + p_grace
                  AND NOT EXISTS (
                      SELECT FROM ticket_board.ticket_notification_queue q
                      WHERE q.ticket_id = cur.id AND q.target_role = item.role AND q.dead_lettered_at IS NULL
                        AND (cur.round_at IS NULL OR q.created_at >= cur.round_at))
                  AND NOT EXISTS (
                      SELECT FROM ticket_board.turn_continuation_lease l
                      WHERE l.ticket_id = cur.id AND l.owner_role = item.role
                        AND l.consumed_at IS NULL AND l.expires_at > p_now)
                  -- At most one a grace, should delivery drop one.
                  AND NOT EXISTS (
                      SELECT FROM ticket_board.notification_trace tr
                      WHERE tr.ticket_id = cur.id AND tr.target_role = item.role AND tr.kind = 'unresolved_turn_repair'
                        AND tr.event = 'enqueue' AND tr.ts >= ep.phase_started_at AND tr.ts > p_now - p_grace) THEN
                -- The turn after the last prompt ended unresolved too soon for its end to be prompted about, or the
                -- hand-back started none: the next of the prompts this phase allows. No turn id: it is about the
                -- silence, not one turn. The key is the generator's, so its own window counts this prompt.
                choices := ticket_board.unresolved_turn_choices(cur.state, cur.assignee, item.role);
                message := format('%s is still yours and unresolved, and nothing has happened on it since %s UTC. ',
                                  cur.id, to_char(clock AT TIME ZONE 'UTC', 'HH24:MI:SS'));
                PERFORM ticket_board.enqueue_notification(
                    cur.id, 'unresolved_turn_repair', item.role,
                    message || ticket_board.unresolved_turn_repair_options(choices)
                        || ' The Director will be told if it stays unresolved.',
                    jsonb_build_object('kind', 'unresolved_turn_repair', 'id', cur.id, 'state', cur.state,
                                       'assignee', cur.assignee, 'owner_role', item.role, 'target_role', item.role,
                                       'choices', to_jsonb(choices), 'message', btrim(message),
                                       'grace', extract(epoch FROM p_grace), 'episode', ep.id,
                                       'phase_no', ep.phase_no, 'attempt', sent + 1),
                    'repair:' || ticket_board.turn_unresolved_identity(
                        cur.id, cur.state, cur.assignee, format('episode-%s-%s-%s', ep.id, ep.phase_no, sent + 1)));
            END IF;
        END IF;
        IF why IS NULL THEN
            CONTINUE;
        END IF;

        SELECT p->>'from_generation' INTO replaced_from FROM jsonb_array_elements(ep.phases) p
        WHERE (p->>'phase_no')::integer = ep.phase_no AND p->>'reason' = 'runtime_replaced' LIMIT 1;
        SELECT string_agg(DISTINCT (x->>'generation'), ', ') INTO reached
        FROM jsonb_array_elements(attempts) x WHERE x->>'generation' IS NOT NULL;
        SELECT string_agg(to_char((x->>'sent_at')::timestamptz AT TIME ZONE 'UTC', 'HH24:MI:SS'), ', ' ORDER BY x->>'sent_at')
        INTO history_text FROM jsonb_array_elements(attempts) x;
        message := format(
            'PRIORITY %s -- %s: %s ',
            cur.id, cur.title, item.role)
            || CASE why
                   WHEN 'busy_no_progress' THEN format(
                       'took it at %s UTC and its pane has said busy since, with nothing moving on screen. ',
                       to_char(handed_at AT TIME ZONE 'UTC', 'HH24:MI:SS'))
                   WHEN 'prompt_unanswered' THEN format(
                       'was prompted at %s UTC to resolve it, and no turn has started since%s. ',
                       to_char(last_sent AT TIME ZONE 'UTC', 'HH24:MI:SS'),
                       CASE WHEN sent > 1 THEN format(' (%s prompts: %s UTC)', sent, history_text) ELSE '' END)
                   WHEN 'prompt_undeliverable' THEN format(
                       'could not be given the prompt to resolve it at %s UTC: its pane does not exist. ',
                       to_char(undelivered AT TIME ZONE 'UTC', 'HH24:MI:SS'))
                   WHEN 'busy_no_turn' THEN format(
                       'has a pane that says busy with nothing moving on screen since %s UTC, and started no turn for the last notice. ',
                       to_char(clock AT TIME ZONE 'UTC', 'HH24:MI:SS'))
                   WHEN 'question_open' THEN format(
                       'has a question open in its pane that nobody has answered since %s UTC. ',
                       to_char(clock AT TIME ZONE 'UTC', 'HH24:MI:SS'))
                   WHEN 'pane_unreadable' THEN format(
                       'has a pane that is gone or cannot be read since %s UTC, so nothing can be sent to it. ',
                       to_char(unreadable AT TIME ZONE 'UTC', 'HH24:MI:SS'))
                   ELSE format(
                       'was prompted %s times (%s UTC) to resolve it, and each turn ended without resolving it. ',
                       sent, history_text)
               END
            || CASE WHEN condition_text IS NOT NULL THEN format('Its pane shows: "%s". ', condition_text) ELSE '' END
            || CASE WHEN generation_now IS NOT NULL THEN format('Its runtime is %s, generation %s%s%s. ', runtime_now,
                    generation_now,
                    CASE WHEN replaced_from IS NOT NULL THEN format(', which replaced generation %s', replaced_from) ELSE '' END,
                    CASE WHEN reached IS NOT NULL AND reached <> generation_now::text
                                         THEN format(' (the prompts reached generation %s)', reached) ELSE '' END)
                    ELSE '' END
            || format('Nothing more will be sent to %s about it until you act: comment on the ticket to hand it back '
                      'for another round, reassign it, or fix the pane (`switchyard attach %s %s`).',
                      item.role, coalesce(nullif(ticket_board.declared_workflow()->>'project', ''), '<project>'), item.role);
        notice_id := ticket_board.enqueue_notification(
            cur.id, 'unresolved_turn', 'director', message,
            jsonb_build_object('kind', 'stall_escalation', 'id', cur.id, 'title', cur.title, 'state', cur.state,
                               'assignee', cur.assignee, 'target_role', 'director', 'role', item.role,
                               'reason', why, 'condition', condition_text, 'episode', ep.id, 'phase_no', ep.phase_no,
                               'attempts', attempts, 'generation', generation_now, 'runtime', runtime_now,
                               'progress_at', clock, 'round_at', cur.round_at,
                               'threshold_seconds', extract(epoch FROM busy_threshold)::integer,
                               'message', message),
            'stall-escalation:' || ep.id || ':' || ep.phase_no);
        UPDATE ticket_board.role_stall_episodes
        SET phase = 'director', escalated_at = p_now, escalation_notification_id = notice_id,
            phases = phases || jsonb_build_array(jsonb_build_object(
                'phase_no', ep.phase_no, 'recipient', 'director', 'started_at', p_now, 'reason', why,
                'notification_id', notice_id, 'attempts', attempts))
        WHERE id = ep.id;
        queued := queued + 1;
    END LOOP;
    RETURN queued;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.role_stall_escalation_stale_reason(p_payload jsonb,
                                                                          p_now timestamptz DEFAULT clock_timestamp())
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    ep ticket_board.role_stall_episodes%ROWTYPE;
    seen timestamptz;
    hook jsonb := p_payload->'owner_hook';
BEGIN
    SELECT * INTO ep FROM ticket_board.role_stall_episodes e WHERE e.id = (p_payload->>'episode')::bigint;
    IF NOT FOUND OR ep.closed_at IS NOT NULL OR ep.phase <> 'director'
       OR ep.phase_no IS DISTINCT FROM (p_payload->>'phase_no')::integer THEN
        RETURN 'episode_closed';
    END IF;
    seen := nullif(p_payload->>'progress_at', '')::timestamptz;
    IF seen IS NULL THEN
        RETURN NULL;  -- queued before SYRD-675: its episode alone decides, as it did
    END IF;
    IF EXISTS (SELECT FROM ticket_board.role_runtime_assignments a
               WHERE a.role = ep.owner_role AND a.registered_at > seen
                 AND a.generation IS DISTINCT FROM nullif(p_payload->>'generation', '')::bigint) THEN
        RETURN 'runtime_replaced';
    END IF;
    IF EXISTS (SELECT FROM ticket_board.execution_leases l
               WHERE l.role = ep.owner_role AND l.ticket_id = ep.ticket_id AND l.state <> 'stale'
                 AND least(coalesce(l.ended_at, l.last_seen_at), l.deadline, p_now) > seen) THEN
        RETURN 'execution_lease';
    END IF;
    IF ticket_board.role_progress_at(ep.ticket_id, ep.owner_role, p_now) > seen THEN
        RETURN 'progress';
    END IF;
    IF jsonb_typeof(hook) = 'object' AND (
           -- An idle pane's state written again is not a turn (SYRD-1123: Claude writes it a minute after every turn),
           -- whatever the escalation says about a pane that was idle (SYRD-1125).
           (nullif(hook->>'updated_at', '')::timestamptz > seen AND hook->>'state' IS DISTINCT FROM 'idle')
           OR nullif(hook->>'turn_started_at', '')::timestamptz > seen
           -- A pane that is gone or cannot be read has no state: not activity either.
           OR (p_payload->>'reason' IN ('busy_no_progress', 'busy_no_turn', 'question_open')
               AND hook->>'state' <> 'busy')
           OR (p_payload->>'reason' = 'pane_unreadable' AND hook->>'state' IS NOT NULL)) THEN
        RETURN 'hook_activity';
    END IF;
    RETURN NULL;
EXCEPTION WHEN invalid_text_representation OR invalid_datetime_format OR datetime_field_overflow THEN
    RETURN NULL;  -- a hook instant nobody can read is "cannot tell", not activity
END;
$$;
