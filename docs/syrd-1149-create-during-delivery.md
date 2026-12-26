# Creating a ticket while a notice is being sent (SYRD-1149)

Creating a ticket during a delivery could stall for 10 to 30 seconds. The client gave up after 10 s, sometimes after
the ticket had been made (SYRD-971 is a duplicate made that way), and the listener's pass could fail.

## The cycle

1. The listener holds the notice's ticket row `FOR SHARE` on a second connection until the send is over (SYRD-631).
2. `next_ticket_id` locked the whole `tickets` table in `EXCLUSIVE` mode, which conflicts with any row lock. The creation
   waited for the hold.
3. The listener's main connection then recorded the send. The record's foreign key locks a ticket row, and that request
   queued behind the waiting creation.
4. The hold ends only after that record is written. PostgreSQL saw no deadlock, because the listener was waiting for
   itself across two connections. Only its 10 s `lock_timeout` ended each statement.

## What changed (pgu1117)

- **The table is locked against writes only.** `next_ticket_id` takes `SHARE ROW EXCLUSIVE`. A creation still waits for
  every transaction that has changed a ticket, and still keeps others from changing one until it ends. The lock no longer
  conflicts with row locks. So it does not wait for a delivery's hold, and the listener's record does not queue behind it.
- **A creation takes the rest of what it needs at the same time, or nothing** (`lock_board_for_new_ticket`, in
  `create_ticket` and `file_bug`): the rows of the blockers it names, and its implementer's assignment lock. If one is
  taken, it lets go of everything, waits for that one with nothing held, and tries again.

The delivery hold is unchanged.

## What the table lock protects

The creation's triggers read the board, and rely on nobody changing it meanwhile. Two examples, both lost in the first
version of this change:

- **A hand-off.** A ticket created straight to an implementer is announced if it takes that implementer's slot. While the
  active ticket is being closed, the slot still looks taken, and the new ticket is later given the slot without a word.
- **A blocker.** While a blocker is being closed, it still looks open, and its close finds no new ticket to release. The
  new ticket then waits for ever on closed work.

## Why nothing is held while waiting

A write locks its ticket's row before it changes anything, and `set_blockers` also takes an implementer's lock before it
updates the ticket. The old lock waited for such a write from its first row lock. The new one lets it be, so a creation
that held the table and then waited for that row or that implementer would deadlock with the write's own update. Taking
the rows first does not help: a creation that holds one blocker and waits for a second deadlocks with the second's
close when the first waits on it, because the close updates it.

## Rejected

- **An advisory lock for the number** (the first version). It serializes only creations, so each thing the table lock
  protected needs a repair of its own. Audit found two that were missed.
- **Moving the listener's records off its main connection.** Any statement there that locks a row of `tickets` would
  bring the cycle back, and a creation would still wait for the whole send.

## Limits

A creation still waits for a write in progress, as before. A write that has changed a ticket and then waits for the one
being sent makes a creation wait until the send is over.

The hand-off gap also existed for a plain `route` to an implementer whose active ticket is being closed. SYRD-1174
repairs it (`docs/syrd-1174-route-during-close.md`).
