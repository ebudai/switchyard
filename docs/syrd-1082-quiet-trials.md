# SYRD-1082: review measures and quiet trials

The Director's guide says how to use it ("Trying a model on real work"). This note is why it is built this way.

## What is measured, and where it is

`pgu1097` adds tables that no board role can read. `rbac.sql` gives every role SELECT on every table, so it takes these
back, from the board service and the listener too; what they need goes through functions.

- `ticket_stage_periods`: each stay in Implementation, Audit's stage and Final Sign-Off, with one owner. A trigger on
  `tickets` opens and closes them. A trigger on `ticket_role_sessions` records when the listener handed the ticket over, so
  waiting in a queue is not counted as work.
- `ticket_review_answers`: Audit's two answers, or the Director's number, written in the verdict's own transaction. With
  them, the commit and its base on main. A cache that cannot answer leaves the base empty and never holds up a verdict.
- `ticket_measure_past`: what was known of the tickets that were already there.
- `review_trials`, `review_trial_tickets`: the flags and the marks.

Complexity, Audit's verdict on it, tokens and models were recorded already and are read where they are.

## Out of sight

- The ticket row is never written, and no comment, field audit, notice or page event is made.
- Reading and setting are one operation, `review_trial`, a POST: the board's GET routes do not know who asks, and the pane's
  socket does. It is refused before the request is read, with the same words whether or not a trial exists.
- It does not go through `_pg_set_caller_role`, because a Director's write there ends autonomous mode, which everybody sees.
- The commands are added to the parsers only for the Director. To another role they are unknown words.

`review_trial_unseen_test` does the same work on two boards, one with a trial, and compares every route `server.py`
answers, the page, every read command, the notices and the answers.

## Choices

- **All others** leaves out the tickets of every trial, not only this one. Two trials at once would otherwise each be part
  of the other's yardstick.
- **A rebase-only kick-back** is one where Audit answered 0 problems and the next review is of another base. With 1 or
  more it is a round and its problems count, also when the implementer did nothing but rebase: ignoring a finding must not
  look better because main moved. When the base is not known it is an ordinary round.
- **Past tickets** have the count of all reviews, not of rounds without rebases. Leaving out only the tickets with more
  than one review would make every past median 1.
- **A documentation kick-back** is a verdict, so it needs both answers. It is not a round on the implementer's work.
- **A return through the board page** is not asked for the number, since the page does not change.
- **Tokens** are known only if every session of that side has a number. Part of a ticket's tokens is not its tokens.
