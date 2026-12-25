-- SYRD-1141 (pgu1118): a Hermes role that names no model, started on its account's own default, is told to the Director,
-- because that can spend money on OpenRouter without anyone having agreed to it.
--
-- The role's start notes it once per default (scripts/hermes_default_model.py), and the pane hands the note to its
-- board in its runtime registration, whose own statement calls note_hermes_default: only the board service runs it.
-- True once the notice is queued; the pane keeps the note until then.
-- schema.sql carries the same function.
BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.note_hermes_default(p_role text, p_note jsonb)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    v_kind text;
    v_model text;
    anchor text;
    command text;
    notice text;
BEGIN
    IF p_note IS NULL OR jsonb_typeof(p_note) <> 'object' OR btrim(coalesce(p_role, '')) = '' THEN
        RETURN false;
    END IF;
    v_kind := coalesce(p_note->>'kind', '');
    v_model := coalesce(p_note->>'model', '');
    -- The model is the tenant's word, typed into the Director's pane: a model id's shape, or nothing where none is known.
    IF NOT ((v_kind IN ('free', 'paid') AND v_model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$')
            OR (v_kind = 'unknown' AND v_model = '')) THEN
        RETURN false;
    END IF;
    anchor := ticket_board.director_notice_anchor();
    IF anchor IS NULL THEN
        RETURN false;  -- a board with no ticket has nothing to hang a notice on: the next start offers it again
    END IF;
    command := format('switchyard set-role-runtime <project> %s --cli hermes', p_role);
    notice := format('%s can spend money on OpenRouter: it names no model, so Hermes runs its account''s own default, ', p_role)
        || CASE v_kind
           WHEN 'free' THEN format('%s. That model is free, but Hermes''s helper tasks may pick a paid one by themselves. '
                                   '`%s --model %s` keeps every request of the role on the free model.', v_model, command, v_model)
           WHEN 'paid' THEN format('%s, which is not one of the free models. Ask the User whether that is wanted. `%s --model '
                                   'MODEL` names another; with the User''s yes, `%s --allow-paid-openrouter` records it.',
                                   v_model, command, command)
           ELSE format('which could not be made out from its setup. Ask the User whether that is wanted. `%s --model MODEL` names a model; with '
                       'the User''s yes, `%s --allow-paid-openrouter` records it.', command, command)
           END
        || ' Nothing was changed or stopped.';
    RETURN ticket_board.enqueue_notification(
        anchor, 'ticket_update', 'director', notice,
        jsonb_build_object('kind', 'hermes_default', 'id', anchor, 'target_role', 'director', 'role', p_role,
                           'model', v_model, 'message', notice),
        'hermes_default:' || p_role || ':' || v_kind || ':' || v_model) IS NOT NULL;
END;
$$;

REVOKE EXECUTE ON FUNCTION ticket_board.note_hermes_default(text, jsonb) FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.note_hermes_default(text, jsonb) TO ticket_board_service;
    END IF;
END $$;

COMMIT;
