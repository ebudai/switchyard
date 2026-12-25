# SYRD-1162: Open tenant-controlled files with `O_NONBLOCK` before checking `S_ISREG`

## Problem

`scripts/no_follow_records.py` (`read_plan_no_follow`, and through it `read_tenant_document_no_follow`) opened files
with `O_RDONLY | O_NOFOLLOW` and only afterwards called `os.fstat(fd)` to verify `stat.S_ISREG(info.st_mode)`.
When a tenant placed a named pipe (FIFO) at the target path, `os.open` blocked waiting for a writer and the `fstat`
check was never reached.

In `switchyard-user-notify.service` (`scripts/user_notify.py`, running as root across every registered project in a
single loop with no watchdog), one project putting a FIFO in place of its Director restart record or its generated
config (for a registry entry without `board_ui`) would stop the bridge pass for every project on the host.

The same blocking open-then-check hazard existed in other root readers of tenant- or user-controlled files, including
`scripts/ticket_board/openrouter_free.py` (`read_record`, called by root's `switchyard status` through
`hermes_openrouter.status_lines`).

## Fix

- Add `os.O_NONBLOCK` to `os.open` in:
  - `scripts/no_follow_records.py` (`read_plan_no_follow`)
  - `scripts/ticket_board/no_follow.py` (`_read_document`)
  - `scripts/github_identity.py` (`_read_no_follow`)
  - `scripts/agy_credential.py` (`_open_agy_source_token`, `_agy_credential_state`)
  - `scripts/role_credentials.py` (`_try_open_credential_source`)
  - `scripts/ticket_board/image_handoff.py` (`_open_owned`)
- Change `scripts/ticket_board/openrouter_free.py` (`read_record`) from `Path.read_text` to
  `os.open(..., O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)` followed by `stat.S_ISREG(os.fstat(fd).st_mode)`,
  returning `None` for non-regular files and symlinks.

On Linux/POSIX, `O_NONBLOCK` has no effect on regular files and causes `open` on a FIFO with no writer to return
immediately so `fstat` rejects it with `"is not a regular file"` (or `None` / unusable).

## Other audited `os.open` sites left unchanged

- `scripts/hermes_local_profile.py` (`_head`): left to SYRD-1142, which handles `~/.hermes/config.yaml`.
- Root-owned-only system paths (not tenant-writable): `scripts/owner_writes.py`, `scripts/root_recorded_owner.py`,
  `scripts/database_auth_transition.py`, `scripts/display_bridge.py`, `scripts/privileged_runtime_plan.py`,
  `scripts/tenant_release_deploy.py`, `scripts/ticket_board/tenant_upgrade_rule.py`,
  `scripts/ticket_board/board_identity.py` (`_release_serves_build`), `scripts/ticket_board/privileged_jobs.py`,
  and `scripts/ticket_board/rollout_journal.py`.
