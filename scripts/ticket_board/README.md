# PGU Ticket Board

Lightweight local ticket board for User and the director.

Launch:

```bash
python3 scripts/ticket-board.py --host 127.0.0.1 --port 8770
```

Shared shell-side ticket creation:

```bash
/home/agent/bin/directorctl ticket-create \
  --board-url http://127.0.0.1:8770 \
  --assignee app \
  --state in_progress \
  --blocked-by "PGU-23, PGU-25" \
  --title "Board: add director as assignee" \
  --body "Allow director-owned action tickets in the assignee enum." \
  --comment-who director \
  --comment-text "Speced + routed to app."
```

Pane write API:

- Pane callers should use the explicit operation routes rather than patching
  ticket JSON directly:
  - `POST /api/tickets/actions/create_ticket`
  - `POST /api/tickets/actions/file_bug`
  - `POST /api/tickets/actions/file_report`
  - `POST /api/tickets/<TICKET-ID>/actions/<operation>`
- Browser HTTP operation requests must include the per-process
  `X-Ticket-Board-Write-Token` emitted into the served board page, plus
  `X-Ticket-Board-Caller-Role` with one of `director`, `user`, `main`, `app`,
  `ops`, `audit`, `inspector`, `perf`, or `research`. Without the token, HTTP
  writes are rejected; read-only HTTP requests remain available.
  `X-PGU-Write-Token` and `X-PGU-Caller-Role` are accepted only as legacy
  compatibility aliases.
- Local pane tooling writes through the Unix-domain socket at
  `/run/pgu-ticket-board/ticket-board.sock`. The launcher atomically registers
  role, runtime, actual target and the pane's kernel-observed PID/start time in
  PostgreSQL before execing the CLI. Every later write is authorized by that
  exact live pane ancestry; `SO_PEERCRED` UID only proves the project account,
  and caller-role headers are ignored. A sibling process under the same account
  therefore cannot impersonate the registered role. Assignment generations
  are retained in `role_runtime_assignment_history` for audit. Notifications,
  active-work checks, presentation attachment, and logical-role Director
  capture/send resolve the same assignment target. The launcher refuses before
  local mutation when the running board does not advertise process authority.
- Ticket-scoped operations are `route`, `start_work`, `submit_to_inspection`,
  `submit_to_audit`,
  `implementer_kick_back`, `audit_sign_off`, `audit_kick_back`,
  `director_dat_sign_off`, `director_dat_kick_back`, `user_sign_off`,
  `user_reopen`, `mark_done`, `defer`, `cancel`, `set_manually_controlled`,
  `set_blockers`, `add_comment`, `edit_fields`, and `merge`.
- Python and shell tooling should use `scripts.ticket_board.write_client` or
  `scripts/ticket-board-write` instead of editing `PGU-N.json` directly. The
  client resolves its default caller role from `TICKET_BOARD_CALLER_ROLE`, then
  legacy `PGU_TICKET_BOARD_CALLER_ROLE`. If neither is set, writes fail instead
  of inferring a role from tmux or falling back to `director`. The standing pane
  launcher exports this variable for each role, so `pgu-main`, `pgu-app`, and
  `pgu-ops` write as `main`, `app`, and `ops` by default. Pass `--caller-role`
  when deliberately acting as a different board role.
- `write_client.py` owns the client: endpoint resolution, the test-process
  write guard, transport, commit-provenance checks and one method per board
  action. `write_cli.py` owns the `ticket-board-write` command line: its
  parser, the `--<name>-file` / `--<name> -` free-text forms, and the dispatch
  from a subcommand to one client call. `write_client.main` forwards to it, so
  the installed wrapper and `python write_client.py` are unchanged. The CLI
  reads everything it takes from the client through the `write_client` module
  at call time, so a patch on `write_client` is still observed.
