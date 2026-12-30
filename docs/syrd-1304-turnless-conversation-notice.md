# SYRD-1304: a conversation no turn began in is nothing lost, and a restart says what it did

## What went wrong

On 2026-12-29 `switchyard restart-role syrd inspector` reported that inspector "started a fresh conversation at its
launch instead of resuming f8ba6a94 ... (preflight_refused)", and that its last conversation "is still where the
provider keeps it". Inspector had never had a conversation. Claude Code writes a conversation's file only with its
first message, so a pane that never took a turn leaves a session id with no file behind. The resume preflight found no
file and refused it, and `fresh_start_note.noted` reported every refused resume to the Director.

The restart's own last line said the conversation "resumes where its rules keep it", which was not so either: the
launch had already started fresh.

## The rule now

1. **A refused resume is not reported only when the record shows the conversation never had a turn.** Everything
   else, "not known" included, is reported as before.
   - `ticket-board-pane-idle-hook` marks a conversation its provider has just opened: an empty file
     `turnless-conversations/<session id>` in the role's session store. It is made only with the first
     `conversation-owners` claim, so a conversation seen before is never marked again.
   - The hook removes the mark at the first sign of a turn: a `busy` or `blocked` write, or a turn's end
     (`Stop`, `StopFailure`, `PostInvocation`, `agentStop`, `post_llm_call`). It removes it for both the pane's
     recorded conversation and the one the event names.
   - `never_had_a_turn` in `scripts/fresh_start_note.py` asks only whether the mark stands.
   - Not marked: a conversation the launcher resumed (agy names no source on its SessionStart, resumed or not), and a
     Copilot one (its `sessionStart` comes with its first prompt, SYRD-1201). Hermes names no source either and is not
     marked.
2. **Every other reported start is unchanged:** `resume_failed`, `agy_switch_refused`, the `foreign_*` refusals and the
   record that went missing (`no_record`) still reach the Director.
3. **The notice says only what is true.** The fresh-start sentence now ends "Its earlier context is not in that pane:
   nothing was resumed." The claim that the conversation is still where the provider keeps it is gone
   (`pgu1173_syrd1304_turnless_fresh_start.sql`; `schema.sql` carries the same function).
4. **The restart's last line says what the start did.** `start_outcome` in `scripts/role_restart.py` reads the
   launcher's own decision for this restart (entries written by the launcher at or after the restart began):
   "it resumed its recorded conversation (X)", "it started a fresh conversation; X was not resumed", or "no start
   decision was recorded for it". The dry run and the own-pane message say the conversation is what the start
   *tries* to resume, not what it will do.

## Why a mark, not the pane's record

The first attempt (d4eed8a6, returned by Audit) compared the pane record's latest turn with its latest SessionStart.
The record keeps only the latest of each, so a resume, a compaction, a `claude -p` run from the role's shell, or the
listener's own write, each made a conversation with turns read as one without, and its loss went unsaid. "No turn
after the latest SessionStart" is not "no turn was ever begun".

The mark is kept with the conversation, and none of those touch it. It fails towards telling: without the file the
answer is "not known", and the Director is told.

## Known limits

- A conversation opened before the hooks kept the mark has none. A turnless one of those is reported once more, at its
  first refused resume; the conversation that replaces it is marked.
- A Codex, agy, Hermes or Copilot conversation that is recorded only when its first prompt comes is never turnless in
  the sense of this ticket. When each records its session was not measured here.
- After a rollback to hooks that do not remove marks, a mark made before it could outlive a turn taken during it.
- The mark is local to the host. The board is not asked.
- `schema.sql`'s copy of `note_fresh_start` is pinned to its migration by `schema_function_drift.assert_no_drift`,
  which `tests/fresh_start_report_test.py` now calls. Before this ticket no suite pinned it.

## Tests

- `tests/fresh_start_turn_record_test.py` (new): the real hook, run as each runtime runs it. Opened and unused; a
  compaction, a resume, an idle prompt and another process's SessionStart on an unused one; a turn followed by a
  resume, a compaction or a `claude -p`; a conversation never seen; each sign of a turn; a claude-sdk pane, which
  passes its session id on every call. Then the last line's outcome.
- `tests/fresh_start_report_test.py` (SYRD-950): a role restarted twice with no message between says nothing; the same
  missing file after a turn is noted; end to end on the live rig; the board's words end "nothing was resumed."; the
  drift pin.
- `tests/role_restart_test.py`: the success line says resumed or started fresh, from the launcher's decision for the
  restart.
