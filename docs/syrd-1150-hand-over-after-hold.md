# A ticket held before its hand-off is handed over when the hold ends (SYRD-1150)

## What was wrong

The listener drops a queued hand-off (`transition`) once its ticket is held. When the blocking ticket went to Done, the
board queued a new one. Every other end of a hold told the owner of a change instead (`ticket_update`), or told nobody:

| The hold ends by | The owner got |
|---|---|
| the blocking ticket going to Done | a hand-off |
| `set_blockers` with none left | "changed by director: blockers" |
| `release_external_blocker` | "changed by director: external blocker released (...)" |
| `clear_awaiting_role` | "changed by ...: the wait on X was cleared" |
| any other write by the awaited role, except a comment, which clears the wait | nothing |
| the end of manual control | nothing |

So an ephemeral role read the change in the middle of another review, and later started the ticket in that conversation.

## What happens now

When a hold ends, nothing else holds the ticket, and its owner was not handed it in this assignment, the board queues a
hand-off. It says what ended the hold, with the reason a release recorded, and replaces the change notice. From there the
ordinary rules apply: it waits for the role's open ticket (SYRD-1132), and clears the conversation once.

An owner that already has the ticket is told what it was told before, unless it was handed another ticket since
(SYRD-1210).

## How

**Where a hold ends.** Constraint triggers on `ticket_blockers`, `ticket_notification_state` and `tickets` see it, not the
operations, so a new way to end one needs no new call. They run at the end of the transaction, because:

- replacing the blockers deletes them all first;
- a release tells the owner why only after it deleted the blocker;
- an approval given under manual control moves the ticket when that ends.

**`hand_over_after_hold`** decides and queues. A hand-off still queued from before a short hold is kept in its place, and the
reason is added to it. A second one, sent because a blocking ticket was done, is dropped. If the listener has claimed the
kept hand-off and not typed it yet, a new row replaces it, and the listener drops the one it took (SYRD-883). If the
listener is writing the row at that moment, the row is left alone, and the owner gets the change notice as well: waiting
for the row could deadlock with a listener that waits for the ticket.

What is already in the pane's composer stays (SYRD-565). A hand-off there is the hand-off, and the change notice gives the
reason. A change notice there is kept, and it alone gives the Director's reason: the new hand-off says only that the blockers
were cleared.

**Who was handed it.** `ticket_was_handed_over` (SYRD-1167) counts any notice sent while no hand-off is queued and no blocker
stands. That was not enough: news passed on while the hand-off waited counted later, once a hold had dropped the hand-off.
The listener now records with each such notice that it was only news (`only_news`): the ticket was held in any way, or its
hand-off was still queued. A notice left in the composer is marked then, since a later record of the same send is not.

**A cleared wait** still waits half a minute for the comment that usually follows (SYRD-797). The comment joins the queued
hand-off, which then goes at once. Told on its own, the owner would start on the ticket and be cleared seconds later.
Clearing the wait once more starts the half minute again, and a new hold does not join: the listener drops the hand-off.

## Who is not handed the ticket this way

- The Director, who keeps one conversation and is told of changes.
- An owner that ended the hold itself.
- An implementer whose turn it is not: the ticket is handed over when it becomes active, as before (SYRD-568).

Roles that keep one conversation do get the hand-off. They were never given the ticket either, and the end of a blocking
ticket already sent them one.

## Limits

- Setting a blocker still tells the owner so, also when it was never handed the ticket.
- For a notice sent before the upgrade, only the blocker mark exists. If the Director commented on a waiting ticket before the
  upgrade, and it is then held and freed, its owner gets the change notice, as it did before.
- A move to another owner inside a stage by `force_move` or `route` still tells the new owner by a change notice.

Tests: `tests/hold_ended_hand_over_test.py`.
