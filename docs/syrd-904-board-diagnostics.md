# SYRD-904: a read-only diagnostics answer on every board

`GET /api/diagnostics` tells anyone who can reach a board how its tenant is doing. Nothing has to be read from the
tenant's account to answer it, so it works the same for a board on this host as for a board in a VM, forwarded to
the host's 127.0.0.1.

**Why.** On 2026-11-28, no ocstab role received a notification for about five minutes after a reboot. syrd could not
tell why: read-only board GETs showed only that OCSTAB-11's delivery was `pending, role_runtime_unassigned`.
Which panes were up, which roles had registered and how the listener was doing all sat in the tenant's own account.

## Reading it

From any account on the host, using the board's port from root's unit file (world-readable):

```sh
port=$(grep -o -- '--port [0-9]*' /etc/systemd/system/<slug>-ticket-board.service | cut -d' ' -f2)
curl -s "http://127.0.0.1:$port/api/diagnostics" | python3 -m json.tool
```

Your own board is `"$TICKET_BOARD_URL/api/diagnostics"`. A board whose database predates the migration answers
`{"available": false, ...}` along with its release.

## What it says

**`roles`:** every role the board declares, with:
- `active`, `runtime` and `target` (its tmux target);
- `pane`: `up` and `process_live`, as the listener last saw them, and `seen_at`;
- `registration`: `runtime`, `target`, `registered_at`, `generation`, and whether it `matches_declaration`. It is
  null when the role never registered;
- `model`: the `--model` (or `-m`) its registered process was started with. Null means the runtime's default;
- `state`, one of:
  - `registered`
  - `registered, process gone`
  - `registered, process unknown`
  - `pane up, not registered`
  - `no pane, not registered`
  - `not registered, pane unknown`
  - `inactive`

  The OCSTAB-11 case reads `pane up, not registered`.

**`listener`:**
- `running`: it publishes itself every 10 s, and a row older than a minute reads as not running. While it is not
  running, no pane, process or model is reported from its last word.
- `pid`, `process_started_at`, `connected_at`, `published_at` and `seconds_since_published`.
- `build_id`.
- `last_delivery`: time, role and kind, from the board's own delivery trace.

**`deliveries`:**
- **`pending`:** the notices waiting, grouped by why they wait. Each group has its `count`, the oldest one's age,
  `next_attempt_at` (and seconds until it; negative means overdue), and the count per role. The reason is the
  listener's own, cut to its name:
  - `role_runtime_unassigned`, `work_paused`, `provider_quota_hold`, `provider_account_hold`,
    `owner_background_work`, `background_work_authorized`, `runtime_assignment_unresolved`, `ticket_context_…`;
  - `pane busy`, `finish current` and `board write in flight`;
  - `queued`: not tried yet, or nothing went wrong.

  Anything else, such as a raw send error, is `other`, so no free text the listener once recorded is shown.
- `in_flight`: notices claimed for delivery right now.
- `dead_lettered_last_day`.

**`held_by_pane`** (SYRD-1089): each role whose notice waits for its pane, with the `count`, the oldest one's age,
the next attempt, the gate's `reason` (`pane_content_changed`, `human_composing`, ...) and `why` in words. It is empty
when no pane holds a notice. `switchyard status` prints the same, one line per role. It needs no migration.

**`work_pause`:** the drain or stop that stands, with its mode, who began it and when, why, and `stop_since`.
Otherwise null.

**`release`:**
- `build_id`, the same as `/api/build`;
- `started_at`: when the board process started;
- `schema`: the newest migration its database ran.

**Nothing secret.** The answer holds no token, no notice message or payload, no worktree or session path (unlike
`/api/runtime-assignments`), no transcript and nothing from any file. Every value is a role name, a runtime, a tmux
target, a model name, a time, a count or a short reason. `tests/board_diagnostics_test.py` pins the field names and
looks for a planted token, a message, the paths and the write token.

## How it is built

**The board service reads the database, nothing else.**
- The board runs as the shared `boardsvc` account, which must never read an owner's file (SYRD-872). So the listener,
  which runs as the owner, publishes what only it can see.
- Every 10 s, and at once on each new database connection, `scripts/ticket_board/listener_health.py` calls
  `ticket_board.note_listener_health` with:
  - its pid, process start, connection start and build;
  - for each active role with a runtime: whether its tmux pane exists (at the target it registered, or else the one
    it declares), whether the registered process is still the one that registered (pid and start time), and that
    process's `--model`.
- That function is listener-only, and it keeps only booleans and a plain model name, for roles the board declares.
- `ticket_board.board_diagnostics()` assembles the answer. Only the board service may call it.
- `scripts/ticket_board/board_diagnostics.py` serves it and adds the board's build and start time. The build is the
  one the server resolved as it started, the same one `/api/build` answers: the server hands it to the app. So a
  request opens no file and starts no process, and importing the board's code runs nothing either (SYRD-916). A test
  watches both through Python's audit hooks.
- **The listener never stops delivering because of this.** A publish that fails (a missing grant, a database older
  than the migration) is logged as `listener health not published: …`, and the pass goes on to deliver.

**The migration:** `pgu1065_syrd904_board_diagnostics.sql` (schema.sql carries the same). It adds:
- the one-row `listener_health` table;
- the functions `note_listener_health`, `notification_wait_reason` and `board_diagnostics`;
- grants in `rbac.sql`: the listener writes its health, and the board service reads the answer.

Until a tenant is upgraded, its board answers `available: false`. Until its listener runs the new release, the
answer says `running: false`.
