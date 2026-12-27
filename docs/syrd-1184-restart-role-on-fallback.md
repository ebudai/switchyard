# SYRD-1184: `restart-role` for a role on a fallback

On 2026-12-25 main was idle on its fallback (`claude`); its own runtime is `claude-sdk`. `switchyard restart-role syrd
main` answered "live pane command does not match configured CLI; rerun with --force to override", and ended nothing.
`restart-role` has no `--force`. It built the replacement from the role's launcher entry, which names the role's own
program, so the launcher compared the pane with that and not with the fallback the board records.

## What it does now

- A role the board records on a fallback is restarted on it: the program, model and effort its pane runs, the
  fallback's billing, and the conversation the role's rules give a restart. It is built by
  `provider_fallback_switch.running_role`, as the recoveries are (SYRD-1131). The board goes on recording the fallback,
  and the role goes back to its own provider when the listener takes it back, as before.
- A role whose pane is gone is started on its fallback, with the effort the switch recorded when it put it there
  (`active_effort` in `GET /api/provider-fallbacks`). That holds for a listed, a ranked and an `entries` declaration.
- A role the board records on no fallback, or whose pane has registered the role's own program since, is built from its
  launcher entry, as before.
- A live pane must run that fallback or the role's own program. Otherwise it is refused before anything is ended, the
  refusal naming both (or saying the board records no fallback). A backgrounded Claude Code session is exempt: this
  command is its recovery.
- A role the launcher would not start again is refused before anything is ended, with the launcher's reason: it starts
  fresh on each ticket, the ticket handed to it has no recorded conversation, and a fresh start would erase it
  (SYRD-1155). This holds on a fallback, where every role starts that way, and for such a role on its own program.
- The launcher's own refusal mentions `--force` only to `pane reload`, which has it.
- `set-commercial <project> yes` names `restart-role` for a role on a Hermes fallback, and says "refused until the role
  fits" by the fallback's model.

## `--dry-run`

It made no comparison: it said "would restart" for a pane the real run then refused. It now says what the run would do,
including the fallback the role would restart on, and refuses what the run would refuse.

## `start`

- **After a reboot** there is no session to compare, so each role starts on its launcher entry's program, also one the
  board records on a fallback. The listener then ends the fallback's record (`external_runtime_change`). The role's
  quota hold ended when it was switched, so it stays on its own provider until that provider refuses a turn again.
  `restart-role` run before any `start`, with the board up, starts the fallback instead.
- **With the panes up**, `start` does compare each pane with the launcher entry. A pane on a fallback of another runtime
  is counted as not running: its session is left alone, but its worktree is prepared as a stopped role's (a clean one is
  refreshed, one with changes is kept). This ticket does not change that.

## Limits

- A role that runs another CLI because of a complexity level's model, with no fallback recorded, is still refused.

## Tests

`tests/restart_role_on_fallback_live_test.py`: the listener's own switch on private tmux panes and a real board, stand-in
CLIs, for claude-sdk to claude, claude to agy and agy to claude; then `restart-role`, its dry run and the return. Also a
role on its own program, a pane that runs neither, a pane that is gone, a ticket with no recorded conversation, and the
start after a reboot.
