-- SYRD-941 (pgu1068): in a project that runs a Router, a new ticket goes to the Router by default.
--
-- The User (2026-11-29): "the router should be the default assignee, you shouldn't have to do anything for that"; "the
-- director should still have the ability to override the assignee ofc". A new ticket used to land in triage (analysis),
-- unassigned and the Director's, who then routed it by hand for the Router to see it.
--
-- place_new_ticket, the first BEFORE INSERT trigger on tickets, acts only where the declared workflow has an active
-- Router and only on a ticket landing in triage unassigned:
-- * the creating request named no state and no assignee (the board service says so with the one-shot transaction
--   setting ticket_board.new_ticket_placement = 'default'), or it is a tenant's report (origin_project), which cannot
--   choose its state: it goes into the Implementation stage assigned to the Router, as the Director's route with no
--   assignee does, and the insert's own delivery tells the Router; the Director is not told. Unless the plan gate is
--   declared and it is not a plan ticket (it stays in triage, and the board says the gate's words), or the Router is
--   not running (it stays, and the board says so, as route refuses);
-- * the request named an Implementation owner and no state (new_ticket_placement = 'assignee:<role>'): a direct route,
--   into the Implementation stage with that owner, under the usual queue rules.
-- Anything else -- a named state (draft, backlog, analysis), or a board with no Router -- is inserted as it was.
--
-- schema.sql carries the same.

BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.place_new_ticket()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE asked text := coalesce(nullif(current_setting('ticket_board.new_ticket_placement', true), ''), '');
    impl jsonb; owners text[]; named text; note text;
BEGIN
    PERFORM set_config('ticket_board.new_ticket_placement', '', true);  -- one insert's, once
    IF ticket_board.declared_workflow() IS NULL OR NOT ticket_board.router_holds(NULL, 'router')
       OR NEW.state IS DISTINCT FROM 'analysis' THEN
        RETURN NEW;
    END IF;
    SELECT s INTO impl FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') s
     WHERE s->>'kind' = 'implementation' LIMIT 1;
    IF impl IS NULL THEN
        RETURN NEW;
    END IF;
    owners := ARRAY(SELECT jsonb_array_elements_text(impl->'owners'));
    IF asked LIKE 'assignee:%' THEN  -- an Implementation owner named: the direct route; any other name is as it was
        named := substr(asked, length('assignee:') + 1);
        IF named = ANY(owners) AND NEW.assignee = named THEN
            NEW.state := impl->>'name';
        END IF;
        RETURN NEW;
    END IF;
    IF NOT (asked = 'default' OR btrim(coalesce(NEW.origin_project, '')) <> '')
       OR coalesce(nullif(btrim(NEW.assignee), ''), 'unassigned') <> 'unassigned' THEN
        RETURN NEW;
    END IF;
    IF ticket_board.plan_policy() IS NOT NULL AND NOT ticket_board.plan_ticket(NEW) THEN
        note := format('Not routed to the Router: %s names no deliverable. On this plan-gated board a ticket enters '
                       'Implementation serving a deliverable of the approved plan (ticket-board-write set-deliverable '
                       '%s --deliverable <id>), or as unplanned with its reason (--unplanned-reason-file PATH); then '
                       'route it.', NEW.id, NEW.id);
    ELSIF NOT ticket_board.router_available() THEN
        note := format('Not routed to the Router: Router is not running, so %s cannot be routed through it; route it '
                       'to an Implementation owner directly (%s), or start Router.', NEW.id,
                       array_to_string(owners, ', '));
    ELSE
        NEW.state := impl->>'name';
        NEW.assignee := 'router';
        RETURN NEW;
    END IF;
    PERFORM set_config('ticket_board.new_ticket_placement_note', note, true);
    RETURN NEW;
END;
$$;

-- Why a new ticket stayed in triage, said on it by the board, once it exists.
CREATE OR REPLACE FUNCTION ticket_board.note_new_ticket_placement()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE note text := nullif(current_setting('ticket_board.new_ticket_placement_note', true), '');
BEGIN
    IF note IS NOT NULL THEN
        PERFORM set_config('ticket_board.new_ticket_placement_note', '', true);
        PERFORM ticket_board.append_ticket_comment(NEW.id, 'ticket_board_service', note);
    END IF;
    RETURN NULL;
END;
$$;

REVOKE ALL ON FUNCTION ticket_board.place_new_ticket() FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_new_ticket_placement() FROM PUBLIC;
DROP TRIGGER IF EXISTS tickets_0_place_new_ticket ON ticket_board.tickets;
CREATE TRIGGER tickets_0_place_new_ticket BEFORE INSERT ON ticket_board.tickets
    FOR EACH ROW EXECUTE FUNCTION ticket_board.place_new_ticket();
DROP TRIGGER IF EXISTS tickets_zzzzzzz_note_new_ticket_placement ON ticket_board.tickets;
CREATE TRIGGER tickets_zzzzzzz_note_new_ticket_placement AFTER INSERT ON ticket_board.tickets
    FOR EACH ROW EXECUTE FUNCTION ticket_board.note_new_ticket_placement();

COMMIT;
