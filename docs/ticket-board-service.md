# Ticket Board Service

This guide covers the current generic board deployment path and retained PGU
compatibility. Literal `pgu`, `agent`, port `8770` and
`/home/agent/pgu-ticketboard-live` values below describe that legacy tenant;
they are not defaults for a new project. New tenants take their service,
database, socket, port and release paths from their registered project
artifacts and normally run as children of the board supervisor.

A tenant can instead have its board run by the host board supervisor,
`switchyard-board-supervisor.service`. Its unit then stays installed but
disabled, and `start`, `stop`, `restart`, `status` and `deploy-restart` below
reach the supervisor's child for it. See `docs/board-supervisor.md` (SYRD-586).

The deploy tooling auto-targets the live board unit:

- if a system `pgu-ticket-board.service` is installed, deploy/start/stop/
  restart/status operate that system unit
- otherwise the scripts fall back to the legacy `agent` user unit

PGU's privileged `boardsvc` system-unit cutover is retained as historical
evidence in `docs/ticket-board-boardsvc-peer-auth-runbook.md`. Do not use that
prep package as the install path for another tenant. Where the PGU system unit
exists, `scripts/ticket-board-service.sh` targets it instead of the shadow
`--user` unit.

Deployed services do **not** run from mutable git checkouts. PGU's retained
controlled export root is:

- deploy root: `/home/agent/pgu-ticketboard-live`
- active release: `/home/agent/pgu-ticketboard-live/current`
- release snapshots: `/home/agent/pgu-ticketboard-live/releases/<sha>`

This makes deploys deterministic: once the director deploys a merged `main`
revision and restarts the service, the running code stays pinned to that SHA
until the next explicit deploy.

## Install / enable

```bash
scripts/ticket-board-service.sh install
```

For a legacy user-unit install, this does:

- exports `origin/main` into `/home/agent/pgu-ticketboard-live/current`
- writes `~/.config/systemd/user/pgu-ticket-board.service`
- bakes `TICKET_BOARD_DATABASE_URL` into the unit so the service does not depend
  on the installing shell environment after reboot
- applies unrecorded SQL migrations from `scripts/ticket_board/migrations/`
  and records their filenames in
  `ticket_board.schema_migrations`
- applies `scripts/ticket_board/rbac.sql` so `ticket_board_service` and
  `ticket_board_listener` exist before the units start
- enables and starts `pgu-ticket-board.service`
- waits for `GET /api/board` to return HTTP 200 before reporting success

Runtime dependency:

- psycopg 3 is required by `scripts.ticket_board.app`
- Pillow is required by module-scope `PIL` imports in `scripts.ticket_board.app`
  and `scripts.ticket_board.server`; the prereq script installs it as
  `python3-pil` on apt systems and `python-pillow` on Arch-family systems
- on Ubuntu 24.04 / noble, `python3-psycopg` is packaged as `3.1.17-2`, below
  the `psycopg>=3.3,<4` runtime pin, so `scripts/install-switchyard-prereqs`
  creates `/opt/switchyard/venv` with system site packages visible and installs
  Psycopg there instead of using `pip install --user`
- on Arch/CachyOS the packaged `python-psycopg` already satisfies the pin, so
  `scripts/install-switchyard-prereqs` installs it with the other pacman
  packages and the system Python imports it directly; no venv and no pip are
  involved. To add it by hand:

```bash
sudo pacman -S python-psycopg
```

Debian/Ubuntu and Arch-family system Python are both PEP-668 externally
managed, so no supported path uses `pip install --user psycopg`, and
`--break-system-packages` is not used anywhere. Verify
the deployed board interpreter in two parts: import the runtime dependencies,
then run the entry point so the board module graph loads:

```bash
/opt/switchyard/venv/bin/python -c 'import psycopg, PIL; print(psycopg.__version__, PIL.__version__)'
/opt/switchyard/venv/bin/python /home/agent/pgu-ticketboard-live/current/scripts/ticket-board.py --help
```

The service runs:

- working directory: `/home/agent/pgu-ticketboard-live/current`
- command: `/opt/switchyard/venv/bin/python /home/agent/pgu-ticketboard-live/current/scripts/ticket-board.py --host 127.0.0.1 --port 8770 --unix-socket /run/pgu-ticket-board/ticket-board.sock` when the shared venv exists; otherwise `/usr/bin/python3` unless `TICKET_BOARD_PYTHON` overrides it
- logs: `/tmp/pgu-ticket-board.log`
- default DB URL: `postgresql:///pgu?host=/var/run/postgresql&user=ticket_board_service`

## Canonical directorctl

The runtime `directorctl` is `/home/agent/bin/directorctl`. Keep
`scripts/directorctl` as the reviewed source, but do not invoke per-checkout
copies from panes or board services. After changing `scripts/directorctl`,
refresh the canonical runtime copy with:

```bash
scripts/install-directorctl
```

`scripts/ticket-board-service.sh render-unit` emits the generic legacy
agent-user unit for comparison and local diagnosis; it is not the deploy
candidate. For a dedicated `boardsvc` deployment, compare and install the
candidate from the release snapshot,
`<release>/deploy/systemd/<service>.boardsvc`, to the live systemd unit path.
Both unit shapes must stay Postgres-only and must not pass the retired backend
selector CLI option.

## Ticket Board Validation

`scripts/ticket-board-test-suite` is the standard one-command validation set
for ticket-board changes. By default it discovers every
`tests/ticket_board_*_test.py` and `tests/ticket_board_*_test.sh`, runs all
runnable suites without fail-fast, and prints per-group and per-suite
PASS/FAIL/SKIP results plus a summary.

Use `--group adjacent` for board-adjacent tests outside the `ticket_board_*`
namespace, `--group host` for repository-hook and Switchyard installation
automation, `--group frontend` for non-browser standalone tests that import
the `scripts.ticket_board` package, `--group browser` for inline Playwright
tests that import `scripts.ticket_board`, or `--group all` for all five groups.
Launcher suites named `tests/team_launcher_*_test.py` are structurally included
in the adjacent group and need no content marker. The remaining extra suites
are discovered from test file content, not a manifest: standalone tests that
reference board URLs, sockets, `ticket-board-write`,
`ticket_board.write_client`, or the `ticket_board_ui_harness` browser harness
are included as adjacent; repository-hook imports and the
`install-all-repository-hooks` or `install-switchyard` entrypoints mark host
automation; remaining inline `scripts.ticket_board` importers are split by
whether they use Playwright/browser markers. PGU-787
measured the 14 inline browser importers at 13.14s and the full 52 inline
importer set at 21.62s, so they are included in `--group all` rather than left
as manual-only tests. Browser dependency handling is centralized in this
runner: when the Playwright Python package is unavailable, every discovered
browser-runtime suite in the selected groups is reported as `SKIP` by name and
counted in the summary instead of failing inconsistently inside individual test
files. Use `--fail-on-skip` when the validation environment is expected to have
every dependency installed; that makes a browser skip a non-zero runner result
while preserving the explicit skipped-suite summary. Tests that execute useful
unprivileged coverage but cannot execute a privileged branch print `COVERAGE REDUCED:
<reason>`; the runner reports the reduction on the PASS line and in its summary
rather than silently treating partial coverage as complete.
Direct invocation of an individual browser test is a developer convenience
path and may fail with the
raw missing dependency; use the suite runner when the skip-vs-fail convention
matters.

