# A `claude-sdk` pane is not idle while a prompt waits in it (SYRD-1318)

## What happened

A turn's end wrote the idle record, and only then did `run_repl` take the next
line. Shown with the real SDK and the gap held open: `restart-role`'s check said
the pane could be ended, and a stop pause marked the role settled.

## The rule

A turn's end, and the session start of a `/clear`, go through
`ClaudeSdkPane._turn_end`. While the pane holds a line that will start a turn by
itself, the record says busy. A slash command starts no turn, and nothing behind
`/quit` runs; neither holds the record. A line a stop holds back counts too.

* The record's source is then `claude-sdk.Waiting`. A `/clear` keeps
  `claude-sdk.SessionStart`, which the board reads the new session from.
* A failed turn still runs its `StopFailure` hook, which records the failure;
  `prompt_waits` in its payload keeps the state busy.
* What was held back is told before the pane next waits for input, if the prompt
  was dropped after all.

## The stop pause

Busy is not enough there. To settle an interrupted turn the pause also reads the
screen, and between two turns it shows what an ended turn shows. `work_pause`
leaves a record of these two sources alone.

A pause set between two turns now interrupts there: the pane takes the Ctrl-C
for the line that waits, which begins and is stopped. That line's turn is not
marked as kept (`claude-sdk.kept.UserPromptSubmit`), because the pause would
send a second Ctrl-C, and a second Ctrl-C drops the prompts behind it.

## What is not covered

* A line typed while the turn's hook is already running is read after the record
  says idle. The same is so for any line typed into an idle pane.
* A background turn that begins as a prompt's turn ends is told after that
  turn's idle record, as before.
