# SYRD-1319: Ctrl-C before a new claude-sdk pane is connected

## What happened

A new pane, and a pane after `/clear`, starts Claude Code with its first line. Until it has connected there is no prompt
to interrupt. Ctrl-C then found none, waited 0.2 s and cancelled the pane's turn. The line was shown as interrupted and
never reached Claude Code, so no later request held it. On a role's pane that line is usually the hand-off of its
ticket, and a stop pause sends this key.

Which delays lose the line depends on how long the connection takes. With it made to take 1 s, the old code loses the
line at 0, 0.02, 0.1 and 0.3 s, new and resumed. The same holds after `/clear`.

## The repair

The SDK backend says when a line waits for a connection (`connecting`). `TurnStop._end_prompt` then waits instead of
cancelling, and once the prompt is written it interrupts it the usual way. Claude Code keeps an interrupted prompt in
the conversation.

The wait ends 30 s after Ctrl-C (`connect_limit`). The turn is then cancelled as before, which also ends the Claude Code
that was starting, and the pane says that the line was not sent. The SDK's own limit for a connection is 60 s or more.
A second Ctrl-C does not shorten the wait: it drops the lines that wait behind, as it does during any stop. A stop pause
must not lose the first line by pressing twice.

`run_repl` set `_turn_interrupted = True` for a Ctrl-C read with its line. `handle_prompt` set it back as it started, so
it did nothing. The repair does not need it, and it is gone.

## Limits

* A line given up after 30 s is in no conversation. It is on the screen, with the words that it was not sent.
* The 30 s count from Ctrl-C. Without Ctrl-C the connection has the SDK's own limit, as before.

## Check

`tests/claude_sdk_first_prompt_stop_test.py`, with the real SDK and Claude Code against a loopback API.
