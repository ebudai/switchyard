-- SYRD-902 (pgu1064): a notice held only because its role had no live runtime assignment goes out within seconds
-- of the role registering, whether work was resumed before or after the project started. A trigger on
-- role_runtime_assignments makes such notices due at once and wakes the listener.
--
-- schema.sql carries the same.

BEGIN;

-- SYRD-902: a notice held only because its role had no live runtime assignment goes out once the role registers.
-- The listener requeues such a notice with a doubling gap (role_runtime_unassigned, up to five minutes), so after a
-- reboot a notice released before its pane registered waited out that gap with the pane already up. Registering a
-- role's runtime now makes its unclaimed notices of that kind due at once and wakes the listener. Only that kind: a
-- notice held for anything else keeps its deadline, and a claimed one is the listener's to judge, which reads the
-- assignments again before backing it off (scripts/ticket_board/registration_wake.py). The wake is sent on every
-- registration, so whatever the listener sends a role only once it has a runtime is sent on its next pass too.
CREATE OR REPLACE FUNCTION ticket_board.wake_notifications_for_registered_role()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = ticket_board, pg_temp AS $$
DECLARE
    reset_at timestamptz := clock_timestamp();
    reset_count integer := 0;
    r record;
BEGIN
    FOR r IN
        UPDATE ticket_board.ticket_notification_queue q
        SET next_attempt_at = reset_at,
            updated_at = reset_at
        WHERE q.target_role = NEW.role
          -- Must match UNASSIGNED in scripts/ticket_board/registration_wake.py.
          AND q.last_error = 'role_runtime_unassigned'
          AND q.next_attempt_at > reset_at
          AND q.claimed_at IS NULL
          AND q.dead_lettered_at IS NULL
        RETURNING q.id, q.ticket_id, q.target_role, q.payload, q.attempts
    LOOP
        PERFORM ticket_board.record_notification_trace(
            r.ticket_id, r.id, r.target_role, r.payload ->> 'kind', 'role_registered', NULL, NULL, NULL,
            jsonb_build_object('generation', NEW.generation, 'attempts', r.attempts, 'payload', r.payload));
        reset_count := reset_count + 1;
    END LOOP;
    PERFORM pg_notify('ticket_board_state_transition',
                      jsonb_build_object('kind', 'wake', 'reason', 'role_registered', 'target_role', NEW.role,
                                         'generation', NEW.generation, 'reset_count', reset_count)::text);
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION ticket_board.wake_notifications_for_registered_role() FROM PUBLIC;
DROP TRIGGER IF EXISTS role_runtime_assignments_wake_held_notifications ON ticket_board.role_runtime_assignments;
CREATE TRIGGER role_runtime_assignments_wake_held_notifications
    AFTER INSERT OR UPDATE ON ticket_board.role_runtime_assignments
    FOR EACH ROW EXECUTE FUNCTION ticket_board.wake_notifications_for_registered_role();

COMMIT;