- Tenant projects may file cross-cutting defects or feature requests upstream
  through the report-only HTTP action `POST /api/tickets/actions/file_report`
  using `X-Ticket-Board-Report-Token`, and only with a `confirmation`: the
  digest a preview printed for exactly that report on exactly that board, which
  the board recomputes and records so a replay creates nothing (SYRD-602,
  `report_confirmation.py`). `ticket-board-write file-report` alone is that
  preview and writes nothing; `--submit-upstream --expect <digest>` submits it.
  It sends only to `TICKET_BOARD_REPORT_URL`, so a tenant reports to an upstream
  board while normal writes still use its own `TICKET_BOARD_URL`. The token is
  read from `TICKET_BOARD_TENANT_REPORT_TOKEN_FILE` or
  `TICKET_BOARD_REPORT_TOKEN_FILE` when set; those files use the same
  EnvironmentFile-style `TICKET_BOARD_TENANT_REPORT_TOKEN=...` format as the
  board service. Direct token env vars remain accepted for manual use, but
  pane launch configs must carry only the file path so the token value does not
  appear in process argv. That credential grants only report filing; it does
  not grant the board write token, Unix socket access, caller roles,
  home-directory access, or shared group membership. Filed reports land
  unassigned in `analysis` with `origin_project` and `external_source_ref`
  metadata preserved, so a tenant cannot inject work into a switchyard
  implementer queue or mutate existing tickets.
- Tests must point write-client calls at disposable board targets. When the
  write client detects it is running under a test process, it refuses writes to
  the live PGU board URL/socket before opening a connection. Use
  `TICKET_BOARD_ALLOW_PRODUCTION_WRITES_UNDER_TEST=1` only for a deliberate
  production-write test.
- The main/app/ops panes should use their own role for allowed pane operations,
  for example `scripts/ticket-board-write start-work PGU-123`,
  `scripts/ticket-board-write submit-to-inspection PGU-123`,
  `scripts/ticket-board-write submit-to-audit PGU-123 --commit-hash <sha>`,
  `scripts/ticket-board-write implementer-kick-back PGU-123 --reason ...`,
  `scripts/ticket-board-write file-bug --source-ticket-id PGU-123 ...`, and
  `scripts/ticket-board-write add-comment PGU-123 --text ...`.

Read-only CLI:

- `scripts/ticket-board-read ticket PGU-123` prints one full ticket in a
  human-readable form: state/assignee, key flags, blocker fields, body,
  implementation, and full chronological comments. `scripts/ticket-board-read
  PGU-123` is shorthand for the same command.
- `scripts/ticket-board-read comments PGU-123` prints only the chronological
  comment thread.
- `scripts/ticket-board-read queue [role]` prints active/review work plus
  backlog in serial-focus order, either grouped for all roles or limited to one
  role.
- `scripts/ticket-board-read board [--all]` prints one line per ticket grouped
  by state; terminal tickets are hidden unless `--all` is set.
- `scripts/ticket-board-read blockers PGU-123` prints `blocked_by`, `blockers`,
  and `blocked_reason` for one ticket.
- `scripts/ticket-board-read director` and `scripts/ticket-board-read mine`
  print items needing director attention.
- Add `--json` to any read subcommand for raw JSON output. The read client only
  uses read-only HTTP `GET` endpoints; it does not import the write client,
  register callers, open the write socket, or mutate board state.

Defaults:

- Store path: `/home/agent/.claude/pgu-tickets`
- Persistent asset path: `/home/agent/.claude/pgu-tickets-assets`
- Screenshot directory: `/tmp/pgu-frames`
- Local URL: `http://127.0.0.1:8770/`

Worktree housekeeping:

- Ticket work happens in isolated git worktrees, so merged ticket branches can
  leave behind real registered worktrees long after the ticket closes.
  `scripts/ticket-board-clean-worktrees --repo /home/agent/Projects/pgu`
  reports the exact clean, merged worktrees that can be removed. It is dry-run
  by default, protects the shared checkout, protects launcher-managed
  `~/.claude/worktrees/pgu-team/*` worktrees, checks live tmux pane directories,
  and reports dirty or unmerged worktrees instead of removing them. Add
  `--execute` only after reviewing the candidate list. Successful
  `scripts/merge-gate-helper` review runs execute the same guarded cleanup, so
  merged clean ticket worktrees are reaped as part of the normal review cycle.

