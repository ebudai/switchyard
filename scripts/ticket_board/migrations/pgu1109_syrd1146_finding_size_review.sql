-- SYRD-1146: with size review on, a research finding is recorded once it is on main, or never pushed.
--
--   * enforce_size_review leaves the Publisher's close of a finding alone. It asked for a scan of the ticket's commit
--     made in the last 10 minutes, after the push: a finding is measured when it is submitted, and the commit it
--     becomes when the Publisher moves it (SYRD-1137) never is. publisher_finish asks about the approved commit itself;
--   * publisher_rehearse asks the board, before the push, whether it would record the publication.
-- schema.sql carries the same.

BEGIN;

CREATE OR REPLACE FUNCTION ticket_board.enforce_size_review()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ticket_board, pg_temp
AS $$
DECLARE
    cfg jsonb;
    action_name text := nullif(current_setting('ticket_board.workflow_action', true), '');
    gated boolean;
    commit_sha text := lower(NEW.commit_hash);
    scan ticket_board.size_scans;
    unresolved text;
BEGIN
    IF NOT ticket_board.size_review_enabled() OR OLD.state = NEW.state OR action_name IS NULL
       OR current_setting('ticket_board.force_move', true) = 'on'
       OR nullif(current_setting('ticket_board.merge_source', true), '') = OLD.id THEN
        RETURN NEW;
    END IF;
    cfg := ticket_board.declared_workflow();
    IF cfg IS NULL THEN
        RETURN NEW;
    END IF;
    -- SYRD-1146: the Publisher closes a finding that is already on main. publisher_finish, the only way to this move
    -- (enforce_publisher_window), has just asked publication_size_problem about the approved commit. That commit does
    -- not change, so how long ago it was measured says nothing; and one the Publisher moved is the same change to files
    -- main left alone, each as long before it and after it as the approved commit had them.
    IF action_name = 'finding_published' THEN
        RETURN NEW;
    END IF;
    -- Matched on the action and the stage it leaves, never on the declared
    -- destination: an approval can land past it (a gate's skip), and a check
    -- that wanted the two equal would wave exactly that approval through.
    SELECT coalesce(bool_or(x ->> 'primitive' = 'approve'), false)
        OR (coalesce(bool_or(coalesce((x ->> 'require_commit')::boolean, false)), false)
            AND coalesce((SELECT (s ->> 'terminal')::boolean FROM jsonb_array_elements(cfg -> 'stages') s
                          WHERE s ->> 'name' = NEW.state), false))
      INTO gated
      FROM jsonb_array_elements(cfg -> 'transitions') x
     WHERE x ->> 'action' = action_name AND x ->> 'from' = OLD.state;
    IF NOT gated THEN
        RETURN NEW;
    END IF;
    IF coalesce(commit_sha, '') = '' THEN
        -- No code, legitimately: a commit-exempt ticket carries nothing to
        -- measure, and its other gates decide it as they always have (SYRD-267).
        -- Exempt only while there is no commit -- one that carries a commit is
        -- measured like any other.
        IF NEW.commit_exempt THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'size review: % needs a candidate commit to measure', action_name USING ERRCODE = '42501';
    END IF;
    -- Authoritative and current: the board's own completed scan of this exact
    -- commit, made just now. The board measures immediately before every gated
    -- action, so an older record -- a stale or concurrent earlier scan, or a
    -- path that skipped the measurement -- cannot stand in for it.
    SELECT * INTO scan FROM ticket_board.size_scans WHERE ticket_id = NEW.id;
    IF NOT FOUND OR scan.candidate <> commit_sha THEN
        RAISE EXCEPTION 'size review: commit % has not been measured; the board measures it when the action is taken',
            left(commit_sha, 12) USING ERRCODE = '42501';
    END IF;
    IF scan.scanned_at < clock_timestamp() - interval '10 minutes' THEN
        RAISE EXCEPTION 'size review: the measurement of % is from %, not this action; take the action through the board, which measures it again',
            left(commit_sha, 12), scan.scanned_at USING ERRCODE = '42501';
    END IF;
    SELECT string_agg(format('%s (%s%s)', f.path, f.reason,
                             CASE WHEN f.after_lines IS NULL THEN '' ELSE format(': %s -> %s lines', f.before_lines, f.after_lines) END),
                      '; ' ORDER BY f.path)
      INTO unresolved
      FROM ticket_board.size_findings f
     WHERE f.ticket_id = NEW.id AND f.state = 'open';
    IF unresolved IS NOT NULL THEN
        RAISE EXCEPTION 'size review: unresolved size findings for %: %. Split or reduce, or the Director approves a bounded exception (approve-size-exception)',
            left(commit_sha, 12), unresolved USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$$;

-- SYRD-1146 (pgu1109): whether the board would record this publication, asked before the push, when a refusal can still
-- keep the commit off main. It is publisher_finish itself, on the attempt as it will be once verified, and undone: so
-- whatever can refuse the record, a trigger on any table included, answers here too. Returns the refusal, or ''. An
-- attempt that is no longer the ticket's is not refused here: the next journal step says so, as before.
CREATE OR REPLACE FUNCTION ticket_board.publisher_rehearse(p_attempt bigint, p_facts jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
BEGIN
    PERFORM ticket_board.require_ticket_board_listener('publisher_rehearse');
    BEGIN
        UPDATE ticket_board.publication_attempts SET step = 'verified', facts = facts || coalesce(p_facts, '{}'::jsonb)
         WHERE id = p_attempt;
        PERFORM ticket_board.publisher_finish(p_attempt, 'published', 'rehearsal', p_facts, NULL);
        RAISE EXCEPTION 'rehearsed' USING ERRCODE = 'SY146';
    EXCEPTION
        WHEN SQLSTATE 'SY146' THEN
            RETURN '';
        WHEN deadlock_detected OR serialization_failure OR lock_not_available THEN
            RAISE;  -- not the board's answer: the attempt stays open, and the next pass asks again
        WHEN OTHERS THEN
            RETURN SQLERRM;
    END;
END;
$$;
REVOKE EXECUTE ON FUNCTION ticket_board.publisher_rehearse(bigint, jsonb) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        GRANT EXECUTE ON FUNCTION ticket_board.publisher_rehearse(bigint, jsonb) TO ticket_board_listener;
    END IF;
END;
$$;

COMMIT;
