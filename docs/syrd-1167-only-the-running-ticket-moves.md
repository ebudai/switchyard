# SYRD-1167: a role goes back to its own provider at its next ticket

## What happened

On 2026-12-24 Claude ran out and main, app and ops moved to their fallbacks. Hours after the limit had reset they were
still there. The switch had marked every ticket in the role's queue as started, not only the one it was working on, and a
role does not leave its fallback in the middle of a ticket. With a queue, it was always in the middle of one.

A marked ticket also lost what its start would have given it. Measured on 66ff3d6a: when its turn came it was sent into the
conversation of the ticket before it, and the start on its level's model was refused, because it counted as active with no
session on record.

## What changed

**Only the ticket the role is on moves with it.** `role_current_tickets` says which that is. An implementer is on the ticket
that holds its slot. A review role has no slot: it is on what it was handed in this conversation. A role that is on nothing
has one next ticket, which counts for the choice of a fallback (its size, its level) but is not marked. The switch, the
return and the shared allowances all ask this one function.

**The role goes back before its next ticket.** When its provider is free and the ticket is done, that next ticket's notice
waits while the role is moved, and says so in the queue: `main goes back to its own provider first`. It waits for two
minutes at most; if the return does not succeed, the ticket starts where the role is. A role moved because its ticket was
refused a share of a shared allowance stays on the fallback for that ticket.

**With shared allowances on, a role asks only for the ticket about to start** (SYRD-1104). Before, the rest of its queue
could reserve shares that other projects then did without.

**The upgrade (pgu1115) puts right what is marked now**, blocked tickets included. It takes back a mark that was made at the
moment of a switch or a return, unless something shows that the role was given the ticket:

- any notice about it sent to the role, except one sent while the ticket was blocked. A ticket whose hand-off was dropped
  starts when the role hears of an update, as SYRD-1161 did;
- the listener's own clear, a claim, a continued conversation, or a commit;
- it holds the role's place and no notice for it is waiting.

So a waiting ticket that was only mentioned to its role keeps a false mark: the two cannot be told apart. It then starts in
the conversation of the ticket before it, as now. On syrd that is at most SYRD-1139, 1165 and 1166, by the listener's log.

A conversation or usage on record proves nothing here: the listener had worked both out from the switch's own note, so on
syrd a waiting ticket was credited with 37 million tokens of the one that was running. Those rows go with the mark. The
upgrade keeps everything it removes, whole, in `taken_back_marks`.

A reviewer's fallback is still chosen with all its waiting reviews in mind, so that it avoids the model families that wrote
them (SYRD-1039).

## Tests

- `provider_fallback_queue_live_test.py`: real panes and whole listener passes. A declared list, a ranked one, a second
  switch during one ticket, and a switch between tickets.
- `role_tickets_board_test.py`: a review role, Router, the notice that waits and its limit, the upgrade, and who may ask.
- `shared_allowance_board_test.py a_queue`: the shares.
