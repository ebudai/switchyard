# Pull board: a reviewer restarted while its ticket was held is told of the release (SYRD-1257)

## What happened

A reviewer's ticket is held, its provider restarts during the hold, no other ticket comes in between, and the hold ends.

- `hand_over_after_hold` did nothing: the reviewer had been handed the ticket and had not left it for another.
- The release queued a change notice (nothing when manual control ends).
- The pane reported another session, so the listener held the notice (`ticket_context_hold`) until the conversation was
  restored. It restores on its own only for tickets in implementation, and a change notice starts no restore.

The reviewer was never told.

## The rule

At the end of a hold, an ephemeral owner outside implementation whose pane no longer holds the ticket's conversation gets
one hand-off in that conversation: one `/resume`, the restored note, the hand-off saying what ended the hold, and no
separate change notice. Where it cannot be restored (another HEAD after the restart, a resume that is not confirmed, a
runtime with no in-session resume), the hand-off is parked and the Director is told. A pane that holds the conversation is
told what it was told before.

## How

The board cannot see a pane, and the listener cannot see a hold that left nothing in the queue. So each does its half:

- `hand_over_after_hold`, where it would do nothing for an ephemeral owner outside implementation that has the ticket,
  leaves a note on the ticket's conversation (`ticket_role_contexts.hold_ended`): what ended the hold, who ended it, when
  a hand-off is due, the current assignment, and the change notice queued for the release, if any.
- The listener's `hold_ended_pass` looks at each note and calls `settle_hold_ended_context` with whether the pane reports
  another session than the conversation's:
  - **it does:** `hand_over_after_hold` is called again and hands over, taking back the change notice;
  - **it does not, and the change notice is still queued:** the note stays, since a restart before delivery loses the
    conversation just the same;
  - **otherwise**, or when the assignment has changed since: the note is dropped.

A hand-off after a cleared wait keeps the half minute it gives the comment that usually follows (SYRD-797).

Implementers are not noted: `repair_pass` puts their conversation back itself, and the change notice follows.

### Locks

An operation that ends a hold takes the ticket, then at its commit the conversation's row. So the listener takes them in
that order, and waits for neither (`SKIP LOCKED`): it looks again on the next pass. The release does not wait for the row
either: a provider switch deletes it and then writes more about the ticket, which would deadlock with a release holding
the ticket. A row passed over that way gets no note; it is being set aside.

## Limits

- A restart while a ticket is not held changes nothing: the listener does not restore a reviewer then, and a notice about
  the ticket still waits for its next hand-off.
- A release whose notice was already stuck before the upgrade stays stuck: nothing is backfilled.
- A later change to the ticket replaces the release's queued notice. If that happens before the listener hands over,
  the hand-off says how the hold ended but not the reason an external blocker's release gave; the ticket has it.
- A provider that has not yet reported its new session when a hold ends through manual control (nothing queued) is taken
  to still hold the conversation.

## Upgrade

Migration `pgu1162` adds the column and the two listener functions and replaces `hand_over_after_hold` with the same
signature. An older listener leaves the note unread and behaves as before.

## Test

`tests/pull_restarted_while_held_test.py`: the real listener on SYRD-1246's rig. `tests/pull_released_after_another_ticket_test.py`
gains the case that ticket left untested: a hold set during a ticket's second restore.
