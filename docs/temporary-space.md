# What sessions and sweeps leave in /tmp

On most hosts `/tmp` is memory. When it is full, the panes, provider CLIs and test suites of every project on the host fail
at once. This page says what Switchyard removes there, what it leaves, and how to see what fills it.

## Sessions' scratchpads

Claude Code gives each session a folder for its own temporary work, `/tmp/claude-<uid>/s/<number>/scratchpad`. It removes the
folder only together with the session's transcript, 30 days later by default (`cleanupPeriodDays`). An ephemeral role starts
a session for every ticket, so these add up quickly. Codex, agy, Hermes and Copilot have no such folder.

The board's listener removes a session's scratchpad once nobody needs it. All of this must hold:

- One of this project's panes recorded the folder: Claude Code names it to the pane's hook when the session starts. The
  listener keeps session, role and folder in `session-scratchpads/known.json` in the project's session store.
- The board has the session down for at least one ticket, and each of its tickets is done or cancelled.
- The session is over: no pane has it as its current one, and no running Claude Code is in it.
- No open ticket names the folder in its text or in a comment.
- No open ticket was given to the role in that session without the board knowing the session's name.
- The folder belongs to the project's account, no part of its path is a link, no process uses it, and nothing is mounted in it.

Everything else stays: another project's folders, the User's own sessions', those of a session with no ticket (such as the
Director's), and those from before the listener kept this record. The listener looks every ten minutes, tries at
most 20 folders a time, those it has not tried yet first, and logs what it
removed (`Removed the scratchpad ... of finished SYRD-12: 1.2 GiB`), or once why a folder stays.

A file another role must read does not belong in a scratchpad. Put it in the ticket, in the commit, or in a folder under the
home directory.

## Sweeps

`tests/sweep.py` removes its own `/tmp/sweep.*` folders and base checkouts (`.sweep-against.*`, beside the worktree). One that
was killed cannot, so the next sweep does: each folder holds a `.sweep-lock` file that the kernel unlocks when its sweep ends.
That file is removed last, so a sweep killed in the middle of removing a folder leaves one that the next sweep still knows.
A folder that a process still uses, or that has no such file (an older version made it), stays.

## Seeing what fills it

`switchyard status` warns once `/tmp` is 80% full, in space or in number of files, and lists what takes the most. In `--json`
it is `temporary_space`, which is there only then. Names are shown in plain ASCII, with anything else escaped: `café`
as `caf\xe9`. An account can measure only what it can read: `sudo switchyard status` measures all of it.
