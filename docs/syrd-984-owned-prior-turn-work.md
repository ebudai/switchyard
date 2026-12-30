# SYRD-984: a finished turn's work for a ticket the role still owns holds its pane

## What happened

On syrd, 2026-12-05, SYRD-983's Audit notice (11500) was typed into Audit's pane
while Audit was waiting on its own suite run for SYRD-981, a ticket it still
held in Audit. Audit answered "finishing SYRD-981 first".

The times are EST, read from the listener log, Audit's transcript,
`/api/execution-leases` and the pane-state files.

| time | what |
| --- | --- |
| 09:55:01 | The listener restarts (release cb6c0f73). |
| 09:55:48 | Audit starts SYRD-981's sweep as a background task: `xargs -P4`, lease 20305. |
| 09:55:51 | "Waiting for the sweep." The `claude.Stop` hook records the task as `background_work` (SYRD-538). |
| later | Claude's `idle_prompt` Notification hook writes idle again. |
| 09:58:13 | "Reset busy notification backoff for 1 idle-pane rows". |
| 09:58:26 | 11500 is delivered. |
| 10:01:53 | The sweep ends. |

## Why it went out

**It was not SYRD-212's fifteen-minute bound.** That bound's clock lives in the
listener's memory, and the listener had restarted 3.5 minutes before the send.
Its release always logs `Delivering notification … past …`, and nothing was
logged for 11500.

**The idle-prompt write.** Claude raises its idle prompt a while after a turn
ends, and the pane hook records it as an idle write of its own. That write did
two things:

1. **It dropped `background_work`.** Only `claude.Stop` carries it, so Audit
   no longer counted as working in the background. The next idle-nudge pass
   reset the notice's backoff.
2. **It moved `updated_at`.** The activity gate reads that value as
   `trusted_idle_at`: the line between this turn's children and a finished
   turn's.

**The stale verdict.** At the pre-send recheck, every process of the sweep
predated the moved turn end, and none used CPU over the gate's 0.6 s sample.
That is `stale_prior_turn_child_work`, a finished turn's leftovers making no
progress. It is not busy, so the notice went out, as SYRD-101 decided for a
leftover poll loop.

