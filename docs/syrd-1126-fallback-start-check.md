# SYRD-1126: a fallback switch checks for the right program, and an answered account ends its holds

## What happened

On 2026-12-24 Claude's weekly limit ran out and four roles were switched to their fallbacks (three to agy, one to
codex). All four replacements started. The board reported all four as failed, with "no replacement session is
running". Their window slots stayed detached, they had no pane state, their notices were requeued, and the board still
recorded them as being on their primary.

A role's launcher entry names its program twice: `cli`, and `live_commands`, the names the start check looks for. The
switch replaced `cli` in memory and kept `live_commands: ["claude"]`, so the check looked for `claude` in a pane
running agy, gave up, and every step after it was skipped.

## What changed

**The start check looks for the program that was started.** `override_role_config` sets `live_commands` with `cli`. The
other places that change a role's `cli` in memory (`live_role_runtime.py`, `role_runtime.py`, `workflow_launcher.py`,
`project_role_add.py`, `new_project_artifacts.py`) already set both.

**A failed start says what is left.** The switch helper looks for the replacement's session, ends it if it is alive,
and answers `replacement`:

| `replacement` | Meaning |
|---|---|
| `none` | no session was left |
| `ended` | a session was alive and was ended |
| `running` | a session is alive and could not be ended |

The Director's notice says exactly that. If the helper gave no answer (it timed out or crashed), the notice says a
replacement may be running. The session is ended rather than kept because its start was never confirmed: finishing the
remaining steps would record a pane that may not be the role's.

**An untrusted worktree refuses the switch.** agy, codex and Claude ask whether to trust a folder they have not opened
before. Switchyard does not answer that for the User, so a switch to such a CLI is refused before the old pane is
touched, and the Director is told which CLI to open where. A return to the primary is not checked. The ranked walk does
not try the next provider after this refusal.

**An answered turn ends the account's holds.** A hold now records the hash of the account that refused. When any
role's turn on that account ends normally, and began after the refusal, `end_provider_holds_on_account` (pgu1102) ends:
- every standing hold on the account, so waiting notices go out;
- every hold a fallback switch ended but that still barred the role's return to its primary. The role returns at its
  next fresh session, as usual.

The Director's turns count, although its pane is never held with the others. An idle role whose hold ends with no
notice waiting is told once to continue. These do not count:
- a turn begun before the newest refusal on the account;
- a turn the provider refused, or one of a process that is not the registered one;
- a turn by another model family, when the limit is one family's own (`seven_day_opus`, for example).

**Another CLI in the same pane changes none of this.** A `claude -p` run from a role's shell tool announces its session
through the pane's own hook, and that record stands as the pane's latest SessionStart until the next one. So:
- an answered turn is taken from the turn's own end record, which names the account and the process;
- the pane's session is the newest of its session start, turn end and failure, not only the session start;
- a hold ends as `new_session` only for a session that showed after the refusal. Before this, a role that ran
  `claude -p` in the turn that was refused lost its hold as soon as the idle prompt replaced the failure record;
- a hold is shared by the account it recorded, with roles whose own current session has named that account.

## Limits

- Only Claude's transcripts name the account. Codex and agy holds still end on the role's own turn, at the reset, or by
  a Director's clear.
- A hold recorded before pgu1102 names no account: it ends as it did before, and is not shared with more roles.
- If a CLI is started in the background of a held role's pane after the refusal, its session still ends that hold. The
  role is then tried once, and held again if the provider still refuses.

## Tests

- `tests/provider_fallback_live_start_test.py`: the launcher's own start and check on a private tmux server, with
  stand-in provider programs, a production-built board and the listener's own pass and delivery. Claude to agy and to
  codex and back, the failed starts, and the untrusted worktree. On main both switches fail as they did on syrd.
- `tests/provider_account_answered_test.py`: SYRD-735's rig, with the real hook program.
