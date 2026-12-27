# SYRD-1193: a stop or a drain ends the turn a role's own scheduled prompt begins

## Measured

Claude Code 2.1.358, offline: a loopback Messages API, a private tmux server, the installed pane hooks.

* A scheduled prompt (`CronCreate`, `ScheduleWakeup`) does not fire while a turn runs, neither while it waits for the
  model nor while it runs a command. It gets a turn of its own, under a `prompt_id` of its own.
* The hook's input is that of a typed prompt. The transcript's `user` record under that `prompt_id` has
  `turnOrigin: "scheduled"`, written after the hook has run -- sometimes a moment after the turn's first API call.
  A typed prompt's record has `turnOrigin: "human"`.
* A prompt typed while a scheduled turn runs waits behind it, and runs the hook at once under the *scheduled* turn's
  `prompt_id`. No hook runs when it later starts.
* Interrupted before it has said anything, Claude Code puts a scheduled **command** (`/look`, `/loop ...`) back in
  the composer, whole, however long; a plain scheduled prompt it does not. With a person's text already in the
  composer it puts nothing back.
* In the transcript, the fire's `scheduled_task_fire` record keeps only the first 200 characters of the prompt. The
  `queue-operation` enqueue record beside it has it whole.
* Esc Esc clears a composer that holds text, however long. On an empty one it opens the rewind menu. Ctrl-U clears
  one row a press, and a burst of them is dropped. Ctrl-C clears it too, but presses add up toward exiting.
* The `claude-sdk` pane's Claude Code fires them too. Its pane marks the turn as one Claude Code began itself, as it
  does the news of a background command, and knows no prompt id for it.

## Change

* The pane hook records `turn_prompt` -- the prompt id and the transcript's path -- beside the turn's start, for
  `claude` and `claude-glm` prompts and for a `claude-sdk` turn of its own (transcript only). It is carried as
  `turn_started_at` is.
* `work_pause.scheduled_at` reads the mark. With a prompt id, that prompt's record; without one, the newest turn's
  record, if it was written no earlier than 10 s before the turn began. Not found means typed, and is asked again on
  the next pass; a found answer is remembered.
* **Stop:** a scheduled turn is interrupted whenever it began, like the other turns nobody typed.
* **Drain:** `work_pause.run` now looks in a drain too. It interrupts a turn only when its mark says scheduled and
  the mark's own time is after the drain began. The mark's time, not the record's `turn_started_at`: a prompt typed
  behind a scheduled turn that ran before the drain moves the latter, and that turn must finish. No notice is typed
  and no background command is reported in a drain.
* A prompt typed at the moment the scheduled turn is interrupted runs the hook under the same id. Every interrupt
  records the turn's prompt id -- also that of a turn running before the stop -- and there is no second one.
* A command put back in a `claude` or `claude-glm` composer is cleared (Esc Esc) in the pass that interrupts, so a
  resume cannot fall in between. Only after a scheduled turn, and only when the composer holds exactly (spaces and `>`
  aside, or the end of a long one) a prompt a schedule fired in this conversation -- any of them, since a second one
  can fire while the first still sits there. Anything else in the composer is left, as before.
* pgu1134: `note_work_pause_interrupt` records an interrupt in a drain too.

The resume is unchanged: an interrupted role is told once that work resumed, after a drain as after a stop.

A pane keeps the hook program it was installed with until the hooks are installed again, which an upgrade does. An
older one records no `turn_prompt`, so its turns count as typed.

## Not covered

* **A turn that ends before the listener's next pass** has already spent what it spends.
* **A resume before the composer is redrawn** (the pass looks for about 2 s) can still leave a command in it.
* **A prompt typed during a scheduled turn, in a `claude-sdk` pane,** names the record at once, so that turn is not
  interrupted. The same holds for self-started turns there (SYRD-1169).
* **The news of background work during a drain** still gets its turn: this ticket is about scheduled prompts, and a
  drain waits for background work anyway (SYRD-1179).
* The scheduled prompt itself stays scheduled. A repeating one fires again, and is interrupted again while the pause
  stands.
* **Codex and agy** were not checked.

## Tests

* `tests/claude_scheduled_prompt_pause_test.py`: Claude Code itself and a `claude-sdk` pane on the real SDK, a real
  board, the listener's `work_pause.run`, with prompts scheduled to fire each minute, plain and as commands, through
  the resume to a delivered notice (about eleven minutes).
* `tests/work_pause_scheduled_test.py`: what the hook records, reading the mark, the pause's decision, and clearing
  what was put back.
