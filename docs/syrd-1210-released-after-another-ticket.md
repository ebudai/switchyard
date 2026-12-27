# A ticket released from a hold does not go on in another ticket's conversation (SYRD-1210)

## What happened

An owner that had a ticket before its hold was told of the hold's end by an update, and never cleared (SYRD-1150). If it
had been handed another ticket meanwhile, it went on with the released one in the other one's conversation. With the
other ticket still open, the update was typed into the middle of that work.

## The rule

For an ephemeral owner, on a board with no pull policy, that was handed another ticket since it last had this one:

- the end of the hold queues a hand-off (`transition`) in place of the update. It says what ended the hold;
- the listener clears for it once, by SYRD-1188's rule, and records the clear, so a restart sends no second one;
- it waits while the other ticket is open with the owner (SYRD-1132).

With nothing in between, the owner is told what it was told before: one update and no clear, and nothing when manual
control ends. This replaces that part of SYRD-1150's acceptance for the case with another ticket in between only.

## How

**`ticket_left_behind(ticket, role)`** is the question: no pull policy, an ephemeral role, and `ticket_context_superseded`.
It is the board's own form of `role_session_left_behind`, which only the listener may call, and only asks of ephemeral
roles. A role that keeps one conversation may still have clears recorded from when it was ephemeral.

**`hand_over_after_hold`** (SYRD-1150) no longer stops at an owner that had the ticket if it left it behind. All its other
rules apply as they are: one hand-off, the change notice taken back, the half minute after a cleared wait for the comment
that follows, and nobody told who ended the hold itself.

**`role_current_tickets`** (SYRD-1167) counted a ticket as open in the pane once it was handed over. Now it does not while
the role has left it behind and it still waits, on somebody or for its new hand-off. A provider switch took such a ticket
along with the one under way, and recorded both as the new pane's, in the order of their numbers. With the higher number
the released ticket then looked like the latest conversation, and was not cleared for.

## Limits

- The question is asked when the hold ends. If the listener is typing the other ticket's `/clear` in that same moment and
  has not recorded it yet, the owner still gets the update.
- A change notice that is already in the pane's composer when the hold ends stays there, beside the hand-off (SYRD-1150).

## Upgrade

Migration `pgu1136`. Nothing is backfilled: the clear rows already say which tickets came in between, so a ticket held
during the upgrade is handed over by the new rule. An older listener delivers the hand-off as any other.

## Test

`tests/released_after_another_ticket_test.py`: the real listener on `open_ticket_hold_test`'s rig, 20 cases. On the
commit this was cut from all of them fail except `nothing_in_between` and `news_only`, which pin what stays.