The browser fallback state-label map in `frontend_script_core.py` is generated
from the `workflow_stages` seed in `schema.sql`. Keep workflow stage labels in
the schema; `ticket_board_workflow_config_equivalence_test.py` pins the emitted
frontend fallback against that canonical source.

## PostgreSQL notification listener

The post-cutover notification shim runs as a separate `agent` user systemd
service. It uses PostgreSQL `LISTEN ticket_board_state_transition`, maps each
state-transition payload to the appropriate `pgu-<role>:0.0` tmux pane, and
does not deliver `eric_review` transitions.

Unlike the board web server, the notify-listener currently remains a user unit;
there is no parallel `boardsvc` system listener in production.

```bash
scripts/ticket-board-notify-listener-service.sh install
```

The listener service runs:

- working directory: `/home/agent/pgu-ticketboard-live/current`
- command: `python3 /home/agent/pgu-ticketboard-live/current/scripts/ticket-board-notify-listener`
- logs: `/tmp/pgu-ticket-board-notify-listener.log`
- default DB role: `ticket_board_listener`
- optional env file: `~/.config/pgu/ticket-board-notify-listener.env`

`scripts/ticket_board/rbac.sql` creates `ticket_board_listener` as a login role
with read-only table access and no write-function grants. The install commands
apply that RBAC file idempotently before starting the services. Override
`TICKET_BOARD_ADMIN_DATABASE_URL` if the installer needs a non-default admin
connection; by default it targets the local `pgu` database as PostgreSQL
`user=postgres`, because creating missing roles requires `CREATEROLE`.
You can run only the RBAC bootstrap with
`scripts/ticket-board-service.sh ensure-roles` or
`scripts/ticket-board-notify-listener-service.sh ensure-roles`. The rendered
listener unit bakes
`TICKET_BOARD_NOTIFY_DATABASE_URL=postgresql:///pgu?host=/var/run/postgresql&user=ticket_board_listener`
by default; the optional env file can still override it for nonstandard local
auth.

You can run only the migration bootstrap with
`scripts/ticket-board-service.sh ensure-migrations` or
`scripts/ticket-board-notify-listener-service.sh ensure-migrations`. Both use
`TICKET_BOARD_ADMIN_DATABASE_URL` because migrations may need DDL privileges.
The underlying runner is `scripts/ticket-board-migrate`; it applies
legacy `NNN_description.sql` files plus new `pgu<num>_description.sql` files
in number order (`pgu999`, then `pgu1000`; SYRD-617), skips names already present in
`ticket_board.schema_migrations`, and records a migration name only after that
SQL file successfully applies. The runner does not do dependency resolution:
if two unapplied migrations genuinely depend on each other, they must be
rebased/combined before merge so the file order is already settled. The
order is decided for the whole directory before the database is touched
(`scripts/ticket_board/migration_order.py`): a number used by two files, a
leading zero, or any other name that is not `pgu<num>_<lowercase description>.sql`
stops the run with nothing applied.

**Choosing a migration number.** Take it from the command, not from the tail of
`migrations/`: `python3 tests/next_migration.py SYRD-N` (SYRD-1250), run in the
ticket's worktree when the file is made and again at each rebase. It prints
`pguNNNN`, the next number above the highest of every migration on origin's main
(fetched first), every migration file in any worktree of the repository, and every
number another ticket has reserved. Reservations are one list per project,
`switchyard-migration-numbers.json` in the project's `control.git`
(`~/.local/state/switchyard/projects/<project>/control.git`), found through
`TICKET_BOARD_PROJECT`, so every clone and worktree of the project draws from the
same list and the same lock (SYRD-1288). Where that place cannot be found, the list
stays in the clone's common git directory, and the command says so. A list a clone
kept in its own git directory is folded into the project's list the first time a
command runs there (`--take-over` does only that). Where two tickets hold one
number, the one that reserved it first keeps it and the other has no reservation:
it gets a new number when it asks again. A ticket that asks again keeps its number
unless main has passed it; then it gets a new one and says so: rename your migration
file to match. `--no-fetch` skips the fetch. Without a fetch the command says that
it used origin's main as it is here.

## Controlled deploy / restart

When the director wants merged board changes live, use:

```bash
scripts/ticket-board-service.sh deploy-restart
```

Run it as the tenant owner. Everything it does to the board and the listener
goes through that account's own systemd user manager, resolved as
`/run/user/$(id -u)`, so run as root for a tenant root does not own it would
address `/run/user/0` -- where the tenant's units do not exist. It refuses that
rather than proceeding: `stop_listener_for_upgrade` would otherwise find no
listener to stop, report success, and let the migrations run with the real one
live. A privileged rollout wraps this command rather than replacing its
identity (SYRD-138).

That command:

1. fetches the source repo
2. resolves `origin/main`
3. exports that exact SHA into `/home/agent/pgu-ticketboard-live/releases/<sha>`
4. applies unrecorded SQL migrations from that release
5. starts a pre-flight canary from that release on a scratch port and scratch
   Unix socket as `boardsvc` by default
6. only after the canary passes, repoints
   `/home/agent/pgu-ticketboard-live/current`
7. restarts the live board unit
8. waits for `GET /api/board` to return HTTP 200
9. asserts that the live `/api/board` response reports the deployed release SHA
   in `build_id`
10. when the live unit is system-scoped, stops/disables any shadow `--user`
   board unit so it cannot crash-loop on port `8770`

When a deploy helper is itself running as root but `SOURCE_REPO` is a
non-root operator checkout, Git commands against that checkout are delegated to
the checkout owner with `sudo -u <owner> -H git -C "$SOURCE_REPO" ...`. This is
required for the initial `git fetch origin`: otherwise the fetch can create
root-owned files under `.git/objects` and break the operator's later
`git pull`. The deploy scripts must not repair that by recursively chowning the
operator repository.

If the canary fails, `deploy-restart` exits nonzero without touching the live
`current` symlink or restarting the service. If the post-restart live smoke
check or live build-id check fails, it repoints `current` back to the previous
release, restarts the service again, verifies the old release is healthy, and
exits nonzero.

**A rollback by hand across a changed unit (SYRD-1095).** The installed unit
may no longer be the one the previous release ships. The rollback restarts the
board under the installed unit anyway, then checks that `/api/build` reports
the release `current` names:
- **It does:** exit 3. If the units differ, the output gives the command that
  puts the previous release's own unit back. Until an operator runs it, a plain
  `restart` refuses, because it compares the two units.
- **It does not, or the restart or smoke check fails:** exit 1, with
  `post-restart-rollback-failed: <check>` and an `ERROR` line that says the
  board is not on that release and what to run.

`switchyard deploy-release` does not take this path: root puts the previous
units back and restarts the board itself.

If `/etc/systemd/system/pgu-ticket-board.service` exists, `deploy-restart`
targets that system unit with plain `systemctl`, not `sudo`. The host should
install the reviewed rule
`deploy/polkit/49-pgu-board-deploy.rules` as
`/etc/polkit-1/rules.d/49-pgu-board-deploy.rules`. That rule allows only the
`agent` user to restart/start/stop `pgu-ticket-board.service` and to
start/stop the fixed, root-owned `pgu-ticket-board-canary.service` unit. This
lets the team run the mandatory canary health gate and then restart the live
board without Eric's active KDE session or blanket sudo.

Do not add `org.freedesktop.systemd1.manage-unit-files` to that rule to support
enable/disable. On this host, `manage-unit-files` implies both `reload-daemon`
and `manage-units`, which would silently expand the narrow grant into global
daemon-reload plus unrestricted unit management. `reload-daemon` cannot be
scoped per unit because polkit receives no unit detail for that action; an
operator must perform daemon reloads outside this deploy grant.

