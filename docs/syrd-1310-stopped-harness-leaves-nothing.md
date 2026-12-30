# SYRD-1310: a stopped or killed mutation harness leaves nothing running

## What was wrong
`tests/bounded_run.py` starts each command in a session of its own, so that a timeout can stop the whole group. Nothing
ended that session when the harness itself was stopped. A mutant that looped for ever then ran on at full speed.

## The change
Each `run_bounded` call is an owned run of `tests/fixture_processes.py` (SYRD-1270); there is no second mechanism.
- SIGTERM, Ctrl-C and SIGHUP stop what the command started, run every `finally` (a mutated file is restored) and exit
  128 + the signal. Before, SIGTERM ended the harness at once and left the file mutated.
- `run_mutation_plan` is one owned run around its commands, so this holds between two commands too, and the signals
  wait while the mutated file is being written or restored.
- `stop_marked`, which the guardian runs, holds what it finds still (SIGSTOP) and looks again before it signals, so a
  child started in between, with an environment of its own, is not lost when its parent goes.
- After SIGKILL the run's guardian stops what carries the run's mark, the command itself and what is under them.
- The command records itself in the run's ledger before it execs (`Run.tracked_from_birth`), so one that drops the mark
  (`env -i`) is found even when the harness is killed before it has finished starting it.
- A signal the harness already ignores (`nohup`) stays ignored (`owned(..., keep_ignored=True)`).

Ordinary results, deadlines and exit codes are as before. Each command now also starts and retires a guardian, a few
tenths of a second.

## Limit
After SIGKILL, a process that dropped the mark (built its environment from nothing) *and* whose parent had already
exited is not found: nothing still ties it to the run.

## Proof
`tests/bounded_run_killed_harness_test.py`: five harness shapes, four ways of stopping, right after the start and in
the loop, one ignored SIGHUP, a child started between the guardian's look and its signals (forced, not left to load),
and a stop at four points of a plan between or beside its commands.
