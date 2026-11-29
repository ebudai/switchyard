# SYRD-932: the deploy's process-binding check reaches a process outside every pane

## What happened

On 2026-11-29, sapi's `deploy-release` of 70b3b1f1 (attempt 0103) passed its canary, its HTTP smoke and its live
build check. It then failed its post-restart `system-runtime` check, and rolled back:

    ticket-board socket process-binding check FAILED: this deployment could not reach a process outside every pane,
    so the unregistered-claim check was never actually made

Its preview had said READY. syrd's deploy of the same release, from the syrd Director's pane a minute earlier, passed.

## Why

`ticket-board-socket-smoke` proves the board still refuses a bare `register-caller` claim from a process with no
role. To be a fair stand-in for a stranger, the claiming process must have no pane above it. The deploy itself is a
descendant of the Director's pane: privileged-action, then pkexec, then the helper, then `sudo -u <tenant>`, then
`ticket-board-service.sh deploy-restart`. So the check leaves the pane by orphaning a process: `setsid`, fork, and
the middle process exits. It then asks `session_identity` whether a pane is above the orphan. That design dates from
SYRD-136.

An orphan is adopted by its nearest ancestor that is a **child subreaper**, and by init only when there is none.
`switchyard-bounded` is a subreaper: it reaps what its command leaves (SYRD-840). A role CLI's tool runner can be
one too. Under such an ancestor, the orphan is adopted back inside the pane, `session_identity` finds the pane, and
the check refuses to make the claim. This was measured from an ops pane:

- **plain:** the orphan's parent is `systemd` (the user manager), and no pane is above it. The check passes.
- **under `switchyard-bounded`:** the orphan's parent is `switchyard-bounded`'s python, below `claude` and
  `tmux: server`. With main's probe, the check fails with sapi's exact message.

**syrd took the same path.** Its board is a system unit too, so `deploy-restart` ran the same `system-runtime`
check. A `deploy-restart` that succeeds has its output captured, not printed, which is why syrd's log shows only
"board release deployed". The difference was what sat above each deploy in its Director's pane.

## The fix: reach a stranger, don't relax the verdict

- **The orphan first, as before.** When it is outside every pane, it makes the claim.
- **When the orphan was adopted inside the pane,** the claim is made by a transient unit of the account's own systemd
  manager:
  - the command is `systemd-run --user --wait --pipe --collect`, running the same script with `--claim`;
  - a unit of the manager has the manager as its parent, and no pane is above it;
  - the account's user manager is found at `/run/user/UID`, never through an inherited environment, which may name
    another account's manager;
  - root's claim goes to the system manager;
  - the unit carries `RuntimeMaxSec` as a hang guard.
- **The `--claim` side checks again.** It refuses to make the claim if a pane is above it, so a manager that ran it
  inside a pane is no proof.
- **"Could not make the check" stays a failure.** When neither route reaches a process outside every pane, the check
  fails with sapi's message, followed by both reasons: who adopted the orphan (`still-owned under PID (COMM)`), and
  what the manager said or did.
- **A pass says which process made the claim:** "an orphan of this process", or "a transient unit of this account's
  own systemd manager, because an orphan of this process was adopted inside the pane (…)".

**Only "still-owned" moves the claim to the manager (SYRD-939).** An answer the orphan got from the board is final.
A 200 fails as "an unregistered process was granted director", and a 500 fails as neither a grant nor a refusal. A
retry through the manager could turn a broken boundary into a pass, so there is none. With no subreaper above, the
orphan makes the claim and the manager is never asked. A `systemd-run` that exits non-zero has not answered, even if
it printed a line first: the line is kept in the reason and never judged.

## The preview predicts it

The release smoke (`scripts/release_smoke.py`, [SYRD-854](syrd-854-release-smoke.md)) is run by preview-upgrade and
again by deploy-release, before anything live changes. It now runs the release's own `ticket-board-socket-smoke`:

- **from where the deploy will run it:** the same pane ancestry, through the same pkexec, as the tenant account;
- **against a second throwaway board with no role account mapped,** because the smoke's first board maps the account
  to director for its trials.

A check that cannot reach a stranger is now NOT READY at the preview. At the deploy, it refuses before the listener
stops or the database migrates, instead of rolling back after the restart. On a good release this step says:

    release smoke: the deploy's process-binding check passes from here: ticket-board process binding refused an
    unregistered process as expected (HTTP/1.1 403 Forbidden); the claim was made from … <route>

## Tests

- **`tests/ticket_board_deploy_smoke_boundary_test.py`:**
  - **Under a subreaper.** The probe runs as its own subreaper, as `switchyard-bounded` is, so it adopts its own
    orphan. A stand-in manager, which the suite starts and orphans outside every pane, runs what the `systemd-run` on
    `PATH` is handed. The claim passes; the board sees it from a process with no pane above it; the message names
    the route and who adopted the orphan; and `systemd-run` was asked `--user --wait --pipe --collect` with the
    probe's own `--claim` for this socket and release.
  - **No way out.** A manager that fails, as a missing bus does, gives the failure with both reasons, the manager's
    in its own words. A manager that runs the claim inside a pane gives "ran it inside a pane too". In both cases no
    claim is made.
  - **The account's own manager.** For an account it is `/run/user/UID`, even when the environment names root's.
    For root it is the system manager.
  - **The verdicts.** `still-owned under …` and `unreachable …` fail, with their reasons. A pass names its route.
  - **An orphan's answer is final (SYRD-939).** The board grants or errors on the first claim and refuses every later
    one. The probe runs from the stand-in manager, so no subreaper is above it. It fails on the 200 or the 500, the
    manager is never asked, and the board sees one claim.
  - **The plain route.** With no subreaper above, the pass names "an orphan of this process", the manager is never
    asked, and the claim comes from no pane.
  - **A failing `systemd-run`.** One that prints `HTTP/1.1 403 Forbidden` and exits 1 fails the check, with the line in
    the reason.
  - **Under `switchyard-bounded`.** The suite passes there too. A subreaper above the suite adopts its orphaned stand-in
    back inside the pane, so the stand-in is then started as a unit of the account's user manager. When neither
    route is outside every pane, the suite stops with one line ("run this suite outside switchyard-bounded, or where
    the account's user manager answers: …", exit 2), not a failed check.
- **`tests/release_smoke_test.py`:**
  - on HEAD, the smoke says the deploy's check passes from here, with the board's 403;
  - a release whose check cannot reach a stranger is NOT READY at that step, before any dry run.
