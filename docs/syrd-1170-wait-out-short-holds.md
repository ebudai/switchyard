# SYRD-1170: a role is not moved when its provider is about to work again

## What happened

On 2026-12-25 Claude's 5-hour limit was reached at 04:09:30, and the hold was to end at 04:12. At 04:10:39 the listener saw
that the Director's turn had been answered and ended the holds. In the same pass it recorded main's switch to another
provider, which had been under way since the pass before. Main lost its conversation and did the rest of its ticket on a
smaller model.

## What changed

**A hold that ends within 15 minutes is waited out.** The role keeps its pane and its conversation, its notices wait, and
at the hold's end it is told to go on. The listener's log says so once: `main stays on claude and waits: its hold ends at …`.

Why 15 minutes: a switch starts a new session, which reads the ticket and the code again. In 25 ticket sessions of syrd's
implementers (2026-12-18 to 25), the first change to a file came 4.6 minutes after the first answer in the median, over
12 minutes in the slowest quarter, and after 180,000 new tokens in the median. In the middle of a ticket the conversation is lost as well.

The end is the hold's own, which is the provider's reset plus two minutes. These are switched as before:

- a hold with no known end. Its deadline is only the next look. Used-up API credits are such a hold;
- a hold that still stands after an earlier deadline of it has passed. Otherwise a provider that keeps saying "in ten
  minutes" would keep the role for good. A passed next look counts as well, because the hold's history does not say which
  of the two a deadline was. So a role that was refused with no end given, found no free fallback, and at the next look is
  told "in eight minutes" is moved if a fallback is free by then. That is rare, and what happened before.

The same goes for a hold on the fallback a role is on. Between two tickets that does not keep it from going back to its own
provider, if that is free.

**The hold is looked at again right before the pane is ended**, by the switch helper, after all its other checks. It asks the
board whether the hold still stands. It also reads what the panes' hooks recorded, because a listener pass can be half a
minute away: a turn on the same account, begun after its last refusal and answered, means the role stays. The listener then
ends the holds on that account from the helper's answer. A board that does not answer leaves the pane alone; the switch is
tried again.

What remains:

- an answer that comes after the old pane has been ended. The role then goes back at its next ticket;
- an answer in a pane that is already in its next turn. It is read only while that pane is idle, as before, so it is seen at
  the end of a later turn.

## Tests

`provider_switch_needed_live_test.py`: whole listener passes, real panes, the real helper and a real board. It has that
morning's order and an answer during the helper's work, each with the roles in both orders, and the lengths above.
