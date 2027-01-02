# Changing a role's agent runtime

`switchyard set-role-runtime <project> <role> --cli <runtime>` moves an existing
role from one agent CLI to another. It is a Director command and needs no root:
the board authorizes the workflow change by caller role, and everything else it
touches belongs to the project owner.

A commercial project uses no Chinese provider, no host that passes requests on to other operators without enforceable
host restriction (such as OpenRouter without `provider_routing.only`, Nous Portal, Hugging Face, Chutes, Venice,
Perplexity, Together AI, DeepInfra, Fireworks's global endpoint, or AI21), and no host that is not known: such a
`--cli`, endpoint or `--model` is refused, as is such a fallback or complexity level. Only the User changes that setting
([the commercial setting](syrd-1092-commercial-setting.md)). Nor does it use an account that is trained on, or that the
User has not confirmed is not ([the training check](syrd-1097-training-check.md)).

```bash
switchyard set-role-runtime syrd audit --cli agy --dry-run   # every check, no change
switchyard set-role-runtime syrd audit --cli agy
switchyard set-role-runtime syrd audit --cli agy --force --reason "provider outage"
switchyard set-role-runtime syrd researcher --cli agy --model gemini-4-neon-high   # a model, durably
```

It is also the one command that changes a role's model (`--model`) or effort
(`--effort`) durably, for every kind of role: implementers, Audit, and detached
roles such as the Researcher, Librarian and Router. It writes every place the
role's runtime, model and effort are recorded, so the choice lasts across
restarts, reboots, upgrades and a tenant made again with `switchyard new
--from`, and nothing is edited by hand. `--dry-run` names each of those files
and fields before anything changes (SYRD-899).

At a terminal with neither `--cli` nor `--model` it shows one numbered list of
each distinct model (Claude -> Claude Code, GPT -> Codex, Gemini -> Antigravity,
Hermes's own default and the release's Hermes models (now Qwen4 Max,
`qwen/qwen4-max`) -> Hermes), and the model chosen decides the runtime;
Antigravity models delay-select their effort level at the effort stage. To put a
role on a harness the list does not show - the monthly API credits
(`claude-sdk`), GLM through Claude Code (`claude-glm`) or GitHub Copilot
(`copilot`) - pass `--cli` to `switchyard set-role-runtime` or `switchyard
add-role`. `switchyard new` does not offer them. Both offer keeping the current one
([the model list](syrd-1096-model-list.md)). With `--effort` and neither, the role keeps its runtime and model and
nothing is asked.

## Where an agy role compacts its conversation

agy sends the whole conversation on every call, and by itself compacts only at
about 510K tokens, which drains the Gemini quota on cached re-reads. An agy role
is therefore started with `AGY_CLI_AUTO_COMPACT_OVERRIDE=200K`, and its own
limit is set with:

```bash
switchyard set-role-runtime syrd main --compact-at 150K   # a token count, K, M, or a percentage
switchyard set-role-runtime syrd main --compact-at ''     # back to the default, 200K
```

A percentage is of the model's whole window, about 1M for Gemini Neon, so `15%`
is about 157K and `80%` about 839K, later than agy's own 510K.

`--cli` is not needed: the role keeps its runtime. The value is the launcher
entry's `compact_at`, so it lasts across restarts and upgrades, and it stays on
the entry while the role runs another runtime. It is taken for a role that runs
agy, or reaches it through a fallback the board declares (listed or ranked), and
refused for any other.

On a role that runs agy, a change restarts it as an effort change does: its
recorded conversation is not resumed, and a working role is refused without
`--force --reason`. On a role that does not, the value is only recorded, its
pane is left as it is, and agy reads it when the role next starts on it.

The pane command sets the variable itself, so it wins over one the project
account's tmux server or shell files still carry. A role that was already
running when its release changed takes the limit at its next start
(`switchyard restart-role`). `/context` in the pane shows the threshold in force.

## What each role's agy has used

`switchyard status <project>` lists, per role, the model calls, new input,
cached input and output agy recorded in the current weekly quota period
(`--json`: `agy_token_use`). agy draws Gemini models and Claude and GPT models
from separate quotas with their own resets, so each has its own table and start.
It reads agy's own conversation databases under the project account, read-only,
and attributes each conversation to the role whose worktree it was opened in;
roles sharing a worktree are shown together, and conversations opened anywhere
else as `(other directories)`. The periods come from `agy usage`; where it does
not answer, the last seven days are shown and said so. Run by another account,
for a project with a role on agy or falling back to it, it says to ask as the
owner.

## Why it is one command

Changing a role by hand means editing generated JSON, applying a workflow
change, restarting one worker, and putting its display slot back — four steps
that fail independently. The failure that prompted this is the quiet one: a
display slot's proxy is an attach to a worker session, so when that session is
replaced the proxy's session-closed hook parks it on a recovery message and
nothing re-attaches it. The replacement worker runs perfectly well behind a
blank pane, and every other signal says the change succeeded.

## What it does, in order

Nothing is written until everything that can be checked has been:

1. The role exists, is one the launcher starts, and the requested runtime is
   supported. Switching to the runtime already configured is reported as
   nothing to do, not an error. It still brings into line any tenant copy left
   naming something else: the launcher's copies of the board's declaration
   (SYRD-558) and the project artifact's record of the role (step 6). It
   rewrites only what differs, restarts nothing, and names each file it
   repaired; an artifact already in line is left alone.
2. The new runtime could actually start, using the launcher's own first-run
   checks: installed, signed in when it uses a hosted provider, and trusting the
   role's worktree when that runtime requires it. A `--local-qwen` profile signs
   in to nothing, so that switch checks the owner's Hermes install but no hosted
   authentication. A runtime that passes here is one the launcher would also
   accept.
3. The role is not mid-turn. This is the launcher's activity gate, which fails
   closed: a live session whose hooks have written no state reads as busy,
   because the alternative is ending a turn on the strength of an absent
   record. `--force` requires `--reason`, which is recorded with the change.
   A role switching itself is mid-turn by definition, so its own turn does not
   count and `--force` is not needed (see "A role that switches itself").
4. The board validates the proposed workflow document without applying it.

Then, journalling each step so it can be undone in reverse:

5. Apply the workflow document, at the revision the preflight read, so a
   concurrent change is refused rather than overwritten.
6. Point the launcher config at the new runtime. Resume settings are rewritten
   from the new runtime's defaults, because a resume flag belonging to the old
   CLI would be handed to one that cannot read it. The same write records the
   role's runtime, model and effort in the project artifact,
   `.switchyard/<project>.project.json`, wherever it records the role, on every
   tenant, workflow-driven or not:
   - the Researcher's `project.research` (stage `researcher`), the Librarian's
     `project.documentation` (gate `librarian`) and Router's `project.router`
     (enabled);
   - `project.role_clis`, `project.role_models` and `project.role_efforts`,
     where they name the role, which covers implementers and Audit.

   They are written as the rewritten launcher entry has them. A setting the
   entry no longer carries leaves the role's block, and is an empty string in a
   table, which reads as the runtime's default: a Librarian moved to agy loses
   its effort. Every file is journalled before it is written, and the launcher
   config is written last, so an interrupted switch still reads as not made and
   the same command finishes it. Before SYRD-899 the switch left the artifact's
   record of the role alone, so the artifact kept the model the role was made
   with, and a tenant made again from it started on that model.
7. Stop the old session, set aside a resume record another runtime wrote — it
   belongs to the runtime being left behind (see "What becomes of the
   conversation") — wait until the stopped pane's process has really gone,
   and start the replacement. On a board that takes runtime registrations, the
   replacement counts as started only once the board's own record names it
   (see below). Then the worker is watched for 5 seconds (see "What counts as
   running").
8. **Only then**, reconnect every display slot mapped to that role. Reconnecting
   into the gap between stop and start attaches the proxy to nothing and parks
   it again for the same reason.

A detached role, or one no slot is showing, simply skips the last step; that is
reported as "no display slot showed it" rather than passed over in silence.

## What becomes of the conversation

The command says it, by session id, before anything changes and on `--dry-run`:

| change | the role's conversation |
|---|---|
| model, effort or compaction limit, same runtime | kept: the replacement resumes it on what was chosen |
| another runtime | set aside and kept for its return; the role starts fresh |
| back to a runtime it ran before | the conversation it left there (SYRD-622) |
| any change of a Hermes role | fresh |

A role that starts fresh for each ticket keeps its record, and its ticket decides
as at any start. Until SYRD-1086 a new model on the same runtime also started
fresh, and only the launch log hinted at it. The time of the choice is recorded
with it (`model_selected_at`), so a conversation whose last turn ran the old
model is no reason for `switchyard start` to refuse the role.

## A role that switches itself

The Director may change its own model, effort or runtime from its own pane. The
command cannot end that pane and live to start it again, so it hands over to a
successor outside the pane, as `restart-role` does (SYRD-713). Whose pane it is
comes from the kernel, never from what the caller says.

1. Other work in the pane, such as a background command, refuses the switch,
   with or without `--force`: the pane's end would kill it.
2. The successor is armed, the tenant's files are written, and the replacement's
   start is checked against them. The board is written last. Any failure up to
   there undoes everything, and the pane is not ended. `--dry-run` refuses what
   the switch would, a recorded conversation that cannot be resumed included.
3. The command exits. The successor ends the pane, starts the role on what was
   chosen, watches it for the same 5 seconds, and reconnects its display slots.
   The outcome is in the pane-state directory's `<role>.successor.json`.

If the role does not come up in three starts:

- **only its model or effort changed:** the files are put back, and the role
  starts as it was, in its conversation. The record says why (`switch_undone`);
- **its runtime changed:** the board already declares the new runtime, and only
  the Director that was just ended may change that. The role is reported
  stopped, with the command that starts it (`switchyard recover-display
  <project>` for the Director), and the User is told of a stopped Director as
  after any failed self-restart.

## A switch that was cut off

A switch dies with the pane it runs in. Its journal names what was asked for and
the process doing it; once that process is gone, the switch is finished from it:

- **`switchyard start`** settles it before it starts any role. Where the board
  declares the runtime asked for, the tenant's files follow it and the role
  starts on it. Where the board was never told, what the switch wrote is put
  back: this role's part, and nothing written there since. Run as root, it has the
  project's account do this; if that fails it says so and names the journal.
- **`switchyard restart-role` and `recover-display`** bring the role back on what
  is configured, and end the journal.
- **The same `set-role-runtime` again** restarts a role still running what it ran
  before, and starts one the switch had stopped.

Each says which it was. A switch is *finished* only when the role is configured as
it asked; one that was undone, or overtaken by a later choice, is said to be that,
and only its journal goes.

A second switch of a role is refused while the first is still in flight.

## Handing the board registration over

On a process-authority board, a role's pane registers itself before its CLI
starts, and the board refuses that registration while the role's recorded
holder is still a live process ("role main is held by a live pane"). Stopping a
session with `tmux kill-session` only hangs the pane up; its process can take a
few seconds to leave. Starting the replacement straight away therefore lost the
race every time: the new pane was refused, closed about 47 ms later, and the
command reported a switch that left the role unregistered (SYRD-559).

So the switch:

- notes who holds the role before it stops anything: the pane's root process,
  which is what a pane registers as, and the board's own record of the holder,
  read before the workflow changes (afterwards the board no longer shows a row
  for the old runtime, though its refusal still counts it);
- after the stop, waits up to 15 seconds for those processes to exit, then sends
  SIGTERM and waits 5 more, then SIGKILL and 3 more. Signals go through a pidfd
  checked against the process's start time, so a reused pid is never hit;
- starts the replacement only once none is left. A holder that outlives all
  three steps stops the switch with nothing new started, naming the pid;
- after the start, waits up to 30 seconds for the board's runtime assignment to
  name the new pane's own process. A pane that closes first is reported at once,
  with its registrar's refusal as the place to look; a row naming any other
  process is not accepted.

Any of these failures undoes the switch like any other. The undo restarts the
previous runtime the same way, waiting both for the attempt it stops and for an
original pane that never left.

## What counts as running

A start that returned, or a tmux session that exists, says nothing about the
worker: on otto a Hermes switch reported "restarted its session; reconnected
slot 5" while `switchyard present otto list` showed `worker=missing`, because
Hermes registered and then exited at once on an argument it did not accept
(SYRD-560). So the switch is reported only once, throughout a 5-second settle
window after the start, the worker is observed:

- with its session still there and its pane not dead;
- running the declared provider: the pane's process tree, or tmux's own
  `#{pane_current_command}` where tmux gives no pid, names it. A pane running
  another program is reported by what it runs ("runs codex, not claude"), and
  one whose processes cannot be read is reported as unreadable, never as fine;
- still holding the role's board registration, where the board takes them;
- and, after the reconnection in step 8, shown in every reconnected slot as
  `switchyard present <project> list` reads it: that role, `connected`, its
  worker `live`.

Anything else fails the switch, which is then undone like any other failure,
restoring and re-verifying the previous runtime the same way. The reason names
what was observed and how to act on it: the provider command the pane ran,
to start by hand in the role's directory and read its own error, or, for a
slot, the exact `switchyard present <project> show <role> --slot <n>` that puts
the role back.

## A role that is not running

It stays not running. Changing a runtime is a configuration change, and starting
a role nobody asked to start would alter the running shape of the team as a side
effect; an operator who wants it up launches the project, and it comes up under
the new runtime when they do. The command says so — "it was not running, and
will start as `<runtime>` at the next launch" — because that is a different fact
from "nothing happened" to someone deciding what to do next.

A resume record from another runtime is set aside even then. It belongs to the
runtime being left behind, and a stopped role that kept it would hand the old
CLI's session id to a new CLI that cannot read it at the next launch.

Steps 7 and 8 are therefore skipped: there is no session to replace, and nothing
for a slot to reconnect to.

## A Director held by a provider safety hold

When a safety refusal holds the Director's own provider account, the Director cannot change its own runtime, and
nothing may act as it. The operator replaces it instead: `pkexec switchyard rebind-director <project> --cli <runtime>
--hold N --reason-file PATH`, previewed and then applied with `--apply --expect <digest>`. It stops the held session,
rebinds the declared runtime through the database owner (as `rebind-workflow-panes` does), writes the projection,
and starts a fresh Director that is handed the board's recovery packet. Unlike this command's rollback, its undo never
restarts the previous runtime: that is the held account, so the Director is left stopped and work paused. See
[SYRD-738](syrd-738-director-rebind.md).

## A model repair while the Director is down

The launch gate stops every role while one is configured for a model its
owner's account does not offer, and prints this command as the repair. The
Director is one of the roles it stopped, so root may run that repair as well:
the operator's own `switchyard set-role-runtime ...` crosses to root through
sudo, as it does for anyone who is not the project's owner. Root may change the
role's model and nothing else, to one the owner's own account lists (or `''`
for the runtime's default), while neither the Director nor that role has a
session, and the board is not written. See
[SYRD-593](syrd-593-stopped-project-model-repair.md).

## Hermes on a free OpenRouter model

A Hermes role whose model ends in `:free` runs behind a proxy of its own: it can reach that model only, never a paid one,
and is held when the account's free requests for the day are used up. See
[Free OpenRouter models through Hermes](openrouter-free-models.md). A Hermes role given no model takes the account's default
when that is free, and otherwise needs a yes to the cost ([there](openrouter-free-models.md#a-role-with-no-model-of-its-own)).

## Hermes on the local model service

`--local-qwen` puts a role on Hermes against the host's local model service, as
the service's own record pins it: exact model, loopback endpoint, server,
revisions, quantization and context. Run it again to re-pin. `--no-local-qwen
--model <hosted model>` takes the role off the service, and moving the role to
another runtime removes the profile as well. A local role's model is not checked
against the owner's hosted catalog: the service serves it, and the role's pane
checks that before Hermes starts. The owner needs Hermes installed, but needs no
hosted key and no `hermes model` setup for this switch; switching to hosted
Hermes still requires the owner to be signed in. See
[SYRD-692](syrd-692-hermes-local-profile.md).

Choose it for one implementer-class role doing small bounded tasks, in a session the operator starts and
attends. Never choose it for the Director, Audit, Librarian or Inspector, nor for more than one role per host
(SYRD-693; [Local model service](local-model-service.md#running-a-role-on-it-syrd-693)).

## When something fails

Every applied step is undone and the command says the switch was undone. The
undo is not a strict reverse: the workflow document, then the launcher config
and the project artifact (byte for byte), go back first, and only then is the
worker restarted, because restarting it while the config still named the new
runtime would bring the role back up under the CLI that just failed to start.

Stopping the worker is journalled the moment it happens rather than after the
replacement starts. A stop recorded only on success is invisible to the undo if
the start then fails, which leaves the role down while the command reports a
clean rollback — the same class of silent failure this command exists to
prevent. A rollback is only called clean once the previous session is proven
live again, and, where the board takes registrations, registered again. If the undo cannot finish, the command says so explicitly, names what is
still wrong, and leaves the journal in place:

```
.../role-runtime-<role>.journal.json
```

That file holds the previous runtime, the previous workflow document and its
revision, the previous launcher config and every other tenant file the switch
rewrites, the project artifact among them, and which steps were applied —
enough to finish the repair by hand. It is deleted on success and on a clean rollback. One that
stays belongs to a switch that is running, that was cut off (see "A switch that was cut off"), or
whose undo did not finish; `recovery` in it then says what to do.

## What it records

The result distinguishes configured state from live state: whether the runtime
changed, and whether a live session was actually replaced. A role that was not
running is reconfigured without claiming its session was restarted.

## Previews and the board's locks

Step 4's preview, and every later workflow apply, runs the board's
`apply_declared_workflow` in full and then rolls it back. That function rebuilds
the stage graph and alters constraints on `tickets`, so even a preview takes
`AccessExclusiveLock` on `workflow_stages` and `tickets` for the moment it runs.
On MEFP (SYRD-572) this went wrong two ways, and nothing had a timeout to end
either:

- concurrent previews deadlocked: each read the serial reservations, holding a
  share lock on `tickets`, before reaching the workflow's advisory lock;
- a ticket read held `tickets` and then, on a second connection, waited for
  `workflow_stages`, which a preview held while it queued for `tickets`.
  PostgreSQL saw only a session idle in a transaction, and every later reader
  queued behind the preview for fifteen minutes.

So, on the board (`scripts/ticket_board/workflow_locking.py`):

- an apply or preview takes the workflow advisory lock first, before anything
  holds a share lock, and waits at most 30 seconds for another one to finish;
  that wait blocks no reader;
- its table locks are waited for at most 5 seconds, because readers queue behind
  a pending exclusive request; the whole statement is bounded at 60 seconds;
- a wait that runs out or a detected deadlock rolls back, which changes nothing,
  and the apply is tried up to 3 times in all; then the command is refused with
  "nothing was changed. Retry once they finish";
- a ticket read takes `workflow_stages` before `tickets`, on its own connection
  and transaction, so a read and an apply always lock in the same order.

## If a board's ticket reads hang anyway

Symptom: `/api/workflow` and `/api/runtime-assignments` answer at once while
`/api/board` and ticket reads time out. Do not restart PostgreSQL, kill processes
or edit tickets. As `postgres`, with your own short timeouts so your session can
never join the queue (`SET statement_timeout='5s'; SET lock_timeout='3s';`):

1. Find the wedge, read-only:

   ```sql
   SELECT pid, state, now()-state_change AS age, backend_xid, wait_event_type,
          pg_blocking_pids(pid) AS blocked_by, left(query, 80)
   FROM pg_stat_activity WHERE datname = '<project>_ticket_board' ORDER BY xact_start;
   ```

   The pattern is one `SELECT ticket_board.apply_declared_workflow(...)` waiting
   on `Lock`, blocked by a `ticket_board_service` session that is `idle in
   transaction`, with everything else waiting behind the apply.
2. Require that blocker's `backend_xid` to be empty: it has written nothing.
   Record before-state: the workflow revision and an `md5` of its document, the
   role definitions, and the runtime assignments.
3. `SELECT pg_cancel_backend(<apply pid>);`. A preview rolls back by design and a
   real apply that has not committed changes nothing, so cancelling it discards
   exactly that. Confirm `SELECT txid_status(<its backend_xid>)` is `aborted`.
   Terminate it only if it still holds `AccessExclusiveLock` ten seconds later.
4. Waiters should drop to 0 and `/api/board` should answer. The idle reader
   usually ends by itself here (its request was waiting on the apply). If it is
   still the same backend (same `backend_start`), still idle in a transaction
   and still without a `backend_xid`, `SELECT pg_terminate_backend(<its pid>);`.
5. Compare after-state with before, plus a ticket and comment count and `md5`.

This is the procedure that recovered MEFP on 2026-10-07: the apply's transaction
was aborted, the reader ended on its own, and every record matched before and
after.

## Ranked provider fallbacks

When an ephemeral role hits a provider quota hold, it can either walk an
explicit list of `{runtime, model}` fallbacks or use **ranked fallbacks**
(SYRD-1039). Ranked fallbacks pick the next unheld provider from a single
project-level order and resolve the model and effort for that provider from the
project's complexity level table (SYRD-1036).

### What the ranking means

- **`provider_ranking`** (top-level workflow field): an ordered, non-empty array
  of distinct known provider IDs from `claude`, `agy-gemini`, `codex`, and
  `agy-claude`. When omitted, the default order is
  `["claude", "agy-gemini", "codex", "agy-claude"]`.
- **`"fallbacks": "ranked"`** (on an ephemeral role): walk `provider_ranking` in
  order, skipping the currently held provider, and switch to the first unheld
  provider that has an available model at the role's fallback level.
- **`"fallbacks": {"mode": "ranked", "exclude": [...], "entries": [...]}`**:
  same ranked walk, omitting any provider listed in `exclude` (each must be a
  known provider ID, no duplicates). Optional `entries` is a model-form list
  used only if no fallback level is available (for example, an unrated ticket).
- **`max_size`** (SYRD-1090): the largest ticket size a fallback takes, for a
  provider with a small daily allowance. In a ranked object it maps providers to
  sizes, `"max_size": {"agy-gemini": "small"}`; in an explicit list it is a field
  of the entry, `{"runtime": "agy", "model": "...", "max_size": "small"}`. A
  fallback too small for the ticket the role is working on, or for one with no
  size, is passed over. A role may set `max_size` for itself too. Only a role
  that implements may use any of these. The [Director
  guide](onboarding/switchyard-director-guide.md) says what the sizes mean.
- **Returning to primary**: if a role is already on a fallback that gets held
  and the ranked walk reaches the primary's own provider while it is free again,
  the listener restores the role to its primary on the primary's own model
  rather than recording the primary as `fallback 1`. A higher-ranked free
  provider is still taken first, and an excluded or unlisted primary is never
  reached this way.
- **The fallback's CLI must already trust the role's worktree** (SYRD-1126).
  Otherwise it would stop at its folder question in a pane nobody watches, so
  the switch is refused, the old pane is kept, and the Director is told which
  CLI to open where. Open each fallback CLI once in the worktree beforehand.

### Which level each kind of role uses

- **Ephemeral implementers** use the active (or reserved) ticket's **ticket
  complexity** (`1`, `2`, or `3`, reported as `level N from ticket complexity`).
  If the ticket is unrated, ranked resolution does not pick a level (and falls
  back to `entries` if any are declared).
- **Other ephemeral roles** (such as an ephemeral `audit`, `inspector`,
  `librarian`, `researcher`, or `planner`) use their role-level
  **`fallback_level`** (`1`, `2`, or `3`, reported as `level N from role
  level`). Only roles with `"ephemeral": true` and ranked fallbacks may set
  `fallback_level`; `validate` and `apply` refuse it on non-ephemeral roles.

### Cross-model review independence (demoted, never excluded)

At the moment of a switch, the listener checks the live model family on the
other side of the review boundary (the reviewer's live family when an
implementer switches; the implementer's live family when a reviewer switches).
Any provider in that family is **moved to the end of the ranking and tried
last, never excluded**. That keeps cross-model review independence whenever
another family is unheld, without stranding a role when only the same family is
available.

When a role does end up on a fallback of the other side's family, the Director
gets one **cross-model review flag** for that switch, about the ticket the role
is working on. It covers every ticket the role takes up while it stays on that
fallback. There is no flag when the role's usual model is of that family too. A
flag still waiting to be sent is kept while its ticket is the role's, or is in
review with that role's work and a review of the same family still to come or
under way. It is dropped once the ticket is reassigned or back with the
Director, once those reviews are over, or once the role has left that fallback.
A dropped flag told nobody, so it can be raised again. Each ticket still records
which model built it.

### How to change ranked fallbacks

Use `ticket-board-workflow` so the board, the project's launcher config /
`workflow.json`, and the rollback journal stay in sync (do not `POST
/api/workflow` directly). Run one supported command per step from the
Director's pane or host (with `$TICKET_BOARD_URL`, `$TICKET_BOARD_SOCKET`, and
`CONFIG` set to the project's launcher config):

1. Read the current workflow document and its revision:

   ```bash
   ticket-board-workflow show --board-url "$TICKET_BOARD_URL" > /tmp/workflow-show.json
   ```

2. Edit `provider_ranking` and an ephemeral implementer's `fallbacks` (here
   `main`), writing the updated document to `/tmp/workflow-doc.json`:

   ```bash
   python3 -c '
   import json
   w = json.load(open("/tmp/workflow-show.json"))
   doc = w["document"]
   doc["provider_ranking"] = ["claude", "agy-gemini", "codex", "agy-claude"]
   for role in doc["roles"]:
       if role.get("name") == "main":
           role["fallbacks"] = {"mode": "ranked", "exclude": ["agy-claude"]}
   json.dump(doc, open("/tmp/workflow-doc.json", "w"), indent=2)
   print("expected_revision:", w["revision"])
   '
   ```

   To configure a non-implementer role's `fallback_level`, the role **must be
   ephemeral** (`"ephemeral": true` in `doc["roles"]`; otherwise `validate` and
   `apply` refuse it):

   ```json
   {
     "name": "inspector",
     "ephemeral": true,
     "fallbacks": "ranked",
     "fallback_level": 3
   }
   ```

3. Validate the edited document against the project's launcher config:

   ```bash
   ticket-board-workflow validate --config "$CONFIG" --document /tmp/workflow-doc.json
   ```

4. Preview the change without writing (`<rev>` is the `expected_revision`
   printed in step 2):

   ```bash
   ticket-board-workflow apply --config "$CONFIG" --board-url "$TICKET_BOARD_URL" --socket "$TICKET_BOARD_SOCKET" --caller-role director --document /tmp/workflow-doc.json --expected-revision <rev> --dry-run
   ```

5. Apply the change:

   ```bash
   ticket-board-workflow apply --config "$CONFIG" --board-url "$TICKET_BOARD_URL" --socket "$TICKET_BOARD_SOCKET" --caller-role director --document /tmp/workflow-doc.json --expected-revision <rev>
   ```

   The tool saves a rollback journal beside the launcher config, named
   `workflow-before-<rev>.json` after the revision it replaced, and prints its
   path as `journal`. Keep it: it is how the change is undone.

   If there is nothing to change (the board already holds this document and the
   project's files match it), `apply` says so, writes nothing and saves no
   journal (`"changed": false`, `"journal": null`). If only the files were out
   of step, it repairs them and names that journal
   `workflow-before-<rev>-files.json` (then `-files-2`, and so on), so the next
   change keeps its usual name.

6. Confirm the live ranking and role fallback status:

   ```bash
   curl -sS "$TICKET_BOARD_URL/api/provider-fallbacks"
   ```

   From the host, `switchyard status` also displays each role's active provider,
   mode (`primary` or `fallback N`), and fallback level source.

To undo the change, roll back with the journal that step 5 saved (`<rev>` is the
same number; add `--dry-run` to preview):

```bash
ticket-board-workflow rollback --config "$CONFIG" --board-url "$TICKET_BOARD_URL" --socket "$TICKET_BOARD_SOCKET" --caller-role director --journal "$(dirname "$CONFIG")/workflow-before-<rev>.json"
```
