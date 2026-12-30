"""Which applied migrations an older release's board and listener can run against (SYRD-855).

A rollback of one tenant to an earlier release keeps every migration the newer release applied: migrations run
forward only, and reversing one would lose what was written under it. So the older board and listener run against a
newer schema, and that is safe only for a migration someone has checked against older code. This table records
that check, one entry per migration from `FIRST_DECLARED` on; `tests/schema_compatibility_test.py` refuses a new
migration that is not in it, so whoever writes a migration decides it.

- **Compatible** means: code from before this migration runs against the schema after it. It holds when the
  migration only adds objects older code never names (tables, functions, triggers) and keeps the signature of every
  function it replaces. A trigger it adds must not refuse an update older code makes.
- **holds_while** is a condition, as one SQL boolean expression over the tenant's own database, when compatibility
  depends on the tenant's declared workflow: typically a stage or gate the older code does not know, which the
  migration's triggers act on only when it is declared. Root evaluates it at the rollback, as the cluster's own
  account. Something that cannot be evaluated is not proof.
- **Not compatible**, or **not declared**, refuses the rollback across it, by name, and changes nothing.

The older release's own `rbac.sql` runs at the rollback (it is part of every deploy): it takes EXECUTE on the
newer functions away from the board roles, which the older code never calls. A later deploy of the newer release
grants them again.

Standard library only: root's launcher reads this, and nothing here imports another Switchyard module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable

#: Every migration numbered from here on is declared in `DECLARED`. Older migrations are not, so a rollback across
#: one of them is refused: nobody checked it.
FIRST_DECLARED = 1051

_NAME = re.compile(r"(?:pgu)?(0|[1-9][0-9]*)_[a-z0-9_]+\.sql", re.ASCII)

RESEARCH_OFF = "NOT ticket_board.research_declared()"
PLAN_GATE_OFF = "ticket_board.plan_policy() IS NULL"


@dataclass(frozen=True)
class OlderCode:
    """One migration's verdict for code from before it."""

    compatible: bool
    reason: str
    #: A SQL boolean expression that must be true on the tenant's database, or "" when the verdict holds always.
    holds_while: str = ""
    #: What `holds_while` says, in words, for a refusal.
    while_text: str = ""