Store contract:

- One JSON file per ticket in the store directory, named `PGU-N.json`
- The web app re-reads disk on every request; there is no in-memory ticket cache
- Browser clients subscribe to `GET /events` (SSE) and re-fetch the board on ticket-store changes
- Director-side shell edits are expected and supported

Ticket schema:

```json
{
  "id": "PGU-1",
  "title": "short title",
  "body": "details and notes",
  "screenshot": "/home/agent/.claude/pgu-tickets-assets/PGU-1-1234567890.png",
  "screenshots": [
    "/home/agent/.claude/pgu-tickets-assets/PGU-1-1234567890.png",
    "/home/agent/.claude/pgu-tickets-assets/PGU-1-1234567891.png"
  ],
  "assignee": "main",
  "state": "analysis",
  "origin_project": "",
  "external_source_ref": "",
  "blocked_by": ["PGU-23", "PGU-25"],
  "implementation": "",
  "audit_prompt": "",
  "audit_signoff": false,
  "needs_audit": true,
  "commit_hash": "0123456789abcdef0123456789abcdef01234567",
  "commit_exempt": false,
  "needs_user_signoff": true,
  "user_signoff": false,
  "created": "2026-07-08T12:34:56+00:00",
  "updated": "2026-07-08T12:40:01+00:00",
  "comments": [
    {
      "who": "director",
      "text": "audit this after diffuse tweak",
      "ts": "2026-07-08T12:41:00+00:00"
    }
  ]
}
```

Allowed values:

- `assignee`: `main`, `app`, `perf`, `ops`, `audit`, `agent`, `director`, `research`, `user`, `unassigned`
- `state`: `draft`, `backlog`, `analysis`, `in_progress`, `inspection`, `audit`, `dat`, `user_review`, `director_review`, `done`, `cancelled`

Notes:

- `user_review` is displayed as UAT only for tickets with `needs_user_signoff:
  true`; director-routed user information requests also use `user_review`, but
  with `needs_user_signoff: false` and no `user_sign_off` requirement
- `dat` is Director Acceptance Testing, a director-owned gate for `needs_user_signoff` tickets after audit and before UAT
- `draft` is an opt-in pre-triage staging state for director/User prep; it stays unassigned and does not notify until released to `analysis`
- `backlog` is for deferred or parked tickets; `analysis` is for active triage/spec work before a ticket is revived into Implementation (`in_progress`)
- For stages with non-empty `workflow_stages.owner_roles`, the stored assignee
  must be one of those owners or `unassigned`; mismatches are rejected with an
  error naming the stage and legal owners. Empty-owner stages such as `backlog`,
  `done`, and `cancelled` remain unconstrained.
