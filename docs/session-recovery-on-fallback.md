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
| effort, when there is no pane to read | `active_effort`: what the switch recorded it started with (SYRD-1184) |
| billing | `active_billing` of the same record |

The pane's command line is read only when the board registered that process on that same program. A role on its own
program and setting is started from its entry, as before. So a level's model or effort is kept too, not only a
fallback's.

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

`switchyard start` counts a role on a fallback as running by the same rule (SYRD-1203): the pane may run the fallback
the board records, or the role's own program. It leaves that pane and worktree as they are, and does not restart it
over provider state; `restart-role` does that. Until SYRD-1203, a role on a fallback of another runtime was taken for a
stopped one, and `start` refreshed its worktree under the live agent.

`start` reads the board's records once for all roles (SYRD-1208). When the board does not answer, or answers only in
part, `start` does not restart a live pane over provider state (SYRD-1215): a role on a fallback of its own program looks
like one on its own setting. It leaves the pane and its worktree as they are and names the role, both for a pane over
older provider state and for one that does not run its role's own program. When the board answers again, run
`switchyard start` again, or `switchyard restart-role` to replace the pane. A role with no session, or only a dead pane,
is prepared and started as before. A project with `role_state_isolation` refuses to start at all while its board's socket
does not answer.

`tests/start_on_fallback_live_test.py` runs `start` against such a role on real panes and worktrees.

The worker pool observes a worker by the same rule (SYRD-1209), so `worker-pool start` and `switchyard ephemeral` find a
worker on its fallback running. When the board does not answer and the pane does not run the worker's own program, the
worker is `unknown` and nothing is started over it. Until SYRD-1209 it read "not running" its own program and the advice
was `worker-pool restart`.

`worker-pool restart` starts a worker again as `restart-role` does (SYRD-1217): on the fallback the board records, or on
its own program. The board's record of the fallback stays. When the board does not say, or the fallback could not
start, nothing is stopped and the output says why. A fallback is started only by the project owner's account.
`worker-pool start` of a stopped worker still starts its own program. `worker-pool status` names a waiting question
with the program the pane runs; when the board does not answer it names the launcher entry's.

`switchyard upgrade` still matches a pane against the launcher entry alone, and does no harm by it. A role on a fallback
is left out of the provider-state record the upgrade finishes, which `start` does not need for it, and the identity probe
is read only for roles with their own accounts, which the upgrade has removed by then.

`tests/upgrade_and_pool_on_fallback_live_test.py` shows both on real panes.

## Tests

`tests/recovery_on_fallback_live_test.py`: a real switch to an agy fallback on private tmux panes and a real board, the
menu recovery, and the listener's return to Claude; the background recovery and `running_role` over a made `/proc`.
