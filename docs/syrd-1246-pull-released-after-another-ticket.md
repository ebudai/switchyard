# Pull board: an owner released from a hold after another ticket gets a hand-off (SYRD-1246)

## What happened

SYRD-1210 restricted `ticket_left_behind(ticket, role)` to boards with no pull policy (`declared_scheduling() IS NULL`).
On a pull board, when an ephemeral owner had ticket A, A was held, ticket B was handed to that owner in between, and A's
hold ended:

1. `hand_over_after_hold` saw `ticket_left_behind(A, role) = false` and did nothing.
2. The hold release queued a `ticket_update` (or nothing at all when manual control ended).
3. The listener checked `session_context.before_delivery(..., handoff=False)`, saw A's conversation was superseded, and
   held the update with `ticket_context_hold` waiting for a restore that only a hand-off (`transition`) starts.
4. Nothing was typed into the pane, and A waited indefinitely.

## The fix

- **`ticket_left_behind(p_ticket, p_role)`** drops `declared_scheduling() IS NULL`: any ephemeral role whose conversation
  for `p_ticket` was superseded by another ticket — or on a pull board whose latest restore is still open or confirmed
  with its checkout not yet `ready` — is left behind, on both pull and non-pull boards.
  - `hand_over_after_hold` now queues one `transition` hand-off that says what ended the hold and drops any separate
    `ticket_update`, including if a ticket is held again mid-restore or while its checkout is being prepared.
  - On a pull board, the listener handles that hand-off through `session_context.before_delivery(..., handoff=True)`:
    one `/resume <session_id>`, checkout readiness check, and one hand-off in the restored conversation (no `/clear`,
    since `role_session_left_behind` remains non-pull only). Where the saved conversation cannot be restored, the
    hand-off is parked and the Director is told, as for any other hand-off.
  - `role_current_tickets` also excludes a left-behind ticket that is held or waiting for its new hand-off on pull boards.
- **`ticket_context_superseded(p_ticket, p_role)`**, **`ticket_context_entries(p_role)`**, and
  **`ticket_context_status(p_ticket, p_role)`** now treat another ticket's confirmed restore (`kind = 'restore'`) of a
  different conversation as moving the pane on and carrying its confirming `SessionStart` checkout
  (`detail->'session_start'->'checkout'`) as `left_checkout`. If two tickets are both held and the first is released
  and restored before the second is released, the second is recognized as superseded and can also prove its checkout
  and restore rather than stalling in `ticket_context_hold`. Continuing into or restoring a package sibling in the same
  conversation still keeps the conversation and does not supersede.
- **Director guide**: updated the last row of "When an ephemeral role's conversation is kept or cleared" in
  `docs/onboarding/switchyard-director-guide.md`.

## Upgrade

Migration `pgu1151_syrd1246_pull_released_after_another_ticket.sql` replaces `ticket_context_entries`,
`ticket_context_superseded`, `ticket_context_status`, and `ticket_left_behind` with the same signatures. No backfill is
needed: existing clear and restore rows already record which tickets came in between, and an older listener already
restores (or parks) any `transition` hand-off on a pull board.
