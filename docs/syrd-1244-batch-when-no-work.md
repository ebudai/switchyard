# SYRD-1244: a test batch is also due when nothing is left to work on

The User, 2026-12-27: with fewer than five finished tickets, but no more that anyone can act on, run the full test anyway.
Otherwise the last few tickets stay untested until new work comes, while the machine is idle.

**The rule** (`test_batch_due_reason`, pgu1150) is asked by everything that asked for the count before: the Director's notice,
the program that runs batches, and what `batches` shows. It answers `due` for enough tickets, whatever else is on the board,
and `no_work` when at least one ticket is Done with a commit since the last batch was started and for ten minutes nothing was
left to work on.

**Left to work on** (`test_batch_work_left`) starts from the stages of SYRD-924 (`project_stage_is_work`): every declared
stage but the backlog-like and the last ones. That rule asks whether any work is *set up*; this one whether somebody could
*work on it now*. So it differs for these, which count there and not here:

- a draft;
- a ticket with an open blocker. The blocker itself counts if it can be worked on, so a chain needs no search: it counts
  exactly when something at its end does. A person, another board's ticket, and a ticket in the backlog or in User Review do
  not count, and what waits for them does not either;
- a ticket that is the User's to move: assigned to the User, or in a role's stage with a wait on the User recorded;
- one held by the Director, or parked.

The board stall alert (`board_stall_runnable`) passes over the same four. It also passes over tickets of the Director's, of a
role whose provider is out of quota, and with a wait on another role. Here those count: somebody will move them.

**Ten minutes.** `test_batch_state.idle_since` is when the listener first saw that nothing was left. It is written by
`test_batch_run_state`, which every pass asks first with or without a test command, and only when it changes. Anything to
work on clears it. The ten minutes also run from the last finished ticket, for one that came and went while no listener
looked. As with the board's other clocks, time while work is paused does not count. What is left is asked once more when
the notice is made and when the program starts the batch.

**Beside another batch.** Not while one runs or is still to be judged: a new one would take its place. The batch is due when
that one is over, if tickets were finished meanwhile. A batch that runs is not stopped by a ticket that comes in.

**A finished ticket that main does not have.** A batch leaves out a ticket whose commit comes after the tested one
(SYRD-1221), so that ticket is in no batch and would make the next one due as soon as this one is over, on the same commit,
without end. It happens when a ticket is closed on a branch that was not merged, or when the board's copy of the repository
has an old main because a fetch failed. So the listener looks before the board says that a batch is due
(`batch_runs.look`): which finished tickets come after main, by the same test that leaves them out of a batch. The board
keeps those with their commits (`test_batch_state.ahead`), and neither rule counts them (`test_batch_counted`). It looks on every pass, but only
while a batch would be due if main had them all. While there are any it has main fetched again every five minutes. Once main
has the commit, or the ticket is closed with another, it counts. `batches` names them. A ticket on an older commit of
a side branch is covered by the next batch, as before: the batch does not leave it out.

**What is told.** `test_batches.reason` is `no_work`, shown as "nothing left to work on" (`--reason no-work`). The notice says it
in place of the count. It is still one notice for each batch: after it, reaching the number tells nothing new.

**Rollback** needs nothing: the workflow document is unchanged, and an older release shows the reason as "no work".