- `blocked_by` is a list of ticket IDs the ticket is waiting on; `blockers` carries the same IDs with a persistent `resolved` flag, and unresolved blockers prevent forward promotion until the referenced blocker reaches `done` or `cancelled`
- `implementation` is an optional director-authored implementation package/spec; ticket body/comments can carry the spec, and only assignee must be set before entering Implementation (`in_progress`)
- `in_progress` is displayed as Implementation and is limited to one active ticket per implementer; extra implementer work is auto-queued as assigned `backlog` with `parked: false`
- `needs_audit` defaults to `true`; setting it to `false` deliberately skips the `audit` stage, then sends completed implementation/inspection work to DAT when UAT is required or to `director_review` otherwise without requiring `audit_signoff`
- `director_review` is displayed as Final Sign-Off and is the director's final gate before `done`
- `audit_prompt` is retained for reference text but is optional in the default workflow
- `commit_hash` stores the verified git commit associated with the ticket when it moves through `submit_to_audit` or `mark_done`; the app verifies non-empty hashes against `TICKET_BOARD_COMMIT_GIT_DIR` before calling the database action, where that environment value may be one git repository path or a colon-separated ordered list of candidate repositories. New writes store the resolved full commit hash, and a write fails with a clear repository-path error if every configured verification repository is missing, and, when one is there but behind a directory the board's account may not search, names that directory and `pkexec switchyard repair-boundary <project>` instead of calling it missing. The SQL schema still enforces hex shape, empty hashes remain absent rather than verified, existing stored hashes are not rewritten, and director hash correction should re-run `mark_done` on the ticket so the correction uses the audited close verb
- `commit_exempt` is an explicit override for non-code/process tickets that should be allowed into `done` without a commit
- `cancelled` is a separate terminal state for abandoned/superseded/won't-do tickets; cancelling requires a non-empty comment reason but no commit/audit sign-off
- `screenshots` is the canonical attachment list; `screenshot` is retained as the first attachment for back-compat with older tools and tickets
- Screenshots referenced by tickets may live in either `/tmp/pgu-frames` or `/home/agent/.claude/pgu-tickets-assets`
- API/write-client attachment paths may still reference `/tmp/pgu-frames` as a transient inbox; once attached to a ticket, each selected image is copied into `/home/agent/.claude/pgu-tickets-assets`
- Clipboard-pasted screenshots are normalized to PNG and staged under `/home/agent/.claude/pgu-tickets-assets` before ticket attachment
- Web uploads can tag a set before attaching. Target uploads are saved as
  `target__upload_<ns>.png`, attempt uploads as
  `attempt-<NNN>-<label>__upload_<ns>.png`, and feedback/freeform labels as
  `<label>__upload_<ns>.png`; untagged uploads keep the legacy
  `upload_<ns>.png` name.
- The detail view groups image attachments into collapsible sets by filename prefix:
  `target__<name>.png` goes into `Target`,
  `attempt-<NNN>-<label>__<name>.png` goes into `Render Attempt NNN - Label`,
  `<label>__<name>.png` goes into a named set such as `Feedback`,
  and unprefixed legacy images go into `Ungrouped`. The newest numbered render
  attempt is expanded by default; older attempts, target references, and
  ungrouped images start collapsed.
- For visual rework tickets, attach reference images with the `target__` prefix
  and attach each new render batch under the next attempt prefix, for example
  `attempt-003-uat-rework__front.png`. Keep the existing descriptive filename
  after the double underscore so lightbox captions remain readable.
- The detail view renders attachments as grouped galleries; click an image to
  view it inline, and hover an image to remove it from the ticket
- Detail image lightboxes can crop an attached render into a numbered Feedback
  set. Crop outputs are named with the source + `x/y/w/h` rectangle and carry
  structured attachment metadata with `source_path`, `source_name`, and the
  original-pixel crop rectangle.
- New transitions into `done` require either a verified `commit_hash` or `commit_exempt: true`
- `draft -> analysis` must use the `release_draft` operation and is restricted to director/User plus configured draft-owner roles
- `analysis -> in_progress` is the default handoff from triage/spec to Implementation
- `file_bug` always creates in `analysis`; if the requested assignee is not an
  owner of `analysis`, the ticket is created as `unassigned` so director triage
  still sees it.
- `start_task` is only coherent for backlog tickets whose assignee can own
  `analysis` or is `unassigned`; other assignees are rejected by the stage-owner
  invariant instead of silently remaining in `backlog`.
