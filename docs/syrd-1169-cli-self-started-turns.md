# SYRD-1169: a stop pause ends the turns the plain `claude` CLI begins by itself

## Measured

Claude Code 2.1.358, offline: a loopback Messages API, a private tmux server, the installed pane hooks, `unshare -rn`.

| What | Starts a turn by itself | `UserPromptSubmit` prompt |
| --- | --- | --- |
| A background command ends | yes | `<task-notification>` … |
| A background sub-agent ends | yes | `<task-notification>` … |
| A Monitor ends | yes | `<task-notification>` … |
| `CronCreate` or `ScheduleWakeup` fires | yes | the scheduled text, as typed |

* News of work that ended while a turn ran does not always get a turn of its own. When the turn then gets a tool's
  result, the news goes with it, inside that turn, and `UserPromptSubmit` runs there. When no tool result follows, the
  news waits, and its turn starts about 0.1 s after that turn ends, also when Esc ended it.
* `prompt_id` alone does not tell the two apart. News inside a turn carries that turn's id, but the turn of a prompt
  that waited behind an interrupted one has an id that no hook ever reported.
* The transcript does. A running turn has its opening prompt (`turnOrigin`) under its `promptId`; a new turn's is
  written only after `UserPromptSubmit` has run. Measured for typed, self-started and queued turns. Other records do
  not count (SYRD-1249): what an Esc leaves of a turn can be written under the next turn's id.
* A prompt typed while a Bash command runs moves the command to the background and joins the running turn, under that
  turn's `prompt_id`. One typed while the turn waits for the model waits for the turn to end.
* The turn starts with text half typed in the composer too, and the text stays.
* Esc leaves background commands running, and no `Stop` hook follows it.

The pane hook wrote `claude.UserPromptSubmit` for every turn Claude Code began, so a stop pause read each one begun after it as typed by
a person, and left it running.

## Change

* The pane hook reads a `claude` prompt before it writes the turn's start. A prompt that begins with
  `<task-notification>` and whose `prompt_id` does not yet have an opening prompt (`turnOrigin`) in the transcript is
  recorded with the source `claude.background.UserPromptSubmit` (`claude-glm.` in a GLM pane). It is still a
  `claude.` source and still a `UserPromptSubmit`, so the gate and `turn_started_at` treat it as before.
* News whose `prompt_id` already has an opening prompt (`turnOrigin`) in the transcript joined a running turn: the
  record stays as it is, so a typed turn stays typed and keeps the time it began, and a self-started one is not dated
  again. If the record says idle -- a queued prompt's turn, after the one before it stopped -- it is written as busy,
  as any prompt is.
* `work_pause` interrupts those sources whenever the turn began, as it does `claude-sdk.background.UserPromptSubmit`.
  A turn a person typed is left alone.

No schema change: the board already records one interrupt for each turn.

A pane keeps the hook program it was installed with until the hooks are installed again, which an upgrade does.

## Not covered

* **Scheduled prompts.** At hook time nothing tells them from typing: the payload has the same keys. The transcript
  marks them (`turnOrigin: "scheduled"`), but its record is written after the hook has run. Since SYRD-1193 the
  listener reads it there (`docs/syrd-1193-scheduled-prompts.md`).
* **A prompt that waits behind a turn waiting for the model, typed before the stop.** `UserPromptSubmit` runs when it is
  typed, not when it starts, so after Esc it runs with no new hook and the record still names the interrupted turn.
  `claude-sdk` handles this case since SYRD-1139. The board holds its own notices while a pane is busy, so this is
  type-ahead by a person, a Director's direct message, or a notice that raced the turn's start.
* **A person typing during a self-started turn.** The record names their prompt at once, so if that happens during the
  stop, before the listener's next pass, the self-started turn is not interrupted.
* **A full screen of interrupts.** The board knows an interrupted turn is over by one more `Interrupted` line on the
  visible screen (unchanged, SYRD-756). Where old lines scroll off as fast as new ones arrive, the count can stay the
  same; a 20-row pane would need about five such turns in one stop.
* **Codex and agy** were not checked.

## Tests

* `tests/claude_real_cli_stop_test.py`: Claude Code itself, the installed hooks, a real board, the listener's
  `work_pause.run`. Commands that ended before the stop, one that ends during it, one that ends during a turn typed
  during it, and ones whose news joins a typed turn (also a queued prompt's). Needs Claude Code on the host
  (`tests/sweep_requirements.py`).
* `tests/work_pause_test.py`: what the hook records for each prompt, and the pause's cases for the two new sources.