The canary unit runs as
`boardsvc`; `deploy-restart` only writes
`/home/agent/pgu-ticketboard-live/canary.env` to point that fixed unit at the
candidate release and scratch port/socket. If the host rule or canary unit is
absent, `systemctl` fails with its normal authorization error.

Other privileged system actions, including system unit installation and
`daemon-reload`, are intentionally outside that rule. For the system-unit path,
`deploy-restart` compares the candidate release unit with the installed unit
before it applies migrations, runs the canary, or repoints `current`. If the
unit content differs, or if systemd reports `NeedDaemonReload=yes`, the deploy
fails loudly and tells the operator to install the candidate unit and run
`systemctl daemon-reload`. Code-only deploys keep using the whitelisted restart
path without attempting a global daemon reload.

Plain `restart` only restarts the currently deployed SHA. It does **not** update
code.

**A database outage is not a restart storm (SYRD-552).**
- **Ordering, not pulling:** a board unit is ordered after
  `postgresql.service` and never pulls it in, so no start or restart of a board
  queues a PostgreSQL start. PostgreSQL is enabled and started by its own unit.
- **Restart limits:** a failed board restarts no faster than every 30 seconds
  (`RestartSec=30s`). Five starts in five minutes leave it failed
  (`StartLimitIntervalSec=5min`, `StartLimitBurst=5`); after the outage, an
  operator resets it with `systemctl reset-failed` and starts it.
- **Logging:** a board whose database is down keeps serving and reports the
  failure once, then at most once a minute, then its recovery once.
- **Upgrades:** `switchyard upgrade` re-renders an existing tenant's unit with
  these settings; pgu's static unit carries them too.

## Operations

```bash
scripts/ticket-board-service.sh status
scripts/ticket-board-service.sh restart
scripts/ticket-board-service.sh stop
scripts/ticket-board-service.sh start
scripts/ticket-board-service.sh logs
```

## Notification Delivery

The old polling watchdog path is retired. Ticket notification delivery is split
between PostgreSQL trigger/cron state and the
`pgu-ticket-board-notify-listener.service` user service. The listener handles
real-time `LISTEN` delivery, replay reconciliation after reconnect, and
NUDGE-message gating against live pane activity.

**One hand-off per entry (SYRD-881).** A hand-off belongs to the stage entry
and owner it was queued for. When a ticket leaves a stage, or changes owner
within one, the hand-offs still queued for that stage and owner are retired:
never delivered, traced as dropped (`left_its_entry`). A notice deferred while
its owner was busy therefore can't come back as a second hand-off if the
ticket returns to the same owner. A hand-off already typed into its pane, with
its delivery proof still open, is left to that proof. A copy the listener had
already claimed is sent only if its queued row is still there under the
delivery hold (SYRD-883). See docs/syrd-881-handoff-per-entry.md.

The listener no longer screen-scrapes pane output. Each agent CLI must run
`scripts/ticket-board-pane-idle-hook` from its lifecycle hooks so the listener
can read a per-pane state file from
`$PGU_TICKET_BOARD_PANE_STATE_DIR` (default:
`/run/user/<agent-uid>/pgu-ticket-board/pane-state`). Missing hook state fails
closed and defers delivery. The listener logs the panes still missing hook
state on startup.

Hook commands must pass `--target pgu-<role>:0.0` or set
`TICKET_BOARD_PANE_TARGET` / `PGU_PANE_TARGET`; the writer does not infer a
target from ambient tmux state. The required state transitions are:

- Claude Code: `SessionStart` writes initial `idle` and records the resume
  session id; `Notification` with matcher `idle_prompt` writes `idle`;
  `UserPromptSubmit` and `Stop` write `busy`; `Notification` with matcher
  `permission_prompt` writes `blocked`, and a `PermissionRequest` hook answers
  the prompts a bypass pane must not stop on (below).
- Codex: `SessionStart` records the resume session id when Codex emits it, but
  interactive Codex 0.150.1 can defer that event until the first prompt instead
  of firing it during idle startup. `Stop` writes `idle`; `UserPromptSubmit`
  writes `busy`; permission prompts write `blocked` if the hook surface exposes
  them.
- Agy: hook config is stored under the Gemini config tree and still emits
  `gemini.*` source labels. `SessionStart` writes initial `idle` and records the
  resume session id; `PreInvocation` writes `busy`; `PostInvocation` and `Stop`
  write `idle`. Do not use Gemini `Notification` for idle because it is
  alert/permission-oriented.
- Hermes: hook config is stored in `~/.hermes/config.yaml` and emits
  `hermes.*` source labels. Hermes has no separate runtime status timer that
  the listener parses today; it is intentionally hook-state-only.
  `pre_llm_call` writes `busy` and is also the Hermes active-work context
  injection point: the hook emits flat `{"context": "..."}` with the current
  `in_progress` ticket identity, body, implementation scope, and audit
  constraints. `post_llm_call`, `on_session_end`, and `on_session_finalize` are
  turn-end idle sources. `on_session_start` only seeds initial idle and the
  resume id, so it still needs the normal pane-content corroboration before
  delivery and does not provide active-work context for Hermes.

On Claude/Codex-style `SessionStart`, the hook also injects active-work context
when the CLI reports a lifecycle source of `compact`, `resume`, or `clear` and
the pane's role already owns an `in_progress` ticket. Each source gets distinct
opening wording so a cleared pane is not told it resumed or compacted. Hermes
does not honor this `hookSpecificOutput.additionalContext` shape; use its
`pre_llm_call` flat context path instead.

A fresh `director` `SessionStart` gets a short pointer to the project's
onboarding packet before any ticket work begins. The hook emits that pointer
only when it can verify an installed `docs/onboarding/` packet, and it resolves
the project root from the generated pane environment before falling back to the
pane cwd. A launcher-provided resume session id suppresses the pointer so normal
director resumes are not nagged.

Session ids are stored under `$TICKET_BOARD_PANE_SESSION_DIR` (default:
`~/.local/state/pgu-ticket-board/pane-sessions`) using the same per-pane file
naming as hook state. This durable directory is the maintained source of truth;
`/run/user/<uid>/pgu-ticket-board/pane-sessions` is legacy seed input only and
is not repopulated after boot. A hook can create the record when none exists,
but replacing an existing session id is guarded for every source:
`SessionStart`, `PreInvocation`, `PostInvocation`, `Stop`, and equivalents. A
different incoming id is accepted only when it matches the launcher-provided
`TICKET_BOARD_PANE_SESSION_ID` or when the hook invocation passed `--session-id`
explicitly, or when it is a `SessionStart` from the pane's own provider: the
User's `/resume`, or a `/clear` (SYRD-569). The pane's own provider is the
first process above the hook that is not a shell, with only shells between it
and the tmux server. A transient CLI launched inside a pane inherits that pane's
target/session environment, but it cannot replace that pane's durable resume id
with a different conversation id, because the pane's provider is above it. Each
change the hook makes to the record, and each one it refuses, is kept in the
pane's `<pane>.resume.log` beside the record, with the launcher's start
decisions.
Before the launcher deliberately starts a pane fresh instead of resuming, it
clears that pane's old session record; the newly launched CLI can then claim the
empty record first. Payloads without a session id still update pane state and do
not create or rewrite a session file. The launcher uses these files to pass
resume ids when recreating panes without losing context.

