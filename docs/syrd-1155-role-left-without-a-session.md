# SYRD-1155: a role is not left without a session when its provider runs out

## What happened

On 2026-12-24 Claude's 5-hour limit ran out. Three implementers were moved to a fallback, and seconds later the model
switch for their ticket ended the new pane and "exited 1". They had no session for up to 53 minutes, until a person ran
`switchyard restart-role`.

| Role | Fallback switch | Second switch, which failed |
|---|---|---|
| main (level 3) | to agy `gemini-4-neon-medium` | back to claude, the provider that was held |
| app (level 2) | to agy `gemini-4-neon-low` | to agy `claude-sonnet-5-5-high` |
| ops (level 3) | to agy `gemini-4-neon-low` | to agy `gemini-4-neon-medium` |

There were three causes:

1. **The start was refused.** agy records a conversation only at its first turn, so a pane that had just been started had
   none. The launcher will not start a role fresh while it holds an active ticket and no session is recorded, because that
   could throw work away. It said so on stderr, which nobody read.
2. **The second switch was planned from an old record** (main, app). The new pane was registered a few seconds before the
   board recorded the switch, and in between the ticket's model was chosen for the setting the role had just left.
3. **The fallback's level came from another ticket** (ops): the lowest-numbered one the role had, not its active one.

## What changed

**One place decides.** The fallback's level is that of the role's active ticket. A model chosen with the fallback for that
level is kept, not looked up again. While a role is being switched, its notices wait until the switch is recorded. No
model switch goes to a provider that is held: the ticket stays on the running model, and the reason is recorded.

**A pane that has had no turn starts fresh**, as does a role that moves to another provider: there is no conversation to
lose. For a model switch on a pane that has had one, the launcher's refusal is looked for before the old pane is ended, so
the role keeps running.

**The notice carries the launcher's words**, and so does the listener's log.

**The board starts a role again** when a switch left it without a session (`role_session_loss.py`, table
`role_session_losses`):

| Try | When | On |
|---|---|---|
| 1 | at once | the setting the switch was for or, after a failed model switch, the fallback the role is recorded on; passed over if that provider is held |
| 2 | when a hold ends | the primary or, if it is free first, the fallback the failed switch was leaving |

The Director is told of each try that fails; after the second the board stops and names the `restart-role` command.
A refusal is not a start, so it never uses up the last try. What passes by itself (the board does not answer, another
restart is in flight, a session somebody just started) is asked again every 30 seconds and nobody is told. What a person
has to settle (a CLI that was not told to trust the worktree, the model policy) is told once and asked again every 5
minutes.

Nothing is started while work is paused or drained, or while the project is stopped. The helper asks that again once the
pane is up, and ends the pane if `switchyard stop` came in between. A role that somebody stopped stays stopped. If a person starts the role first, the board leaves it at that. The record is in the database, so a listener
restart loses nothing already recorded.

**A long outage no longer stops the listener.** The wait before a notice's next try was computed as a power that stops
fitting a float after 1024 tries, which is three and a half days of a role being down. It is bounded now.

## Limits

- A stop that comes during a provider or model switch, rather than during one of these restarts, is not looked for: the
  replacement can come up in the stopped project, as before this change.
- A listener that is restarted while a switch is running loses that switch's result, and with it the record that the role
  has no session.
- Fallbacks declared as a list have no level of their own, so the level table may still change their model once.
