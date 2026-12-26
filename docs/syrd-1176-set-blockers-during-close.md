# Setting blockers while a blocker ticket is being closed (SYRD-1176)

`set_blockers` on an existing ticket could record a local blocker as unresolved even though that blocker ticket was
being closed at the same moment. Neither transaction saw the other: the close found no blocker row to resolve, and
`set_blockers` read the blocker's pre-close state. Once both committed, the blocker row stayed `resolved = false`
forever.

## What changed (pgu1126)

- **`set_blockers` locks everything it depends on together, or nothing (`lock_tickets_for_set_blockers`).** Before
  reading or writing blockers, it takes:
  - the target ticket row `FOR UPDATE`,
  - every local blocker row it names or already waits on `FOR SHARE`,
  - the target ticket's implementer assignment locks (`slot_implementers`), and
  - the ticket each of those slots passes to if the target gives it up, `FOR KEY SHARE`. Its hand-over notice locks
    that row through a foreign key; if that ticket is being closed at the moment, its close holds the row and waits
    for the slot.

  All are tried with `NOWAIT` / `pg_try_advisory_xact_lock`. If any one is held by another writer, the subtransaction
  rolls back (releasing every lock taken in that attempt), waits for that one lock with nothing held, lets go of it,
  and tries again.

  - If the close commits first, `set_blockers` sees the blocker's `done` or `cancelled` state and records
    `resolved = true`.
  - If `set_blockers` commits first, the close waits for `FOR SHARE` on the blocker row, then resolves the new blocker
    row and notifies the dependent ticket's owner as usual.
  - Because `FOR SHARE` is compatible with the listener's delivery hold (`FOR SHARE`), `set_blockers` does not wait
    for a notice delivery on a blocker ticket.
  - Because nothing is held while waiting, `set_blockers` does not deadlock with a close (even when two blockers are
    linked or the close hands an implementer's slot to the target ticket), a creation (`lock_board_for_new_ticket`), or
    a route.
  - With its locks held, `set_blockers` can still wait for a creation's lock on the whole table. That creation holds
    all it needs by then, and one that has to wait for a blocker lets go of the table first, so this is no circle.
  - Two closes, or a close and a route, that concern the same two implementers can still deadlock with each other, as
    before. `set_blockers` has no part in that.

- **Upgrade repair.** `pgu1126` resolves any local blocker row already left with `resolved = false` on a `done` or
  `cancelled` ticket of this board, refreshes each affected ticket's `source_json`, and sends its owner the usual
  unblock notification (respecting manual control, other unresolved blockers, and serial-focus queueing). External and
  `operator:` blockers are untouched.
