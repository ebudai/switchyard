# Pull board: a restarted pane gets a notice in its ticket's conversation, and a held ticket waits (SYRD-1300)

## What happened

Both after a provider restart, under a pull policy.

1. A reviewer's ticket was not held. A comment arrived. The listener held it (`ticket_context_hold`), since the pane
   did not hold the ticket's conversation, and outside implementation nothing restores one without a hand-off. The
   comment stayed queued until some later hand-off.
2. An implementer's ticket was held. `repair_pass` restored it during the hold and typed "Continue <ticket>".

## The rules

- A notice about a ticket the role has, sent to a restarted pane, restores the conversation itself: one `/resume`, the
  restored note, then the notice. Where it cannot be restored, it is parked and the Director is told.
- `repair_pass` leaves a ticket alone while it holds its owner back. It is restored once the hold has ended, and says
  "Continue" then.
- **A wait that has been answered does not hold its owner back** (`ticket_holds_owner`): only the owner ends it. A
  restarted implementer is restored without a new notice, and the note says to read the answer, then act or clear the
  wait. A restarted reviewer gets it back when the answered notice reaches it.
- A held implementer still gets what is sent to it during the hold, such as a comment: that notice restores the
  conversation, and the note says the ticket is on hold.
- A held reviewer's notice still waits: the end of its hold hands the ticket over (SYRD-1257).
- **Whoever was told to wait is told when the last hold ends.** Where the operation that ends it queues a notice of its
  own (a release, a cleared wait, cleared blockers, a finished blocking ticket), that notice is it. Where it queues
  none (manual control), the board queues one: "the hold on it has ended". Nobody is told who ended the hold itself,
  or whose ticket is queued behind another at that moment: that ticket is handed over when its turn comes.

A pane is taken as restarted only when the session it reports is no ticket's. A pane in another ticket's conversation,
a ticket the pane has left for another, a process not yet registered, a ticket that is no longer the role's, and a
release the listener has still to look at (`hold_ended`) are as before.

## How

Migration `pgu1170`:

- `ticket_context_status` also says whether the ticket holds its owner back and in what kind of stage the role has it.
  `session_context.before_delivery` uses that for a notice that is not a hand-off (`_notice_restores`).
- `restart_note` chooses what the restored note says about going on, and marks the restore attempt `owed_hold_end`
  when it says to wait.
- `note_hold_ended`, which sees every way a hold ends, calls `tell_hold_over`. That queues the notice when something
  is owed, no hold is left and the operation queued none, and takes the mark off.

### Locks

Whatever ends a hold holds the ticket. `restart_note` takes the ticket before it reads the holds, so an end being
written is committed before the read, or comes after the mark and finds it. Neither side waits for a restore attempt's
row (`SKIP LOCKED`): a provider switch deletes it and then writes more about the ticket, as SYRD-1257 found.

## Limits

- A reviewer that restarts after its answer was delivered, with no notice since, is restored by nothing: the listener
  restores without a notice only in implementation. The Director is told of an unanswered wait after 30 minutes.
- After a restart, once one ticket's conversation is restored, a notice about another ticket waits as before.
- A hold that ends by unparking has no trigger, so nothing is said of it.

## Upgrade

The migration replaces two functions with the same signatures and adds three. An older listener ignores the new keys
and never asks for a restart's note, so nothing is ever owed. A comment already stuck when the board is upgraded is
delivered on the listener's next pass.

## Test

`tests/pull_restarted_notice_test.py`: the real listener on SYRD-1246's rig. Two older tests changed with the
behaviour: `pull_restarted_while_held_test.py` pinned the comment left queued after a release was told, and
`pull_released_after_another_ticket_test.py` compares the function's text with the newest migration that replaced it.