For notification delivery, idle hook records are not all equally authoritative.
Only turn-end sources from the pane's configured runtime can establish idle on
their own. Session-lifecycle sources such as `SessionStart`, foreign-runtime
sources inherited through pane target/session environment, and other
non-turn-end idle records must be corroborated by a working-timer/content probe.
Hermes is a known hook-state-only runtime in this table; a Hermes-configured
role should not report `foreign_runtime_*` merely because its hook source is
`hermes.*`. A successful probe with stable pane content is idle evidence; a
failed or otherwise inconclusive probe still treats the pane as busy and records
a specific trace reason instead of collapsing the decision into `hook_idle`.

A turn-end hook is not the end of the turn's work. It says the runtime finished
its own turn; it says nothing about the shells that turn started, and a long
test, build or mutation sweep prints nothing for minutes -- so the hook reads
idle, the visible region does not change, and every screen-based probe agrees
the role is free. SYRD-57's trace caught exactly that: a reminder minted eleven
seconds into a running sweep, delivered with decision reason `hook_idle`, and
two director escalations behind it while the same work continued.

The gate therefore also reads the pane's own process tree, through `#{pane_pid}`
and `/proc`. Nothing is named: a turn is working if a process appeared under the
pane, or if its descendants used more than a resting runtime's worth of CPU
between two samples a fraction of a second apart.

Movement is not the only evidence, because a turn blocked on a fetch, a lock or
a long build has an unchanging pid set and no CPU at all. Two further signals
cover that, and neither has a duration at which it stops counting -- a wait does
not stop being a wait because it is long.

The first is session ancestry, and it needs no history. A tool that starts a
shell gives it a session of its own; the pane shell, the runtimes and the
helpers a runtime keeps all stay in the pane's session. Measured on this host: a
pane shell and the CLI under it share one session id, while a shell that CLI
started for a verification run is its own session leader. A descendant in a
session of its own is therefore work, on the first observation, which is what
fails closed when the listener restarts in the middle of a turn's work.

The second is arrival. A process the gate watched appear is work until it
leaves. That covers a same-session child, and two things keep it off a
runtime's furniture: only processes seen to arrive count, so a helper already
present the first time the gate looked never does; and a new turn beginning
supersedes the previous turn's arrivals, because the evidence belonged to the
turn that started it. A tree that shrinks is a turn finishing rather than
movement, and is not work.

A pane with no descendants at all is idle, which is what keeps a genuinely idle
pane reachable, and an unreadable pane pid or process table makes the probe
decline rather than guess. The trace reason is `pane_child_work`, and it is work evidence like any
other: a self-addressed reminder observed against it is voided rather than
retried, and the stall generator is told work was seen, which is what stops the
escalation counter advancing against a role that never stopped working.

Two consequences follow from that. A reminder is minted against the same gate it
is sent against -- generation used the weaker one and delivery the stronger one,
so a reminder could be minted for a role the pre-send gate then held, and the
stall counter behind it advanced anyway. And the clock a reminder is measured
against starts at the last work actually observed rather than at the hook
timestamp, when work was seen against that same hook state; a pane in which
nothing was observed keeps its hook timestamp, so a listener restart does not
make a genuinely idle pane wait.

If a queued notification targets a tmux pane that no longer exists, the listener
does not keep retrying it as a busy pane and does not silently drop it. The row
stays in `ticket_board.ticket_notification_queue` with `dead_lettered_at` set
and `terminal_reason='tmux_target_missing'`, is excluded from future claims, and
has a `dead_letter` trace event. A director can explicitly clear a visible
terminal or otherwise stuck notification through the supported write API:

```bash
scripts/ticket-board-write dismiss-notification <notification-id> --reason "pane was detached"
scripts/ticket-board-write dismiss-notification --ticket-id PGU-772 --target-role perf --kind transition --reason "pane was detached"
```

The staged role bundle is self-contained. A role account cannot traverse the
owner's home, so the executables it needs are staged root-owned under
`/usr/local/lib/switchyard/<project>` -- and each of them puts that directory on
`sys.path` and imports from it. Whatever they import has to be there too: the
first rollout to stage `switchyard-board-skill` without its `board_skill_cli`
sibling installed cleanly and then died with `ModuleNotFoundError` the first
time a role ran it. Those modules are now discovered from the entry points'
own imports rather than listed, so the next one to grow a sibling import is
staged with it.

Two other things travel with them, for the same reason. The canonical `skills/`
tree, because the installer's default source tree is the tree it ships in, and a
staged wrapper that resolved to a directory holding no skills would have nothing
to install. And the release marker, because a skill installed from a tree that
cannot name its commit is unprovenanced, and `verify` rejects it -- so the
bundle would install and then fail its own check. The marker copy is guarded,
because a deployment made from a plain checkout has none -- and the guard's
other branch removes any marker already staged, so a source that names no
commit cannot leave the previous release's commit behind to stamp the next
install with a release that does not contain it.

Install the hook writer and persistent CLI hook config entries with:

```bash
scripts/ticket-board-install-pane-hooks install
```

That command copies the standalone writer to
`~/.local/bin/ticket-board-pane-idle-hook` and writes managed entries to:

- Claude: `~/.claude/settings.json`, which also gets `promptSuggestionEnabled: false` and `spinnerTipsEnabled: false`
  (no suggested next prompt in the input box, no tips under the spinner) where the owner has not set them; an
  explicit value is kept
- Codex: `~/.codex/hooks.json`
- Agy/Gemini config tree: `~/.gemini/config/hooks.json`

### The permission prompt a bypass pane cannot answer

Claude Code 2.1.278 keeps one confirmation that **no permission mode skips**: a
recursive removal whose target is a critical path -- `/`, `/etc`, a home
directory, the working directory, or an expansion that could become one. It is a
provider circuit breaker rather than an ordinary permission check, so
`--dangerously-skip-permissions` does not suppress it, and a role pane with
nobody watching stops there until a person notices.

So the installer registers `ticket-board-claude-permission-hook` on
`PermissionRequest`, with no matcher, and it **allows only when the hook input
itself says `permission_mode` is `bypassPermissions`**. In every other mode --
and on malformed input, a wrong event, a missing or non-string mode -- it prints
nothing, which Claude reads as "no decision" and leaves its normal permission
flow untouched. It never reads the mode from a file, an environment variable or
its own arguments, so it cannot widen a session that was not started that way.

The helper is **staged root-owned** in `/usr/local/lib/switchyard/<project>/`
and the hook entry points there, not at a copy in the role's home: a role that
could rewrite it could make it answer for a session that is not in bypass.

Measured against the installed 2.1.278 rather than taken from the documentation,
which says a hook cannot override the breaker -- true of `permissions.allow`
rules and `PreToolUse`, and not of `PermissionRequest`. With no hook, `rm -rf .`
in bypass mode is refused by the permission layer; with the hook it is allowed
and reaches `rm`.

Anything the helper does not answer still stops the pane, and that is now said
out loud: the `permission_prompt` notification writes `blocked`, and the
listener tells the Director once per episode, after a short grace
(`TICKET_BOARD_PERMISSION_PROMPT_GRACE_SECONDS`, default 120). Before this, a
pane waiting on a prompt read as *busy* to the activity gate and notifications
simply queued behind it, so the role looked like it was working for as long as
nobody looked. Every other generator fires off the idle path, and a pane stopped
on a prompt never goes idle.