DECLARED: dict[str, OlderCode] = {
    "pgu1051_syrd842_research_briefs.sql": OlderCode(
        True, "adds the research-brief table, its functions and two tickets triggers, which act only on a board "
        "that declares the research stage", RESEARCH_OFF, "the research stage is not declared"),
    "pgu1052_syrd843_plan_gate.sql": OlderCode(
        True, "adds the plan tables, their functions and the tickets and workflow triggers, which act only on a "
        "board that declares the plan gate", PLAN_GATE_OFF, "the plan gate is not declared"),
    "pgu1053_syrd848_documentation_pair.sql": OlderCode(
        True, "adds the documentation-layer table, its read, and an AFTER UPDATE trigger that writes only that "
        "table; an older Publisher publishes the implementer commit alone, as it did"),
    "pgu1054_syrd849_findings_publication.sql": OlderCode(
        True, "replaces publisher_finish, publication_missing_signoffs and enforce_publisher_window with the same "
        "signatures, adding branches for research findings only", RESEARCH_OFF, "the research stage is not declared"),
    "pgu1055_syrd852_finding_mark.sql": OlderCode(
        True, "replaces the research-round trigger function, which acts only on a board that declares the research "
        "stage", RESEARCH_OFF, "the research stage is not declared"),
    "pgu1056_syrd864_close_requires_commit.sql": OlderCode(
        True, "replaces validate_declared_workflow with the same signature, only adding a refusal of a move into done "
        "without require_commit; older code's composers never write such a move, and older code calls the function "
        "only to apply a document, so it refuses nothing older code produces"),
    "pgu1057_syrd868_no_code_reasons.sql": OlderCode(
        True, "adds the no-code reason table and an AFTER UPDATE trigger on tickets that writes only that table; "
        "older code never reads it"),
    "pgu1058_syrd870_release_notice_message.sql": OlderCode(
        True, "adds a nullable message column to release_notices and replaces note_release_available with the same "
        "signature, storing the message as well; older code reads neither"),
    "pgu1059_syrd873_review_placement.sql": OlderCode(
        True, "adds the review-placement and fresh-review tables, a trigger writing only the first, and a balancer "
        "variant; replaces balance_review_stage, resolve_ticket_context_restore, request_fresh_ticket_context and "
        "board_stall_runnable with the same signatures. Older code's balancer call now also leaves a review the "
        "Director placed where it is, and its other calls behave as before"),
    "pgu1060_syrd875_review_return.sql": OlderCode(
        True, "adds the review-return table, a trigger writing only it, and listener-only functions; replaces "
        "enforce_declared_ticket_update, balance_review_stage_skipping, resolve_ticket_context_restore and "
        "request_fresh_ticket_context with the same signatures. Older code's submissions now land with the reviewer "
        "that kicked the work back when it can take it, its balancer call leaves such a rework there, and a restore "
        "that cannot be made for that reviewer starts a fresh review instead of parking; older code never calls the "
        "listener's fallback, so a rework returned to a reviewer that stopped waits for it"),
    "pgu1061_syrd881_handoff_per_entry.sql": OlderCode(
        True, "adds an AFTER UPDATE trigger on tickets that deletes only undelivered transition notices naming the "
        "stage and owner the ticket just left, tracing each as dropped; older code's listener would have found each "
        "of them stale, or delivered it as a second hand-off for a later entry, and never relied on either"),
    "pgu1062_syrd888_scope_change_route_target.sql": OlderCode(
        True, "replaces request_scope_change with the same signature, only naming the target stage of the move it "
        "already chose; older code calls it the same way and gets the same result, or a scope change where it was "
        "refused as ambiguous"),
    "pgu1063_syrd891_tool_denial_alerts.sql": OlderCode(
        True, "adds the tool-denial record and the listener-only note_tool_denials that writes it and queues a "
        "Director notice; older code never calls it, and an older listener drops a notice it already queued as stale"),
    "pgu1064_syrd902_registration_wakes_held_notices.sql": OlderCode(
        True, "adds an AFTER INSERT OR UPDATE trigger on role_runtime_assignments that only makes the registering "
        "role's unclaimed notices held for want of a runtime (role_runtime_unassigned) due now, traced, and wakes the "
        "listener; register_role_runtime keeps its signature and result, and an older listener delivers those notices "
        "on its next pass as it would have at their deadline"),
    "pgu1065_syrd904_board_diagnostics.sql": OlderCode(
        True, "adds the one-row listener-health table, the listener-only note_listener_health that writes it, and two "
        "reads (notification_wait_reason, board_diagnostics) that write nothing; older code calls none of them, and "
        "the table is read only by board_diagnostics"),
    "pgu1066_syrd920_unsent_draft_holds.sql": OlderCode(
        True, "adds four nullable columns to composer_hold_episodes and a draft_changed close reason, an eight-argument "
        "note_composer_hold beside the four-argument one (kept, now a wrapper that passes no draft), and a new key in "
        "board_diagnostics' answer; older code writes neither close reason nor columns and reads no such key"),
    "pgu1067_syrd924_project_completion.sql": OlderCode(
        True, "adds the completion flag, its change log and the empty-spell state and episodes, with functions older "
        "code never calls (set_project_completed, note_project_idle, project_completion_status and their helpers); "
        "widens user_events' kinds with project_incomplete, which only the new listener writes; replaces "
        "user_events_after and board_diagnostics with the same signatures, adding a standing branch and a key older "
        "code never reads; an older listener judges a project_incomplete notice already queued as an ordinary Director "
        "update on its anchor ticket, and queues no more"),
    "pgu1068_syrd941_router_default_placement.sql": OlderCode(
        True, "adds two trigger functions and their triggers on tickets' insert; place_new_ticket acts only on an "
        "insert into analysis, unassigned, on a board with an active Router, when the board service set the "
        "new_ticket_placement setting (older code never does) or the ticket is a tenant's report, which then lands "
        "with the Router as the Director's route would; older code's own creations are otherwise inserted as before"),
    "pgu1069_syrd944_draft_splice.sql": OlderCode(
        True, "adds the draft_splices table and the listener-only note_draft_splice that writes it and queues one "
        "Director ticket_update; older code calls neither, and an older listener delivers such a notice already "
        "queued as any Director update"),
    "pgu1070_syrd946_composer_read_no_evidence.sql": OlderCode(
        True, "replaces the eight-argument note_composer_hold with the same signature and result: an episode closes as "
        "draft_changed only on two different drafts read, and one with no draft takes the first read; older code calls "
        "it, or the four-argument wrapper, exactly as before"),
    "pgu1072_syrd951_resume_tells_active_owners.sql": OlderCode(
        True, "replaces resume_work with the same signature and result keys: after telling a stop's interrupted and told "
        "roles as before, it also tells each other role holding active, runnable work, once, recording it in "
        "work_pause_roles; older code calls it exactly as before and reads the same answer"),
    "pgu1073_syrd953_director_notice_anchor.sql": OlderCode(
        True, "adds director_notice_anchor and replaces note_release_available, note_report_closed and "
        "report_work_pause_background with the same signatures and answers; each queues its notice on a fallback "
        "ticket where it answered no_anchor before; older code calls them exactly as before"),
    "pgu1074_syrd962_idle_nudges_to_owner.sql": OlderCode(
        True, "adds owner_nudge_message and replaces notify_idle_stall_nudges and notify_due_nudges with the same "
        "signatures; their nudges about an owner's ticket go to that owner instead of the Director, a kind and payload "
        "older listeners already deliver by the owner rule"),
    "pgu1075_syrd966_stall_holds_before_owner.sql": OlderCode(
        True, "replaces board_stall_runnable with the same signature and columns; only the order of its reasons "
        "changes, so a held or blocked Director-stage ticket is excluded as held rather than counted"),
    "pgu1076_syrd950_fresh_start_reports.sql": OlderCode(
        True, "adds the fresh_start_reports table and note_fresh_start, which only the new board service's registration "
        "calls; older code never calls it, and an older listener delivers such a Director notice already queued as "
        "any Director update"),
    "pgu1077_syrd974_nudges_wait_out_provider_holds.sql": OlderCode(
        True, "adds nudge_owner_held and replaces notify_idle_stall_nudges and notify_due_nudges with the same "
        "signatures; they queue no owner nudge for a role under a provider hold, which older listeners never needed"),
    "pgu1078_syrd1018_user_notice_delivery.sql": OlderCode(
        True, "adds user_notify_bridge_state and user_notice_deliveries tables and record_user_notice_status / "
        "director_notices_status functions that only the new board routes call; older code never touches them"),
    "pgu1079_syrd1020_review_scope.sql": OlderCode(
        True, "adds validate_review_scopes, review_role_accepts_ticket, and review_default_owner and updates "
        "validate_declared_workflow, enforce_declared_ticket_update, balance_review_stage_skipping, and "
        "review_return_fall_back with the same signatures; a workflow with no review_scope behaves identically, "
        "and a workflow declaring review_scope is enforced by the database even under an older listener"),
    "pgu1080_syrd1023_send_to_director_message_in_notice.sql": OlderCode(
        True, "replaces notify_ticket_state_transition with the same trigger signature; appends the User's "
        "same-transaction Send to Director message to the Director's transition notification text, which older "
        "boards and listeners deliver unchanged"),
    "pgu1081_syrd1022_agy_quota_siblings.sql": OlderCode(
        True, "replaces note_provider_quota with the same signature and return keys; sibling coalescing now also "
        "matches limit bucket and a 60s reset window for relative reset durations, which older listeners call identically"),
    "pgu1082_syrd1024_claude_daemon_lease_guard.sql": OlderCode(
        True, "adds is_runtime_daemon_command and note_backgrounded_role_session and updates "
        "request_execution_lease_interrupt with the same signature to refuse runtime daemon leases; older boards and "
        "listeners call request_execution_lease_interrupt identically"),
    "pgu1083_syrd1025_provider_fallback_validation.sql": OlderCode(
        True, "adds model_family, provider_allowance, role_allows_runtime, and validate_role_fallbacks and updates "
        "validate_declared_workflow, register_role_runtime, router_available, set_blocked_reason, and "
        "request_blocker_review with the same signatures; roles without fallbacks behave identically"),
    "pgu1084_syrd1025_provider_fallback_state.sql": OlderCode(
        True, "adds role_provider_fallbacks, ticket_role_sessions, ticket_cross_model_flags, commit provenance trigger, "
        "and fallback switching/status functions and updates clear_provider_hold with the same signature; older boards "
        "and listeners never call the new fallback functions and call clear_provider_hold identically"),
    "pgu1085_syrd1027_provider_fallback_failure_notice.sql": OlderCode(
        True, "adds note_provider_fallback_failure for the listener; older boards and listeners never call it"),
    "pgu1086_syrd1036_ticket_complexity_schema.sql": OlderCode(
        True, "adds per-ticket complexity, verdict, application, rework, token-usage, and project config tables, "
        "adds nullable columns to router_decisions, ticket_role_sessions, and ticket_cross_model_flags (making "
        "fallback_index nullable), keeps check_ticket_cross_model_fallback and ticket_provider_record with the same "
        "signatures, and adds an AFTER UPDATE trigger that only counts review-to-implementation returns; older boards "
        "and listeners call existing functions identically"),
    "pgu1087_syrd1036_ticket_complexity_ops.sql": OlderCode(
        True, "adds 5-arg router_assign, record_audit_complexity, set_project_complexity_config, "
        "note_ticket_complexity_applied, record_ticket_token_usage, and complexity_report while keeping 3-arg "
        "router_assign and ticket_routing with the same signatures; older boards and listeners call existing functions "
        "identically"),
    "pgu1088_syrd1038_autonomous_mode.sql": OlderCode(
        True, "adds autonomous_mode_sessions, autonomous_mode_audit, autonomous_mode_releases, triggers, and "
        "autonomous-mode functions, and replaces ticket_current_reserved_ticket, notify_ticket_state_transition, "
        "ticket_turn_is_resolved, end_provider_hold, note_provider_quota, and resume_work with the same signatures; "
        "with autonomous mode off by default older boards and listeners behave identically"),
    "pgu1089_syrd1061_agy_usage_quota.sql": OlderCode(
        True, "adds end_provider_hold_recovered, extend_provider_hold, and note_agy_menu_recovery for the listener; "
        "older boards and listeners never call them"),
    "pgu1090_syrd1032_api_credits_allowance.sql": OlderCode(
        True, "adds 3-arg provider_allowance, resolve_api_credits_hold, and defer_api_credits_hold and updates "
        "model_family, 2-arg provider_allowance, validate_role_fallbacks, provider_target_hold_until, "
        "record_role_fallback_switch, and provider_fallback_status with the same signatures; roles without "
        "api_credits billing behave identically under older boards and listeners"),
    "pgu1091_syrd1037_complexity_catalog_core.sql": OlderCode(
        True, "adds verdict_reason, past_cases_enabled, shown_cases, router_handoff_cases, "
        "ticket_usage_is_implementer, and complexity_catalog/router_similar_cases/record_router_handoff_cases; "
        "older boards and listeners never call them"),
    "pgu1092_syrd1037_complexity_catalog_ops.sql": OlderCode(
        True, "updates router_assign, router_return, ticket_routing, ticket_complexity_status, and complexity_report "
        "with the same signatures, and adds 6-arg record_audit_complexity and 4-arg set_project_complexity_config "
        "while keeping existing 5-arg and 3-arg wrappers intact; older boards and listeners call existing functions "
        "identically"),
    "pgu1093_syrd1039_ranked_provider_fallbacks.sql": OlderCode(
        True, "adds nullable fallback_level and defaulted fallback_level_source to role_provider_fallbacks, adds "
        "14-arg record_role_fallback_switch while keeping 12-arg record_role_fallback_switch, role_allows_runtime, "
        "validate_role_fallbacks, check_ticket_review_independence, and provider_fallback_status with the same "
        "signatures; roles with model-form fallbacks behave identically under older boards and listeners"),
    "pgu1094_syrd1033_claude_sdk_runtime.sql": OlderCode(
        True, "widens runtime CHECK constraints and runtime validators to allow 'claude-sdk', and widens "
        "resolve_api_credits_hold and defer_api_credits_hold with the same signatures to match lapsed holds "
        "referenced by an active role_provider_fallbacks row",
        "NOT EXISTS (SELECT 1 FROM ticket_board.workflow_roles r "
        "WHERE r.definition->>'runtime' = 'claude-sdk' "
        "OR (jsonb_typeof(r.definition->'fallbacks') = 'array' "
        "AND EXISTS (SELECT 1 FROM jsonb_array_elements(r.definition->'fallbacks') fb "
        "WHERE fb->>'runtime' = 'claude-sdk')))",
        "no role declares the claude-sdk runtime"),
    "pgu1095_syrd1076_fallback_return_handover.sql": OlderCode(
        True, "adds a four-argument end_role_fallback(text, text, boolean, boolean) overload for mid-ticket "
        "return-to-primary handovers while keeping the three-argument end_role_fallback(text, text, boolean) "
        "wrapper with identical behavior for older code"),
    "pgu1097_syrd1082_review_measures.sql": OlderCode(
        True, "adds the review-measure and trial tables, two AFTER triggers (on tickets and ticket_role_sessions) that "
        "write only those tables, and functions only the new board calls; an older board neither asks Audit for the "
        "answers nor records them, and a verdict it takes has none"),
    "pgu1098_syrd1081_claude_glm_runtime.sql": OlderCode(
        True, "widens runtime CHECK constraints and runtime validators to allow 'claude-glm', gives GLM models the "
        "family 'glm' in model_family, and validates a role's 'endpoint', all with the same signatures",
        "NOT EXISTS (SELECT 1 FROM ticket_board.workflow_roles r "
        "WHERE r.definition->>'runtime' = 'claude-glm' "
        "OR r.definition ? 'endpoint')",
        "no role declares the claude-glm runtime or an endpoint"),
    "pgu1099_syrd1105_no_nudge_while_prompting.sql": OlderCode(
        True, "adds owner_stall_prompting and replaces role_stall_notice_is_current, discard_notification and the two "
        "nudge producers with the same signatures; they queue and type no owner nudge while the owner is being prompted, "
        "and a nudge payload gains a key older listeners ignore"),
    "pgu1100_syrd1123_unanswered_prompt_escalates.sql": OlderCode(
        True, "replaces note_role_stall and role_stall_escalation_stale_reason with the same signatures; an older "
        "listener calls them as before, and the escalation it delivers only carries a new reason value"),
    "pgu1101_syrd1125_open_episode_never_silent.sql": OlderCode(
        True, "replaces note_role_stall and role_stall_escalation_stale_reason with the same signatures; an older "
        "listener reports no held question and no missing or unreadable pane, so those two are not escalated for it, and it delivers "
        "the new prompt and reason values as it does the ones it knows"),
    "pgu1102_syrd1126_account_answered.sql": OlderCode(
        True, "replaces note_provider_quota with the same signature, only keeping an account key older evidence never "
        "sends, and adds the listener-only end_provider_holds_on_account, which older code never calls; its holds "
        "end as before"),
    "pgu1103_syrd1090_ticket_size.sql": OlderCode(
        True, "adds the ticket size tables, columns and functions, and keeps the older signatures of router_assign and "
        "record_ticket_token_usage; an older board gives no sizes and an older listener counts no calls, and the "
        "workflow validator accepts max_size, which older code refuses when it reads the workflow",
        "NOT EXISTS (SELECT 1 FROM ticket_board.workflow_roles r "
        "WHERE r.definition ? 'max_size' "
        "OR (jsonb_typeof(r.definition->'fallbacks') = 'object' AND r.definition->'fallbacks' ? 'max_size') "
        "OR jsonb_path_exists(r.definition, 'lax $.fallbacks[*].max_size', '{}', true) "
        "OR jsonb_path_exists(r.definition, 'lax $.fallbacks.entries[*].max_size', '{}', true))",
        "no role, fallback or ranked provider declares a max_size"),
    "pgu1104_syrd1100_usage_counted.sql": OlderCode(
        True, "adds a cost column, a notice column, report helpers, three listener-only functions and a trigger that queues "
        "an ordinary Director notice, and replaces the two report functions with the same signatures; it blanks token "
        "counts an older listener simply writes again"),
    "pgu1105_syrd1091_openrouter_free_allowance.sql": OlderCode(
        True, "replaces provider_allowance, provider_target_hold_until and end_provider_holds_on_account with the same "
        "signatures; only a Hermes role on a `:free` model gets another answer, and older code records no hold for one"),
    "pgu1106_syrd1101_model_results.sql": OlderCode(
        True, "adds a nullable column to ticket_token_usage, the listener-only record_ticket_round_models and the "
        "Director's model_results_facts, none of which older code reads, writes or calls"),
    "pgu1107_syrd1137_publisher_moves.sql": OlderCode(
        True, "adds publication_attempts.published and ticket_parent_returns, and replaces publisher_finish, "
        "uat_missing_gates, record_review_answers and review_trial_facts with the same signatures; an older "
        "Publisher never names a moved commit and returns the ticket as before, and an older report ignores the new key"),
    "pgu1109_syrd1146_finding_size_review.sql": OlderCode(
        True, "adds the listener-only publisher_rehearse, which older code never calls, and replaces enforce_size_review "
        "with the same signature; only the Publisher's close of a finding, which it had pushed already, gets another answer"),
    "pgu1110_syrd1102_model_tries.sql": OlderCode(
        True, "adds nullable columns to ticket_token_usage, and tables and functions for the tries of models that older "
        "code does not use; model_results_facts keeps its signature and its answer, with more keys in a round. An older "
        "listener starts every ticket with the level table"),
    "pgu1111_syrd1155_role_session_losses.sql": OlderCode(
        True, "adds the role_session_losses table and four listener-only functions, none of which older code reads or "
        "calls; an older listener leaves a role without a session as it did before"),
    "pgu1112_syrd1148_hold_outlives_switch.sql": OlderCode(
        True, "adds hold_outlives_switch, which only the board's own functions call, and replaces the functions that end, "
        "clear and look up holds with the same signatures. An older listener never says a role is moving, and the record of "
        "its switch still puts the hold right"),
    "pgu1113_syrd1104_shared_allowances.sql": OlderCode(
        True, "adds two tables and functions that only the new listener and board service call; "
        "provider_target_hold_until keeps its signature and also reports a refusal another project met, which it forgets "
        "10 minutes after the host's service last wrote. Older code starts every ticket without asking"),
    "pgu1114_syrd1109_user_decisions_first.sql": OlderCode(
        True, "replaces claim_notification with the same signature and rows: the order of due notices changes, and a listener "
        "that names when its pass began is not handed a busy hold of that pass again. Older code names none"),
    "pgu1115_syrd1167_only_the_running_ticket_moves.sql": OlderCode(
        True, "adds ticket_was_handed_over and role_current_tickets, which only the new listener and the board's own functions "
        "call, and replaces record_role_fallback_switch and end_role_fallback with the same signatures: they mark only work "
        "that has begun. An older listener finds the waiting tickets not started, as they are"),
    "pgu1116_syrd1161_session_handed.sql": OlderCode(
        True, "adds a nullable column to ticket_role_sessions and four functions older code does not call, and replaces the "
        "functions that write and read session rows with the same signatures. An older listener never says that a ticket was "
        "given to its pane, so the use of the rounds it records stays unknown, and so does when a stage was handed over"),
    "pgu1117_syrd1149_create_during_delivery.sql": OlderCode(
        True, "replaces next_ticket_id, create_ticket and file_bug with the same signatures and results, and adds one "
        "function only they call: a creation takes other locks, which older code never names"),
    "pgu1118_syrd1141_hermes_default.sql": OlderCode(
        True, "adds note_hermes_default, which only the new board service's registration calls; an older listener delivers "
        "such a Director notice already queued as any Director update"),
    "pgu1119_syrd1127_test_time.sql": OlderCode(
        True, "adds the ticket_test_runs and ticket_test_notices tables and functions only the new listener and board "
        "service call; an older listener records no test run and tells nobody"),
    "pgu1120_syrd1150_hand_over_after_hold.sql": OlderCode(
        True, "adds four functions and four triggers, and replaces notify_ticket_owner_in_place_change and "
        "ticket_was_handed_over with the same signatures: the end of a hold queues an ordinary hand-off where it queued a "
        "change notice. An older listener delivers it as any other, and marks no notice as only news"),
    "pgu1121_syrd1151_resume_names_not_started.sql": OlderCode(
        True, "replaces resume_work and work_pause_notice_is_current with the same signatures, adding one result key and "
        "one Director notice kind; an older listener does not know that kind, and judges its notice as any ticket update"),
    "pgu1122_syrd1154_finding_with_waiters.sql": OlderCode(
        True, "replaces the trigger function enforce_publisher_window, which now lets the board refresh the source_json of "
        "the tickets a published finding releases. Older code never calls it, and its Publisher records such a finding too"),
    "pgu1123_syrd1157_one_cross_model_flag.sql": OlderCode(
        True, "adds a nullable column to role_provider_fallbacks and to ticket_cross_model_flags, a trigger on "
        "notification_trace that writes only the latter, and functions only the new board calls, and replaces "
        "check_ticket_review_independence with the same signature and return keys; an older listener sends a queued flag "
        "without asking whether it still holds, as it did before"),
    "pgu1124_syrd1174_route_during_close.sql": OlderCode(
        True, "replaces two trigger functions of the tickets table and adds one function only they call: a move into "
        "implementation takes the same locks a moment earlier. Older code calls none of them"),
    "pgu1126_syrd1176_set_blockers_during_close.sql": OlderCode(
        True, "adds lock_tickets_for_set_blockers and replaces set_blockers with the same signature, locking local "
        "blockers and the ticket's implementer slots together before reading or writing blockers, and resolves any "
        "local blocker already left unresolved on a done or cancelled ticket. Older code calls set_blockers identically"),
    "pgu1127_syrd1179_drain_state.sql": OlderCode(
        True, "adds the table work_pause_drain and two functions only the new listener and board service call; older code "
        "records nothing there, and a newer page reads a drain it has not looked at as still draining"),
    "pgu1128_syrd1175_claim_notification_lock_order.sql": OlderCode(
        True, "replaces claim_notification, notification_delivery_superseded, dead_letter_notification and "
        "dismiss_notification_by_key with the same signatures and results: they lock the ticket row FOR KEY SHARE "
        "before the queue row FOR UPDATE (with SKIP LOCKED in claim_notification), which older callers invoke "
        "identically"),
    "pgu1129_syrd1192_director_told_of_user_pause.sql": OlderCode(
        True, "adds one function only pause_work calls and replaces pause_work and work_pause_notice_is_current with the "
        "same signatures and results: a pause the Director did not set queues one more Director notice; an older listener "
        "does not know its kind, and judges it as any ticket update"),
    "pgu1130_syrd1195_create_during_blocker_close.sql": OlderCode(
        True, "replaces create_ticket and file_bug with the same signatures and results: they suppress the creation "
        "notice only when at least one named blocker is still unresolved after lock_board_for_new_ticket, so a ticket "
        "created while its blocker closes is announced once; older boards and listeners call both identically"),
    "pgu1131_syrd1188_return_after_another_ticket.sql": OlderCode(
        True, "adds role_session_left_behind, which only the new listener calls, and replaces record_role_session_clear "
        "with the same signature: it also records again a ticket the pane had left, which an older listener never asks "
        "to record"),
    "pgu1132_syrd1205_refused_api_credits_key.sql": OlderCode(
        True, "adds record_api_credits_probe and the listener-only refuse_api_credits_hold, and replaces "
        "defer_api_credits_hold with the same signature and result: older listeners call it for a refused key as before, "
        "record it as exhausted and tell nobody; an older listener judges a refused-key notice already queued as any "
        "ticket update"),
    "pgu1133_syrd1197_workflow_action_lock_order.sql": OlderCode(
        True, "adds lock_for_workflow_action and replaces perform_workflow_action_as with the same signature and "
        "results: a workflow action takes the target ticket, its unresolved dependents on close, all concerned "
        "implementer assignment locks, and each slot's next ticket together or not at all; older code calls "
        "perform_workflow_action identically"),
    "pgu1134_syrd1193_drain_ends_scheduled_turns.sql": OlderCode(
        True, "replaces note_work_pause_interrupt with the same signature: it records an interrupt in a drain too, which "
        "an older listener, looking only during a stop, never asks for"),
    "pgu1135_syrd1213_scope_change_lock_order.sql": OlderCode(
        True, "adds lock_for_scope_change and replaces lock_tickets_for_set_blockers and request_scope_change with "
        "the same signatures and results: both take their table lock before row and implementer assignment locks, "
        "together or not at all; older code calls set_blockers and request_scope_change identically"),
    "pgu1136_syrd1210_released_after_another_ticket.sql": OlderCode(
        True, "adds one function only the board's own functions call, and replaces hand_over_after_hold and "
        "role_current_tickets with the same signatures and columns: a hold's end queues an ordinary hand-off for an owner "
        "that had another ticket meanwhile, where it queued a change notice. An older listener delivers it as any other"),
    "pgu1137_syrd1225_drain_post_handin_interrupt.sql": OlderCode(
        True, "adds table role_last_handin and three functions only the new board service and listener call, and "
        "replaces note_work_pause_interrupt, work_pause_notice_text, work_pause_notice_is_current and resume_work with "
        "the same signatures and results: older callers never write role_last_handin or interrupt post-hand-in drain "
        "turns, and an older listener judges a drain-interrupt Director notice as any ticket update"),
    "pgu1138_syrd1221_test_batches.sql": OlderCode(
        True, "adds the test batch tables, functions only the new board and listener call, and a trigger on "
        "workflow_configuration that writes only their state, and replaces provisioned_workflow with the same signature; "
        "the workflow validator accepts batch_testing, which older code refuses when it reads the workflow",
        "NOT coalesce(ticket_board.declared_workflow() ? 'batch_testing', false)", "the workflow declares no batch_testing"),
    "pgu1139_syrd1234_lease_declared_ticket.sql": OlderCode(
        True, "replaces observe_execution_lease with the same signature and return value: when an open lease has no "
        "ticket_id and a subsequent call passes a non-empty p_ticket_id, it fills in ticket_id; older listeners pass "
        "NULL on subsequent calls and see no behaviour change"),
    "pgu1141_syrd1230_test_batch_runs.sql": OlderCode(
        True, "adds columns with defaults to the test batch tables and functions only the new board and listener call, and "
        "replaces the test batch functions and provisioned_workflow with the same signatures; the workflow validator accepts "
        "test commands in batch_testing, which older code refuses when it reads the workflow",
        "NOT coalesce(ticket_board.declared_workflow()->'batch_testing' ?| ARRAY['run', 'rerun', 'checks'], false)",
        "the workflow declares no test commands in batch_testing"),
    "pgu1143_syrd1235_review_balance_active_work.sql": OlderCode(
        True, "replaces balance_review_stage_skipping with the same signature and return value, skipping candidates "
        "whose reviewer already holds a live execution lease for the ticket or wrote a comment or field edit on it "
        "since assignment; older listeners call the same function unchanged"),
    "pgu1144_syrd1228_paused_director_reminders.sql": OlderCode(
        True, "adds one trigger on work_pauses, which as a pause ends moves queued hand-off reminders and their expiry "
        "on by the paused time and drops all but the newest held unresolved-turn prompt to the Director for a ticket, "
        "and replaces notify_unresolved_turn_end with the same signature, leaving paused time out of its one-prompt "
        "window; older code reads those rows and calls that function as before"),
    "pgu1145_syrd1223_batch_testing_offered.sql": OlderCode(
        True, "adds a column to test_batch_state, the guides_left_told table and functions only the new listener calls, and "
        "replaces the trigger function, the due notice and its currency check with the same signatures: an older listener "
        "asks for the due notice and may offer batch testing with it, and judges that notice as any Director ticket update; the "
        "workflow validator accepts batch_testing.pick, which older code refuses when it reads the workflow",
        "NOT coalesce(ticket_board.declared_workflow()->'batch_testing' ? 'pick', false)",
        "the workflow declares no batch_testing.pick"),
    "pgu1146_syrd1236_note_role_session_empty_model.sql": OlderCode(
        True, "replaces note_ticket_role_session with the same signature and return value, filling in an empty model "
        "on the same hand-over row instead of inserting a duplicate round; older listeners call the same function unchanged"),
    "pgu1148_syrd1231_detective.sql": OlderCode(
        True, "adds the first_in_queue and test_batch_repairs tables, columns with defaults on test_batches, and functions only "
        "the new board and listener call, and replaces the test-batch, queue-order and validator functions with the same "
        "signatures: without a Detective a batch's notices are the Director's as before, and a repair filed by the newer board "
        "keeps its place in the queue; the workflow validator accepts the capability test_batch, which older code refuses when "
        "it reads the workflow",
        "NOT EXISTS (SELECT FROM ticket_board.workflow_roles r WHERE r.definition->'capabilities' ? 'test_batch')",
        "the workflow declares no Detective"),
    "pgu1149_syrd1232_ticket_causes.sql": OlderCode(
        True, "adds the ticket_causes table and its functions, which older code never names, and replaces "
        "model_results_facts and model_try_facts with the same signatures, their answers gaining keys that older code "
        "does not read"),
    "pgu1150_syrd1244_batch_when_no_work.sql": OlderCode(
        True, "adds three columns to test_batch_state, a value to test_batches.reason, three functions only the board's own "
        "functions call and one only a new listener calls, and replaces the due notice, the start of a batch and what the "
        "listener and the reads ask of batches with the same signatures: an older listener tells of, or starts, a batch when nothing is left to work on as one that "
        "is due, and never says which finished tickets main does not have, so all count, as before; an older read shows the "
        "reason's own name"),
    "pgu1151_syrd1246_pull_released_after_another_ticket.sql": OlderCode(
        True, "replaces ticket_context_entries, ticket_context_superseded, ticket_context_status and ticket_left_behind "
        "with the same signatures and return types: on a pull board, the end of a hold for an ephemeral owner that had "
        "another ticket meanwhile (or is still mid-restore) now queues an ordinary hand-off where it queued a change "
        "notice, and another ticket's confirmed restore of a different conversation also counts as superseding and "
        "records its confirming SessionStart checkout as left_checkout; an older listener restores the saved "
        "conversation for that hand-off or parks it as any other"),
    "pgu1153_syrd1248_long_batches_and_old_logs.sql": OlderCode(
        True, "adds three columns with defaults or none to test_batches, three functions only a new listener or another of "
        "these calls, and replaces what the listener asks of batches, records of a run, and reads and checks of them with the "
        "same signatures: an older listener tells of no batch that runs long and removes no logs, and ignores the new "
        "answers"),
    "pgu1154_syrd1265_known_faults.sql": OlderCode(
        True, "replaces reading a test batch, recording its result, telling of it and handing it over with the same "
        "signatures: an older board service says nothing of what git knows, so a batch then passes with a known fault only "
        "where its ticket is open and, with a base, no commit is blamed, and it shows such a batch as passed"),
    "pgu1155_syrd1276_awaited_role_answers.sql": OlderCode(
        True, "adds a nullable column to ticket_notification_state, two functions only the board's own functions call and "
        "a trigger that rewords an unread answered notice when a newer wait starts, and replaces the reminders of a wait, "
        "set_awaiting_role and add_comment with the same signatures: an older listener delivers the answered notice as "
        "any change notice, and drops a reminder the answer deleted or moved"),
    "pgu1156_syrd1254_undo_commit.sql": OlderCode(
        True, "adds a nullable column to test_batch_repairs, and replaces reading a test batch, filing its repair and "
        "telling of it with the same signatures: an older read does not read the column, and words the recommendation "
        "from the cause as it did"),
    "pgu1157_syrd1262_restart_attempt.sql": OlderCode(
        True, "adds the ticket_restarts table, functions only the new board and listener call, and a trigger that refuses a "
        "submission only from a session that was not cleared since its attempt was given up, which an older listener does "
        "at the next hand-over; replaces set_aside_review_conversation, model_try_facts, model_tries_to_count and "
        "save_model_try_level with the same signatures: an older listener does a given-up attempt again on the model it would "
        "choose anyway, and settles a level again where a restart is waiting to count"),
    "pgu1158_syrd1283_answered_notice_names_comment.sql": OlderCode(
        True, "replaces the answered notice of a wait and its rewording with the same signatures: an older listener "
        "delivers the words as any change notice and ignores the new key in the payload"),
    "pgu1160_syrd1253_repair_complexity.sql": OlderCode(
        True, "adds a second form of filing a batch's repair with a level and its reason, and keeps the old form with the same "
        "signature: an older board service calls that one and the repair takes the level of the ticket that caused it, which "
        "an older listener applies as any level"),
    "pgu1161_syrd1274_notice_limits_and_queue_wait.sql": OlderCode(
        True, "adds nullable/defaulted queue-wait columns to execution_leases, adds note_execution_lease_alerts only the "
        "new listener calls, and replaces note_background_hold, background_hold_notice_left, observe_execution_lease, "
        "observe_execution_lease_again, clear_execution_lease_alert and provisioned_workflow with the same signatures; "
        "the workflow validator accepts notice_limits, which older code refuses when it reads the workflow",
        "NOT coalesce(ticket_board.declared_workflow() ? 'notice_limits', false)",
        "the workflow declares no notice_limits"),
    "pgu1162_syrd1257_restarted_while_held.sql": OlderCode(
        True, "adds a nullable column to ticket_role_contexts and two functions only a new listener calls, and replaces "
        "hand_over_after_hold with the same signature: an older listener leaves the note unread, and a reviewer restarted "
        "while its ticket was held stays untold, as before"),
    "pgu1163_syrd1260_research_keeps_conversation.sql": OlderCode(
        True, "adds a nullable column to ticket_role_session_clears, a defaulted one to ticket_research_briefs, a function "
        "only a new listener calls and a five-argument set_research_brief beside the old one, and replaces "
        "record_ticket_context, ticket_context_entries, ticket_context_superseded and ticket_research_handoff with the same "
        "signatures: an older listener clears before every new research ticket, as before"),
    "pgu1164_syrd1277_batch_corners.sql": OlderCode(
        True, "replaces judging a batch's failure, reading a test batch and telling of its result with the same signatures: "
        "an older board service is asked about a blamed commit after a judgment of the surroundings, shows no recommendation "
        "to undo that no judgment supports, and reads the shortened notice as any other"),
    "pgu1165_syrd1282_awaited_answer_recipient.sql": OlderCode(
        True, "adds one function, called only by the two it replaces, and replaces the reminder of a wait and answer_awaiting_role "
        "with the same signatures: the words are written by the SQL function, which stays after a rollback, so an older listener delivers the new ones, and "
        "the answer goes to the same reader as before where it was already right"),
    "pgu1168_syrd1290_answered_notice_reads_from_answer.sql": OlderCode(
        True, "replaces answer_awaiting_role and reword_overtaken_answers with the same signatures: the words are written by the SQL function, which stays after a rollback, so an older listener "
        "delivers the new ones, which read from the time of the answer's first comment on, and "
        "a later comment by the awaited role is told no more than before"),
    "pgu1169_syrd1279_keep_begun_active_ticket.sql": OlderCode(
        True, "adds nullable ticket_notification_queue.sending_at, its BEFORE UPDATE clear trigger, "
        "mark_notification_sending and settle_aborted_sending_focus (called only by the new listener), "
        "ticket_active_handed_at and the review-return focus trigger, and replaces ticket_current_reserved_ticket "
        "with the same signature: older board and listener code reads the same serial slot and keeps a begun ticket active"),
    "pgu1170_syrd1300_restarted_notices.sql": OlderCode(
        True, "adds one function only a new listener calls and two only the board calls, and replaces note_hold_ended and "
        "ticket_context_status with the same signatures: an older listener never asks for a restart's note, so nothing "
        "is owed at a hold's end, and a restarted reviewer's comment stays queued, as before"),
    "pgu1172_syrd1303_batch_long_floor.sql": OlderCode(
        True, "replaces test_batch_runs_long with the same signature: an older listener is told of a batch that runs long "
        "no sooner than ten minutes, and nothing else changes"),
    "pgu1173_syrd1304_turnless_fresh_start.sql": OlderCode(
        True, "replaces note_fresh_start with the same signature: only the words of the fresh-start notice change, and "
        "older code calls nothing new; a conversation no turn began in is no longer noted, which older code never relies on"),
    "pgu1174_syrd1281_batch_rule_notice.sql": OlderCode(
        True, "adds helper functions called only by the new listener and the functions it replaces, and replaces "
        "note_batch_testing_declared and test_batch_notice_is_current with the same signatures: older code's workflow "
        "updates enqueue rule notices for active roles and an older listener delivers or drops them as ordinary ticket "
        "updates"),
    "pgu1175_syrd1309_queued_wait_answer.sql": OlderCode(
        True, "adds one function only settle_serial_focus calls, and replaces answer_awaiting_role, "
        "enqueue_awaiting_role_handoff and settle_serial_focus with the same signatures: an older listener "
        "still reads the answer of a queued ticket as before, and the new reminder words are written by the SQL "
        "function, which stays after a rollback"),
    "pgu1176_syrd1301_batch_commit_coverage.sql": OlderCode(
        True, "adds an AFTER INSERT OR UPDATE trigger on tickets that records exact-commit batch coverage in "
        "test_batch_tickets and a listener-only note_test_batch_covered function older code never calls; replaces "
        "test_batch_run_state and start_test_batch_run with the same signatures, adding keys older listeners ignore "
        "and refusing only due program runs on an already-judged commit"),
}


