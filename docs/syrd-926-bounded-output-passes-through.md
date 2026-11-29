# SYRD-926: `switchyard-bounded` passes a redirected output through whole, never decodes, and makes a cut loud

## What sapi hit

sapi wrapped a privileged copy of the User's logs in `switchyard-bounded` and redirected its stdout, an uncompressed tar
of 8,478,720 bytes, to `logs.tar`. The wrapper said `exit 0 after 4.182s`. `logs.tar` was 65,569 bytes: 64 KiB of head
and tail with an "omitted" marker between. tarfile then failed with "unexpected end of data". The rerun under plain
`timeout` gave the whole tar, and cost the User a second polkit prompt.

There were three faults in `ticket_board/bounded_exec.py`:
- **Every output was cut.** The command wrote to temporary files (SYRD-403), and at most 64 KiB of each was printed,
  head and tail, wherever the caller's output went.
- **Every output was decoded** as UTF-8 with replacement before it was printed. So binary output was altered even
  under the limit. sapi's repro, 200,000 random bytes, arrived as 118,493: cut, and each invalid byte turned into a
  3-byte U+FFFD.
- **The cut was silent.** Only the marker inside the output said so, and the exit status was the command's.

## What it does now

**An output the caller redirected is the command's own.** When the wrapper's stdout is not a terminal (a file or a
pipe), the command inherits it and writes there directly: byte for byte, unlimited, while it runs. The same goes for
stderr, decided on its own. No flag is needed (the User's rule: flags only to deviate). The limit was there to protect a
pane's context, and a redirect already does that.
- **Measured here:** a Claude Code role's Bash tool gives its command a regular file for both stdout and stderr (its
  task output file). So a role's wrapped command is no longer cut by the wrapper. The CLI shows a long output its own
  way: it keeps the whole output and shows a preview.
- **Streaming is new.** Before, a reader saw nothing until the command ended. Now a background run's output file shows
  progress as it is written, and a pipe's reader can answer it.
- **SIGPIPE behaves as for any command.** A pipe whose reader has gone is the command's own concern, so `| head` stops
  it the usual way.

**A terminal's output is still bounded**, and it still goes through a temporary file, as in SYRD-403.
- The default rises from 64 KiB to **1 MiB**, head and tail (the User asked for an increase). This is a choice, not a
  measurement: about 16,000 lines of 64 characters.
- The bytes are printed as the command wrote them, never decoded. A head or tail may end inside a multi-byte
  character; that is the command's bytes, cut.

**An explicit `--output-limit N` bounds both outputs**, redirected or not. That is the deviation for a caller who wants a
bounded file. A negative value is refused.

**A cut is loud.** For each output cut, a line on stderr names it and the bytes omitted, for example:

```
switchyard-bounded: stdout was cut: 2097152 of its 3145728 bytes omitted from the middle, at the output limit of 1048576 bytes; redirect stdout to keep all of it
switchyard-bounded: exit 0 after 0.31s; output was cut, so this exits 123
```

- **Exit status:** a command that exited 0 with an output cut exits **123**. That is beside the wrapper's own 124
  (timeout), 125 (leftover processes) and 130 (interrupted).
- **A command that failed** keeps its own status, and the cut is still named.
- **The redirect hint** is left out when the limit was explicit.

## What stays the same

The rest is unchanged: deadlines, the stop sequence, the process group, the subreaper, leases, and the run budget.

**One edge:** a redirected output is now held by the command and its descendants, not by a file only the wrapper knew.
Every descendant is still stopped when the command ends, so it is held for no longer. If one ever survived SIGKILL (the
"still present after cleanup" report, exit 125), it would hold the caller's pipe until it ended.

`tests/bounded_run.py` (SYRD-403's mutation runner) has the same head-and-tail reader, but it returns text to a Python
caller and never writes a caller's stream. It is not changed here.

## Evidence

**`tests/bounded_exec_output_test.py`** runs on main (abf2d686) first, from a git archive. The entry script runs in
real processes, with its output to a file, to pipes, and to pseudo-terminals in raw mode.

- **On main:**
  - sapi's repro arrives as fewer bytes, with exit 0;
  - a redirected file is cut;
  - a small non-UTF-8 output gains U+FFFD;
  - a pipe sees nothing until the command ends;
  - a terminal's head is altered, and the cut is silent.
- **On this tree:**
  - **Redirected, whole:** 200,000 random bytes, redirected to a file, arrive as exactly those 200,000 bytes; stderr
    holds only the verdict.
  - **Pipes:** stdout and stderr pipes each get exactly the bytes written.
  - **Never decoded:** non-UTF-8 bytes come through unchanged.
  - **While it runs:** a command that waits for its reader to answer gets the answer.
  - **A terminal, cut:** with 3 MiB on each stream, each is cut to 1 MiB of raw head and tail. Each cut is named with
    its byte counts, and the exit status is 123.
  - **A terminal, under the limit:** the output is exact and nothing is said.
  - **A failed command:** it keeps its exit status of 3, and the cut is still named.
  - **Mixed:** a redirected stdout stays whole while a terminal stderr is cut.
  - **Explicit limit:** `--output-limit 1000` bounds a redirect, raw and loud.
  - **A deadline:** it still stops a command writing to a redirect, which keeps what it wrote, and nothing is left.
- **`tests/bounded_exec_test.py`** (SYRD-616) passes unchanged.