Project provisioning passes `--seed-codex-hook-trust-if-new` so a fresh owner
does not need a redundant Codex `/hooks` approval for hooks Switchyard just
wrote. Manual reinstalls should omit that flag; if Codex hooks or trust records
already exist, hook trust remains a manual `/hooks` re-approval.

The hook cutover order is strict:

1. Run `scripts/ticket-board-install-pane-hooks install`.
2. Restart every live pane CLI so it reloads its hook config. Claude and Gemini
   should seed hook-state files immediately. Codex may not emit `SessionStart`
   until the first prompt, so launcher startup reporting warns when Codex has
   only launcher-seeded state and no fresh `codex.*` hook state.
3. Verify all hook-state files exist:

```bash
scripts/ticket-board-install-pane-hooks verify-state
```

4. Only after `verify-state` passes for every pane, deploy or restart the
   listener:

```bash
scripts/ticket-board-notify-listener-service.sh deploy-restart
```

Do not deploy the listener first. Until each pane writes hook state, the
listener intentionally treats that pane as busy and holds notification delivery.

The director pane also uses cursor/composer checks as a no-clobber latch. The
listener treats unavailable cursor state as busy. `directorctl` is a final
guard only for a positively detected non-empty human composer: markerless
agent/tool output is delivered to the director, and a still-busy composer waits
only for the bounded retry count before delivering with a warning so
pane-to-director escalations cannot starve forever.

## Local write authority (SYRD-69)

A project has one persistent Unix identity. `SO_PEERCRED` establishes only the
project boundary; it does not identify a logical role. The role comes from the
PostgreSQL `role_runtime_assignments` row whose process PID, `/proc` start time,
and UID match the tmux pane ancestor of the socket peer. Caller-role headers are
ignored. A sibling process under the same project account has no assignment and
cannot inherit a registered pane's authority.

The pane launch wrapper registers runtime, actual target, worktree, session
directory, and process identity in one database statement before it execs the
agent CLI. PID start time closes PID-reuse inheritance. A live assignment may
not be replaced; after its pane dies, a restarted or temporary worker can
atomically publish its actual target. Notification delivery reads that target
instead of reconstructing `<project>-<role>:0.0`, and holds queued work while an
active role has no registered runtime.

The same read-only assignment API drives presentation attachment and logical
Director addressing (`directorctl send app ...`, `directorctl capture app`).
The launcher probes that API and its advertised `process` authority mode before
it changes a layout, worktree, state file, or tmux session. A new launcher paired
with an old board therefore refuses before mutation; a legacy launcher/unit
continues through the retained uid-authority path until repatriation is complete.

Every successful generation is appended to
`role_runtime_assignment_history` in the same transaction. Workflow targets
may use a recovery session name, but remain constrained to the project's tmux
namespace; changing runtime or target immediately invalidates the old process
row until the replacement launch gate publishes the matching assignment.

Fresh provisioning creates only the project account. It does not create a Unix
user or sudo/tmux grant per role, and the board unit contains no
`TICKET_BOARD_ROLE_ACCOUNTS`. The board socket remains `0660` inside a `0750`
runtime directory and is shared with the project account's group.

Each role has its own worktree and session path beneath the project account's
state root. Upgrade repatriates legacy role records and provider conversation
stores without overwriting owner-side data, verifies the normal resume
preflight, and only then atomically removes `run_as_user` bindings. It refuses
while any dedicated-account pane is live and never deletes the old accounts,
so an interrupted or uncertain migration remains recoverable.

The sections below describe the superseded dedicated-account rollout and are
retained only as historical operator context.

While a tenant remains on that compatibility topology, the root-installed
`TICKET_BOARD_ROLE_ACCOUNTS` map is also the routing source for notification
activity probes and `directorctl` capture/send. Unknown roles, malformed maps
and foreign-project targets fail closed; the absence of the map preserves the
shared-account PGU path, and `TICKET_BOARD_PROCESS_AUTHORITY=1` atomically
selects the current PostgreSQL assignment path even if a stale map remains.

### Why the uid, and nothing else

`SO_PEERCRED` reports the connecting process's uid. The kernel sets it and an
unprivileged process cannot change it. Everything else a peer could offer --
a role name in the payload, the `X-Ticket-Board-Caller-Role` header, an
environment variable, its own argv, its `/proc` `comm`, or a file it can write
-- is chosen by the caller, and none of them are consulted for authorization.

Each configured role therefore runs as **its own Unix account**:

- `TICKET_BOARD_ROLE_ACCOUNTS` in the board unit carries the authoritative
  `role=account` table, generated from the project's declared roles. Role names
  are data; nothing in the board hardcodes them.
- `LocalRoleAuthority` resolves a peer's uid through that table on **every
  request**. There is no registration and nothing is remembered, so a board
  restart cannot leave a role vacant and a role cannot be claimed by whoever
  asks first.
- A uid that is not a configured role account gets no role at all, whatever it
  asks for. A `register-caller` payload or header naming a different role is
  refused and logged with the real peer uid and pid.
- If two roles are configured onto one account -- a half-finished migration --
  **both** are refused rather than one silently receiving the other's
  authority, and the board logs the conflict.
- Roles that never run a local process, such as the human `user` role, get no
  account; they reach the board over its separately authenticated HTTP path.

### Socket reach

The socket is `0660` inside a `0750` runtime directory, both group-owned by the
project's roles group. The board service joins that group, so it can hand the
socket to it without privilege at runtime. Only that project's role accounts,
the board service and the tenant owner are in the group, so another tenant's
Unix account cannot connect at all. A board restart repairs an already-deployed
socket's ownership and mode, so provisioning and `switchyard upgrade` both carry
the repair before roles launch.

### The board page is the User (SYRD-598)

Over the board's TCP port a request acts as the human `user` role and nothing
else: a request naming any other role in `X-Ticket-Board-Caller-Role` is refused
("over HTTP a request acts as the User, not director; role panes act through the
board's Unix socket"). The page asserts no role and its comments are the
User's. A Director operation the board lends to the page -- route, reassign,
blockers, manual control, recovery, notice dismissal, publication decisions,
cancel/defer/mark done, non-approval control transitions, merge, and withdrawing
a sign-off -- is the User's decision, confirmed on the page and done under a
single-use grant the database issues for exactly that ticket, operation, payload
and ticket version; approvals, gates, `commit_exempt`, force/override moves,
generic Director edits, size approvals, workflow configuration and host
controls are never lent. The board UI lends only to a loopback connection the
kernel (/proc/net/tcp) says an approved board UI user owns. Root records who
that is in the project's registry record (`/etc/switchyard/projects/<slug>.json`,
key `board_ui`): the host's approved desktop owner, or the account an operator
names with `switchyard new|upgrade --board-ui-user ACCOUNT`. Each decision is
journalled in the rollout journal. Root, the board service, the project account
and the role accounts are never recorded. The board reads the record from its
unit's `--board-ui-record`, never from the tenant's EnvironmentFile, and trusts
it only while root owns it. Until an operator-run upgrade records one, the board
UI lends nothing and says an operator must configure an approved board UI user.
See `docs/syrd-598-board-ui-delegation.md`.

The User's own decisions are the User's alone (SYRD-976): a User Review sign-off or Send to Director (any move only
the user-kind role makes), marking the project complete, Ask Director, pausing or resuming work, a provider account
hold, and a comment answering an operator wait or a wait on the User are accepted over HTTP only from the approved
desktop account's own connection or the User's own tailnet login; any other local process, a role's pane included,
is refused even with the page's write token, and is told why.

