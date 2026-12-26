-- SYRD-1154: a research finding that other tickets wait for is published and recorded.
--
-- Closing the finding releases those tickets in the same transaction, and enforce_publisher_window took the refresh of
-- their source_json for a write to another ticket in the Publisher's name. It lets exactly that refresh through. Nothing
-- else about a waiting ticket can be changed there, and no other ticket at all.
-- schema.sql carries the same.

BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.enforce_publisher_window()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE publishing text := nullif(current_setting('ticket_board.publisher_ticket', true), '');
BEGIN
    IF (current_setting('ticket_board.workflow_action', true)
            IN ('publication_published', 'publication_return', 'publication_escalate', 'finding_published',
                'finding_publication_return')
        OR current_setting('ticket_board.workflow_actor', true) = 'publisher'
        OR current_setting('ticket_board.caller_role', true) = 'publisher')
       AND publishing IS DISTINCT FROM OLD.id THEN
        -- SYRD-1154: closing a finding releases the tickets that wait for it, in the same transaction
        -- (resolve_completed_blockers), and each one's source_json is written anew. That is the whole of what passes:
        -- the copy the board builds from its own rows, on a ticket whose blocker the published ticket was.
        -- (ticket_number is generated from the id, which is compared, and NEW does not have it yet.)
        IF to_jsonb(NEW) - ARRAY['source_json', 'row_updated_at', 'ticket_number']
               = to_jsonb(OLD) - ARRAY['source_json', 'row_updated_at', 'ticket_number']
           AND EXISTS (SELECT FROM ticket_board.ticket_blockers b
                       WHERE b.ticket_id = OLD.id AND b.blocker_ticket_id = publishing AND b.resolved)
           AND NEW.source_json = ticket_board.build_ticket_source_json(OLD.id) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'only the Publisher takes publication moves, through ticket_board.publisher_finish'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$$;

COMMIT;