def migration_number(name: str) -> int | None:
    """The number in a migration's file name, or None for anything else (`schema.sql`)."""
    match = _NAME.fullmatch(name)
    return int(match.group(1)) if match else None


def crossed(applied: Iterable[str], carried: Iterable[str]) -> list[str]:
    """The migrations the database has applied that the older release does not carry, in number order."""
    known = set(carried)
    newer = [name for name in set(applied) if name not in known and migration_number(name) is not None]
    return sorted(newer, key=lambda name: (migration_number(name), name))


def refusals(newer: Iterable[str], *, holds: Callable[[str], bool | None]) -> list[str]:
    """Why the older release cannot run against each of `newer`; empty when it can against all of them.

    `holds` evaluates a `holds_while` expression on the tenant's database: True, False, or None when it could not
    be evaluated.
    """
    problems: list[str] = []
    for name in newer:
        verdict = DECLARED.get(name)
        if verdict is None:
            problems.append(f"{name} is not declared safe for older code (schema_compatibility), so nobody has "
                            "checked the older board against it")
        elif not verdict.compatible:
            problems.append(f"{name} is declared unsafe for older code: {verdict.reason}")
        elif verdict.holds_while:
            answer = holds(verdict.holds_while)
            if answer is None:
                problems.append(f"{name} is safe for older code only while {verdict.while_text}, and that could "
                                "not be read from the database")
            elif not answer:
                problems.append(f"{name} is safe for older code only while {verdict.while_text}, and it is "
                                "declared on this board")
    return problems