### The User's phone, over Tailscale Serve (SYRD-718)

The User's phone reaches the board through this host's Tailscale Serve, which
proxies to the board's loopback port as root. The board treats such a request
as the User only when all of these hold:

- the kernel says root owns the connection, so it is tailscaled's;
- it carries exactly one `Tailscale-User-Login` and no
  `Tailscale-Funnel-Request`;
- it is for the board's page by its tailnet name (`*.ts.net`) or tailnet address,
  over HTTPS;
- the login is one root recorded beside an approved board UI user.

Record the login with `switchyard upgrade <slug> --board-ui-user
ACCOUNT=LOGIN`, for example `--board-ui-user eric=eric@example.com`:

- a later upgrade keeps it while the account keeps its uid;
- `ACCOUNT=` removes it.

That User may do the User's own actions from the phone: Ask Director, Accept
and Send to Director. No Director operation is ever lent over the tailnet.

Any other request that came through a proxy, or carries a proxy's headers or a
name other than `127.0.0.1`, `localhost` or `[::1]`, gets no write token, on
the page or from `/api/client-config`, and its writes are refused. That covers:

- another tailnet user;
- a tagged device;
- Funnel;
- the host's own traffic;
- a local account sending the headers itself.

A desktop page on loopback is unchanged. See
`docs/syrd-718-phone-uat-authority.md`.

### Role sessions and control

Because each role is a different account, each role gets its **own tmux server**
by construction; there is no shared server for a role to reach into. Director
presentation and control therefore go through an explicit, narrow privileged
interface rather than ambient access: the generated
`/etc/sudoers.d/<project>-role-control` lets the director account run `tmux`,
and only `tmux`, as the other role accounts. It grants no root and no other
command, and it is validated with `visudo -c` before installation.

### Provisioning, migration and ownership

`role_accounts_command` in the provisioning artifacts creates the roles group
and one account per role, adds each to the group, and gives each role a home it
owns at `0700`, so one role cannot read another's worktree, config or
credentials. Every step is guarded by an existence check, which is what makes
the same artifact the **migration** for a tenant that previously ran every role
under one account: re-running it creates only what is missing.

Until a tenant has been migrated its roles still share one account. The board
does not pretend otherwise -- it refuses roles that share a uid and says so in
the log, rather than resolving to whichever was configured first.

A role can also arrive later, from the workflow document rather than from
provisioning. On a tenant that has opted into per-role identities such a role is
projected with its own `<project>-<role>` account, from the same naming function
provisioning uses, and the generated plan's role-account and worktree tables are
refreshed with it. It is deliberately never given the account of the role it was
templated from: the board resolves authority from the uid, so an inherited
account would make the new role answer as the role it was copied from and unable
to act as itself. On a tenant that has not opted in, nothing is assigned --
projection does not opt a project into isolation it never asked for.

The generated systemd unit is **not** rewritten by that projection. Applying a
workflow document, setting a role prompt and every other projection path runs
unprivileged as the tenant, while the unit is installed by root -- a tenant that
could edit it could choose what root runs. It is therefore left out of the
projection entirely, and out of the ownership handoff, so an unprivileged apply
neither needs to write it nor is refused for not being able to. `switchyard
upgrade <project>` renders it from the refreshed plan and installs it. Until an
operator does that, the new role is configured on the board but its account is
not in the unit's table, so the board cannot resolve it: apply names exactly
those roles, both on stderr and as `role_account_refresh_required` in its JSON
result.

### Role credentials, and the boundary they do and do not draw

Each role runs as its own Unix account with its own home, so its CLI starts with
no credentials. Switchyard seeds them, and what it seeds is deliberately narrow.

**What is copied.** Only the specific artifacts each supported CLI needs to
start authenticated, from the already-authenticated owner:

| CLI | Seeded artifact |
|---|---|
| `claude` | `.claude/.credentials.json` |
| `codex` | `.codex/auth.json` |
| `agy` | `.gemini/antigravity-cli/antigravity-oauth-token` |
| `hermes` | a **newly constructed** `.env` in the role's own `HERMES_HOME`, holding only inference-provider keys selected from the owner's `.hermes/.env`. The source is never copied |

**Hermes needs more than a copy.** It keeps model-provider keys in the *same*
`.env` as `SUDO_PASSWORD` -- which its own terminal tool consumes -- along with
messaging bot tokens, GitHub and tool credentials, terminal SSH key paths and
general settings. Handing that file to every role would give each one the
owner's login password and external identities, which is the opposite of what
per-role accounts are for. So the file is **parsed against an explicit
inference-provider allowlist and a new file is written** containing only those
keys; everything else is dropped and named in the output so the omission is
visible. Plain `KEY=value` grammar prevents shell execution but constrains
nothing about *which* secrets cross, so grammar alone is not the check.
`.hermes/auth.json` is deliberately **not** seeded: its schema is not something
this code can verify is provider-only, and an artifact whose contents cannot be
constrained must not cross the boundary. A `.env` with no provider credentials
at all fails closed rather than producing an empty credential.

**What is never copied:** an entire CLI home, conversations, histories, caches,
hooks, or general settings. Credentials are never symlinked and never placed in
a directory readable by the roles group. Each role gets a **private copy**: owned
by that role, mode `0600`, under a `0700` directory it owns, inside a role home
that is itself `0700`, and **every path component** from the home downwards is
opened with `O_NOFOLLOW`, so a symlinked ancestor is refused rather than followed -- the roles group exists to reach the board socket and
never makes one role's home readable to another. Copying reuses the
anchored `openat`/`O_NOFOLLOW` model from SYRD-28, so no privileged step is
handed a whole path a symlink could redirect, and ownership is assigned to the
open file description rather than to a path.

Presence is not enough to count as ready: a credential that is a symlink,
owned by the wrong account, or readable beyond its owner is reported as unsafe
and refused, on the owner's side as well as the role's, so an unsafe credential
is never propagated.

`switchyard seed-role-credentials <project>` performs it and is idempotent: a
role that already has a credential is left alone, and `--reseed` is the
deliberate repair and re-sync path. Token refresh afterwards rotates the role's
own copy. If the owner has not authenticated a CLI, seeding **fails closed** and
the role is not launched: `role_isolation_gaps` reports a precise per-role,
per-artifact manifest at launch and at upgrade.

**The boundary this draws, plainly.** All roles of a project act as **the same
model-provider identity** and share that account's quota. That is deliberate:
repeated interactive login per role is not the default, especially for ephemeral
workers. A tenant wanting provider-level separation can give each role its own
provider login later.

**What it does not share.** Roles share no filesystem access: each copy is
private, and one role cannot read another's home, worktree, session records or
credentials. It has **no influence on board authority**, which remains derived
from `SO_PEERCRED`'s uid; seeding a credential grants no board permission.

### Publishing: a push, by the implementer

Every role in a project runs as one Unix account (SYRD-69), and the User has
restored that account's ordinary write access to the project's GitHub
repository. So publishing a candidate is a push, made by the implementer that
wrote it, with no Director in the path and nothing on the host running as root
to do it (SYRD-123).

**The implementer publishes and then submits.** `switchyard-publish-candidate`
pushes the commit the role already made in its own worktree to
`roles/<role>/<branch leaf>` on the project remote, and prints the exact commit
to submit. Submission records that commit: the write client checks it is on
`origin` before it asks, and the board resolves it in its own copy of the
repository, so a recorded `commit_hash` is a public commit. Audit fetches it
into its own separate worktree by that id.

