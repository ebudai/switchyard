"""The legacy, pre-declarative table of which roles may call each operation.

Built once at import from the board unit's environment
(TICKET_BOARD_IMPLEMENTER_ROLES, TICKET_BOARD_DRAFT_ROLES,
TICKET_BOARD_OPERATION_ALLOWED_ROLES) and the app's caller roles. The handler
decides admission: a declared workflow's capabilities first, this table only
for a board that declares none.
"""

from __future__ import annotations

import json
import os
import re
from typing import Mapping

from .app import CALLER_ROLES as APP_CALLER_ROLES

CALLER_ROLES = set(APP_CALLER_ROLES)
DEFAULT_IMPLEMENTER_ROLES = ("main", "app", "ops", "perf", "research")


def _role_set_from_env(name: str, default: tuple[str, ...]) -> set[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return set(default)
    roles = {item.strip().lower() for item in raw.split(",") if item.strip()}
    return roles or set(default)


IMPLEMENTER_ROLES = _role_set_from_env("TICKET_BOARD_IMPLEMENTER_ROLES", DEFAULT_IMPLEMENTER_ROLES)
DRAFT_ROLES = _role_set_from_env("TICKET_BOARD_DRAFT_ROLES", ())
TASK_ROLES = IMPLEMENTER_ROLES | {"director", "audit", "inspector"}
DEFAULT_OPERATION_ALLOWED_ROLES = {
    "create_ticket": {"director", "user"},
    "file_bug": IMPLEMENTER_ROLES | {"audit"},
    "release_draft": DRAFT_ROLES | {"director", "user"},
    "route": {"director"},
    "reassign": {"director"},
    "force_move": {"director"},
    "director_edit": {"director"},
    "override_move": {"director"},
    "start_work": IMPLEMENTER_ROLES,
    "submit_to_inspection": IMPLEMENTER_ROLES,
    "submit_to_audit": IMPLEMENTER_ROLES,
    "submit_to_audit_without_commit": IMPLEMENTER_ROLES,
    "implementer_kick_back": IMPLEMENTER_ROLES,
    "request_commit_exempt": IMPLEMENTER_ROLES,
    "start_task": TASK_ROLES,
    "complete_task": TASK_ROLES,
    "await_role": CALLER_ROLES - {"user"},
    # The same permission as await_role, because it IS await_role plus the
    # sentence that explains it (SYRD-133).
    "request_dependency": CALLER_ROLES - {"user"},
    # Bounded recovery for a ticket whose owner left it behind. Control
    # authority is what actually admits it; this is the pre-declarative table
    # (SYRD-133).
    "recover_stalled_ticket": {"director"},
    "clear_awaiting_role": CALLER_ROLES - {"user"},
    "inspector_sign_off": {"inspector"},
    "inspector_kick_back": {"inspector"},
    "audit_sign_off": {"audit"},
    "audit_kick_back": {"audit"},
    "director_dat_sign_off": {"director"},
    "director_dat_kick_back": {"director"},
    "user_sign_off": {"user"},
    "user_reopen": {"user"},
    "mark_done": {"director"},
    "defer": {"director"},
    "cancel": {"director"},
    "set_manually_controlled": {"director"},
    "set_blockers": {"director"},
    # SYRD-723: the owner's explanation of its own ticket's blocker; the database checks owner and runtime.
    "set_blocked_reason": IMPLEMENTER_ROLES,
    # SYRD-726: the owner asks the Director to review its ticket's standing external blocker; the database decides.
    "request_blocker_review": IMPLEMENTER_ROLES,
    # SYRD-746: restoring a mistaken reopen is the Director's repair.
    "restore_reopened": {"director"},
    # SYRD-270: the other half of an external blocker, so the same authority.
    "release_external_blocker": {"director"},
    # SYRD-537: deferring optional reminders is less than holding the ticket.
    "snooze_reminders": {"director"},
    "clear_reminder_snooze": {"director"},
    # SYRD-616: moving a role's command's deadline, or stopping it, is the Director's.
    "extend_lease": {"director"},
    "interrupt_lease": {"director"},
    # SYRD-628: a provider cohort's quota, and the record of convergence, are the Director's.
    "set_cohort_quota": {"director"},
    "clear_cohort_quota": {"director"},
    "record_cohort_change": {"director"},
    "begin_cohort_drain": {"director"},
    "end_cohort_drain": {"director"},
    # SYRD-644: ending a provider quota hold early is the Director's.
    "clear_provider_hold": {"director"},
    # SYRD-672: a provider account's safety hold, by hand and its clear: the Director, or the User when the Director's
    # own account is held.
    "hold_provider_account": {"director", "user"},
    "clear_provider_account_hold": {"director", "user"},
    # SYRD-756: the pause switch and its resume: the Director, or the User from the board page.
    "pause_work": {"director", "user"},
    "resume_work": {"director", "user"},
    "set_report_intake": {"director"},
    # SYRD-541: the integrator's bounded size decisions.
    "approve_size_exception": {"director"},
    "enable_size_review": {"director"},
    "measure_size": {"director"},
    "add_comment": CALLER_ROLES,
    "edit_fields": CALLER_ROLES,
    "crop_attachment": {"director", "user"},
    "merge": {"director"},
    "dismiss_notification": {"director"},
    # SYRD-598: lowering one named approval, with why; the database checks control authority.
    "withdraw_signoff": {"director"},
    # SYRD-626: a package boundary -- start this ticket in a fresh conversation.
    "force_fresh_context": {"director"},
    "set_uat_instructions": {"director"},
    "set_research_brief": {"director"},  # SYRD-842
    "set_ticket_deliverable": {"director"},  # SYRD-843
    "request_scope_change": {"director"},  # SYRD-843
    "ask_director": {"user"},
    # SYRD-662: a wait on the User is the Director's decision.
    "await_user": {"director"},
    # SYRD-673: where Audit's kick-back returns a ticket with no valid origin is the Director's record.
    "set_audit_return": {"director"},
    # SYRD-714: the Director's ad hoc phone notification; the database checks control authority and the live pane.
    "notify_user": {"director"},
    # SYRD-924: only the User marks the project complete; the Director may reopen it. The database checks which.
    "set_project_completed": {"director", "user"},
    # SYRD-1036: Director or User sets complexity / mappings; Fable opt-in is strictly User-only in the database.
    "set_complexity": {"director", "user"},
    "set_complexity_config": {"director", "user"},
    "set_size": {"director", "user"},  # SYRD-1090
    "set_caused_by": {"director"},  # SYRD-1232
    "restart_attempt": {"audit", "director"},  # SYRD-1262
    # SYRD-1038: autonomous mode switch: the User from the board page, or the Director from the CLI.
    "set_autonomous_mode": {"director", "user"},
    "review_trial": {"director"},  # SYRD-1082
    "model_results": {"director"},  # SYRD-1101
    "model_tries": {"director"},  # SYRD-1102
    "test_batch": {"director"},  # SYRD-1221
}

#: The two operations that exist to move a ticket the declared workflow will
#: not. A document may not grant them as capabilities -- that would be declaring
#: its own bypass -- so the database admits them by control-role identity
#: instead (SYRD-49, SYRD-78). This layer has to ask the same question, or it
#: refuses an operation it advertises and the database would accept (SYRD-180).
CONTROL_OVERRIDE_OPERATIONS = {"force_move", "override_move"}
#: SYRD-672: a provider account's safety hold, by hand, and its clear. The Director's -- a role holding
#: set_manually_controlled -- or the User's, the workflow's user-kind role, for when the Director's own account is the
#: one held. No capability marks the User alone, so it is admitted by its kind; the database checks the same.
OPERATOR_OR_CONTROL_OPERATIONS = frozenset({"hold_provider_account", "clear_provider_account_hold",
                                            "pause_work", "resume_work",  # SYRD-756: the pause switch, the same two
                                            # SYRD-924: the User marks the project complete, the Director may only
                                            # reopen it; the database tells the two apart.
                                            "set_project_completed",
                                            # SYRD-1036: Director or User sets complexity / mappings; database enforces User-only Fable.
                                            "set_complexity", "set_complexity_config", "set_size",
                                            # SYRD-1038: autonomous mode switch, User or Director.
                                            "set_autonomous_mode"})

#: Operations that are COMPOSITIONS of declarable capabilities. A declared
#: workflow cannot grant these by name: they are deliberately absent from
#: `workflow_config.CAPABILITIES`, so no document can name one and none ever
#: has. Checking the operation name here therefore refused them on every
#: declared board, whatever the document said -- which is how SYRD-133's
#: documented equivalence for `request_dependency` came to hold on legacy
#: boards only, and how SYRD-193's App ended a turn with a Director question
#: and no durable wait (SYRD-194).
#:
#: Admission requires ALL of the parts, and that broadens nothing: a role
#: holding the set can already reach the identical end state by calling the
#: parts in sequence. A role holding only one half is still refused, and the
#: database re-checks each part under its own capability regardless.
COMPOSED_OPERATION_CAPABILITIES = {
    # "The same permission as await_role, because it IS await_role plus the
    # sentence that explains it" -- the comment on OPERATION_ALLOWED_ROLES
    # below, which the legacy table honours and the declarative path did not.
    # `add_comment` is named too because the sentence is half of what it does.
    "request_dependency": frozenset({"add_comment", "await_role"}),
    # Releasing a blocker is setting the ticket's blockers (SYRD-270); the
    # database checks set_blockers itself.
    "release_external_blocker": frozenset({"set_blockers"}),
    # SYRD-723: a ticket's blocker explanation is its text, as edit_fields edits its implementation notes; no blocker,
    # state, owner or wait. The database admits only the ticket's implementation owner, from its live runtime.
    "set_blocked_reason": frozenset({"edit_fields"}),
    # SYRD-726: asking the Director to review a standing blocker is a dependency handoff's authority, the one
    # request_dependency takes, for the case it is refused in. The database admits only the owner, from its runtime.
    "request_blocker_review": frozenset({"add_comment", "await_role"}),
    # SYRD-746: a narrated repair of protected fields, as a Director edit is; the database checks director_edit.
    "restore_reopened": frozenset({"director_edit"}),
    # A reminder snooze silences a subset of what holding a ticket silences, for
    # a bounded time, so it takes the hold's authority; the database checks
    # set_manually_controlled itself (SYRD-537).
    "snooze_reminders": frozenset({"set_manually_controlled"}),
    "clear_reminder_snooze": frozenset({"set_manually_controlled"}),
    # Deciding a role's command may run on, or must stop, is the same hold over
    # its work; the database checks set_manually_controlled itself (SYRD-616).
    "extend_lease": frozenset({"set_manually_controlled"}),
    "interrupt_lease": frozenset({"set_manually_controlled"}),
    # Holding a cohort's claims back, or recording which of its workers run, is
    # the same hold over work; the database checks set_manually_controlled (SYRD-628).
    "set_cohort_quota": frozenset({"set_manually_controlled"}),
    "clear_cohort_quota": frozenset({"set_manually_controlled"}),
    "record_cohort_change": frozenset({"set_manually_controlled"}),
    "begin_cohort_drain": frozenset({"set_manually_controlled"}),
    "end_cohort_drain": frozenset({"set_manually_controlled"}),
    "clear_provider_hold": frozenset({"set_manually_controlled"}),
    # Approving growth into main, or turning the review on, is the integrator's
    # decision: the capability that closes reviewed work into main (SYRD-541).
    "approve_size_exception": frozenset({"merge"}),
    "enable_size_review": frozenset({"merge"}),
    "measure_size": frozenset({"merge"}),
    # Where a tenant report that asks for Backlog lands is a stage only the
    # Director could otherwise give it: the Director's edit authority. The
    # database checks director_edit itself (SYRD-548).
    "set_report_intake": frozenset({"director_edit"}),
    # How the next ticket's conversation starts is the Director's edit of that
    # ticket; the database checks director_edit itself (SYRD-626).
    "force_fresh_context": frozenset({"director_edit"}),
    # SYRD-629: preparing the User's UAT steps is a Director edit of the ticket;
    # the User's question is a comment that also tells the Director.
    "set_uat_instructions": frozenset({"director_edit"}),
    # SYRD-842: a research brief is the Director's edit of the ticket, as UAT steps are.
    "set_research_brief": frozenset({"director_edit"}),
    # SYRD-843: naming the deliverable a ticket serves is the Director's edit; a scope change is a blocker it sets.
    "set_ticket_deliverable": frozenset({"director_edit"}),
    "request_scope_change": frozenset({"set_blockers"}),
    "ask_director": frozenset({"add_comment"}),
    # SYRD-662: a wait on the User is await_role and its sentence, as request_dependency is, and the Director's
    # alone: the capabilities that identify the control role. The database checks both itself.
    "await_user": frozenset({"add_comment", "await_role", "merge", "set_blockers", "set_manually_controlled"}),
    # Withdrawing an approval is the control role's: the capabilities that define it (SYRD-49). The
    # database checks role_controls_project itself (SYRD-598).
    "withdraw_signoff": frozenset({"set_manually_controlled", "merge"}),
    # SYRD-673: recording where Audit's kick-back returns a ticket is the control role's, like withdrawing a
    # sign-off; the database checks role_controls_project itself.
    "set_audit_return": frozenset({"set_manually_controlled", "merge"}),
    # SYRD-714: an ad hoc phone notification is the control role's, like withdrawing a sign-off; the database checks
    # role_controls_project and that the caller is that role's registered live process.
    "notify_user": frozenset({"set_manually_controlled", "merge"}),
    # SYRD-1082: the control role's, reads included; the database checks it again.
    "review_trial": frozenset({"set_manually_controlled", "merge"}),
    "model_results": frozenset({"set_manually_controlled", "merge"}),  # SYRD-1101
    "model_tries": frozenset({"set_manually_controlled", "merge"}),  # SYRD-1102
    "test_batch": frozenset({"set_manually_controlled", "merge"}),  # SYRD-1221
    "set_caused_by": frozenset({"set_manually_controlled", "merge"}),  # SYRD-1232: the database checks it again
    "restart_attempt": frozenset({"set_manually_controlled", "merge"}),  # SYRD-1262: the Director's part of it
}

#: An operation in place of a declared transition: whoever may take that one on the ticket now may ask for this instead.
#: SYRD-1262: Audit restarts an attempt instead of kicking it back. The database checks the same.
OPERATION_IN_PLACE_OF = {"restart_attempt": "audit_kick_back"}

#: SYRD-93: publication is admitted by declared capability, never by role name.
#: This map is the legacy, pre-declarative admission table, so these two
#: operations are deliberately absent from it: a board with no declared workflow
#: has no capability to check, and admitting by name would be the reusable-role
#: contract broken at the first boundary a caller reaches.
PUBLICATION_OPERATIONS = frozenset({"request_publication", "resolve_publication"})


def _copy_operation_role_map(source: Mapping[str, set[str]]) -> dict[str, set[str]]:
    return {operation: set(roles) for operation, roles in source.items()}


def _operation_roles_from_value(value: object, *, operation: str) -> set[str]:
    if isinstance(value, str):
        roles = {item.strip().lower() for item in value.split(",") if item.strip()}
    elif isinstance(value, list):
        roles = set()
        for item in value:
            if not isinstance(item, str):
                raise RuntimeError(f"operation role config for {operation} must contain only role strings")
            normalized = item.strip().lower()
            if normalized:
                roles.add(normalized)
    else:
        raise RuntimeError(f"operation role config for {operation} must be a comma-list or string list")
    unknown_roles = roles - CALLER_ROLES
    if unknown_roles:
        raise RuntimeError(f"operation role config for {operation} references unknown caller roles: {sorted(unknown_roles)}")
    return roles


def _operation_role_map_from_env(name: str, default: Mapping[str, set[str]]) -> dict[str, set[str]]:
    roles_by_operation = _copy_operation_role_map(default)
    raw = os.environ.get(name, "").strip()
    if not raw:
        return roles_by_operation
    if raw.startswith("{"):
        decoded = json.loads(raw)
        if not isinstance(decoded, dict):
            raise RuntimeError(f"{name} must be a JSON object or operation=roles list")
        entries = decoded.items()
    else:
        parsed: list[tuple[str, str]] = []
        for chunk in re.split(r"[;\n]+", raw):
            chunk = chunk.strip()
            if not chunk:
                continue
            if "=" not in chunk:
                raise RuntimeError(f"{name} entry must be operation=role,role: {chunk}")
            operation, roles = chunk.split("=", 1)
            parsed.append((operation.strip(), roles.strip()))
        entries = parsed
    for operation, value in entries:
        if not isinstance(operation, str):
            raise RuntimeError(f"{name} operation names must be strings")
        normalized_operation = operation.strip()
        if normalized_operation not in roles_by_operation:
            raise RuntimeError(f"{name} references unknown operation: {normalized_operation}")
        roles_by_operation[normalized_operation] = _operation_roles_from_value(value, operation=normalized_operation)
    return roles_by_operation


OPERATION_ALLOWED_ROLES = _operation_role_map_from_env(
    "TICKET_BOARD_OPERATION_ALLOWED_ROLES",
    DEFAULT_OPERATION_ALLOWED_ROLES,
)
