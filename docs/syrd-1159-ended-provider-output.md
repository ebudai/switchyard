# SYRD-1159: what a provider printed just before it ended is shown

## The defect

`run_provider_first_run_session` asked `session.poll()` before it read the
terminal. When the provider had ended, it returned at once, and whatever had
been printed since the last read was never shown. The last line is often the
reason the sign-in failed, so the User saw only "sign-in not finished".

That was one of several ways out of the loop that lost it. A step can also be
closed because its setup is recorded, because the provider is idle at its
prompt, or at the deadline. Output was not read again after any of these:

- a provider that ended in the half second before the step is closed, which is
  what a login command does: record the sign-in, say so, exit;
- one that ended during the last wait after the exit input, or whose exit was
  seen by that wait;
- one that Switchyard terminated, and that said something as it went.

## The change

There is one read (`_show_what_is_left`), in the block every way out of the loop
passes through, after the provider has been stopped and before the terminal is
handed back. It replaces no earlier read; it is the last one. The output takes
the same path as everything read before it: the sign-in link watcher sees it,
and a terminal mode it switches on is recorded and switched off again.

After Ctrl-C nothing is read: the whole run is stopping and nothing more is said
about the step, as before.

The read is bounded (`ENDED_PROVIDER_READ_LIMIT`, 64 reads). Something the
provider started can still hold its terminal and keep printing, and that must
not hold the step open. A provider that ignores the terminate for the whole
ten-second wait is read up to that point only.

## Reading after the end is enough

A session leader's exit hangs up its terminal, which raised the question of
whether the kernel also discards output that nobody has read yet. Measured on
the deploy host with a one-line program on a real pty, read only after the
program had exited: the line was there in every one of 6,000 runs at load
average 46, and again at load average 90. So no change to how the provider is
started is needed.

## What it does not change

The step's screen is still cleared when it ends. The line is shown the same way
as the rest of the provider's output and stays in the terminal's scrollback as
far as that output does.

## Tests

`tests/provider_session_last_output_test.py` runs real programs on the real pty
session, one for each way out, and forces only the order, through the loop's own
`sleep` or by having the program speak when it is terminated. The cases that
expect output all fail on the earlier code without needing load.