**The board's copy is brought up to date by the push, not by the submission.**
Publishing already needs the network; submitting should not need it again, and
it must never need somebody to fetch something by hand -- which is what happened
on SYRD-122, where the public ref was right and the board's copy did not have the
commit (SYRD-125). So once the remote has confirmed the exact ref, the push
wrapper asks the board which repositories it verifies against (`/api/client-config`
reports them, because nothing tells a role pane otherwise) and fetches that one
ref into each of them from that repository's own remote -- the project's public
URL, so no credential of the role's is involved and nobody can point the refresh
elsewhere. It then checks the commit really resolves there rather than trusting
the fetch. Because the fetch is scoped to the ref and verified afterwards, it
cannot put a commit in the board's copy that the public ref does not carry.

A refresh that cannot run says so and exits non-zero, naming both halves: the
ref IS published, and submitting may still be refused. Re-running is safe -- the
push is a no-op and the refresh is retried. The backstop for a commit pushed
some other way is the board's ask, below.

**On a miss, the board asks the cache's owner to refresh; it never fetches
itself (SYRD-872).** The trusted cache belongs to the project account: its
config, hooks and refs are that account's to write. The board service runs as
`boardsvc`, one account shared by every tenant's board, and its unit keeps the
cache read-only by design (`ProtectHome=read-only`, `ReadWritePaths=` only its
assets and frames, and a named `boardsvc:rX` grant on the store alone). A fetch
run as `boardsvc` into that cache would run commands the owner configures
there (measured: `core.alternateRefsCommand` with an owner-named alternate) and
would follow the owner's `remote.origin.url`, so a tenant could act as the
account that serves every board.

- **The ask.** When a submission names a commit the cache does not have, the
  board sends `refresh:<random token>` with `pg_notify` on
  `ticket_board_commit_refresh`. It sends it from a connection of its own,
  closed before it waits, so no transaction or lock is held. Then it re-reads
  the cache. The wait scales from the listener's last measured fetch (three
  times it, plus a quarter second to gather and the two-second interval). It
  is at least 4 s and at most 8 s, inside the write client's 10 s request
  timeout.
