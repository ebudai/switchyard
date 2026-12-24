# SYRD-773: a rolled-back deploy names the check that failed, and the journal keeps all of it

## What happened
On 2026-11-13 a syrd `deploy-release` rolled back with exit 3. Its only account of why was the first 400 characters of
the deploy's stderr: `rolled back: deploying 48c426a7... failed (exit 3): [ticket-board-service] skipping ...
[ticket-board-service] canary-pass for /opt/switchyard/releases/48c426a73af8ef92`. It stopped mid-path.

Root's rollout journal had the same cut text. It records what the privileged action prints, and
`deploy_release_in_transaction` piped the deploy's own streams and printed only that problem. Five checks after the
restart can each roll the deploy back. Which one failed, and what it said, was lost, and the tenant account cannot read
the board's systemd journal.

## Now
`deploy-restart` (`ticket-board-service.sh`) names the check that failed. Each of the five calls `rollback_live_service`
with its name. The checks are:
- `http-smoke`;
- `live-build-id`;
- `commit-repositories`;
- `listener-pane-state-authority`;
- `system-runtime`.

Before rolling back, it writes one fixed line, `[ticket-board-service] post-restart-check-failed: <name>`. The check's
own output is just above that line. The rollback's messages then name the check:
- `post-restart check <name> failed; rolling back current to <previous>`;
- then `rollback-pass; restored <previous> after <name> failed`. If the rollback's own smoke check fails, the deploy
  dies saying so.

`deploy_release_in_transaction` hands a failed deploy to `scripts/deploy_failure_report.deploy_failure`, which does two
things:
1. **It prints every line the deploy wrote**, stderr then stdout, as `switchyard:   [stderr] ...`. Root's rollout
   journal records what the privileged action prints, so it now keeps the deploy's whole account, within the journal's
   own 4 MB stream and 64 KB line limits. Each line is shown as plain text (`phone_text.clean_text`), because the deploy
   repeats what the board answered.
2. **It returns a one-line problem that names the check:** `rolled back: deploying <sha> failed (exit 3): the
   post-restart check <name> failed; its full output is in root's rollout journal (switchyard rollout-log <project>
   --output)`. A failure that names no check, such as an earlier step, is quoted from its **end**, where the failure
   is, with the same pointer.

## Tests
`tests/deploy_failed_check_report_test.py` covers each of the five checks failing in turn:
- **The real script:** the real `deploy_restart_service` and `rollback_live_service` run, sourced, with the earlier
  steps stubbed.
- **What it writes:** it exits 3 and names the check, as does the rollback's result.
- **The journal:** the output goes into a real rollout-journal job attempt. The problem names the check, and the
  journal holds the check's whole message (over 2,000 characters), uncut and in order, with nothing truncated.
- **The list of checks:** every rollback in `deploy_restart_service` names one of the five, in order.
- **No check named:** the output is quoted from its end.
- **Plain text:** a board's escape characters are printed as plain text.

## SYRD-1095: a rollback by hand
What follows is about the `deploy-restart` that root's `deploy-release` runs. One run by hand also checks the build it
restored, and names every rollback that failed, including one whose restart failed: see "Controlled deploy / restart" in
[ticket-board-service.md](ticket-board-service.md).

## SYRD-775: a rollback that failed is said plainly
When a check fails and the rollback cannot run, or does not pass its own smoke check, `rollback_live_service` exits
with status 1. Before that it writes a second fixed line, `[ticket-board-service] post-restart-rollback-failed: <name>`.
It is written in both cases: when there is no previous release to roll back to, and when the restored release does not
pass its smoke check.

A rollback can also stop without either line. Its restart (`systemctl restart`, `daemon-reload`, the unit's reload
check) can fail, and `set -euo pipefail` then ends deploy-restart there, after the `current` link was already put back.
So `deploy_failure` also treats as failed any rollback that did not finish: a check was named, there is no
`rollback-pass`, and the exit is not the rolled-back 3. It quotes only what the rollback itself said, never the failed
check's earlier error line. That is the rollback's last `ERROR:` line if it has one. Otherwise the problem says "the
rollback stopped before its smoke check" and quotes the rollback's last line of output, such as systemctl's `Job for
... failed`. A rollback that passed, followed by a listener that would not start, also exits 1, but has `rollback-pass`;
the board is back, and that is not called a failed rollback (Audit of the first candidate).

`deploy_failure` then returns a problem that opens `rollback failed:` (`ROLLBACK_FAILED`), much as a clean rollback's
problem opens `rolled back:`. It reads: "the post-restart check <name> failed and the rollback did not pass its smoke
check (or: there was no previous release to roll back to): the board may not be answering (<deploy-restart's last
`ERROR:` line, as plain text>)", followed by the pointer to the journal.

For such a problem, `tenant_release_deploy`'s summary no longer says "the board still names <before>", which read as the
board being back to normal. It says that the board's release link names `<before>` again, but the board did not pass
its smoke check on it, so it may not be answering.

`tests/deploy_failed_check_report_test.py` covers both cases through the real `rollback_live_service`. It also runs the
real `deploy-release` path (`catalogued_deploy_release_test`'s host), fed deploy-restart's real output for a failed
rollback, and checks that its summary says so.
