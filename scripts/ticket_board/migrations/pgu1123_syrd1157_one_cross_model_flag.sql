-- SYRD-1157: the Director gets one cross-model review flag for one fallback switch.
--
-- A role on a fallback of the reviewer's model family raised the flag for every ticket it held. Now:
--   * one switch is told once, of the ticket the role is working on; a later one it takes up is covered;
--   * none when the role's usual model is of the reviewer's family too;
--   * a flag whose ticket is no longer the role's, or whose switch has ended, is dropped before it is sent, and one
--     that was dropped told nobody: it can be raised again, with or without a switch.
-- The ticket's own record (ticket_role_sessions, ticket_cross_model_flags, commit provenance) is as before.
-- schema.sql carries the same.

BEGIN;

-- SYRD-1157: one cross-model flag to the Director for one fallback switch. The switch remembers the notice it was told
-- in; a notice that was dropped before it was sent told nobody.
ALTER TABLE ticket_board.role_provider_fallbacks ADD COLUMN IF NOT EXISTS cross_model_notification_id bigint;
ALTER TABLE ticket_board.ticket_cross_model_flags ADD COLUMN IF NOT EXISTS notification_id bigint;

-- Whether a queued cross-model flag still says something to act on, asked before it is sent. The ticket is still the
-- flagged role's: assigned to it, or past implementation with that role the last implementer on it and a review of the
-- flag's family still under way or ahead. And, for a flag about a switch, the role is still on that switch.
CREATE OR REPLACE FUNCTION ticket_board.cross_model_notice_is_current(p_payload jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    WITH cfg AS (SELECT ticket_board.declared_workflow() AS doc),
    stages AS (
        SELECT s.def, s.pos FROM cfg,
               jsonb_array_elements(coalesce(cfg.doc->'stages', '[]'::jsonb)) WITH ORDINALITY AS s(def, pos))
    SELECT EXISTS (
        SELECT FROM ticket_board.tickets t
          JOIN ticket_board.workflow_stages ws ON ws.name = t.state
         CROSS JOIN cfg
         WHERE t.id = p_payload->>'id' AND NOT ws.is_terminal
           AND (t.assignee = p_payload->>'role'
                OR (p_payload->>'role' = (
                        SELECT r.role FROM ticket_board.ticket_role_sessions r
                          JOIN ticket_board.workflow_roles w ON w.name = r.role
                         WHERE r.ticket_id = t.id AND ticket_board.role_has_kind(w.definition, 'implementer')
                         ORDER BY r.id DESC LIMIT 1)
                    AND EXISTS (
                        SELECT FROM ticket_board.ticket_cross_model_flags f
                          JOIN stages review ON review.def->>'kind' = 'review' AND (review.def->'owners') ? f.review_role
                          JOIN stages here ON here.def->>'name' = t.state
                         WHERE f.ticket_id = t.id AND f.role = p_payload->>'role'
                           AND f.model_family = p_payload->>'model_family' AND f.resolved_at IS NULL
                           AND here.pos > (SELECT min(i.pos) FROM stages i WHERE i.def->>'kind' = 'implementation')
                           AND here.pos <= review.pos
                           AND (review.def->>'gate' IS NULL
                                OR ticket_board.workflow_flag(to_jsonb(t), review.def->>'gate', cfg.doc)))))
           AND (p_payload->>'fallback_id' IS NULL OR EXISTS (
               SELECT FROM ticket_board.role_provider_fallbacks fb
                WHERE fb.id = (p_payload->>'fallback_id')::bigint AND fb.ended_at IS NULL)));
$$;
REVOKE ALL ON FUNCTION ticket_board.cross_model_notice_is_current(jsonb) FROM PUBLIC;

-- Whether a flag's notice told the Director, or still will: sent, or queued and still current. One that was dropped or
-- given up on told nobody.
CREATE OR REPLACE FUNCTION ticket_board.cross_model_notice_told(p_notification_id bigint)
RETURNS boolean LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (SELECT FROM ticket_board.ticket_notification_queue q
                    WHERE q.id = p_notification_id AND q.dead_lettered_at IS NULL
                      AND ticket_board.cross_model_notice_is_current(q.payload::jsonb))
        OR EXISTS (SELECT FROM ticket_board.notification_trace n
                    WHERE n.notification_id = p_notification_id AND n.event IN ('send', 'send_unconfirmed'));
$$;
REVOKE ALL ON FUNCTION ticket_board.cross_model_notice_told(bigint) FROM PUBLIC;

-- Whether a flag that is not about a switch still owes the Director its notice, by the ticket's own row. A row marked
-- before notices were tracked (marked, with no id) counts as told.
CREATE OR REPLACE FUNCTION ticket_board.cross_model_row_owed(p_ticket text, p_role text, p_review_role text, p_family text)
RETURNS boolean LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM ticket_board.ticket_cross_model_flags f
         WHERE f.ticket_id = p_ticket AND f.role = p_role AND f.review_role = p_review_role
           AND f.model_family = p_family AND f.resolved_at IS NULL
           AND NOT (f.notified_director AND f.notification_id IS NULL)
           AND NOT ticket_board.cross_model_notice_told(f.notification_id));