- Any state can move to `backlog` to defer work; backlog tickets can be revived to `analysis`
- The default UAT-bound review path is `in_progress -> audit -> DAT (internal state: dat) -> UAT (internal state: user_review, assignee=user) -> director_review -> done`; code-only tickets keep `in_progress -> audit -> director_review -> done`
- Implementer focus is reserved from `in_progress` through agent/director review (`inspection`, `audit`, DAT, and director review). UAT tickets assigned to `user` do not hold an implementer reservation. Finishing/cancelling/parking a reserved ticket auto-activates that implementer's oldest unblocked queued backlog ticket
- Director deferral parks the current ticket as `backlog` with `parked: true`; queued implementer backlog (`parked: false`) is intentionally excluded from idle-stall nudges until it becomes active
- When a ticket is legitimately waiting on another pane, use `scripts/ticket-board-write await-role PGU-N --role perf|inspector|audit|...`; active awaiting markers suppress stall nudges, clear when that role ACTS on the ticket -- a state change or a reassignment -- and expire after the fallback timeout. Do not await your own role: the guarded write path rejects it, and a direct same-actor marker would be self-defeating because the same ticket-activity rule clears it. A comment does not clear it, including a comment by the awaited role: an acknowledgement is not an action, and treating it as one silently dropped escalations (PGU-909/PGU-915). The awaited role's comment, once it has been told of the wait, stops its reminders, tells the ticket's owner once and counts the director's 30-minute escalation from itself (SYRD-1276). The one exception to "does not clear" is a Librarian, whose comment ends the wait. Any other awaited role whose deliverable is the comment itself may clear the marker with `clear-awaiting-role`
- Discretionary idle-stall/backstop nudges route to the director as coordination signals; primary transition/work-delivery notifications still route to the responsible pane
- For new shell-created tickets, use `/home/agent/bin/directorctl ticket-create`; it writes through the board action API.
- Do not hand-write `PGU-N.json` files. The retired JSON store is not a board backend.

Ticket board validation:

- `scripts/ticket-board-test-suite` is the standard one-command validation set
  for ticket-board changes. By default it discovers every
  `tests/ticket_board_*_test.py` and `tests/ticket_board_*_test.sh`, runs all
  runnable suites without fail-fast, and prints per-group and per-suite
  PASS/FAIL/SKIP results plus a summary. Use `--group adjacent` for
  board-adjacent tests outside the `ticket_board_*` namespace, `--group
  host` for repository-hook and Switchyard installation automation, `--group
  frontend` for non-browser standalone tests that import `scripts.ticket_board`,
  `--group browser` for inline Playwright tests that import
  `scripts.ticket_board`, or `--group all` for every group.
- Launcher suites named `tests/team_launcher_*_test.py` are structurally part
  of the adjacent group; they do not need marker comments or board calls.
  Other adjacent suites and the host, frontend, and browser groups are
  discovered from test file content, not manifests. Board URLs, sockets,
  `ticket-board-write`, `ticket_board.write_client`, and
  `ticket_board_ui_harness` mark other adjacent suites. Repository-hook imports
  and the `install-all-repository-hooks` or `install-switchyard` entrypoints
  mark host automation. Remaining inline `scripts.ticket_board` importers are
  split into frontend or browser by Playwright/browser markers.
- A suite that runs useful unprivileged checks while omitting a privileged
  branch prints `COVERAGE REDUCED: <reason>`. The runner keeps it as a passing
  executed suite but reports the reduction on its result and in a dedicated
  summary section; reduced coverage is never a silent pass or a false skip.
- PGU-787 measured the 14 inline browser importers at 13.14s and the full 52
  inline importer set at 21.62s, so `--group all` includes both importer groups
  instead of leaving them as manual-only tests.
- Browser dependency handling lives in the runner. When the Playwright Python
  package is unavailable, every discovered browser-runtime suite in the selected
  groups is reported as `SKIP` by name and counted in the summary instead of
  failing or passing inconsistently inside individual test files.
- The frontend fallback `DEFAULT_STATE_LABELS` map is generated from the
  `workflow_stages` seed in `schema.sql`; update the schema when a workflow
  label changes. `ticket_board_workflow_config_equivalence_test.py` pins the
  generated browser fallback to that canonical source.
- The runner strips live board/socket and pane-hook environment variables before
  launching each suite, so an ambient pane environment cannot redirect tests to
  the production board.
