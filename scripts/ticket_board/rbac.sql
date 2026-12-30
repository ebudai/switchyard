-- PGU ticket-board PostgreSQL roles and grants.
--
-- Single-writer write path: the board service role gets read access plus
-- EXECUTE on narrow SECURITY DEFINER functions. Pane roles keep read access
-- only; app-layer identity decides who may request each write. Direct
-- INSERT/UPDATE/DELETE on ticket_board tables is revoked from every non-owner
-- role; triggers remain the coarse backstop for writes performed inside the
-- functions.

BEGIN;

DO $$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['director', 'user', 'ops', 'app', 'audit', 'inspector', 'perf', 'research', 'main'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION', role_name);
        END IF;
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ticket_board_service') THEN
        CREATE ROLE ticket_board_service LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ticket_board_listener') THEN
        CREATE ROLE ticket_board_listener LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
END;
$$;

REVOKE ALL ON SCHEMA ticket_board FROM PUBLIC;
GRANT USAGE ON SCHEMA ticket_board TO director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;

REVOKE ALL ON ALL TABLES IN SCHEMA ticket_board FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA ticket_board FROM PUBLIC;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA ticket_board FROM PUBLIC;

REVOKE ALL ON ticket_board.tickets FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.ticket_blockers FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.ticket_comments FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.ticket_attachments FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.ticket_notification_queue FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.notification_trace FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.ticket_role_session_clears FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.schema_migrations FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.workflow_stages FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.workflow_transitions FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.workflow_transition_shadow_log FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.workflow_transition_rbac_shadow_log FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON SEQUENCE ticket_board.ticket_comments_id_seq FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON SEQUENCE ticket_board.ticket_notification_queue_id_seq FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON SEQUENCE ticket_board.notification_trace_id_seq FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
-- SYRD-668: director_edit writes the field audit with definer rights; no
-- principal writes it, or draws its ids, directly.
REVOKE ALL ON ticket_board.ticket_field_audit FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE ALL ON SEQUENCE ticket_board.ticket_field_audit_id_seq FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA ticket_board FROM director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;

GRANT SELECT ON ALL TABLES IN SCHEMA ticket_board TO director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
GRANT SELECT ON ticket_board.schema_migrations TO director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
GRANT SELECT ON ticket_board.workflow_stages, ticket_board.workflow_transitions TO director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
GRANT SELECT ON ticket_board.workflow_transition_shadow_log TO director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;
GRANT SELECT ON ticket_board.workflow_transition_rbac_shadow_log TO director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service, ticket_board_listener;

GRANT EXECUTE ON FUNCTION ticket_board.create_ticket(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.create_ticket(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.create_ticket(text, text, text, text[], text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.create_ticket(text, text, text, text[], text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.create_ticket(text, text, text, text[], text, boolean, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.create_ticket(text, text, text, text, text[], text, boolean, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.file_report(text, text, text, text) TO ticket_board_service;
-- SYRD-548: a report's requested stage, and the Director's report-intake policy.
GRANT EXECUTE ON FUNCTION ticket_board.file_report(text, text, text, text, text) TO ticket_board_service;
-- SYRD-602: the only way the board server files a tenant report: confirmed, once.
REVOKE ALL ON ticket_board.report_confirmations FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.file_confirmed_report(text, text, text, text, text, text) TO ticket_board_service;
-- SYRD-721: a report filed as one of a group across the reporting project's ancestors.
GRANT EXECUTE ON FUNCTION ticket_board.file_confirmed_report(text, text, text, text, text, text, text) TO ticket_board_service;
-- SYRD-677: a tenant's follow-up on its own report; the provenance it is checked against.
REVOKE ALL ON ticket_board.report_provenance, ticket_board.report_follow_ups FROM PUBLIC;
GRANT SELECT ON ticket_board.report_provenance, ticket_board.report_follow_ups TO ticket_board_service;
-- SYRD-868: the reason a ticket closed with no code, for the report-status read.
REVOKE ALL ON ticket_board.ticket_no_code_reasons FROM PUBLIC;
GRANT SELECT ON ticket_board.ticket_no_code_reasons TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.report_follow_up_target(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.append_report_follow_up(text, text, text, text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.report_intake() TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.set_report_intake(boolean, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.file_bug(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.file_bug(text, text, text) TO audit;
GRANT EXECUTE ON FUNCTION ticket_board.file_bug(text, text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.file_bug(text, text, text, text, text[], text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.file_bug(text, text, text, text, text[], text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.release_draft(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.route(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.force_move(text, text, text, boolean) TO ticket_board_service;
-- SYRD-83: the Director's generic edit. Nothing granted here lets the writer
-- raise a sign-off: it reaches the tickets table only through definer-rights
-- functions, and the one added here refuses to. That function writes the field
-- audit itself, and only definer-rights functions call signoff_fields and
-- role_controls_project, so the writer holds neither those nor any write on the
-- audit (SYRD-668).
GRANT EXECUTE ON FUNCTION ticket_board.director_edit(text, jsonb, text) TO ticket_board_service;
-- SYRD-93: the two halves of publication. The writer may record an ask and
-- record a decision; it cannot push anything, because nothing here is a
-- credential and the program that holds one runs as another account entirely.
GRANT EXECUTE ON FUNCTION ticket_board.request_publication(text, text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.require_publication_control() TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.resolve_publication(bigint, text, text, text) TO ticket_board_service;
GRANT SELECT ON ticket_board.publication_requests TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.reassign(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.start_work(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.submit_to_inspection(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.submit_to_audit(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.submit_to_audit_without_commit(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.implementer_kick_back(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.request_commit_exempt(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.start_task(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.complete_task(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.set_awaiting_role(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.request_dependency(text, text, text) TO ticket_board_service;
-- Atomic like request_dependency above it, and the owner's alone: the
-- function itself refuses a caller that does not own the ticket.
GRANT EXECUTE ON FUNCTION ticket_board.grant_turn_continuation(text, text, text, interval) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.recover_stalled_ticket(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.clear_awaiting_role(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.audit_sign_off(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.audit_kick_back(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.audit_kick_back(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.director_dat_sign_off(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.director_dat_kick_back(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.inspector_sign_off(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.inspector_kick_back(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.inspector_kick_back(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.user_sign_off(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.user_reopen(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.mark_done(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.defer(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.cancel(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.set_manually_controlled(text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.set_blockers(text, text[], text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.release_external_blocker(text, text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.serial_reservations() TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.add_comment(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.add_comment(text, text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.edit_fields(text, jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.append_ticket_attachment(text, text, jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.merge(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.dismiss_notification(bigint, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.dismiss_notification_by_key(text, text, text, text) TO ticket_board_service;

GRANT EXECUTE ON FUNCTION ticket_board.claim_notification(timestamptz, interval) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.next_notification_attempt(timestamptz, interval) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.finish_current_blocker(text, text, timestamptz, interval) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.finish_current_stage_blocker(text, text, text, timestamptz, interval) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.ack_notification(bigint) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.discard_notification(bigint, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.dead_letter_notification(bigint, text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.requeue_notification(bigint, interval, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.reset_notification_backoff_for_idle_roles(jsonb, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.record_notification_trace(text, bigint, text, text, text, text, text, text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_session_clear_pending(text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.record_role_session_clear(text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_session_left_behind(text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_report_closed(text, text, text, text, text, text, boolean) TO ticket_board_listener;  -- SYRD-827
-- SYRD-869: which closes it recorded without a notice, and which releases this board was told of.
GRANT SELECT ON ticket_board.report_closures, ticket_board.release_notices TO ticket_board_listener;
REVOKE ALL ON FUNCTION ticket_board.ticket_test_tier(text) FROM PUBLIC;  -- SYRD-836: the hand-off's test tier
GRANT EXECUTE ON FUNCTION ticket_board.ticket_test_tier(text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.notify_idle_stall_nudges(jsonb, timestamptz, interval, interval, integer, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.notify_idle_turn_end_nudges(jsonb, timestamptz, interval, jsonb) TO ticket_board_listener;
-- SYRD-194: the unresolved-turn guard beside the reminder generator, and the
-- lease it consults. The listener reads leases and retires them; it never
-- grants one, because a continuation is the owner's statement, not the
-- listener's.
GRANT EXECUTE ON FUNCTION ticket_board.notify_unresolved_turn_end(jsonb, timestamptz, interval, jsonb) TO ticket_board_listener;
-- SYRD-517: delivery asks the same question the generator asked before enqueueing.
GRANT EXECUTE ON FUNCTION ticket_board.ticket_turn_is_resolved(text, timestamptz) TO ticket_board_listener;
-- SYRD-234: the generator that tells the Director about a pane stopped on a
-- permission prompt. The listener is the only thing that can see a pane state.
GRANT EXECUTE ON FUNCTION ticket_board.notify_permission_prompt_waits(jsonb, timestamptz, interval) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.consume_turn_continuation(text, text) TO ticket_board_listener;
GRANT SELECT ON ticket_board.turn_continuation_lease TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.notify_serial_focus_queue_wakeups(timestamptz) TO ticket_board_listener;
-- SYRD-537: the Director's reminder snooze, its reads, and the listener's half.
GRANT EXECUTE ON FUNCTION ticket_board.snooze_reminders(text[], timestamptz, text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.clear_reminder_snooze(bigint, text[], text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_reminder_snooze(text, timestamptz) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.reminder_snoozes(timestamptz) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_reminders_snoozed(text, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.emit_due_reminder_snoozes(timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.reminder_snooze_due_stale_reason(jsonb) TO ticket_board_listener;  -- SYRD-679
GRANT EXECUTE ON FUNCTION ticket_board.hold_reminder_snooze_due(jsonb) TO ticket_board_listener;  -- SYRD-679
-- SYRD-541: size review records, the Director's exception and enablement, and the packet read.
GRANT EXECUTE ON FUNCTION ticket_board.size_review_enabled() TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.size_ceilings(text, text[]) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.record_size_scan(text, text, text, jsonb, jsonb, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.approve_size_exception(text, text, text, boolean, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.enable_size_review(text, jsonb, jsonb, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_size_review(text) TO ticket_board_service;
-- The delivery currency check (_notification_is_current -> _current_ticket_state)
-- calls ticket_has_unresolved_blockers; the listener role must be able to run it,
-- otherwise every delivery throws "permission denied for function" and no
-- notification is ever sent. Added after PGU-549 introduced the call without a grant.
GRANT EXECUTE ON FUNCTION ticket_board.ticket_has_unresolved_blockers(text) TO ticket_board_listener;
-- The superseded-reminder check (_superseding_awaiting_role) asks the same
-- predicate the enqueue side uses, so delivery and enqueue cannot drift apart on
-- what an active wait is. Without the grant every delivery throws instead
-- (SYRD-99).
GRANT EXECUTE ON FUNCTION ticket_board.ticket_awaiting_role_is_active(text, timestamptz, timestamptz, interval) TO ticket_board_listener;

-- SYRD-530: inside the transaction. Deploys now replay this file on a live
-- board, and these grants, when they followed the COMMIT, left the service
-- without transition_target_role and perform_workflow_action for a moment.
DO $workflow_grants$ BEGIN
IF to_regclass('ticket_board.workflow_configuration') IS NOT NULL THEN
    GRANT EXECUTE ON FUNCTION ticket_board.transition_target_role(text,text),ticket_board.legacy_transition_target_role(text,text) TO ticket_board_service;

    GRANT EXECUTE ON FUNCTION ticket_board.workflow_wait_stage(text) TO ticket_board_service, ticket_board_listener;
REVOKE ALL ON ticket_board.workflow_configuration,ticket_board.workflow_revisions,ticket_board.workflow_roles FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.apply_declared_workflow(jsonb),ticket_board.perform_workflow_action(text,text,jsonb) FROM PUBLIC;
GRANT SELECT ON ticket_board.workflow_configuration,ticket_board.workflow_revisions,ticket_board.workflow_roles TO ticket_board_service,ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.apply_declared_workflow(jsonb),ticket_board.perform_workflow_action(text,text,jsonb) TO ticket_board_service;

GRANT EXECUTE ON FUNCTION ticket_board.apply_declared_workflow(jsonb,bigint), ticket_board.declared_workflow(), ticket_board.workflow_flag(jsonb,text,jsonb), ticket_board.set_workflow_flag(jsonb,text,boolean), ticket_board.enforce_declared_ticket_update(ticket_board.tickets,ticket_board.tickets) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.declared_workflow() TO ticket_board_listener;

GRANT EXECUTE ON FUNCTION ticket_board.set_declared_flags(text,jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.register_role_runtime(text,text,text,text,text,bigint,bigint,bigint,bigint) TO ticket_board_service;
GRANT SELECT ON ticket_board.role_runtime_assignments TO ticket_board_service,ticket_board_listener;
GRANT SELECT ON ticket_board.role_runtime_assignment_history TO ticket_board_service;
END IF;
END $workflow_grants$;

-- SYRD-539: pull scheduling.
GRANT SELECT ON ticket_board.pull_releases, ticket_board.pull_claims TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.claim_ready_ticket(text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_ready_for_pull(text, text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.declared_scheduling() TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.pull_queue_status() TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.notify_pull_idle_capacity(jsonb, timestamptz) TO ticket_board_listener;

-- SYRD-540: ticket contexts.
GRANT SELECT ON ticket_board.ticket_role_contexts, ticket_board.ticket_context_restores TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.pending_ticket_contexts() TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.record_ticket_context(text, text, text, text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_context_status(text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.open_ticket_context_restore(text, text, text, text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.mark_ticket_context_delivered(bigint) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.resolve_ticket_context_restore(bigint, text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.open_ticket_context_restores() TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.held_ticket_contexts(), ticket_board.hold_ended_contexts(), ticket_board.settle_hold_ended_context(text, text, boolean), ticket_board.restart_note(bigint) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_ticket_context_probe(bigint) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.set_ticket_context_checkout(bigint, text, jsonb) TO ticket_board_listener;

-- SYRD-568: assigned implementation queues.
GRANT SELECT ON ticket_board.serial_focus, ticket_board.first_in_queue TO ticket_board_service, ticket_board_listener;  -- SYRD-1231
GRANT SELECT ON ticket_board.user_review_releases TO ticket_board_service, ticket_board_listener;
REVOKE EXECUTE ON FUNCTION ticket_board.settle_serial_focus(text, boolean, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.serial_queue() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.serial_queue() TO ticket_board_service, ticket_board_listener;

-- SYRD-565: delivery proof.
REVOKE ALL ON ticket_board.notification_proofs FROM PUBLIC;
GRANT SELECT ON ticket_board.notification_proofs TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.record_unsubmitted_notification(bigint, text, timestamptz, text, interval) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.watch_notification_receipt(bigint, text, timestamptz, timestamptz, interval) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.open_notification_proofs() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.note_notification_submit_attempt(bigint) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.resolve_notification_proof(bigint, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.record_unsubmitted_notification(bigint, text, timestamptz, text, interval) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.watch_notification_receipt(bigint, text, timestamptz, timestamptz, interval) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.open_notification_proofs() TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_notification_submit_attempt(bigint) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.resolve_notification_proof(bigint, text, text, text) TO ticket_board_listener;

-- SYRD-557: background-hold alerts.
REVOKE ALL ON ticket_board.background_hold_episodes FROM PUBLIC;
GRANT SELECT ON ticket_board.background_hold_episodes TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.note_background_hold(bigint, text, interval, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.background_hold_notice_left() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_background_hold(bigint, text, interval, text) TO ticket_board_listener;

-- SYRD-570: composer-hold alerts.
REVOKE ALL ON ticket_board.composer_hold_episodes FROM PUBLIC;
GRANT SELECT ON ticket_board.composer_hold_episodes TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.close_composer_hold(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.note_composer_hold(bigint, text, boolean, interval) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.composer_hold_notice_left() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_composer_hold(bigint, text, boolean, interval) TO ticket_board_listener;
-- SYRD-920: the same, with the draft.
REVOKE EXECUTE ON FUNCTION ticket_board.note_composer_hold(bigint, text, boolean, interval, text, integer, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_composer_hold(bigint, text, boolean, interval, text, integer, text, text) TO ticket_board_listener;

-- SYRD-583: background-child alerts.
REVOKE ALL ON ticket_board.background_child_alerts FROM PUBLIC;
GRANT SELECT ON ticket_board.background_child_alerts TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.note_background_child(bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_background_child(bigint, text, text) TO ticket_board_listener;

-- SYRD-113: privileged jobs. Only the board service records one, and only its
-- reconciler session may (record_privileged_job checks); the listener, whose
-- account every role shares, gets nothing here.
REVOKE ALL ON ticket_board.privileged_jobs FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.record_privileged_job(jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ticket_privileged_jobs(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.finished_privileged_jobs() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.record_privileged_job(jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_privileged_jobs(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.finished_privileged_jobs() TO ticket_board_service;
-- SYRD-714: the events that need the User are recorded by triggers alone; the service only reads them, for the
-- host's phone bridge.
REVOKE ALL ON ticket_board.user_events, ticket_board.user_event_operator_waits, ticket_board.director_notices FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.user_events_after(bigint, integer) TO ticket_board_service;
-- The Director's ad hoc notification: the function checks the control role and its registered live pane.
GRANT EXECUTE ON FUNCTION ticket_board.record_director_notice(bigint, bigint, bigint, text, text, text, boolean, text,
                                                              text) TO ticket_board_service;
-- SYRD-723: an implementer's own ticket's blocker explanation; the function checks the owner and its live runtime.
GRANT EXECUTE ON FUNCTION ticket_board.set_blocked_reason(text, text, bigint, bigint, bigint) TO ticket_board_service;

-- SYRD-589: work delivered to a replaced provider, told to its replacement once.
REVOKE EXECUTE ON FUNCTION ticket_board.redeliver_replaced_work(jsonb, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.redeliver_replaced_work(jsonb, timestamptz) TO ticket_board_listener;

-- SYRD-594: Codex capacity retries; the listener reports, the board decides.
REVOKE ALL ON ticket_board.provider_capacity_episodes FROM PUBLIC;
GRANT SELECT ON ticket_board.provider_capacity_episodes TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.withdraw_provider_capacity_notice(bigint, bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.close_provider_capacity(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.note_provider_capacity(jsonb, double precision[], timestamptz) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.provider_capacity_retry_is_current(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_provider_capacity(jsonb, double precision[], timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.provider_capacity_retry_is_current(jsonb) TO ticket_board_listener;

-- SYRD-595: role stall episodes; the listener reports, the board decides.
REVOKE ALL ON ticket_board.role_stall_episodes FROM PUBLIC;
GRANT SELECT ON ticket_board.role_stall_episodes TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.close_role_stall(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.role_generation_at(text, timestamptz) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.note_role_stall(jsonb, integer, interval, timestamptz, interval) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.role_stall_notice_is_current(text, text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_role_stall(jsonb, integer, interval, timestamptz, interval) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_stall_notice_is_current(text, text, jsonb) TO ticket_board_listener;
-- SYRD-675: the listener names why a stall escalation it drops no longer holds; the clock is read inside.
REVOKE EXECUTE ON FUNCTION ticket_board.role_progress_at(text, text, timestamptz) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.role_stall_escalation_stale_reason(jsonb, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.role_stall_escalation_stale_reason(jsonb, timestamptz) TO ticket_board_listener;

-- SYRD-599: Router's two operations, its read, and the predicate the stage and
-- notification helpers the service calls directly now ask.
REVOKE ALL ON ticket_board.router_decisions FROM PUBLIC;
GRANT SELECT ON ticket_board.router_decisions TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.router_assign(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.router_return(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_routing(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.router_holds(text, text) TO ticket_board_service, ticket_board_listener;

-- SYRD-598: board UI delegations; minted and consumed by the board service only.
REVOKE ALL ON ticket_board.ui_delegations FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ui_delegation_control_role() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ui_delegable(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ui_ticket_version(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.require_ui_delegation_caller() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.mint_ui_delegation(text, text, text, text, jsonb, text, integer) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.consume_ui_delegation(text, text, text, text, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ui_delegated_authority(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ui_delegation_for(text, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.enter_ui_delegation(text, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.leave_ui_delegation() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ui_entered_authority(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publication_request_ui_delegation_ticket() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.signoff_raised(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.withdraw_signoff(text, text, text) FROM PUBLIC;
GRANT SELECT ON ticket_board.ui_delegations TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ui_delegable(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ui_ticket_version(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.mint_ui_delegation(text, text, text, text, jsonb, text, integer) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.consume_ui_delegation(text, text, text, text, jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.withdraw_signoff(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.signoff_raised(text, text) TO ticket_board_service;

-- SYRD-626: context continuations.
REVOKE ALL ON ticket_board.ticket_context_continuations, ticket_board.ticket_context_fresh_requests FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ticket_lineage(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ticket_context_entered_at(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ticket_context_entries(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.decide_ticket_context_continuation(text, text, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.apply_ticket_context_continuation(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ticket_context_continuation_note(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.request_fresh_ticket_context(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ticket_context_continuation(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.role_context_recovery(text) FROM PUBLIC;
GRANT SELECT ON ticket_board.ticket_context_continuations, ticket_board.ticket_context_fresh_requests
    TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.decide_ticket_context_continuation(text, text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.apply_ticket_context_continuation(text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_context_continuation_note(text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.request_fresh_ticket_context(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_context_continuation(text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_context_recovery(text) TO ticket_board_service;

-- SYRD-633: blocked pane episodes.
REVOKE ALL ON ticket_board.blocked_pane_episodes FROM PUBLIC;
GRANT SELECT ON ticket_board.blocked_pane_episodes TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.close_blocked_pane(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.note_blocked_panes(jsonb, interval) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_blocked_panes(jsonb, interval) TO ticket_board_listener;

-- SYRD-629: UAT instructions and questions.
REVOKE ALL ON ticket_board.ticket_uat_instructions, ticket_board.ticket_uat_instruction_history,
    ticket_board.ticket_uat_questions FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.uat_stage(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.uat_implementation_stage(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.uat_instructions_gap(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.require_uat_instructions() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.supersede_uat_instructions() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.set_uat_instructions(text, text, text, text, boolean) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ask_director(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.ticket_uat(text) FROM PUBLIC;
GRANT SELECT ON ticket_board.ticket_uat_instructions, ticket_board.ticket_uat_instruction_history,
    ticket_board.ticket_uat_questions TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.set_uat_instructions(text, text, text, text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ask_director(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_uat(text) TO ticket_board_service, ticket_board_listener;

-- SYRD-625: the Publisher's journal and its listener-only functions.
REVOKE ALL ON ticket_board.publication_attempts FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.publication_attempts_id_seq FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publisher_pending() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publisher_begin(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publisher_step(bigint, text, text, jsonb, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publisher_finish(bigint, text, text, jsonb, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publisher_rehearse(bigint, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.supersede_publication_attempts(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publication_attempt_current(bigint) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publisher_declared(jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publication_missing_signoffs(jsonb, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publication_size_problem(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.publication_ready(ticket_board.tickets) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.enforce_publisher_window() FROM PUBLIC;
GRANT SELECT ON ticket_board.publication_attempts TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.publisher_pending() TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.publisher_begin(text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.publisher_step(bigint, text, text, jsonb, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.publisher_finish(bigint, text, text, jsonb, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.publisher_rehearse(bigint, jsonb) TO ticket_board_listener;
-- End of SYRD-625.

-- SYRD-631: the listener holds the rows that decide a notice for its last read and its send.
REVOKE ALL ON FUNCTION ticket_board.hold_for_delivery(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.hold_for_delivery(text, text) TO ticket_board_listener;

-- SYRD-637: the board stall alert's tables and functions.
REVOKE ALL ON ticket_board.board_progress_events, ticket_board.board_stall_state, ticket_board.board_stall_episodes FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.board_progress_events_id_seq, ticket_board.board_stall_episodes_id_seq FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_stage_counts(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_note_progress(text, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_ticket_progress() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_blocker_progress() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_dependency_progress() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_delivery_progress() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_comment_progress() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_runnable(timestamptz) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_role_evidence(text, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_responsible(text, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.note_board_stall(jsonb, integer, timestamptz) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_notice_is_current(jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.board_stall_status(timestamptz) FROM PUBLIC;
GRANT SELECT ON ticket_board.board_progress_events, ticket_board.board_stall_state, ticket_board.board_stall_episodes TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_board_stall(jsonb, integer, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.board_stall_runnable(timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.board_stall_notice_is_current(jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.board_stall_status(timestamptz) TO ticket_board_service, ticket_board_listener;
-- SYRD-724: root's provisioning packet applies its recorded workflow through this, as the board's writer.
GRANT EXECUTE ON FUNCTION ticket_board.provisioned_workflow(jsonb) TO ticket_board_service;
-- End of SYRD-637.

-- SYRD-636: the listener reports a hand-over's leftover background work to the Director.
REVOKE ALL ON FUNCTION ticket_board.note_handoff_child(text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_handoff_child(text, text, text, text) TO ticket_board_listener;

-- SYRD-616: execution leases: the listener records and alerts; the Director extends and interrupts.
REVOKE ALL ON ticket_board.execution_leases FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.execution_leases_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.observe_execution_lease(text, text, integer, integer, bigint, timestamptz, text, text,
    timestamptz, timestamptz, text, boolean, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.observe_execution_lease_again(ticket_board.execution_leases, timestamptz,
    timestamptz, text, boolean, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.clear_execution_lease_alert(bigint, text, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_execution_lease_turn(bigint, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_execution_lease_alert(bigint, text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.end_execution_lease(bigint, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.extend_execution_lease(bigint, integer, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.request_execution_lease_interrupt(bigint, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.record_execution_lease_interrupt(bigint, text, text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.prune_execution_leases() FROM PUBLIC;
GRANT SELECT ON ticket_board.execution_leases TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.observe_execution_lease(text, text, integer, integer, bigint, timestamptz, text,
    text, timestamptz, timestamptz, text, boolean, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_execution_lease_turn(bigint, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_execution_lease_alert(bigint, text, text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.end_execution_lease(bigint, text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.record_execution_lease_interrupt(bigint, text, text, text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.prune_execution_leases() TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.extend_execution_lease(bigint, integer, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.request_execution_lease_interrupt(bigint, text) TO ticket_board_service;

-- SYRD-1127: test time: the listener records runs and tells the Director; the board service shows them.
REVOKE ALL ON ticket_board.ticket_test_runs, ticket_board.ticket_test_notices FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.test_run_counts(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.ticket_test_time(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_test_run(bigint, timestamptz, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_ticket_test_time(text, integer, text) FROM PUBLIC;
GRANT SELECT ON ticket_board.ticket_test_runs TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_test_time(text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.record_ticket_test_run(bigint, timestamptz, text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_ticket_test_time(text, integer, text) TO ticket_board_listener;

-- SYRD-619: the listener asks whether a turn end is resolved before it delivers a repair prompt or its escalation.
REVOKE ALL ON FUNCTION ticket_board.ticket_turn_end_is_resolved(text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_turn_end_is_resolved(text, timestamptz) TO ticket_board_listener;

-- SYRD-628: provider cohorts: the service reads and records, the Director sets quota, the listener signals.
REVOKE ALL ON ticket_board.cohort_quota FROM PUBLIC;
REVOKE ALL ON ticket_board.cohort_events FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.cohort_events_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.cohort_effective_ceiling(text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.cohort_holders(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.cohort_claim_refusal(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.require_declared_cohort(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.set_cohort_quota(text, integer, text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.clear_cohort_quota(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_cohort_quota_signal(text, text, integer, text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.record_cohort_change(text, text, text, text, text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.cohort_status(timestamptz) FROM PUBLIC;
REVOKE ALL ON ticket_board.cohort_drains FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.begin_cohort_drain(text, text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.end_cohort_drain(text) FROM PUBLIC;
GRANT SELECT ON ticket_board.cohort_quota, ticket_board.cohort_events TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.cohort_status(timestamptz) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.set_cohort_quota(text, integer, text, integer) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.clear_cohort_quota(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.record_cohort_change(text, text, text, text, text, jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.begin_cohort_drain(text, text, integer) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.end_cohort_drain(text) TO ticket_board_service;
GRANT SELECT ON ticket_board.cohort_drains TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_cohort_quota_signal(text, text, integer, text, integer) TO ticket_board_listener;

-- SYRD-644: provider quota holds: the listener observes and suppresses, the Director clears.
REVOKE ALL ON ticket_board.provider_quota_holds FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.provider_quota_holds_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.role_provider_hold_is_current(text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.role_provider_hold_until(text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.ticket_turn_terminal(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.provider_hold_anchor(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.provider_held_ticket_owner(text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.end_provider_hold(bigint, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.release_provider_hold(bigint, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_provider_quota(text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.reconcile_provider_quota_holds(jsonb, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.clear_provider_hold(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.provider_hold_status(timestamptz) FROM PUBLIC;
GRANT SELECT ON ticket_board.provider_quota_holds TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_provider_hold_until(text, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_provider_hold_is_current(text, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.provider_held_ticket_owner(text, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_provider_quota(text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.reconcile_provider_quota_holds(jsonb, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.provider_hold_status(timestamptz) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.clear_provider_hold(text, text) TO ticket_board_service;

-- SYRD-662: the Director's wait on the User, and how a ticket's wait on the User reads.
REVOKE ALL ON ticket_board.ticket_user_wait_requests FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.user_wait_pending(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.workflow_user_wait_stage(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.user_wait_refusal(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.user_wait_guidance(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.await_user(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.guard_user_wait() FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.user_wait_status(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.uat_missing_gates(jsonb, jsonb, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.require_uat_gates() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.await_user(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.user_wait_status(text) TO ticket_board_service;

-- SYRD-673: where Audit's kick-back returns a ticket, and the Director's record of it.
-- The ticket read asks audit_return_status only of a ticket in a stage Audit's kick-back leaves.
GRANT EXECUTE ON FUNCTION ticket_board.audit_return_transition(jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.audit_return_status(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.set_audit_return(text, text, text, text) TO ticket_board_service;

-- SYRD-725: the listener asks whether the User's answer to an operator wait is still the Director's to act on.
GRANT EXECUTE ON FUNCTION ticket_board.operator_response_is_current(jsonb) TO ticket_board_listener;
-- SYRD-726: the owner's request to review a standing blocker, which checks the owner and its live runtime; and the
-- listener's question whether that request still stands.
GRANT EXECUTE ON FUNCTION ticket_board.request_blocker_review(text, text, text, bigint, bigint, bigint)
    TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.blocker_review_is_current(jsonb) TO ticket_board_listener;

-- SYRD-728: the Director's capacity episodes, which the listener keeps and the board page reads.
GRANT EXECUTE ON FUNCTION ticket_board.note_director_capacity(jsonb, double precision[], timestamptz)
    TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.record_director_capacity_attempt(bigint, integer, text, timestamptz)
    TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.director_capacity_status() TO ticket_board_service;
-- SYRD-736: the listener reports pull-ready rework pinned to a worker that cannot take it.
GRANT EXECUTE ON FUNCTION ticket_board.notify_pull_pinned_rework_strands(jsonb, jsonb, timestamptz)
    TO ticket_board_listener;

-- SYRD-745: the listener hands a waiting review to an idle owner of the same review stage.
GRANT EXECUTE ON FUNCTION ticket_board.balance_review_stage(text, text, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.balance_review_stage_skipping(text, text, timestamptz, text[]) TO ticket_board_listener;  -- SYRD-873
GRANT EXECUTE ON FUNCTION ticket_board.review_return_fall_back(text, timestamptz, jsonb) TO ticket_board_listener;  -- SYRD-875

-- SYRD-668: last, after every grant above. The board's own principals are the
-- role users this file creates and its service and listener, and nothing is
-- granted to any other role. Migrations once granted to every role that passed
-- a privilege test while PostgreSQL's default PUBLIC EXECUTE still stood --
-- PostgreSQL's predefined roles on every database, and the role users on a
-- host's second and later -- so whatever any other role holds on the schema or
-- anything in it is taken away here, on every provision and every deploy. The
-- object's owner keeps its own.
DO $strangers$
DECLARE
    principals text[] := ARRAY['director', 'user', 'ops', 'app', 'audit', 'inspector', 'perf', 'research', 'main',
                               'ticket_board_service', 'ticket_board_listener'];
    held record;
BEGIN
    FOR held IN
        SELECT DISTINCT 'SCHEMA' AS kind, 'ticket_board' AS object, a.grantee
          FROM pg_namespace n, aclexplode(n.nspacl) a
         WHERE n.nspname = 'ticket_board' AND a.grantee NOT IN (0, n.nspowner)
        UNION
        SELECT DISTINCT CASE WHEN c.relkind = 'S' THEN 'SEQUENCE' ELSE 'TABLE' END, c.oid::regclass::text, a.grantee
          FROM pg_class c, aclexplode(c.relacl) a
         WHERE c.relnamespace = 'ticket_board'::regnamespace AND a.grantee NOT IN (0, c.relowner)
        UNION
        SELECT DISTINCT CASE WHEN p.prokind = 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END, p.oid::regprocedure::text,
               a.grantee
          FROM pg_proc p, aclexplode(p.proacl) a
         WHERE p.pronamespace = 'ticket_board'::regnamespace AND a.grantee NOT IN (0, p.proowner)
    LOOP
        IF NOT pg_get_userbyid(held.grantee) = ANY(principals) THEN
            EXECUTE format('REVOKE ALL ON %s %s FROM %I', held.kind, held.object, pg_get_userbyid(held.grantee));
        END IF;
    END LOOP;
END;
$strangers$;

-- SYRD-672 (pgu1030): provider account holds.
REVOKE ALL ON ticket_board.provider_account_holds FROM PUBLIC;
REVOKE ALL ON ticket_board.provider_refusal_evidence FROM PUBLIC;
REVOKE ALL ON ticket_board.provider_refusal_sightings FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_refusal_sighting(text, bigint, bigint, text) FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.provider_account_holds_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.role_account_runtime(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.role_account_hold(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.provider_account_hold_actor(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.begin_provider_account_hold(text, text, text, text, text, text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_provider_refusal(text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.hold_provider_account(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.clear_provider_account_hold(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.provider_account_hold_status() FROM PUBLIC;
GRANT SELECT ON ticket_board.provider_account_holds TO ticket_board_service, ticket_board_listener;
GRANT SELECT ON ticket_board.provider_refusal_evidence TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_account_runtime(text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_account_hold(text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_provider_refusal(text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_refusal_sighting(text, bigint, bigint, text) TO ticket_board_listener;
GRANT SELECT ON ticket_board.provider_refusal_sightings TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.hold_provider_account(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.clear_provider_account_hold(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.provider_account_hold_status() TO ticket_board_service, ticket_board_listener;

-- SYRD-746 (pgu1032): restore a mistaken reopen.
REVOKE ALL ON ticket_board.ticket_reopen_records FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_reopen_records_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.record_ticket_reopen() FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.reopen_restore_admits(ticket_board.tickets, ticket_board.tickets) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.restore_reopened_ticket(text, text) FROM PUBLIC;
GRANT SELECT ON ticket_board.ticket_reopen_records TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.restore_reopened_ticket(text, text) TO ticket_board_service;

-- SYRD-756 (pgu1036): the Director's pause switch.
REVOKE ALL ON ticket_board.work_pauses FROM PUBLIC;
REVOKE ALL ON ticket_board.work_pause_roles FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.work_pauses_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.current_work_pause() FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.role_paused(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.unpaused_since(timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.work_pause_actor(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.work_pause_notice_text(text, ticket_board.work_pauses, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.pause_work(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.resume_work(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_work_pause_interrupt(bigint, text, text, double precision, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_work_pause_settled(bigint, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_work_pause_notice(bigint, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.report_work_pause_background(bigint, text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.work_pause_notice_is_current(jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.work_pause_status() FROM PUBLIC;
GRANT SELECT ON ticket_board.work_pauses TO ticket_board_service, ticket_board_listener;
GRANT SELECT ON ticket_board.work_pause_roles TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.current_work_pause() TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.role_paused(text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.unpaused_since(timestamptz, timestamptz) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.pause_work(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.resume_work(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.note_work_pause_interrupt(bigint, text, text, double precision, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_work_pause_settled(bigint, text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_work_pause_notice(bigint, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.report_work_pause_background(bigint, text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.work_pause_notice_is_current(jsonb) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.work_pause_status() TO ticket_board_service, ticket_board_listener;

-- SYRD-1179 (pgu1124): what the listener saw of a drain. Written through the listener's function alone, read through
-- the board service's.
REVOKE ALL ON ticket_board.work_pause_drain FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_work_pause_drain(bigint, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.work_pause_drain_status() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_work_pause_drain(bigint, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.work_pause_drain_status() TO ticket_board_service;

-- SYRD-1225 (pgu1137): a role's latest hand-in and the Director's one line when a drain interrupts a turn past 2m.
REVOKE ALL ON ticket_board.role_last_handin FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_role_handin(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.role_last_handin(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.report_work_pause_drain_interrupt(bigint, text, text, text, double precision) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_role_handin(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.role_last_handin(text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.report_work_pause_drain_interrupt(bigint, text, text, text, double precision) TO ticket_board_listener;

-- SYRD-738 (pgu1039): rebind a held Director. Root's functions are granted to no role.
REVOKE ALL ON ticket_board.director_rebinds FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.director_rebinds_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.director_rebind_hold(bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.director_rebind_pause(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.director_rebind_unavailable(bigint, text, text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.begin_director_rebind(bigint, text, text, text, text, jsonb, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_director_rebind_step(bigint, text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.director_rebind_notice_text(ticket_board.director_rebinds) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.finish_director_rebind(bigint, text, jsonb, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.director_rebind_notice_is_current(jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.director_rebind_status() FROM PUBLIC;
GRANT SELECT ON ticket_board.director_rebinds TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.director_rebind_notice_is_current(jsonb) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.director_rebind_status() TO ticket_board_service, ticket_board_listener;

-- SYRD-739 (pgu1040): break-glass grants. Opening, ending and handing back are root's, granted to no role.
REVOKE ALL ON ticket_board.break_glass_grants FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.break_glass_grants_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.open_break_glass(bigint, text, text, text, text[], integer, text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.claim_break_glass(text, text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.finish_break_glass(bigint, boolean, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.end_break_glass(bigint, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.break_glass_notice_text(ticket_board.break_glass_grants) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.hand_back_break_glass(bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.break_glass_notice_is_current(jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.break_glass_status() FROM PUBLIC;
-- Every column but the token's hash, which only the claim compares.
GRANT SELECT (id, hold_id, operator, reason, runtime, operations, packet, opened_at, expires_at, state, attempted,
              completed, ended_at, ended_by, handback) ON ticket_board.break_glass_grants
    TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.claim_break_glass(text, text, jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.finish_break_glass(bigint, boolean, jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.break_glass_notice_is_current(jsonb) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.break_glass_status() TO ticket_board_service, ticket_board_listener;

-- SYRD-772: the slot reader asks whether a ticket past implementation gave up its author's slot while blocked.
GRANT SELECT ON ticket_board.blocked_slot_releases TO ticket_board_service, ticket_board_listener;
REVOKE ALL ON FUNCTION ticket_board.record_blocked_slot_release(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.record_blocked_slot_release_for_ticket() FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.record_blocked_slot_release_for_blocker() FROM PUBLIC;

-- SYRD-842: the research brief is the Director's write through the service; the listener's timebox pass and hand-off line.
REVOKE ALL ON ticket_board.ticket_research_briefs FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.set_research_brief(text, text, integer, text), ticket_board.set_research_brief(text, text, integer, text, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_research_timeboxes(timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.ticket_research_handoff(text), ticket_board.research_keeps_conversation(text, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.set_research_brief(text, text, integer, text), ticket_board.set_research_brief(text, text, integer, text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.note_research_timeboxes(timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_research_handoff(text), ticket_board.research_keeps_conversation(text, text, boolean) TO ticket_board_listener;
REVOKE ALL ON FUNCTION ticket_board.research_timebox_notice_is_current(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.research_timebox_notice_is_current(jsonb) TO ticket_board_listener;

-- SYRD-843: the plan gate. The service records indexes and findings, and makes the Director's writes; it reads the plan.
REVOKE ALL ON ticket_board.plan_indexes, ticket_board.plan_approvals, ticket_board.ticket_deliverables,
    ticket_board.plan_milestone_notices, ticket_board.plan_findings FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.record_plan_index(text, text, jsonb, integer) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.set_ticket_deliverable(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.request_scope_change(text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.note_plan_finding(text, text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.plan_status() TO ticket_board_service, ticket_board_listener;

-- SYRD-848: the Publisher reads the board-recorded implementer + documentation pair.
REVOKE ALL ON FUNCTION ticket_board.publication_documentation_pair(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.publication_documentation_pair(text) TO ticket_board_listener;

-- SYRD-891: the listener reports agy roles whose tool calls are all denied; it reads nothing of the record.
REVOKE ALL ON ticket_board.tool_denial_alerts FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_tool_denials(jsonb) TO ticket_board_listener;

-- SYRD-904: the listener publishes its health and what it sees of each pane; the board service reads the answer.
REVOKE ALL ON ticket_board.listener_health FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_listener_health(integer, timestamptz, timestamptz, text, jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.board_diagnostics() TO ticket_board_service;

-- SYRD-924: the User marks the project complete (the Director may reopen it), through the board service; the listener
-- judges the empty spell and checks its notice; both read the status.
REVOKE ALL ON ticket_board.project_completion, ticket_board.project_completion_changes, ticket_board.project_idle_state,
    ticket_board.project_idle_episodes FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.set_project_completed(boolean, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.project_completion_status() TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.note_project_idle(integer, integer, timestamptz) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.project_incomplete_notice_is_current(jsonb) TO ticket_board_listener;

-- SYRD-944: a draft splice is told to the Director by the listener alone.
REVOKE ALL ON ticket_board.draft_splices FROM PUBLIC;
GRANT SELECT ON ticket_board.draft_splices TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.note_draft_splice(bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_draft_splice(bigint, text) TO ticket_board_listener;

-- SYRD-950: a fresh start's note is recorded by the board service's registration alone.
REVOKE ALL ON ticket_board.fresh_start_reports FROM PUBLIC;
GRANT SELECT ON ticket_board.fresh_start_reports TO ticket_board_service;
REVOKE EXECUTE ON FUNCTION ticket_board.note_fresh_start(text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_fresh_start(text, jsonb) TO ticket_board_service;

-- SYRD-1141: likewise a start's note that Hermes runs its account's own default model.
REVOKE EXECUTE ON FUNCTION ticket_board.note_hermes_default(text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_hermes_default(text, jsonb) TO ticket_board_service;

-- SYRD-1018: per-notice delivery status from the host phone bridge, read and written through the board service alone.
REVOKE ALL ON ticket_board.user_notify_bridge_state, ticket_board.user_notice_deliveries FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.record_user_notice_status(boolean, text, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION ticket_board.director_notices_status(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.record_user_notice_status(boolean, text, jsonb) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.director_notices_status(integer) TO ticket_board_service;

-- SYRD-1024: runtime daemon interrupt guard and once-per-episode backgrounded-session Director notice.
REVOKE ALL ON FUNCTION ticket_board.is_runtime_daemon_command(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.note_backgrounded_role_session(text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_backgrounded_role_session(text, text, text, text) TO ticket_board_listener;

-- SYRD-1025: ephemeral role provider fallbacks, session/commit provenance, and cross-model review flags.
REVOKE ALL ON ticket_board.role_provider_fallbacks, ticket_board.ticket_role_sessions,
    ticket_board.ticket_cross_model_flags FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.role_provider_fallbacks_id_seq, ticket_board.ticket_role_sessions_id_seq,
    ticket_board.ticket_cross_model_flags_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.model_family(text, text),
    ticket_board.provider_allowance(text, text),
    ticket_board.role_allows_runtime(jsonb, text),
    ticket_board.validate_role_fallbacks(jsonb),
    ticket_board.provider_target_hold_until(text, text, timestamptz),
    ticket_board.check_ticket_cross_model_fallback(text, text, integer, text, text),
    ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text),
    ticket_board.record_ticket_commit_provenance(),
    ticket_board.record_role_fallback_switch(text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text),
    ticket_board.end_role_fallback(text, text, boolean),
    ticket_board.end_role_fallback(text, text, boolean, boolean),
    ticket_board.provider_fallback_status(timestamptz),
    ticket_board.ticket_provider_record(text) FROM PUBLIC;
GRANT SELECT ON ticket_board.role_provider_fallbacks, ticket_board.ticket_role_sessions,
    ticket_board.ticket_cross_model_flags TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.model_family(text, text),
    ticket_board.provider_allowance(text, text),
    ticket_board.role_allows_runtime(jsonb, text),
    ticket_board.provider_target_hold_until(text, text, timestamptz),
    ticket_board.provider_fallback_status(timestamptz),
    ticket_board.ticket_provider_record(text) TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.check_ticket_cross_model_fallback(text, text, integer, text, text),
    ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text),
    ticket_board.record_role_fallback_switch(text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text),
    ticket_board.end_role_fallback(text, text, boolean),
    ticket_board.end_role_fallback(text, text, boolean, boolean) TO ticket_board_listener;

-- SYRD-1027: once-per-episode Director notice when a provider fallback switch or restore fails or is refused.
REVOKE ALL ON FUNCTION ticket_board.note_provider_fallback_failure(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.note_provider_fallback_failure(text, text, text) TO ticket_board_listener;

-- SYRD-1032: Anthropic monthly API credits allowance and refill probe hold resolution/deferral.
REVOKE ALL ON FUNCTION ticket_board.provider_allowance(text, text, text),
    ticket_board.resolve_api_credits_hold(text),
    ticket_board.defer_api_credits_hold(timestamptz, text),
    ticket_board.record_api_credits_probe(timestamptz, jsonb),
    ticket_board.refuse_api_credits_hold(timestamptz, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.provider_allowance(text, text, text)
    TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.resolve_api_credits_hold(text),
    ticket_board.defer_api_credits_hold(timestamptz, text),
    ticket_board.refuse_api_credits_hold(timestamptz, text, text, text) TO ticket_board_listener;

-- SYRD-1036: per-ticket complexity, Audit calibration verdicts/raises, review independence, and token usage.
REVOKE ALL ON ticket_board.ticket_complexity, ticket_board.ticket_complexity_history,
    ticket_board.ticket_complexity_applications, ticket_board.ticket_complexity_verdicts,
    ticket_board.ticket_complexity_reworks, ticket_board.ticket_token_usage,
    ticket_board.project_complexity_config FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_complexity_history_id_seq,
    ticket_board.ticket_complexity_applications_id_seq,
    ticket_board.ticket_complexity_verdicts_id_seq,
    ticket_board.ticket_token_usage_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.validate_complexity_input(integer, text),
    ticket_board.complexity_actor(boolean),
    ticket_board.track_complexity_rework(),
    ticket_board.check_ticket_review_independence(text, text, text, text, integer, text, text),
    ticket_board.ticket_complexity_status(text),
    ticket_board.set_ticket_complexity(text, integer, text, boolean, boolean),
    ticket_board.router_assign(text, text, text, integer, text),
    ticket_board.record_audit_complexity(text, text, integer, boolean, text),
    ticket_board.set_project_complexity_config(jsonb, boolean, text),
    ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text, text, integer, boolean),
    ticket_board.note_ticket_complexity_applied(text, text, text, text, text, integer, boolean, text, boolean, timestamptz, text),
    ticket_board.record_ticket_token_usage(text, text, integer, text, text, text, text, integer, text,
        bigint, bigint, bigint, bigint, bigint, bigint, text, text),
    ticket_board.complexity_report() FROM PUBLIC;
GRANT SELECT ON ticket_board.ticket_complexity, ticket_board.ticket_complexity_history,
    ticket_board.ticket_complexity_applications, ticket_board.ticket_complexity_verdicts,
    ticket_board.ticket_complexity_reworks, ticket_board.ticket_token_usage,
    ticket_board.project_complexity_config TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.set_ticket_complexity(text, integer, text, boolean, boolean),
    ticket_board.router_assign(text, text, text, integer, text),
    ticket_board.router_assign(text, text, text),
    ticket_board.ticket_routing(text),
    ticket_board.record_audit_complexity(text, text, integer, boolean, text),
    ticket_board.set_project_complexity_config(jsonb, boolean, text),
    ticket_board.ticket_complexity_status(text),
    ticket_board.complexity_report(),
    ticket_board.ticket_provider_record(text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.check_ticket_review_independence(text, text, text, text, integer, text, text),
    ticket_board.check_ticket_cross_model_fallback(text, text, integer, text, text),
    ticket_board.note_ticket_role_session(text, text, text, text, text, bigint, text, text, integer, boolean),
    ticket_board.note_ticket_complexity_applied(text, text, text, text, text, integer, boolean, text, boolean, timestamptz, text),
    ticket_board.record_ticket_token_usage(text, text, integer, text, text, text, text, integer, text,
        bigint, bigint, bigint, bigint, bigint, bigint, text, text),
    ticket_board.ticket_complexity_status(text),
    ticket_board.complexity_report(),
    ticket_board.ticket_provider_record(text) TO ticket_board_listener;

-- SYRD-1090: a ticket's size, and the model calls it is judged by.
REVOKE ALL ON ticket_board.ticket_sizes, ticket_board.ticket_size_history FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.ticket_size_history_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.router_assign(text, text, text, integer, text, text, text),
    ticket_board.set_ticket_size(text, text, text),
    ticket_board.store_ticket_size(text, text, text, text, text),
    ticket_board.ticket_size_status(text),
    ticket_board.ticket_size_excess(text, text, text),
    ticket_board.fallback_size_excess(text, text, text),
    ticket_board.ticket_implementer_calls(text),
    ticket_board.refresh_ticket_size_outcome(text),
    ticket_board.record_ticket_token_usage(text, text, integer, text, text, text, text, integer, text,
        bigint, bigint, bigint, bigint, bigint, bigint, text, text, bigint) FROM PUBLIC;
GRANT SELECT ON ticket_board.ticket_sizes, ticket_board.ticket_size_history TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.router_assign(text, text, text, integer, text, text, text),
    ticket_board.set_ticket_size(text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.record_ticket_token_usage(text, text, integer, text, text, text, text, integer, text,
        bigint, bigint, bigint, bigint, bigint, bigint, text, text, bigint) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.fallback_size_excess(text, text, text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_size_status(text) TO ticket_board_service, ticket_board_listener;
-- SYRD-1100: the listener records a session's cost; the other new functions are the report's and a trigger's own.
REVOKE ALL ON FUNCTION ticket_board.ticket_had_implementation(text), ticket_board.ticket_cancelled_unworked(text),
    ticket_board.ticket_implementer_tokens_known(text), ticket_board.note_complexity_streak(),
    ticket_board.record_ticket_token_cost(text, text, integer, numeric),
    ticket_board.rebind_ticket_role_session(bigint, text),
    ticket_board.record_ticket_usage_partial(text, text, integer, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.record_ticket_token_cost(text, text, integer, numeric),
    ticket_board.rebind_ticket_role_session(bigint, text),
    ticket_board.record_ticket_usage_partial(text, text, integer, text, text, text) TO ticket_board_listener;

-- SYRD-1161: the listener says when a ticket was given to its role's pane.
REVOKE ALL ON FUNCTION ticket_board.role_session_given(timestamptz),
    ticket_board.role_session_began(timestamptz, timestamptz),
    ticket_board.record_role_session_handed(bigint, timestamptz, text),
    ticket_board.record_role_session_model(bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.role_session_given(timestamptz),
    ticket_board.role_session_began(timestamptz, timestamptz),
    ticket_board.record_role_session_handed(bigint, timestamptz, text),
    ticket_board.record_role_session_model(bigint, text, text) TO ticket_board_listener;

-- SYRD-1038: autonomous mode switch, sticky per-ticket releases, audit, and Director return summary.
REVOKE ALL ON ticket_board.autonomous_mode_sessions, ticket_board.autonomous_mode_audit,
    ticket_board.autonomous_mode_releases FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.autonomous_mode_sessions_id_seq,
    ticket_board.autonomous_mode_audit_id_seq,
    ticket_board.autonomous_mode_releases_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION ticket_board.stage_is_director_review(text),
    ticket_board.autonomous_mode_actor(text),
    ticket_board.actor_is_director(text),
    ticket_board.current_autonomous_mode(),
    ticket_board.ticket_autonomous_mode_held(text),
    ticket_board.resolve_ticket_base_commit(text, text),
    ticket_board.record_autonomous_mode_release_base(text, text),
    ticket_board.stamp_autonomous_mode_release(bigint, text),
    ticket_board.apply_autonomous_mode_releases(),
    ticket_board.end_autonomous_mode(text, text, text),
    ticket_board.set_autonomous_mode(boolean, text),
    ticket_board.auto_disable_autonomous_mode_if_director(),
    ticket_board.trigger_autonomous_mode_director_write(),
    ticket_board.record_autonomous_mode_release(),
    ticket_board.autonomous_mode_status() FROM PUBLIC;
GRANT SELECT ON ticket_board.autonomous_mode_sessions, ticket_board.autonomous_mode_audit,
    ticket_board.autonomous_mode_releases TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.stage_is_director_review(text),
    ticket_board.current_autonomous_mode(),
    ticket_board.ticket_autonomous_mode_held(text),
    ticket_board.autonomous_mode_status() TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION ticket_board.actor_is_director(text),
    ticket_board.record_autonomous_mode_release_base(text, text),
    ticket_board.set_autonomous_mode(boolean, text),
    ticket_board.auto_disable_autonomous_mode_if_director() TO ticket_board_service;

-- SYRD-1061 (pgu1089): automatic agy quota hold recovery, extension, and menu recovery notice.
REVOKE ALL ON FUNCTION
    ticket_board.end_provider_hold_recovered(bigint, text, boolean),
    ticket_board.extend_provider_hold(bigint, timestamptz, timestamptz, timestamptz, text),
    ticket_board.note_agy_menu_recovery(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.end_provider_hold_recovered(bigint, text, boolean),
    ticket_board.extend_provider_hold(bigint, timestamptz, timestamptz, timestamptz, text),
    ticket_board.note_agy_menu_recovery(text, text, text) TO ticket_board_listener;

-- SYRD-1126 (pgu1102): a turn answered on an account ends the holds on it.
REVOKE ALL ON FUNCTION ticket_board.end_provider_holds_on_account(text, timestamptz, text, text, text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.end_provider_holds_on_account(text, timestamptz, text, text, text[])
    TO ticket_board_listener;

-- SYRD-1037 (pgu1091): Router complexity catalog, FTS similar cases, handoff snapshot, and past-cases config.
REVOKE ALL ON ticket_board.router_handoff_cases FROM PUBLIC;
REVOKE ALL ON FUNCTION
    ticket_board.ticket_usage_is_implementer(text, text),
    ticket_board.complexity_fts_query(text, text),
    ticket_board.complexity_case_line(text, integer, text, boolean, text),
    ticket_board.complexity_catalog_entries(),
    ticket_board.router_similar_cases(text, integer, boolean),
    ticket_board.record_router_handoff_cases(text),
    ticket_board.complexity_catalog(text, text, integer),
    ticket_board.record_audit_complexity(text, text, integer, boolean, text, text),
    ticket_board.set_project_complexity_config(jsonb, boolean, text, boolean) FROM PUBLIC;
GRANT SELECT ON ticket_board.router_handoff_cases TO ticket_board_service, ticket_board_listener;
GRANT EXECUTE ON FUNCTION
    ticket_board.complexity_catalog(text, text, integer),
    ticket_board.router_similar_cases(text, integer, boolean),
    ticket_board.record_audit_complexity(text, text, integer, boolean, text, text),
    ticket_board.set_project_complexity_config(jsonb, boolean, text, boolean) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION
    ticket_board.record_router_handoff_cases(text),
    ticket_board.router_similar_cases(text, integer, boolean),
    ticket_board.complexity_catalog(text, text, integer) TO ticket_board_listener;

-- SYRD-1039 (pgu1093): ranked provider fallbacks (14-arg record_role_fallback_switch + review_independence_context).
REVOKE ALL ON FUNCTION
    ticket_board.review_independence_context(text, text[]),
    ticket_board.record_role_fallback_switch(
        text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text, integer, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.review_independence_context(text, text[]),
    ticket_board.record_role_fallback_switch(
        text, integer, text, text, text, text, text, text, text, bigint, timestamptz, text, integer, text)
    TO ticket_board_listener;

-- SYRD-1082 (pgu1097): the review measures and the Director's trials. The general SELECT above is taken back: these
-- tables are read and written only by the functions below, which check who asks, and by their triggers.
REVOKE ALL ON ticket_board.review_measure_start, ticket_board.ticket_stage_periods, ticket_board.ticket_review_answers,
    ticket_board.ticket_measure_past, ticket_board.review_trials, ticket_board.review_trial_tickets
    FROM PUBLIC, director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service,
         ticket_board_listener;
REVOKE ALL ON FUNCTION
    ticket_board.review_measure_stage(text),
    ticket_board.mark_given_ticket(text, text),
    ticket_board.note_stage_period(),
    ticket_board.note_stage_handed(),
    ticket_board.record_review_answers(text, text, integer, text, integer, text, text),
    ticket_board.require_review_trial_actor(),
    ticket_board.start_review_trial(text, text, text, text, boolean),
    ticket_board.stop_review_trial(text),
    ticket_board.mark_review_trial_ticket(text, text, boolean),
    ticket_board.review_trial_facts() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.record_review_answers(text, text, integer, text, integer, text, text),
    ticket_board.start_review_trial(text, text, text, text, boolean),
    ticket_board.stop_review_trial(text),
    ticket_board.mark_review_trial_ticket(text, text, boolean),
    ticket_board.review_trial_facts() TO ticket_board_service;

-- SYRD-1101 (pgu1106): the results per model are the Director's; the function checks who asks. The listener names a round's models.
REVOKE ALL ON FUNCTION
    ticket_board.model_results_stage(text),
    ticket_board.model_results_facts(),
    ticket_board.record_ticket_round_models(text, text, integer, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.model_results_facts() TO ticket_board_service;
GRANT EXECUTE ON FUNCTION ticket_board.record_ticket_round_models(text, text, integer, jsonb) TO ticket_board_listener;

-- SYRD-1137 (pgu1107): what the Publisher moved, and the returns that were only for main having moved. The second is a
-- review measure: read and written only by the functions above and publisher_finish.
REVOKE ALL ON ticket_board.ticket_parent_returns
    FROM PUBLIC, director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service,
         ticket_board_listener;
REVOKE ALL ON FUNCTION
    ticket_board.settle_parent_returns(text),
    ticket_board.adopt_moved_candidate(text, jsonb) FROM PUBLIC;

-- SYRD-1102 (pgu1110): which ticket was a try of another model is the Director's to see. The listener decides, the
-- service answers the Director, and nobody reads the tables.
REVOKE ALL ON ticket_board.model_try_settings, ticket_board.model_try_tickets, ticket_board.model_try_levels,
    ticket_board.allowance_readings
    FROM PUBLIC, director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service,
         ticket_board_listener;
REVOKE ALL ON FUNCTION
    ticket_board.model_results_tickets(text[]),
    ticket_board.role_round_end(bigint),
    ticket_board.model_try_start(text, text),
    ticket_board.record_model_try(text, text, integer, boolean, boolean, text, text, text, text[]),
    ticket_board.end_model_try(text, text),
    ticket_board.model_try_facts(),
    ticket_board.settle_allowance_points(),
    ticket_board.note_allowance_reading(text, numeric, timestamptz, timestamptz),
    ticket_board.record_ticket_round_use(text, text, integer, numeric, numeric),
    ticket_board.model_tries_to_count(),
    ticket_board.save_model_try_level(integer, jsonb, jsonb, text[], text),
    ticket_board.set_model_tries(boolean, integer, integer, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.model_try_start(text, text),
    ticket_board.record_model_try(text, text, integer, boolean, boolean, text, text, text, text[]),
    ticket_board.end_model_try(text, text),
    ticket_board.model_try_facts(),
    ticket_board.settle_allowance_points(),
    ticket_board.note_allowance_reading(text, numeric, timestamptz, timestamptz),
    ticket_board.record_ticket_round_use(text, text, integer, numeric, numeric),
    ticket_board.model_tries_to_count(),
    ticket_board.save_model_try_level(integer, jsonb, jsonb, text[], text) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION
    ticket_board.model_try_facts(),
    ticket_board.set_model_tries(boolean, integer, integer, integer) TO ticket_board_service;

-- SYRD-1155 (pgu1111): a role left without a session is the listener's to start again; nobody reads the table.
REVOKE ALL ON ticket_board.role_session_losses
    FROM PUBLIC, director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service,
         ticket_board_listener;
REVOKE ALL ON FUNCTION
    ticket_board.note_role_session_lost(text, jsonb),
    ticket_board.open_role_session_losses(),
    ticket_board.note_role_session_start(bigint, text),
    ticket_board.end_role_session_loss(bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.note_role_session_lost(text, jsonb),
    ticket_board.open_role_session_losses(),
    ticket_board.note_role_session_start(bigint, text),
    ticket_board.end_role_session_loss(bigint, text) TO ticket_board_listener;

-- SYRD-1104 (pgu1113): shares of an allowance several projects use. The listener asks, the service passes on what the
-- host's root service answers, and nobody touches the tables.
REVOKE ALL ON ticket_board.shared_allowance_asks, ticket_board.shared_allowance_host
    FROM PUBLIC, director, "user", ops, app, audit, inspector, perf, research, main, ticket_board_service,
         ticket_board_listener;
REVOKE ALL ON FUNCTION
    ticket_board.shared_allowance_state(),
    ticket_board.ask_shared_allowance(text, text, text, numeric, boolean),
    ticket_board.end_shared_allowance_ask(uuid, text),
    ticket_board.note_shared_allowance_reading(jsonb),
    ticket_board.answer_shared_allowance(jsonb, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.shared_allowance_state(),
    ticket_board.ask_shared_allowance(text, text, text, numeric, boolean),
    ticket_board.end_shared_allowance_ask(uuid, text),
    ticket_board.note_shared_allowance_reading(jsonb) TO ticket_board_listener;
GRANT EXECUTE ON FUNCTION
    ticket_board.shared_allowance_state(),
    ticket_board.answer_shared_allowance(jsonb, jsonb), ticket_board.ticket_active_handed_at(text, text) TO ticket_board_service;

-- SYRD-1167 (pgu1115), SYRD-1279 (pgu1169): what a role is on, for the listener's passes and serial slot.
REVOKE ALL ON FUNCTION
    ticket_board.ticket_was_handed_over(text, text), ticket_board.ticket_active_handed_at(text, text), ticket_board.note_review_return_serial_focus(), ticket_board.clear_notification_sending_on_unclaim(), ticket_board.mark_notification_sending(bigint), ticket_board.settle_aborted_sending_focus(text),
    ticket_board.role_current_tickets(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.ticket_was_handed_over(text, text), ticket_board.ticket_active_handed_at(text, text), ticket_board.mark_notification_sending(bigint), ticket_board.settle_aborted_sending_focus(text),
    ticket_board.role_current_tickets(text) TO ticket_board_listener;

-- SYRD-1150 (pgu1120): whether a notice the listener sends is only news of a ticket that is still to be handed over.
REVOKE ALL ON FUNCTION
    ticket_board.ticket_is_held(text),
    ticket_board.ticket_notice_is_news(text, text),
    ticket_board.hand_over_after_hold(text, text, interval), ticket_board.hold_ended_contexts(), ticket_board.settle_hold_ended_context(text, text, boolean),
    ticket_board.note_hold_ended(), ticket_board.ticket_holds_owner(text), ticket_board.restart_note(bigint), ticket_board.tell_hold_over(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.ticket_notice_is_news(text, text) TO ticket_board_listener;

-- SYRD-1210 / SYRD-1246 (pgu1136, pgu1151): only the board's own functions ask them.
REVOKE ALL ON FUNCTION ticket_board.ticket_context_superseded(text, text), ticket_board.ticket_left_behind(text, text) FROM PUBLIC;

-- SYRD-1157 (pgu1123): whether a queued cross-model flag is still sent.
REVOKE ALL ON FUNCTION
    ticket_board.cross_model_flag_owed(bigint, text, text),
    ticket_board.cross_model_row_owed(text, text, text, text),
    ticket_board.cross_model_notice_told(bigint),
    ticket_board.note_cross_model_flag_sent(),
    ticket_board.cross_model_notice_is_current(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ticket_board.cross_model_notice_is_current(jsonb) TO ticket_board_listener;

-- SYRD-1221 (pgu1138): test batches: the board service writes and shows the record, the listener asks whether one is due.
REVOKE ALL ON ticket_board.test_batch_state, ticket_board.test_batches, ticket_board.test_batch_tickets,
    ticket_board.test_batch_failures, ticket_board.test_batch_repairs, ticket_board.guides_left_told FROM PUBLIC;
REVOKE ALL ON SEQUENCE ticket_board.test_batches_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION
    ticket_board.validate_detective_declaration(jsonb), ticket_board.test_batch_detective(), ticket_board.test_batch_detective_available(),  -- SYRD-1231
    ticket_board.test_batch_repair_line(bigint), ticket_board.tell_test_batch_result(bigint), ticket_board.hand_over_test_batch(bigint, text, text),
    ticket_board.check_test_batch_hand_off(timestamptz), ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text), ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text, integer, text),
    ticket_board.test_batch_suite_history(bigint, text), ticket_board.test_batch_every(jsonb), ticket_board.note_batch_testing_declared(),
    ticket_board.test_batch_pending(text), ticket_board.test_batch_work_left(), ticket_board.test_batch_due_reason(boolean), ticket_board.test_batch_counted(),  -- SYRD-1244
    ticket_board.last_passed_test_batch(),
    ticket_board.test_batch_writer(text),
    ticket_board.open_test_batch(bigint),
    ticket_board.start_test_batch(text, text, text[]),
    ticket_board.record_test_batch_failure(bigint, text, jsonb, boolean, text, text),
    ticket_board.judge_test_batch_failure(bigint, text, text, text, boolean, text, text),
    ticket_board.finish_test_batch(bigint, text, text, text),
    ticket_board.note_test_batch_due(),
    ticket_board.test_batch_notice_is_current(jsonb), ticket_board.test_batch_rule_delivered_text(jsonb),
    ticket_board.test_batch_facts(ticket_board.test_batches),
    ticket_board.test_batch(bigint),
    ticket_board.test_batch_status() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.test_batch_pending(text),
    ticket_board.test_batch_status(),
    ticket_board.test_batch(bigint),
    ticket_board.start_test_batch(text, text, text[]),
    ticket_board.record_test_batch_failure(bigint, text, jsonb, boolean, text, text),
    ticket_board.judge_test_batch_failure(bigint, text, text, text, boolean, text, text), ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text), ticket_board.file_test_batch_ticket(bigint, text[], text, text, text, text, integer, text),
    ticket_board.finish_test_batch(bigint, text, text, text) TO ticket_board_service;
GRANT EXECUTE ON FUNCTION
    ticket_board.note_test_batch_due(), ticket_board.check_test_batch_hand_off(timestamptz),
    ticket_board.test_batch_notice_is_current(jsonb), ticket_board.test_batch_rule_delivered_text(jsonb) TO ticket_board_listener;

-- SYRD-1230 (pgu1141): the listener starts and records the batches a program runs; the board service asks for one.
REVOKE ALL ON FUNCTION
    ticket_board.offer_batch_testing(), ticket_board.ticket_test_rule(text, text), ticket_board.note_guides_left(jsonb, text),  -- SYRD-1223
    ticket_board.test_batch_runs(jsonb),
    ticket_board.next_test_batch_run(),
    ticket_board.test_batch_run_state(), ticket_board.note_test_batch_ahead(jsonb), ticket_board.note_test_batch_covered(jsonb), ticket_board.note_ticket_covered_by_test_batch(), ticket_board.test_batch_runs_long(bigint),
    ticket_board.note_test_batch_cannot(text), ticket_board.note_test_batch_long(bigint, jsonb), ticket_board.test_batch_logs_old(bigint[]),  -- SYRD-1248
    ticket_board.request_test_batch_run(text, text),
    ticket_board.start_test_batch_run(text, text[]),
    ticket_board.record_test_batch_run(bigint, jsonb), ticket_board.note_execution_lease_alerts(bigint[], text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ticket_board.ticket_test_rule(text, text), ticket_board.note_guides_left(jsonb, text),  -- SYRD-1223
    ticket_board.test_batch_run_state(), ticket_board.note_test_batch_ahead(jsonb), ticket_board.note_test_batch_covered(jsonb),
    ticket_board.note_test_batch_cannot(text), ticket_board.note_test_batch_long(bigint, jsonb), ticket_board.test_batch_logs_old(bigint[]),
    ticket_board.test_batch_pending(text),
    ticket_board.start_test_batch_run(text, text[]),
    ticket_board.record_test_batch_run(bigint, jsonb), ticket_board.ticket_cause_status(text), ticket_board.attempt_restart_status(text), ticket_board.note_restart_kept(text, integer, text, text), ticket_board.restart_needs_director(text, integer, text), ticket_board.note_execution_lease_alerts(bigint[], text, text) TO ticket_board_listener;  -- SYRD-1232, 1262, 1274
GRANT EXECUTE ON FUNCTION ticket_board.request_test_batch_run(text, text), ticket_board.set_ticket_cause(text, text, text), ticket_board.repair_causes(), ticket_board.ticket_cause_status(text), ticket_board.restart_attempt(text, text) TO ticket_board_service;  -- SYRD-1232, 1262
REVOKE ALL ON ticket_board.ticket_causes, ticket_board.ticket_restarts FROM director, "user", ops, app, audit, inspector, perf, research, main;  -- SYRD-1232: read through the board

COMMIT;