$$;
REVOKE ALL ON FUNCTION ticket_board.cross_model_row_owed(text, text, text, text) FROM PUBLIC;

-- Whether switch p_fallback_id still owes the Director its flag, and p_ticket is one to tell it of: for a role with one
-- slot, the ticket in it and none that waits behind.
CREATE OR REPLACE FUNCTION ticket_board.cross_model_flag_owed(p_fallback_id bigint, p_ticket text, p_role text)
RETURNS boolean LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
    SELECT (NOT ticket_board.ticket_is_implementer_assignee(p_role)
            OR coalesce(ticket_board.ticket_current_reserved_ticket(p_role), p_ticket) = p_ticket)
       AND NOT EXISTS (
           SELECT FROM ticket_board.role_provider_fallbacks f
            WHERE f.id = p_fallback_id AND ticket_board.cross_model_notice_told(f.cross_model_notification_id));
$$;
REVOKE ALL ON FUNCTION ticket_board.cross_model_flag_owed(bigint, text, text) FROM PUBLIC;

-- A ticket's flag row says the Director was told only once its notice was sent.
CREATE OR REPLACE FUNCTION ticket_board.note_cross_model_flag_sent()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    UPDATE ticket_board.ticket_cross_model_flags SET notified_director = true
     WHERE notification_id = NEW.notification_id AND NOT notified_director;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.note_cross_model_flag_sent() FROM PUBLIC;
DROP TRIGGER IF EXISTS notification_trace_cross_model_flag_sent ON ticket_board.notification_trace;
CREATE TRIGGER notification_trace_cross_model_flag_sent
    AFTER INSERT ON ticket_board.notification_trace
    FOR EACH ROW
    WHEN (NEW.event IN ('send', 'send_unconfirmed') AND NEW.notification_id IS NOT NULL)
    EXECUTE FUNCTION ticket_board.note_cross_model_flag_sent();

-- Bidirectional review-independence check:
-- - Implementer -> checks applicable review roles (existing behavior).
-- - Reviewer (e.g. Audit) -> checks the ticket's implementer session family (SYRD-1039).
CREATE OR REPLACE FUNCTION ticket_board.check_ticket_review_independence(
    p_ticket text,
    p_role text,
    p_runtime text,
    p_model text,
    p_fallback_index integer DEFAULT NULL,
    p_source text DEFAULT 'complexity',
    p_primary_family text DEFAULT ''
)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_source text := lower(btrim(coalesce(p_source, 'complexity')));
    v_family text := ticket_board.model_family(p_runtime, p_model);
    v_primary_family text := lower(btrim(coalesce(p_primary_family, '')));
    v_cfg jsonb;
    v_ticket ticket_board.tickets%ROWTYPE;
    v_ticket_doc jsonb;
    v_is_reviewer boolean := false;
    v_stage jsonb;
    v_owner text;
    v_rev_fb ticket_board.role_provider_fallbacks%ROWTYPE;
    v_rev_rt text;
    v_rev_model text;
    v_rev_family text;
    v_impl record;
    v_impl_family text;
    v_health jsonb;
    v_flag_id bigint;
    v_flagged jsonb := '[]'::jsonb;
    v_key text;
    v_msg text;
    v_switch ticket_board.role_provider_fallbacks%ROWTYPE;  -- SYRD-1157: the switch the flag is about, if it is one
    v_covers text := '';
    v_tell boolean;
    v_notice bigint;
