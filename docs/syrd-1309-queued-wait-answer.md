# An answer to a wait on a queued ticket (SYRD-1309)

## What happened

SYRD-1276 and SYRD-1282, on main. app waited for ops on a ticket queued behind
another of app's active tickets. Ops answered. The notice of the answer went to
app's queue at delivery and was dropped there: a ticket queued behind its
implementer's active work is not theirs yet (SYRD-582), and its activation
hands it over once. The reminder had said app was told. The escalation was not
dropped: 30 minutes after the answer the Director was told of an unresolved
hand-off, though it had been answered.

## The rule

| Ticket | Answer | Result |
|---|---|---|
| Queued (not the implementer's active ticket), reader is its owner | Given | Owner told nothing now. The escalation is held. |
| Queued, reader is someone else (the Director asked the owner) | Given | Told now, as on an active ticket. The escalation is held. |
| Takes up the slot | Held, or its notice was dropped untyped | Told once, after the hand-over. |
| Takes up the slot | Answered, wait still standing | The escalation is re-armed to fall 30 minutes later, unless one was already sent. |
| Queued, nothing answered | none | Escalates as before. |
| Active | Given | Told at once, as before. |

A slot can move more than once, so two things are decided by what was typed,
not by what was queued:

- **Told** means a `send` or `send_unconfirmed` for the notice. A notice queued
  and then dropped, because the ticket lost the slot first, is told at the next
  take-up. So is one that main dropped before this migration.
- The **escalation** is re-armed at every take-up of an answered, standing wait,
  whether or not the answer was already told: the listener drops it if it falls
  due while the ticket waits. One already sent is not sent again.

A Librarian's answer to a queued ticket leaves the wait standing until the
ticket takes up the slot; then the owner is told and the wait ends. A
Librarian's wait that already ended, whose notice was dropped untyped, is found
by what was queued for it in this visit to the stage, and queued again.

The reminder says the owner is told "when it takes the ticket up" only where the
owner is the reader. One already told or escalated is known by the wait's own
start time, so it says nothing of a later wait on the same ticket.

## A comment crossing the take-up

The end of the active ticket and a comment on the queued one can run at once.
The first candidates read the wait with its notification row locked, and the
two deadlocked: the comment held that row and waited at its UPDATE of the
ticket, which the take-up's record of the slot holds `FOR KEY SHARE`. Main has
no such lock and no such deadlock.

The ticket's row orders them now:

- `announce_held_wait_answer` takes no lock on the notification row. By then the
  slot's record holds the ticket `FOR KEY SHARE`, so a comment's UPDATE of it is
  either committed and read, or waits and then finds the ticket active. Other
  writers of that row (`cancel`, the kick-backs) take it before the ticket's, so
  waiting for it from the take-up could deadlock with them too.
- The take-up still writes that row where it ends a Librarian's answered wait.
  `add_comment` therefore takes the ticket's row `FOR UPDATE` before it writes
  anything, the strength its UPDATE takes anyway: behind a take-up it waits
  holding nothing.

## Where

- `answer_awaiting_role` (`schema.sql` and `pgu1175`): holds the answer of a
  queued ticket where the reader is its owner. A blocked ticket has no wait to
  answer (`apply_blockers` clears it).
- `announce_held_wait_answer` (new, `pgu1175`), called by `settle_serial_focus`
  after the hand-over, whenever the slot moves to the ticket.
- `add_comment` (`schema.sql` and `pgu1175`): the ticket's row `FOR UPDATE`.
- `enqueue_awaiting_role_handoff`: the reminder's words for a queued ticket.
- `notification_eligibility.py`: an answered wait's escalation is dropped while
  the ticket is queued. It reads `serial_queue()`: the listener's role may not
  execute `ticket_serial_waiting`.

## Limits

- A newer wait started before the ticket takes up the slot supersedes a held
  answer: the old answer is not told, as on main, and the newer wait's own
  hand-off covers the owner. On an active ticket SYRD-1276 rewords the unread
  notice instead.
- The re-armed escalation counts 30 minutes from the take-up, not from the
  answer, so the Director hears of an unresolved hand-off only once the owner
  has had 30 minutes to act.

## Test

`tests/queued_wait_answer_test.py`: the real board and listener, one fresh board
per case, main first from a git archive, then this tree fresh and upgraded. The
cases move the slot between an answer's queueing and its typing (`early`,
`untyped`, `librarian_moved`), after it was told (`displaced`, `director_asks`),
after the escalation was sent (`late`), and across the migration (`upgrade`);
follow an earlier wait with a later one (`second`); and leave an ended
Librarian wait behind with another owner (`reassigned`) or an earlier visit to
the stage (`new_visit`). `race` holds a row from a second session to force each
order of a comment and a take-up.

`notification_eligibility_boundary_test`'s golden digest moved, because the
awaiting-role decision's query changed. `awaited_role_answers_test`'s mirror
check now leaves `answer_awaiting_role`, `enqueue_awaiting_role_handoff` and
`add_comment` to this test, as `pgu1175` holds them, and
`operator_response_test` checks `add_comment` against `pgu1175`.
