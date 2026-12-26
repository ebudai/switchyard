# The listener asks the screen whether a turn runs (SYRD-1183)

The listener types a notice, a `/clear` or a model change into a pane only when its activity gate calls the pane idle.
`set-role-runtime` and `reconcile-role-models` ask the same gate. It goes by the record the CLI's hooks write, and two
records were read wrongly.

## The faults

- **A live turn counted as idle.** Once a busy record was two minutes old, a screen that stood still for a second was taken
  for an interrupted turn. An answer that pauses stands still too. For Codex the gate also wrote `idle` over the record, so
  every later look agreed. Shown with Codex 0.180.0, offline: the record became
  `idle listener.stale_codex_busy_recovery` while the footer said "esc to interrupt"; now it stays busy
  (`tests/fixtures/syrd1128_probe/codex_probe.py`). On main, the new live test finds
  notices typed into paused Codex turns and a paused Claude Code turn, and a `/clear` before one of them.
- **An interrupted agy turn counted as busy for ever.** agy runs no hook when Escape stops its turn (measured on 1.5.1 to
  1.6.4). The gate looked again only at Codex and Claude Code, so an agy pane's notices waited until somebody typed in it.

## Now

`scripts/ticket_board/turn_screen.py` reads the evidence `restart-role` has used since SYRD-1128, and both use that module.

| The screen shows | The gate says |
| --- | --- |
| "esc to interrupt" in the footer, or Codex's status row in its own place | busy (`turn_on_screen`), whatever the record says or its age |
| agy's idle footer under an empty prompt, busy record older than two minutes | idle (`stale_agy_busy`) |
| any other agy screen: an answer, a command, a list of background tasks, a footer nobody has seen | busy, as recorded |
| Codex without today's footer ("← for agents"), and no "■ Conversation interrupted" under its last prompt | busy, as recorded |
| Claude Code with a spinner line above its prompt, or with something else in its footer's place | busy, as recorded |
| a question, a draft, a screen that cannot be read | busy, as before |

- The record is not touched while a turn shows. For an interrupted agy turn it stays busy too, as Claude Code's does
  (SYRD-793): the watchdog for stuck panes reads it, and the notice begins a turn that replaces it.
- A hook that writes while the screen is being read is believed over the screen.
- A live turn does not always say so. Measured on Codex 0.180.0 and Claude Code 2.1.358
  (`tests/fixtures/syrd1183_probe/states_probe.py`, recorded in `tests/fixtures/syrd1183_states.json`): the shortcut help (`?`)
  replaces the footer of both, and stands between Codex's status row and its prompt. Under about 45 columns Claude Code cuts
  the words short, and at 28 they are gone. Codex 0.166 never says them while an answer pauses. So an old busy record needs the
  screen to say that the turn ended.
- Codex's status row counts only directly above the prompt, or above the messages that wait there: each one moves the row up a
  line. A command or an answer that quotes the row is no turn.
- Only "■ Conversation interrupted" ends a turn. Codex starts other errors with "■" too, also when it refuses a command
  because a turn is running.
- The words must be a part of the footer of their own. Codex's status line names the conversation by its first prompt, which
  may contain them.
- They do not delay a notice after a turn. Claude Code 2.1.358 and Codex 0.180.0 drop them 12 to 18 ms after their Stop hook
  has written idle (six turns each, `tests/fixtures/syrd1183_probe/turn_end_probe.py`).

## The time a round takes

Six real panes in one tmux server, seven rounds of the real listener each, with nothing due
(`tests/fixtures/syrd1183_probe/round_time.py`):

| The six panes show | main | now |
| --- | --- | --- |
| idle prompts | 2.48 s | 2.48 s |
| turns, records old | 2.47 s | 0.08 s |
| interrupted turns, records old | 2.47 s | 2.48 s |

A shown turn is told from one capture; the two seconds are the wait for a second one, which a pane now needs only when it
shows no turn. An interrupted agy pane takes one such wait (1.2 s) where it took none. Panes are looked at together
(SYRD-1109), so it lengthens a round only when no other pane waits.

## What else changes

- A paused Codex turn keeps its busy record, so the watchdog for stuck panes can report one that never moves again.
- A question on an agy pane with an old busy record is named as the question it is, not as `hook_busy`.
- A Codex 0.166 pane whose "■ Conversation interrupted" line has scrolled away holds its notices until somebody types.
- Claude Code interrupted, with its shortcut help left open, holds its notices until the help is closed: nothing on that screen
  says that the turn ended.

## Tests

- `tests/turn_screen_gate_test.py`: the gate on every recorded screen.
- `tests/listener_turn_screen_live_test.py`: the real listener, board and tmux, with stand-in CLIs that draw the recorded
  screens and write down what is typed into them. Nothing reaches a turn; each held notice goes out once when the turn ends,
  the ephemeral role's after its `/clear`; a runtime switch is refused until then; interrupted panes are served.
