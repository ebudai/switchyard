# SYRD-1325: bounded_run refuses a call while another thread is inside one

## What was wrong
`run_bounded` takes every child the process gains during a call to be that call's own. Called from several threads at
once, the first call to finish stopped the others' commands and reported them as `completed`, often with exit 0 and no
output. A mutation plan run that way could report a killed mutant as survived.

## The change
A `run_bounded` or `run_mutation_plan` that begins while another thread of the process is inside one raises
`ConcurrentCall` and starts nothing. A plan's own calls, and calls from its callbacks, are on its thread and pass. A
forked child starts with no call under way. To run copies at once, give each a process of its own (`tests/sweep.py`, or
one `bounded_run.py` for each).

Threads were not made to work: that needs each call to know which children are its own, including those that left its
process group and came back to the process as orphans.

## Limit
A child that another thread starts by other means (`subprocess`, say) during a call is still taken for the call's own
and stopped. The module text says so.

## Proof
`tests/bounded_run_test.py`: eight threads at once, three rounds, each call right or refused with no command started;
calls in turn from any thread; a plan's own calls and a forked child pass while another thread is refused.
