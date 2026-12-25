# SYRD-1128: restart-role restarts an idle pane, and ends no running command

On 2026-12-24 `switchyard restart-role` refused four idle backup panes as "working". The Director quit each CLI by hand
before the restart was accepted.

## What was measured

The installed agy 1.6.1, offline, under Switchyard's real hooks
(`tests/fixtures/syrd1128_probe/interrupt_probe.py`; its screens are in `tests/fixtures/syrd1128_agy_interrupt.json`):

| pane | record | screen | processes |
|---|---|---|---|
| before its first turn | none: agy runs no hook until then | `>`, footer `? for shortcuts` | agy |
| during a turn | `busy`, `gemini.PreInvocation` | spinner, footer `esc to cancel` | agy, and its command |
| after Escape | the same `busy`, for ever | "Interrupted", `>`, footer `? for shortcuts` | agy; the command was ended |
| after a turn that left a command running | `idle`, `gemini.Stop` | a list of running commands above the footer | agy, and the command |

So both cases in the ticket are agy's normal behaviour, and the footer tells a turn from an idle prompt.

agy starts a command as its own child **in the pane's session**. The activity gate looks for commands in sessions of
their own, as Claude Code and Codex start them, so it never saw agy's. An MCP server is agy's child too; it has three
pipes for stdin, stdout and stderr, where a command has one pipe for both outputs.

### Codex, by version

`codex_probe.py` in the same directory ran four Codex versions side by side, with the flags Switchyard starts Codex with
(`tests/fixtures/syrd1128_codex_screens.json`). Where each one says that a turn runs:

| version | nothing answered yet, or a command runs | the answer has begun and paused | idle footer |
|---|---|---|---|
| 0.144.1 | status row, `Working (3s • esc to interrupt)` | status row | the status line only |
| 0.166.0 (SYRD-756's screens) | not measured | **nowhere** | `? for shortcuts` |
| 0.177.4, 0.179.0, 0.180.0 | status row; the footer is the idle one | footer, `esc to interrupt`; no status row | `← for agents · ? for shortcuts` |

So neither the footer nor the status row alone tells a turn; the two together do. `esc to interrupt` stays readable down
to 25 columns, while `? for shortcuts` goes below 60 when Codex shows warnings, as it does in every pane Switchyard starts.

A resumed conversation shows its earlier prompts and has no record until its next turn.

## Two gaps on main

**A paused turn.** Once a Claude or Codex record is two minutes old, the activity gate takes a still screen for an
interrupted turn. A Codex answer that had paused could be restarted, and was ended. For Codex the gate also writes `idle`
over the record, so a second attempt found an idle pane. Claude's spinner usually moves, but it changed only four times
in ten seconds while nothing had been answered. A restart is now refused while the screen says `esc to interrupt`,
whatever the record says.


**A running command.** A restart was also **accepted** while a command from a finished or interrupted turn was still running, on all three
CLIs, and ended it. The command's own description and the Director guide said it is refused. It is refused now.

## An idle Director

The activity gate holds the Director's notices for a while after a listener starts. The gate that `restart-role` makes has
always just started, so an idle Director's pane was refused every time, as "working" (seen on the live pane, read-only).
`restart-role` no longer applies that hold.

## The change

`scripts/restart_busy.py` decides for `restart-role` alone. The activity gate is unchanged: for a notice, "busy" when it
cannot tell only delays; for a restart it means somebody has to do it by hand.

- **agy after an interrupted turn, and any of the three CLIs with no record:** restarted when the pane is seen idle. Its
  screen must be still, with an empty prompt, the footer the CLI draws only while no turn runs, and no open question.
  A record less than two minutes old is still a live turn.
- **A turn on the screen** refuses the restart: `esc to interrupt` under the prompt (Claude, Codex) or in Codex's status
  row. A screen that cannot be read refuses it too.
- **Codex 0.166** cannot be told apart while an answer pauses. With no record, a pane with that footer counts as idle
  only while no prompt is on it. With an old busy record it is restarted, as before: right after an interrupted turn,
  wrong during a paused one.
- **A command still running** refuses the restart whatever the record says, and is named. It must be there on two looks
  0.6 s apart. The CLIs' own helpers do not count: Claude's background-session daemon, Codex's app-server and code-mode
  host, agy's MCP servers.
- **The refusal says what it rests on:** what was seen now, or an old record, with its age and what to do.

Other runtimes (Copilot, Hermes, claude-sdk) are refused on an old busy record as before, now with its age: their screens
were not measured for this.

## Not changed

`set-role-runtime` and `reconcile-role-models` still ask the gate alone. So does the listener: it holds notices for an agy
pane whose turn was interrupted, and takes a paused Codex turn for idle once its record is two minutes old.
