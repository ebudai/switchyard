# SYRD-1013: Board UI card shows the assigned auditor in the audit stage

## Context

Projects can run more than one auditor — persistent pairs such as `audit` and `audit2` (or `audit-2`), or ephemeral benches `auditor-1..N` (SYRD-915). Previously `renderCard` in `scripts/ticket_board/frontend_script_core.py` rendered `.card-assignee` only when `ticket.state === 'in_progress'`, so cards in the audit column never named which auditor held the ticket, and a hardcoded `'in_progress'` literal ignored declared workflows whose stage names differ.

The User asked for the assigned auditor on the card in the board UI and narrowed the scope to just the assigned auditor while the ticket is in the audit stage: leave the implementation-stage line as it is, do not add assignees to other review stages, and do not add post-audit signer info to the card.

## Rule

Two helpers in `scripts/ticket_board/frontend_script_core.py` decide from `state.workflow` rather than stage-name literals:

- `ticketIsAuditStage(ticket)`:
  - When `state.workflow` is present: matches the stage in `state.workflow.stages` whose `name === ticket.state`, returning true when `stage.kind === 'review'` and `(stage.gate === 'needs_audit' || stage.signoff === 'audit_signoff')`.
  - On a legacy board with no `state.workflow`: falls back to `ticket.state === 'audit'`.
- `ticketShowsCardAssignee(ticket)`:
  - When `state.workflow` is present: returns true when the stage has `stage.kind === 'implementation'` or `ticketIsAuditStage(ticket)` is true, and false for every other stage (including other review stages with multiple owners, such as multi-owner `inspection`, as well as `documentation`, `dat`, `user_review`, and `director_review`).
  - On a legacy board with no `state.workflow`: falls back to `ticket.state === 'in_progress' || ticketIsAuditStage(ticket)`.

In `renderCard(ticket)`, when `ticketShowsCardAssignee(ticket)` is true and `roleLabel(ticket.assignee)` is non-empty, the card renders the existing `.card-assignee` / `.card-assignee-value` element with `roleLabel(ticket.assignee)` (no `.card-assignee-label`).

## Layout and sizing

No new card CSS was required. `.card-assignee` sits inside `.card-title-wrap` (`min-width: 0`) within `.card` (`min-width: 0; overflow: hidden`), and `.card-assignee-value` already carries `overflow-wrap: anywhere`. Headless Chromium geometry checks verify that both `auditor-12` and a 64-character unbreakable role name stay contained inside their card and column without horizontal clipping or lane overflow at 2560x1440 (`device_scale_factor=1.5`, matching 3840x2160 at 1.5 scale), 1280x900, and the 981/980/901/900px responsive breakpoints.

## Verification

- `tests/board_card_auditor_browser_test.py`: runs the real board server and page in headless Chromium (via `tests/browser_launch.launch`), first against a `git archive` of `main` to reproduce the bug and then against the candidate across:
  - a 15-stage declared workflow with multiple auditors (`audit`, `audit2`, `auditor-12`, and a 64-char auditor) and a multi-owner excluded review stage (`inspection`);
  - a declared workflow with renamed implementation (`building`) and audit (`peer_check`, `mandatory_audit`, `sec_check`) stages plus decoys literally named `audit` and `in_progress`, non-review stages carrying `needs_audit` or `audit_signoff`, and a blank-assignee audit ticket;
  - a legacy board with no workflow document;
  - bounding-box and `scrollWidth <= clientWidth` containment checks across all tested viewports and breakpoints.
- Updated existing regression tests that pinned the old `in_progress`-only behavior or `renderCard` function extraction: `tests/board_card_assignee_test.py`, `tests/board_card_assignee_browser_test.py`, and `tests/active_work_delivery_frontend_test.py`.
