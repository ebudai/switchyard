# A session recovery restarts what the role runs now (SYRD-1131)

Two unattended recoveries replace a role's pane: the `agy` menu recovery (`scripts/agy_menu_recover.py`) and the
Claude Code background-session recovery (`scripts/claude_session_recover.py`). Both built the replacement from the
role's launcher entry, which names the role's own program. A role on a fallback was therefore moved off it while the
board still recorded it there: a Claude role stuck at agy's menu came back as Claude, on the account that had just run
out. An agy or Codex role on a Claude fallback was refused as "not a claude role" and never recovered.

## What the replacement is built from

`provider_fallback_switch.running_role` answers it, with the switch helper's own `override_role_config`:

| | from |
| --- | --- |
| program | `active_runtime` of the role in `GET /api/provider-fallbacks` |
| model, effort | the command line of the registered pane, which is what the board's listener health records |
| model, when there is no pane to read | the fallback's recorded model |
| billing | `active_billing` of the same record |

The pane's command line is read only when the board registered that process on that same program. A role on its own
program and setting is started from its entry, as before. So a level's model or effort is kept too, not only a
fallback's.

The effort of a fallback is in the board's table but not in that public answer. It is not needed there: the background
recovery always has a live pane to read, and `agy` takes no effort (its model id carries it).

The recovery writes nothing about the fallback, so the listener returns the role to its own program as it would have.

## When it does nothing

- The board does not say what the role runs: the pane is left alone and the listener retries.
- The menu recovery finds the role recorded on a program other than `agy`, or the background recovery on one that is
  not Claude.
- The launcher would refuse the replacement's start (`_start_refusal`, as the switch helper asks). A role rebuilt for
  a fallback takes a fresh session per ticket, so a conversation the board cannot name would otherwise be found only
  after the pane had ended.

`switchyard restart-role` builds its replacement the same way for a role on a fallback
([details](syrd-1184-restart-role-on-fallback.md)).

## Tests

`tests/recovery_on_fallback_live_test.py`: a real switch to an agy fallback on private tmux panes and a real board, the
menu recovery, and the listener's return to Claude; the background recovery and `running_role` over a made `/proc`.