BEGIN
    IF v_source NOT IN ('fallback', 'complexity', 'primary') THEN
        v_source := 'complexity';
    END IF;
    IF v_family = '' THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    IF v_source = 'complexity' AND v_primary_family <> '' AND v_primary_family = v_family THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    IF v_source = 'fallback' AND (p_fallback_index IS NULL OR p_fallback_index < 1) THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    -- SYRD-1157: a model picked by complexity on the fallback's own runtime is part of that switch.
    SELECT * INTO v_switch FROM ticket_board.role_provider_fallbacks f
     WHERE f.role = p_role AND f.ended_at IS NULL
       AND (v_source = 'fallback'
            OR (v_source = 'complexity' AND f.fallback_runtime = lower(btrim(coalesce(p_runtime, '')))));
    IF v_switch.id IS NOT NULL THEN
        -- The role's usual model is of this family too: the switch changed nothing about the review.
        IF ticket_board.model_family(v_switch.primary_runtime, v_switch.primary_model) = v_family THEN
            RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
        END IF;
        v_covers := format(' This one flag stands for every ticket %s takes up on this fallback.', p_role);
    END IF;
    SELECT * INTO v_ticket FROM ticket_board.tickets t WHERE t.id = p_ticket;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    v_cfg := ticket_board.declared_workflow();
    IF v_cfg IS NULL THEN
        RETURN jsonb_build_object('flagged', false, 'flags', '[]'::jsonb);
    END IF;
    v_ticket_doc := to_jsonb(v_ticket);
    SELECT h.panes INTO v_health FROM ticket_board.listener_health h WHERE h.singleton;

    SELECT EXISTS (
        SELECT 1 FROM ticket_board.workflow_roles wr
         WHERE wr.name = p_role AND ticket_board.role_has_kind(wr.definition, 'reviewer')
    ) INTO v_is_reviewer;

    IF v_is_reviewer THEN
        -- Reviewer fell back: check against the ticket's implementer session family.
        SELECT s.role, s.runtime, s.model, s.model_family INTO v_impl
          FROM ticket_board.ticket_role_sessions s
          JOIN ticket_board.workflow_roles wr ON wr.name = s.role
         WHERE s.ticket_id = p_ticket
           AND s.role <> p_role
           AND ticket_board.role_has_kind(wr.definition, 'implementer')
         ORDER BY (CASE WHEN nullif(btrim(coalesce(v_ticket.commit_hash, '')), '') IS NOT NULL
                             AND s.commit_hash = v_ticket.commit_hash THEN 0 ELSE 1 END),
                  s.id DESC
         LIMIT 1;
        IF FOUND THEN
            v_impl_family := coalesce(nullif(v_impl.model_family, ''),
                                      ticket_board.model_family(v_impl.runtime, v_impl.model));
            IF v_impl_family <> '' AND v_impl_family = v_family THEN
                v_flag_id := NULL;
                INSERT INTO ticket_board.ticket_cross_model_flags (
                    ticket_id, role, fallback_index, fallback_runtime, fallback_model, model_family,
                    review_stage, review_role, review_runtime, review_model, source
                ) VALUES (
                    p_ticket, p_role, p_fallback_index, p_runtime, coalesce(p_model, ''), v_family,
                    v_ticket.state, v_impl.role, v_impl.runtime, coalesce(v_impl.model, ''), v_source
                )
                ON CONFLICT DO NOTHING
                RETURNING id INTO v_flag_id;
                IF v_switch.id IS NOT NULL THEN
                    v_tell := ticket_board.cross_model_flag_owed(v_switch.id, p_ticket, p_role);
                ELSE
                    v_tell := ticket_board.cross_model_row_owed(p_ticket, p_role, v_impl.role, v_family);
                END IF;
                IF v_flag_id IS NOT NULL THEN
                    v_flagged := v_flagged || jsonb_build_array(jsonb_build_object(
                        'id', v_flag_id, 'source', v_source, 'review_stage', v_ticket.state,
                        'review_role', v_impl.role, 'model_family', v_family));
                END IF;
                IF v_tell THEN
                    v_key := format('cross-model-%s:%s:%s:%s:%s', v_source, p_ticket, p_role, v_impl.role, v_family);
                    v_msg := format(
                        'Cross-model review flag on %s (%s): reviewer %s is running on fallback %s (%s / %s, family %s), '
                        'which matches implementer %s (%s%s, stage %s). Reassign the review if cross-model '
                        'independence is needed.',
                        p_ticket, v_ticket.title, p_role, p_fallback_index, p_runtime, p_model,
                        v_family, v_impl.role, v_impl.runtime,
                        CASE WHEN coalesce(v_impl.model, '') <> '' THEN ' / ' || v_impl.model ELSE '' END,
                        v_ticket.state) || v_covers;
                    v_notice := ticket_board.enqueue_notification(
                        p_ticket, 'ticket_update', 'director', v_msg,
                        jsonb_build_object('kind', CASE WHEN v_source = 'fallback' THEN 'cross_model_fallback'
                                                        ELSE 'cross_model_complexity' END,
                                           'source', v_source, 'id', p_ticket, 'role', p_role,
                                           'fallback_id', v_switch.id,
                                           'fallback_index', p_fallback_index, 'fallback_runtime', p_runtime,
                                           'fallback_model', p_model, 'model_family', v_family,
                                           'review_stage', v_ticket.state, 'review_role', v_impl.role,
                                           'review_runtime', v_impl.runtime, 'review_model', coalesce(v_impl.model, ''),
                                           'target_role', 'director', 'message', v_msg),
                        v_key);
                    UPDATE ticket_board.role_provider_fallbacks SET cross_model_notification_id = v_notice
                     WHERE id = v_switch.id;
                    UPDATE ticket_board.ticket_cross_model_flags SET notification_id = v_notice, notified_director = false
                     WHERE ticket_id = p_ticket AND role = p_role AND review_role = v_impl.role
                       AND model_family = v_family AND resolved_at IS NULL;
                END IF;
            END IF;
        END IF;
        RETURN jsonb_build_object('flagged', jsonb_array_length(v_flagged) > 0, 'flags', v_flagged);
    END IF;

    FOR v_stage IN SELECT value FROM jsonb_array_elements(coalesce(v_cfg->'stages', '[]'::jsonb)) LOOP
        IF v_stage->>'kind' <> 'review' THEN
            CONTINUE;
        END IF;
        IF v_stage->>'gate' IS NOT NULL
           AND NOT ticket_board.workflow_flag(v_ticket_doc, v_stage->>'gate', v_cfg) THEN
            CONTINUE;
        END IF;
        FOR v_owner IN SELECT value FROM jsonb_array_elements_text(coalesce(v_stage->'owners', '[]'::jsonb)) LOOP
            IF v_owner = p_role THEN
                CONTINUE;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM ticket_board.workflow_roles wr
                 WHERE wr.name = v_owner AND ticket_board.role_has_kind(wr.definition, 'reviewer')
            ) THEN
                CONTINUE;
            END IF;
            IF NOT ticket_board.review_role_accepts_ticket(v_cfg, v_stage->>'name', v_owner, v_ticket_doc) THEN
                CONTINUE;
            END IF;
            SELECT * INTO v_rev_fb FROM ticket_board.role_provider_fallbacks f
             WHERE f.role = v_owner AND f.ended_at IS NULL;
            IF FOUND THEN
                v_rev_rt := v_rev_fb.fallback_runtime;
                v_rev_model := v_rev_fb.fallback_model;
            ELSE
                SELECT coalesce(a.runtime, r.definition->>'runtime', '') INTO v_rev_rt
                  FROM ticket_board.workflow_roles r
                  LEFT JOIN ticket_board.role_runtime_assignments a ON a.role = r.name
                 WHERE r.name = v_owner;
                v_rev_model := coalesce(v_health -> v_owner ->> 'model', '');
            END IF;
            IF coalesce(v_rev_rt, '') = '' THEN
                CONTINUE;
            END IF;
            v_rev_family := ticket_board.model_family(v_rev_rt, v_rev_model);
            IF v_rev_family <> '' AND v_rev_family = v_family THEN
                v_flag_id := NULL;
                INSERT INTO ticket_board.ticket_cross_model_flags (
                    ticket_id, role, fallback_index, fallback_runtime, fallback_model, model_family,
                    review_stage, review_role, review_runtime, review_model, source
                ) VALUES (
                    p_ticket, p_role, p_fallback_index, p_runtime, coalesce(p_model, ''), v_family,
                    v_stage->>'name', v_owner, v_rev_rt, coalesce(v_rev_model, ''), v_source
                )
                ON CONFLICT DO NOTHING
                RETURNING id INTO v_flag_id;
                IF v_switch.id IS NOT NULL THEN
                    v_tell := ticket_board.cross_model_flag_owed(v_switch.id, p_ticket, p_role);
                ELSE
                    v_tell := ticket_board.cross_model_row_owed(p_ticket, p_role, v_owner, v_family);
                END IF;
                IF v_flag_id IS NOT NULL THEN
                    v_flagged := v_flagged || jsonb_build_array(jsonb_build_object(
                        'id', v_flag_id, 'source', v_source, 'review_stage', v_stage->>'name',
                        'review_role', v_owner, 'model_family', v_family));
                END IF;
                IF v_tell THEN
                    v_key := format('cross-model-%s:%s:%s:%s:%s', v_source, p_ticket, p_role, v_owner, v_family);
                    IF v_source = 'fallback' THEN
                        v_msg := format(
                            'Cross-model review flag on %s (%s): %s is running on fallback %s (%s / %s, family %s), '
                            'which matches review role %s (%s%s, stage %s). Reassign the review if cross-model '
                            'independence is needed.',
                            p_ticket, v_ticket.title, p_role, p_fallback_index, p_runtime, p_model,
                            v_family, v_owner, v_rev_rt,
                            CASE WHEN coalesce(v_rev_model, '') <> '' THEN ' / ' || v_rev_model ELSE '' END,
                            v_stage->>'name');
                    ELSE
                        v_msg := format(
                            'Cross-model review flag on %s (%s): %s is running on complexity-selected model (%s / %s, family %s), '
                            'which matches review role %s (%s%s, stage %s). Reassign the review if cross-model '
                            'independence is needed.',
                            p_ticket, v_ticket.title, p_role, p_runtime, p_model,
                            v_family, v_owner, v_rev_rt,
                            CASE WHEN coalesce(v_rev_model, '') <> '' THEN ' / ' || v_rev_model ELSE '' END,
                            v_stage->>'name');
                    END IF;
                    v_msg := v_msg || v_covers;
                    v_notice := ticket_board.enqueue_notification(
                        p_ticket, 'ticket_update', 'director', v_msg,
                        jsonb_build_object('kind', CASE WHEN v_source = 'fallback' THEN 'cross_model_fallback'
                                                        ELSE 'cross_model_complexity' END,
                                           'source', v_source, 'id', p_ticket, 'role', p_role,
                                           'fallback_id', v_switch.id,
                                           'fallback_index', p_fallback_index, 'fallback_runtime', p_runtime,
                                           'fallback_model', p_model, 'model_family', v_family,
                                           'review_stage', v_stage->>'name', 'review_role', v_owner,
                                           'review_runtime', v_rev_rt, 'review_model', coalesce(v_rev_model, ''),
                                           'target_role', 'director', 'message', v_msg),
                        v_key);
                    UPDATE ticket_board.role_provider_fallbacks SET cross_model_notification_id = v_notice
                     WHERE id = v_switch.id;
                    UPDATE ticket_board.ticket_cross_model_flags SET notification_id = v_notice, notified_director = false
                     WHERE ticket_id = p_ticket AND role = p_role AND review_role = v_owner
                       AND model_family = v_family AND resolved_at IS NULL;
                END IF;
            END IF;
        END LOOP;
    END LOOP;
    RETURN jsonb_build_object('flagged', jsonb_array_length(v_flagged) > 0, 'flags', v_flagged);
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.check_ticket_review_independence(text, text, text, text, integer, text, text) FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.cross_model_notice_is_current(jsonb) TO ticket_board_listener;
    END IF;
END $$;

COMMIT;