**The ticket was still Audit's.** The sweep's execution lease named a ticket
Audit still held (the lease records the ticket the command was started for,
which need not be the role's active ticket; SYRD-1120). SYRD-583 already reads that ticket, and releases at once when the
ticket is no longer the role's. Nothing used the other answer: that the ticket
is still the role's.

## The rule

A finished turn's leftover command under an open execution lease (SYRD-616)
for a ticket the role still owns holds a later notice, the same way that
ticket's work held it while the turn ran.

- **Ownership:** the ticket is assigned to the role and its stage is not
  terminal.
- **Only an open lease counts.** The listener leases every command of the
  role's that runs 60 s, or at once when `switchyard-bounded` declares it. The
  lease names the ticket the command was started for (SYRD-1120). A worktree alone is not enough:
  SYRD-636 decided that a quiet job a queued ticket's worktree left behind is
  delivered past and reported at the hand-over, and that stays so.

The Director's pane is outside this rule (SYRD-1226): its own finished turn's leftovers never hold its notices,
whatever ticket they are leased for.

### Where it applies

- **The stale verdict.** On `stale_prior_turn_child_work`, the gate keeps what
  it sampled as holders. At the pre-send recheck, given the board connection,
  the listener reads the holders' open leases. If any is for an owned ticket,
  the verdict becomes a `prior_turn_child_work` hold with those holders.
- **SYRD-212's bound.** A `prior_turn_child_work` or `orphaned_prior_turn_waiter`
  hold with any holder under such a lease is never released by the clock,
  except (SYRD-1295) when the held notice is the handoff (`transition`) for the
  role's *active* ticket (`serial_focus`) and every owned holder belongs to
  another ticket (including nested sessions spawned by a finished turn's leased
  command, which otherwise report `pane_child_work` while the pane is
  trusted-idle): then the fifteen-minute bound applies, with or without a
  declared deadline, earlier handoffs sent before the held notice itself was
  queued (`ticket_notification_queue.created_at`) do not suppress delivery as
  `owner_already_acted` (as for every held hand-off, SYRD-1299), the pane keeps its current model
  so `apply-model` does not refuse over the running command, the delivered
  notice carries SYRD-1247's note naming each running command and its ticket
  (saying not to work in its worktree and that its run goes on; SYRD-1321), and
  the command is not touched. Notices about the ticket the command runs for, and
  panes with a turn under way, stay held.

### What it does not change

- **Leftovers under no open lease of an owned ticket.** No lease, or a lease
  whose ticket is finished or reassigned: they are what they were. A stale leftover is delivered past. A
  cycling one is bounded at fifteen minutes. A lapsed lease (SYRD-583) is
  released at once, and the Director is told which child it was (by the
  lease's own alert when it has one).
- **Nothing is typed, stopped or escalated by this rule.** A long owned run is
  reported to the Director by its execution lease's own notice. SYRD-557's
  held-notice alert still applies to the hold.
- **SYRD-538 holds reminders only,** and its transitions are not held by it, as
  before.
- **SYRD-1247 kick-back exception:** when a ticket sent back to a role is that
  role's active ticket (and this return has not yet been handed over in the
  stage), the runtime's trusted hook says the turn is over with an empty
  composer, and every command holding the pane belongs to another ticket of the
  role (by lease or worktree), that kick-back is delivered without stopping the
  command, keeps the pane on its current model, and names the command in the
  notice. A run for a non-active ticket in a clean clone needs `--ticket <ID>`
  or its worktree so its lease is not filed under the active ticket. Ordinary
  hand-offs, later notices (such as unblocking), unknown commands, and commands
  of the returned ticket itself still hold as above.
- **SYRD-1281 batch-testing rule exception:** the `test_batch_rule` notice (batch testing turned on or off, or its pick/run command changed) is delivered past any child-work hold under the same trusted-idle, empty-composer condition, whatever ticket the command belongs to. It is traced as `gate_bypass` with busy reason `batch_rule_background_child`, and it never starts the prior-turn hold timer.

## Not changed here (follow-ups)

- **SYRD-987: the idle-prompt write moves `trusted_idle_at` past the turn's real end,**
  for every pane. A child started between the Stop and the idle prompt then
  reads as the finished turn's.
- **SYRD-988: the idle-prompt write clears SYRD-538's `background_work`.** SYRD-538
  meant the record to last until a turn start, a Stop with nothing running, or
  a new session.

## Tests

`tests/background_child_lease_test.py` covers this on its real board, real
listener and gate, and real `/proc`, with an Audit pane added for the full run
(a reviewer can hold two tickets in its stage; an implementer cannot).

- **Step 10, the live shape:**
  - a run for PGU-600, which Audit owns, declared as `switchyard-bounded` does,
    so the listener leases it for PGU-600: one process started before the turn
    end, one after it, then quiet;
  - then the idle-prompt write;
  - PGU-601's handoff is held as `prior_turn_child_work`, and still held past
    the bound;
  - nothing escalated, and nobody told.
- **Step 11:** the run moves on to a bounded poll loop under the same lease, and
  holds the handoff past the bound.
- **Step 12:** PGU-600 is done. The run is a lapsed lease, and the handoff goes
  out at once. The Director hears of the run once, from its lease.
- **Step 13:** a quiet leftover with no lease, in the finished PGU-600's
  worktree, is stale, as before. PGU-602 goes out at once, with nothing
  escalated.

`handoff_child_report_test` (SYRD-636) stays as it was: a job from the queued
ticket's own worktree, with no lease, is delivered past and reported.

SYRD-212's own case stays pinned by `bound_past` here and by
`ticket_board_orphaned_prior_turn_waiter_test`.
