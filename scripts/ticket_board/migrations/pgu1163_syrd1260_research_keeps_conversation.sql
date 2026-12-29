-- SYRD-1260: the Researcher keeps its conversation between tickets, unless the Director says the topic is new.
--
-- Every first hand-off of a ticket to an ephemeral role was preceded by a clear, so the Researcher, which the research
-- stage declares ephemeral, forgot everything between two research tickets. The first hand-off of a ticket in Research to
-- the stage's owner is now made in the conversation the pane is in (research_keeps_conversation), and recorded where the
-- clear would be, marked as kept: it leaves no other ticket behind (ticket_context_superseded). A research brief may say
-- the topic is new, and then the clear comes as before. No workflow document changes: the role stays ephemeral, with its
-- fallbacks. The hand-off names the latest earlier findings, for a conversation that was lost on the way. schema.sql
-- carries the same.

BEGIN;

-- SYRD-1260: equal to cleared_at while the role took the ticket up in the conversation it was in, with no clear. A clear
-- or a provider switch recorded later moves cleared_at alone, and the row says a clear again.
ALTER TABLE ticket_board.ticket_role_session_clears ADD COLUMN IF NOT EXISTS kept_at timestamptz;

-- SYRD-1260: the Director's word that the question has nothing to do with what was researched before.
ALTER TABLE ticket_board.ticket_research_briefs ADD COLUMN IF NOT EXISTS new_topic boolean NOT NULL DEFAULT false;

CREATE OR REPLACE FUNCTION ticket_board.record_ticket_context(
    p_ticket text, p_role text, p_runtime text, p_session text, p_evidence jsonb)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE inserted int;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('record_ticket_context');
    INSERT INTO ticket_board.ticket_role_contexts(ticket_id, role, runtime, session_id, state, evidence)
    VALUES (p_ticket, p_role, coalesce(p_runtime, ''), nullif(btrim(coalesce(p_session, '')), ''),
            CASE WHEN nullif(btrim(coalesce(p_session, '')), '') IS NULL THEN 'unconfirmed' ELSE 'bound' END,
            coalesce(p_evidence, '{}'::jsonb))
    ON CONFLICT (ticket_id, role) DO NOTHING;
    GET DIAGNOSTICS inserted = ROW_COUNT;
    IF inserted = 1 AND nullif(btrim(coalesce(p_session, '')), '') IS NULL THEN
        PERFORM ticket_board.notify_ticket_context_exception(p_ticket, p_role, 'unconfirmed',
            format('%s''s conversation for %s was not confirmed%s (%s); if it is reworked later, it cannot be restored.',
                   p_role, p_ticket, CASE WHEN p_evidence ? 'kept' THEN '' ELSE ' after its clear' END,  -- SYRD-1260
                   coalesce(p_evidence->>'reason', 'no SessionStart')),
            'ticket-context-unconfirmed:' || p_ticket || ':' || p_role);
    END IF;
    RETURN inserted = 1;
END;
$$;

