# SYRD-1303: a test batch is not told of as running long before ten minutes

A batch that finished in seconds was reported to the Director as running long (`TEST BATCH 2 RUNS LONG (0 s)`).
The rule (`test_batch_runs_long`, SYRD-1248) was three times the longest run of a batch that passed, or six hours while
none has. With the longest at a second, three seconds was the limit, so a run a little slower on a busy machine was over
it at once.

## The rule now

No run counts as long before ten minutes. Above that the rule stays: three times the longest that passed, six hours
while none has, not while work is paused, nothing stopped. The function takes `greatest(600, …)` of the limit.

| longest that passed | told of a running batch after |
|---|---|
| none | 6 hours |
| 1 s | 10 minutes |
| 10 min | 30 minutes |

## Where it lives

- `scripts/ticket_board/migrations/pgu1172_syrd1303_batch_long_floor.sql`: replaces the function (same signature, same
  privileges), so a board upgraded from main gets the rule.
- `scripts/ticket_board/schema.sql`: the same function in place, byte for byte, so a fresh board runs it too.
- `scripts/ticket_board/schema_compatibility.py`: the migration is declared compatible. An older listener is told of a
  batch that runs long no sooner than ten minutes, and nothing else changes.
- `tests/test_batch_runs_board_test.py`, `runs_long`: the one-second case (nothing at nine minutes fifty, the notice
  at ten), the paused batch, and the ten-minute case (nothing at twenty-nine minutes fifty, the notice at thirty). The
  owning migration of `test_batch_runs_long` is now the pgu1172 file.
- `docs/onboarding/switchyard-director-guide.md` and `docs/syrd-1248-batch-program-limits.md`: say "ten minutes at least".

## Evidence

- The new test fails on main code at "not before ten minutes" (`runs_long`), so it is red without the change.
- On the candidate, the suites picked for the change pass (see the handoff for the list and how it was chosen).
- Mutants on both the function and its migration copy: a floor of 60 seconds and no floor. Each is killed by
  `runs_long` at "not before ten minutes" (240 seconds). The `upgraded` and `upgraded_again` parts also fail in those
  trees, because a copy without `.git` cannot run `git log`; that is not a kill and is not counted as one.