- Environment-dependent skips are reported by suite name with the reason next
  to the result. Use `--fail-on-skip` when the validation environment is
  expected to have every dependency installed; browser skips then make the
  runner exit non-zero while preserving the explicit skipped-suite summary.
  Direct invocation of one browser test is a developer convenience path and may
  fail with the raw missing dependency; use the suite runner when the
  skip-vs-fail convention matters.

PostgreSQL board backend:

- `scripts/ticket_board/schema.sql` is the live board schema.
- A migration that is one transaction (`BEGIN;` first, `COMMIT;` last) and loses a deadlock to the running board is applied again, up to five times, and the log says so; so is `rbac.sql`. Any other error stops at once. Write new migrations in that shape.
- `scripts/ticket-board-migrate` records migration filenames by `name` in
  `ticket_board.schema_migrations`; new migrations must use the collision-free
  `pgu<num>_slug.sql` naming scheme. Take the number from
  `python3 tests/next_migration.py SYRD-N` (docs/ticket-board-service.md,
  "Choosing a migration number"). The legacy `270-287` numbered filenames
  are preserved as historical names and backfilled as already-applied when a DB
  was provisioned directly from `schema.sql`.
- Migration apply order is the number in the name, then nothing else
  (`scripts/ticket_board/migration_order.py`, SYRD-617): `pgu1000` follows
  `pgu999`. One number is one file; a reused number, a leading zero or a
  malformed name is refused before anything is applied. Test helpers that need
  the order use `ordered_files()` and `key()` from that module, never a text
  sort or a string comparison of names. If two unapplied
  migrations genuinely depend on each other, rebase/combine them before merge
  rather than expecting the runner to infer dependencies.
- Tickets are stored in normalized ticket, blocker, comment, and attachment tables.
- The PostgreSQL backend requires psycopg 3 at runtime and for
  `tests/ticket_board_postgres_backend_test.py`. Ubuntu 24.04 / noble packages
  `python3-psycopg` as `3.1.17-2`, below the `psycopg>=3.3,<4` pin, so
  `scripts/install-switchyard-prereqs` installs Psycopg into a
  system-site-packages venv at `/opt/switchyard/venv` and the service renderers
  use that interpreter when it exists and is executable. The board also imports
  Pillow at module scope; install it with apt `python3-pil` or pacman
  `python-pillow`. Verify runtime dependencies and the board entry point with
  `/opt/switchyard/venv/bin/python -c 'import psycopg, PIL; print(psycopg.__version__, PIL.__version__)'` and
  `/opt/switchyard/venv/bin/python /home/agent/pgu-ticketboard-live/current/scripts/ticket-board.py --help`.
  On Arch/CachyOS, install Psycopg with `sudo pacman -S python-psycopg` or keep
  the user-pip path from the prereq script.
  `scripts/ticket_board/requirements.txt` records the equivalent pip
  dependency for non-system Python environments.
- `scripts/ticket_board/rbac.sql` creates the login roles for each board pane/service role without setting passwords and grants minimal table/column permissions; only `director` can update `tickets.manually_controlled`
- `tickets.manually_controlled` defaults to `false`; transition and notification gates must no-op when it is `true` so the director can hand-manipulate exceptional tickets, but state changes still normalize the assignee to the target stage owner before enforcing the stage-owner invariant
- The PGU-207 trigger layer enforces workflow gates, maintains `ticket_notification_state`, emits `pg_notify('ticket_board_state_transition', ...)` on state transitions, and exposes `notify_due_nudges()` for the 5-minute pg_cron reminder cadence. The notify listener reconciles missed transition notifications on reconnect so listener downtime does not drop implementation/audit/review nudges.
- Transition notifications are not queued back to the same `ticket_board.caller_role` that caused the transition; the trigger still emits a wake notification for listeners to reconcile state.
- Notification delivery is traced in `ticket_board.notification_trace`; use `scripts/ticket_board/dump_notification_trace.py --ticket-id PGU-N` to inspect enqueue/send/drop/ack/failure history for spurious-ping reports. High-volume diagnostic rows such as claim/requeue/gate-defer are pruned after a short retention window.