- **The answer.** The project's listener runs as the owner. A worker thread,
  on its own LISTEN connection, accepts only that exact form and runs the
  existing refresh: the configured origin, the integration lock, the
  Publisher-mark refspecs, the pinned `safe.directory`, and the transport
  limits. It always names its own refspec, origin's branches into
  `refs/remotes/origin/*`, and never prunes. So whatever the cache is
  configured to fetch (mefp's is `+refs/*:refs/*`), the refresh deletes no
  ref, and the published refs that publication writes, which the board's
  proofs read, stay readable. It records the tokens it served, and how long the fetch took, in
  `switchyard-refresh-served.json` in the cache's git directory. The store's
  default ACL lets the board read that file.
- **Coalesced.** One fetch runs at a time, at most one every two seconds.
  Asks gathered for a quarter second after the first are served by one fetch.
  An ask that arrives during a fetch is served by the next one. At most 256
  are held, and the rest are dropped.
- **No listener.** If the listener is down or crash-looping, the board
  refuses within the bound and names `switchyard-publish-candidate`, which
  brings the commit in from the pane.
- **pgu and otto.** Their boards read their `/data/git` remotes, which are
  eric's, in place, on releases that predate this refresh. Tenant-owned
  caches for both are approved, and they are added when each tenant is next
  upgraded:
  - pgu: `/home/pgu-agent/pgu-commit-cache.git:/data/git/switchyard.git`;
  - otto: `/home/otto-agent/otto-commit-cache.git`.

  docs/syrd-876-pgu-otto-commit-caches.md has the measured values, the
  `--no-local` seed, the upgrade line, the preflight (including pgu's legacy
  `agent` listener), the proof and the rollback.
- **Only repositories the listener's account owns are refreshed (SYRD-878).**
  The refresh compares each listed repository's git directory owner with its
  own effective uid, and skips any other account's repository before its
  lock is taken and before any git runs. Such an entry, like pgu's read-only
  `switchyard.git`, eric's, stays in `TICKET_BOARD_COMMIT_GIT_DIR`, and the
  board still reads it in place.

**A push that fails is the implementer's to retry.** Nothing is recorded, the
remote is unchanged, and re-running the command after fixing the cause is the
ordinary response rather than a repair. The Director is involved when there is
something to escalate -- a credential the forge refuses, a ref someone else
moved -- and not as a step in the normal path.

Two things the push wrapper does beyond `git push`, both about not aiming a push
somewhere it was not meant to go. The ref is derived from the role and the
branch, and a name that collides with an integration branch or sits in another
role's namespace is refused; this is a guard rail rather than a boundary, since
the account can reach plain git, and forge-side branch protection is what
actually holds `main`. And after the push the remote is asked what the ref now
resolves to, because "the push reported success" and "the public ref is at this
commit" are different claims and submission depends on the second.

**Replacing a candidate.** Work that is rebuilt on a moved `main` is not a
descendant of what was published before it, so an ordinary push is refused as a
non-fast-forward. `--replace` pushes with `--force-with-lease` against exactly
the commit the remote held a moment earlier, so a ref that moved in between is
refused by the forge rather than overwritten. There is no path to a bare
`--force`.

**What this replaced.** Between SYRD-93 and SYRD-123 the shared credential was
read-only at the forge and publication was a request on the board answered by a
root-owned publisher the control role reached through one NOPASSWD rule. That
hop is gone: the rule is removed on upgrade, the privileged programs are no
longer staged, and fresh provisioning installs no credential root owns. The
machinery is disconnected rather than deleted -- `switchyard-install-authority`
still offers it to an operator who deliberately asks -- and the board's
publication request and verdict remain available for escalation while no longer
appearing in any normal handoff.

### What a privileged run leaves behind

A provisioning or upgrade run is the one thing on this host that a role cannot
do and cannot watch, so its evidence has to outlive the terminal it ran in --
and must not be owned by the account the run was about. Every role in a project
runs as one Unix account (SYRD-69), so a log written under that account's home
is one any role can rewrite or delete afterwards. That is what the first
operator wrappers did, and it is what `switchyard-record-rollout` replaces
(SYRD-128).

The operator runs the reviewed step through the recorder rather than instead of
it: the command is handed over whole -- its quoting and its `&&` chain intact,
inside one `bash -c`, so no part of it runs outside the record -- and its output
still reaches the terminal. What survives is a root-owned attempt directory
under `/var/lib/switchyard/rollout/<project>/`: `stdout.log`, `stderr.log` and
`result.json` with the command, the target commit, the operator, both
timestamps, the exit status and the hash of each captured file.

**Who ran it comes from whatever elevated the process**, and from nothing else:
`PKEXEC_UID` when polkit authorized the run, `SUDO_USER` when sudo did, each
resolved through the account database and recorded with the mechanism that
asserted it. Polkit is consulted first, because when a run was elevated by
pkexec that is the mechanism that authorized it and `SUDO_USER` may be left over
from an outer shell. A value naming no account records as unknown rather than as
itself, and `USER`, `LOGNAME` and `os.getlogin()` are never consulted -- a record
that names a human on the strength of a variable any caller can set is worse
than one that names nobody. Reading only `SUDO_USER` left every polkit-authorized
run recorded with no operator at all (SYRD-132). Completed files
are mode 0444 and the tree is root's, so a role reads all of it without sudo and
can write none of it.

**Attempts, not appends.** Each run gets its own directory. A rerun after a
failure is a different run with a different outcome, and two runs sharing a log
is how the first one's success gets read as the second one's.

**Started and finished are both recorded**, chained into one `index.jsonl`. A
run that is killed outright cannot write its own ending, so it appears as an
attempt that started and never completed rather than as one that never happened;
`result.json` still says `running`, which is the truth. Each index line carries
the hash of the line before it, so an entry removed, altered or reordered
without the hashes after it being recomputed breaks the chain, and
`switchyard rollout-log` says so.

**Where the trust boundary actually is.** Root ownership is the boundary, and it
is the one this exists for: the project account is every role, and a role cannot
edit or delete the evidence of a run it was the subject of. The chain is an
integrity check layered on that -- it catches accidental edits, truncated or
interrupted writes, and hand-deletions that do not recompute what follows. It is
**not** an authenticity proof against root. The entries and the hashes linking
them live in one root-owned file, so a root that rewrites it and recomputes the
chain leaves a journal that verifies clean. Proving this record against root
would need a witness root cannot reach -- an append-only store elsewhere, or a
signing key held off the host -- and Switchyard has neither.

**Secrets are redacted as the bytes are written**, never in a pass afterwards --
a secret written and cleaned up later was still on disk, and on a shared account
that window is the whole problem. Tokens, passwords, key material, credentials
in URLs and `Authorization:` headers go; a public key stays legible, because an
operator has to be able to read the one they are being asked to register.

**Roles read it directly.** `switchyard rollout-log <project>` lists the
attempts, prints the latest record, optionally prints the captured output, and
verifies the chain. Nobody has to paste a privileged run's output into a ticket.
It reads an attempt only from the absolute directory its start entry recorded.
An attempt whose start entry was lost, garbled or names no absolute directory
is listed as such and refused when asked for; nothing is read from where the
command runs (SYRD-441).

### Integrating into the integration branch

Integration is a workflow responsibility, not a local credential boundary. The
Director merges reviewed work and pushes the integration branch with the same
account credential everyone else publishes with, so what keeps an implementer
from pushing `main` is the candidate wrapper declining to aim there and, where a
project wants it enforced, branch protection configured on the forge. That is an
operator and project policy rather than a Switchyard helper (SYRD-123).

The root-owned `switchyard-integrate-main`, which moved the integration branch
under an exact lease on behalf of the registered control-role process, is no
longer staged or granted. Its lease discipline is worth keeping by hand: state
the tip the candidate was prepared against, push with `--force-with-lease`
against exactly that value, and let the forge refuse an integration that landed
in between rather than overwriting it.

A project can hand that routine to the Publisher instead (`switchyard publisher
<project> enable`, SYRD-625). The Publisher is a stage after Audit, taken by a
system actor that the notify listener runs as the project account. It publishes
the exact approved candidate with that lease discipline: one commit on the tip,
pushed from a verified bundle under `--force-with-lease` on that tip. The one
exception is the documentation pair the board recorded at a Librarian's
documentation sign-off: the implementer's commit on the tip and the
documentation commits the board recorded on it go in that same leased push,
each with its author (SYRD-848). A candidate, or such a pair, built on an earlier
tip is first moved onto the new one, when main changed none of its files and it is
still the same change there (SYRD-1137). It then
verifies the public branch and the trusted cache before recording the move on.
It returns lineage problems to the implementer and everything else to the
Director. See `docs/syrd-625-publisher.md`.

One limit worth stating: processes sharing a uid can `ptrace` each other unless
the host restricts it, so the process boundary above is as strong as
`kernel.yama.ptrace_scope` on that host. It is the same limit the board's own
peer-credential authority has.

### Where what root installs comes from

The provisioning directory is the tenant's. It holds `plan.json`, which the
unprivileged workflow projection writes, and a copy of each generated file for
the tenant's own tooling. None of it decides anything root does.

What root installs is rendered from a **root-owned baseline plan** kept at
`/etc/switchyard/provision/<project>/plan.json`, into that same root-owned
directory. Provisioning writes the baseline from the plan it just computed.

A tenant that predates the baseline still needs one, and root does not adopt the
tenant's document to get it -- not even a checked version of it. Checking a
document field by field is a list of the attacks someone happened to think of,
and the fields are load-bearing in ways that are easy to miss: `role_accounts`
renders a passwordless sudoers grant as well as the board's uid table, and
`owner_home` anchors any containment check made against it, so setting it to `/`
makes every such check vacuously true.

Instead root **reconstructs** the baseline from facts it holds. The tenant's
identity is the owner of the provision directory, which only root can set; the
home comes from the passwd database. Everything root installs -- the account the
service runs as, every generated file name, every path, and the whole
role-to-account table -- is regenerated by the same `build_plan` provisioning
uses. The document contributes only typed, individually validated values that
decide nothing root runs: the display name, the port, the ticket prefix, whether
a designer or auditor exists, and role *names*.

Regenerating is not the same as silently replacing. A project provisioned with
any of the regenerated values set differently -- `--board-root`,
`--service-user`, `--asset-dir`, `--frame-dir`, `--commit-git-dir`, `--database`
are all exposed by the shipped tooling -- was not built the way root would
rebuild it, and installing the regenerated artifacts would change what runs: a
board that will not start, or, for `commit_git_dir`, one that resolves ticket
commit provenance against a different repository without saying so. Every such
field is compared and the refusal names it, telling the operator to
re-provision. It is never reconciled toward the document; the document is not an
authority. The one exception is the role-to-account table, which is regenerated
from validated role names and completed by the delta path, and which is also the
channel a tenant would use to smuggle an account into the sudoers grant -- what
the document says about that is ignored rather than reported.

Exactly one thing crosses from the tenant's plan into the baseline: a role the
workflow projection added, and only under `<project>-<role>`, that role's own
canonical account. An account for a role root already knows, a non-canonical
account, and every other field are ignored and reported.

The bytes are never routed through a tenant path. They are rendered into a
root-only temporary directory, compared against the root-owned copy, and written
into it with `O_NOFOLLOW` and a rename, so an operator never reads a
half-written unit. The tenant's copies are published the same way -- replaced by
rename with `O_NOFOLLOW`, so a symlink left at one of those names is replaced
rather than followed to whatever it points at -- and root never reads them back.

The printed install commands name root's copy. If it has not been staged (the
refresh has only ever run unprivileged), they fall back to the provision
directory and say plainly that the source is tenant-owned and what to run to fix
it.

### What a deploy checks

The post-restart smoke claims `director` over the socket from an account that is
not a role, and expects the board to refuse it. That assertion only holds once
the tenant has a role-account table to resolve a uid through, so the probe reads
the installed unit's `TICKET_BOARD_ROLE_ACCOUNTS` first. A tenant that has not
run the rollout is reported plainly -- role binding is not enforced yet, the
board still honours the role a caller claims -- and the deploy continues. That
is the open state this work closes, not a deploy regression, and failing the
release would not have closed it.

### What this does and does not cover

It covers: another tenant's Unix account reaching this board, any local process
asserting a role it does not run as, and both of those across board restarts and
role restarts, because authority is re-derived from the kernel every request.

It does not remove the need for the host to be sound. A user who can become
another role's account, or root, is that role; per-role accounts move the
boundary onto standard Unix privilege separation, they do not replace it.
Environment variables, prompt text, and the no-impersonation rule in the role
skill remain **not** enforcement and must never be presented as isolation.
