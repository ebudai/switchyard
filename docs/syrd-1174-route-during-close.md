# Routing a ticket while the implementer's active one is being closed (SYRD-1174)

A ticket routed to an implementer at the moment its active ticket was being closed could end up active without anybody
telling the implementer. Only the idle nudge repaired that, once the implementer had sat idle.

## The gap

1. The close has changed the old ticket and is not committed.
2. The route moves the new ticket to Implementation. `notify_ticket_state_transition` asks whether it waits in the
   implementer's queue. The old ticket still looks active, so the answer is yes and nothing is sent.
3. `settle_serial_focus`, a few triggers later, takes the implementer's assignment lock, and so waits for the close.
4. The close commits. The new ticket gets the slot. `settle_serial_focus` does not announce a ticket whose own row
   moved, because the move's own notice does that. That notice was skipped in step 2.

Two tickets routed to one free implementer at once had the reverse fault: both were announced, and one of them waited.

## What changed (pgu1124)

A move into Implementation takes the assignment lock **before** it asks whether the ticket waits. The answer then cannot
change until the move commits:

- the close commits first: the slot is free, and the move's own notice hands the ticket over;
- the route commits first: it is queued, and the close hands it over when it frees the slot.

It is the same for every write that can free the slot, such as a blocker set on the active ticket, and for every move
into Implementation, such as a kick-back.

## Why this adds no deadlock

- **The same locks in the same order.** `slot_implementers` names the implementers a change concerns, sorted, and both
  the notice and `settle_serial_focus_for_ticket` use it. A move that took only the new owner's lock first could
  deadlock with one that goes the other way.
- **Nothing is waited for in between.** From the notice to `settle_serial_focus` a move into Implementation writes only
  rows of its own ticket, which it has locked already.
- **Only for moves into Implementation.** A close updates the tickets that wait on it. If it held the lock by then, it
  would deadlock with a route of one of them.

`tests/route_during_close_test.py` has a case for each.

## Limits

- Writes to several linked tickets could already deadlock with each other, and still can: a close, for example, hands the
  slot to a ticket whose row `set_blockers` holds while that waits for the slot's lock. PostgreSQL ends one of them with
  an error, and it can be sent again. Six writers at random for 450 s met 60 such deadlocks before this change and 48
  after, in 25,000 writes each; 116 active tickets had no notice before, and none after.
- A ticket created straight to an implementer that names a blocker which is being closed had its own older gap
  (creation suppressed its notice before seeing the blocker had closed); SYRD-1195 repairs it (`pgu1130`).