CREATE OR REPLACE FUNCTION ticket_board.ticket_context_entries(p_role text)
RETURNS TABLE(ticket_id text, at timestamptz, kind text, checkout jsonb, bound boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT c.ticket_id, c.cleared_at, 'clear',
           -- SYRD-1260: a kept conversation began tickets ago, so its SessionStart does not say where the last one was left.
           coalesce(x.evidence->'observed'->'checkout', x.evidence->'session_start'->'checkout'), x.ticket_id IS NOT NULL
      FROM ticket_board.ticket_role_session_clears c
      LEFT JOIN ticket_board.ticket_role_contexts x ON x.ticket_id = c.ticket_id AND x.role = c.role
     WHERE c.role = p_role
    UNION ALL
    SELECT k.ticket_id, k.applied_at, 'continuation', k.evidence->'observed'->'checkout', true
      FROM ticket_board.ticket_context_continuations k
     WHERE k.role = p_role AND k.decision = 'continue' AND k.applied_at IS NOT NULL
    UNION ALL
    SELECT r.ticket_id, r.resolved_at, 'restore', r.detail->'session_start'->'checkout', true
      FROM ticket_board.ticket_context_restores r
     WHERE r.role = p_role AND r.outcome = 'confirmed';
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_context_entries(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ticket_board.ticket_context_superseded(p_ticket text, p_role text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT coalesce((
        SELECT greatest(mine.at, coalesce(mine_restore.at, '-infinity'::timestamptz)) < latest.at
          FROM (SELECT ticket_board.ticket_context_entered_at(p_ticket, p_role) AS at,
                       (SELECT x.session_id FROM ticket_board.ticket_role_contexts x
                         WHERE x.ticket_id = p_ticket AND x.role = p_role) AS session_id) mine,
               LATERAL (SELECT max(r.resolved_at) AS at FROM ticket_board.ticket_context_restores r
                         WHERE r.ticket_id = p_ticket AND r.role = p_role AND r.outcome = 'confirmed') mine_restore,
               LATERAL (SELECT max(other.at) AS at FROM (
                            SELECT c.cleared_at AS at FROM ticket_board.ticket_role_session_clears c
                             WHERE c.role = p_role AND c.ticket_id <> p_ticket
                               -- SYRD-1260: a research ticket taken up in the same conversation left none behind.
                               AND c.kept_at IS DISTINCT FROM c.cleared_at
                            UNION ALL
                            SELECT r.resolved_at AS at FROM ticket_board.ticket_context_restores r
                             WHERE r.role = p_role AND r.ticket_id <> p_ticket AND r.outcome = 'confirmed'
                               AND (mine.session_id IS NULL OR r.session_id IS DISTINCT FROM mine.session_id)
                        ) other) latest
         WHERE mine.at IS NOT NULL AND latest.at IS NOT NULL), false);
$$;
REVOKE ALL ON FUNCTION ticket_board.ticket_context_superseded(text, text) FROM PUBLIC;

-- The Director writes (or rewrites) a ticket's research brief, which makes it a research ticket.
CREATE OR REPLACE FUNCTION ticket_board.set_research_brief(
    p_ticket text, p_question text, p_timebox_seconds integer, p_usable_answer text, p_new_topic boolean)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    who text;
    ticket ticket_board.tickets;
    question text := btrim(coalesce(p_question, ''));
    answer text := btrim(coalesce(p_usable_answer, ''));
    fresh boolean := coalesce(p_new_topic, false);
    had text;
    saved ticket_board.ticket_research_briefs;
BEGIN
    PERFORM ticket_board.require_actor(ARRAY['director'], 'director_edit');
    who := ticket_board.current_app_actor();
    IF NOT ticket_board.research_declared() THEN
        RAISE EXCEPTION 'this board has no research stage; the Director turns it on with: switchyard research-stage <project> enable';
    END IF;
    SELECT * INTO ticket FROM ticket_board.tickets WHERE id = p_ticket FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ticket % does not exist', p_ticket;
    END IF;
    IF coalesce((SELECT (x->>'terminal')::boolean FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') x
                  WHERE x->>'name' = ticket.state), false) THEN
        RAISE EXCEPTION '% is %: there is no research to brief', p_ticket, ticket.state;
    END IF;
    IF question = '' THEN
        RAISE EXCEPTION 'a research ticket needs the question it answers: --question is blank';
    END IF;
    IF answer = '' THEN
        RAISE EXCEPTION 'a research brief says what a usable answer looks like: --usable-answer is blank';
    END IF;
    IF length(question) > 2000 OR length(answer) > 2000 THEN
        RAISE EXCEPTION 'keep the question and the usable answer short (2000 characters each at most) and put detail in the body';
    END IF;
    IF p_timebox_seconds IS NULL OR p_timebox_seconds NOT BETWEEN 900 AND 2592000 THEN
        RAISE EXCEPTION 'a research timebox is from 15 minutes to 30 days, not %',
            coalesce(ticket_board.research_timebox_text(p_timebox_seconds), 'none');
    END IF;
    IF fresh AND ticket.state = 'research' AND ticket_board.ticket_context_entered_at(p_ticket, ticket.assignee) IS NOT NULL THEN
        RAISE EXCEPTION '% is already with %, whose conversation is not cleared in the middle of it. Leave --new-topic out, or say it once the ticket is back in triage',
            p_ticket, ticket.assignee;
    END IF;
    IF fresh THEN
        -- SYRD-1260: handed over before, the ticket would come back to its old conversation. This makes its next
        -- hand-off a first one again.
        FOR had IN SELECT o FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') x,
                                 jsonb_array_elements_text(x->'owners') o
                    WHERE x->>'name' = 'research' AND ticket_board.ticket_context_entered_at(p_ticket, o) IS NOT NULL LOOP
            PERFORM ticket_board.set_aside_conversation(p_ticket, had, who, 'the research brief was written anew, for a new topic');
        END LOOP;
    END IF;
    INSERT INTO ticket_board.ticket_research_briefs AS b
        (ticket_id, question, timebox_seconds, usable_answer, new_topic, written_by, written_at)
    VALUES (p_ticket, question, p_timebox_seconds, answer, fresh, who, clock_timestamp())
    ON CONFLICT (ticket_id) DO UPDATE
       SET question = EXCLUDED.question, timebox_seconds = EXCLUDED.timebox_seconds,
           usable_answer = EXCLUDED.usable_answer, new_topic = EXCLUDED.new_topic, written_by = EXCLUDED.written_by, written_at = EXCLUDED.written_at
    RETURNING * INTO saved;
    IF NOT ticket_board.workflow_flag(to_jsonb(ticket), 'needs_research', ticket_board.declared_workflow()) THEN
        UPDATE ticket_board.tickets
           SET workflow_flags = coalesce(workflow_flags, '{}'::jsonb) || '{"needs_research": true}'::jsonb
         WHERE id = p_ticket;
    END IF;
    PERFORM ticket_board.append_ticket_comment(p_ticket, who,
        format(E'Research brief.\nQuestion: %s\nTimebox: %s\nA usable answer: %s%s',
               saved.question, ticket_board.research_timebox_text(saved.timebox_seconds), saved.usable_answer,
               CASE WHEN saved.new_topic THEN E'\nNew topic: the research starts on a cleared conversation.' ELSE '' END));
    RETURN jsonb_build_object('ticket_id', p_ticket, 'question', saved.question,
                              'timebox_seconds', saved.timebox_seconds,
                              'timebox', ticket_board.research_timebox_text(saved.timebox_seconds),
                              'usable_answer', saved.usable_answer, 'new_topic', saved.new_topic,
                              'written_by', saved.written_by, 'written_at', ticket_board.utc_text(saved.written_at));
END;
$$;

-- SYRD-1260: the brief as an older board service writes it, which knows no new topic.
CREATE OR REPLACE FUNCTION ticket_board.set_research_brief(
    p_ticket text, p_question text, p_timebox_seconds integer, p_usable_answer text)
RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT ticket_board.set_research_brief(p_ticket, p_question, p_timebox_seconds, p_usable_answer, false);
$$;

-- SYRD-1260: whether p_role takes p_ticket up in the conversation its pane is in, with no clear: a research ticket's
-- first hand-off to the owner of the Research stage it is in, unless its brief says a new topic or the Director asked for
-- a fresh context. With p_record that is also written down, in place of the clear: true for the one call that wrote it.
CREATE OR REPLACE FUNCTION ticket_board.research_keeps_conversation(p_ticket text, p_role text, p_record boolean)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE moment timestamptz := clock_timestamp();
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('research_keeps_conversation');
    IF NOT ticket_board.research_declared()
       OR NOT EXISTS (SELECT FROM ticket_board.tickets t JOIN ticket_board.ticket_research_briefs b ON b.ticket_id = t.id
                       WHERE t.id = p_ticket AND t.state = 'research' AND t.assignee = p_role AND NOT b.new_topic)
       OR EXISTS (SELECT FROM ticket_board.ticket_context_fresh_requests f WHERE f.ticket_id = p_ticket)
       OR ticket_board.ticket_context_entered_at(p_ticket, p_role) IS NOT NULL THEN
        RETURN false;
    END IF;
    IF p_record THEN
        INSERT INTO ticket_board.ticket_role_session_clears(ticket_id, role, cleared_at, kept_at)
        VALUES (p_ticket, p_role, moment, moment) ON CONFLICT (ticket_id, role) DO NOTHING;
        RETURN FOUND;
    END IF;
    RETURN true;
END;
$$;

-- The line a transition notice carries for a research ticket, or NULL: the brief for the researcher, and the finding
-- for Audit's review and for the Director when it comes back.
CREATE OR REPLACE FUNCTION ticket_board.ticket_research_handoff(p_ticket text)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE t ticket_board.tickets; b ticket_board.ticket_research_briefs; dir text; finding text;
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('ticket_research_handoff');
    IF NOT ticket_board.research_declared() THEN
        RETURN NULL;
    END IF;
    SELECT * INTO t FROM ticket_board.tickets WHERE id = p_ticket;
    SELECT * INTO b FROM ticket_board.ticket_research_briefs WHERE ticket_id = p_ticket;
    IF t.id IS NULL OR b.ticket_id IS NULL THEN
        RETURN NULL;
    END IF;
    dir := coalesce(ticket_board.declared_workflow()->'research'->>'directory', 'docs/research');
    IF t.state = 'research' THEN
        RETURN format('Research question: %s Timebox: %s. A usable answer: %s A findings commit changes only %s/%s.md.',
                      b.question, ticket_board.research_timebox_text(b.timebox_seconds), b.usable_answer, dir, t.id)
            -- SYRD-1260: a restart, a switch of provider or the CLI's own compaction may have taken what the researcher
            -- found before. The board cannot see which, so it says where that is, unless the topic has nothing to do with it.
            || CASE WHEN b.new_topic THEN '' ELSE coalesce(
                   (SELECT ' Earlier findings, if you no longer have them: ' || string_agg(f.said, ', ' ORDER BY f.at DESC) || '.'
                      FROM (SELECT CASE WHEN o.finding->>'action' = 'submit_finding'
                                        THEN format('%s/%s.md (commit %s)', dir, o.ticket_id, left(o.finding->>'commit_hash', 12))
                                        ELSE format('%s (in its comments)', o.ticket_id) END AS said, (o.finding->>'at')::timestamptz AS at
                              FROM ticket_board.ticket_research_briefs o
                             WHERE o.ticket_id <> t.id AND o.finding IS NOT NULL
                             ORDER BY 2 DESC LIMIT 5) f), '') END;
    END IF;
    IF b.finding IS NULL OR NOT (t.state = 'research_review' OR t.state = ticket_board.research_triage()) THEN
        RETURN NULL;
    END IF;
    finding := CASE WHEN b.finding->>'action' = 'submit_finding'
        THEN format('Research finding: commit %s, %s/%s.md.', b.finding->>'commit_hash', dir, t.id)
        ELSE format('Research finding: no commit; the finding is the reason on %s''s submission.', b.finding->>'actor') END;
    IF t.state = 'research_review' THEN
        RETURN finding || ' Review its evidence: is every claim backed by what was run or cited?';
    END IF;
    RETURN finding || ' Close it on the finding, file the tickets it justifies, or return it.';
END;
$$;

REVOKE EXECUTE ON FUNCTION ticket_board.ticket_research_handoff(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.set_research_brief(text, text, integer, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.set_research_brief(text, text, integer, text, boolean) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.research_keeps_conversation(text, text, boolean) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.set_research_brief(text, text, integer, text, boolean) TO ticket_board_service;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.research_keeps_conversation(text, text, boolean) TO ticket_board_listener;
    END IF;
END;
$$;

COMMIT;
