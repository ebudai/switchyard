# SYRD-1114: the phone notice for a stopped Director in a VM

SAPI's Director did not come back from its own restart on 2026-12-23, and no notice went out. Since SYRD-1018 the host's
phone bridge returned for a project in a VM without looking, because the Director's record and process are in the VM.

## How the host learns it

- **The guest answers.** `scripts/vm_director_check.py <slug>` runs in the VM as root and prints one line:
  `{"schema": "switchyard.vm-director-check.v1", "stopped": "<transaction or empty>"}`. It uses the bridge's own rule,
  `user_notify.stopped_director`, which a project on the host is judged by too: the Director's self-restart record says
  `stopped` and the board registers no live Director process. A tenant with a suspension record (`switchyard stop`) is
  never reported.
- **The supervisor asks.** `project_vm_supervisor` runs that check every 60 s through the guest's admin, over the ssh it
  already uses for the lanes, the report link and the paste sweep, and writes the answer to `director` in the VM's status
  record. No port or connection is new.
- **The bridge reads.** For a VM project it takes `director.stopped` from the status record, read with the same ownership
  checks as the board's address, and only while the VM is up (`project_vm_status.judge`). The event's key is the
  restart's transaction, so one stop is one message.
- **Host projects too.** `role_self_restart.outcome_path` now resolves `<project>-ticket-board/pane-state` (rather than
  hardcoded `pgu-ticket-board`), so a host project's restart record and lock live in its own directory even without the
  pane's environment.

## What the guest is trusted with

Only whether to send, and which restart. Anything that is not a 32-digit hexadecimal id is dropped by the supervisor,
the message's text is the bridge's own, and the slug is the host's.

## What sends nothing

- A restart still running (`armed`), or one that completed.
- `switchyard stop`, in the VM or from the host, and a VM that is powered off: the bridge reads nothing from a VM that is
  not up.
- A check that failed, hung past 60 s or answered something else. The status record says why.

A VM that is down without having been stopped is already reported: the bridge's board read fails and the VM's record says
`failed` or `down`, which is a `project_outage` notice. No Director notice is sent for it.

## Limits

- As on the host, only a self-restart that ended `stopped` is noticed. A Director whose pane dies outside a restart is not.
- The answer is up to a minute old, so a Director recovered within a few seconds of stopping may still be reported.
- Both releases matter: the host's supervisor takes the change up when the VM's unit restarts, and the check needs the
  guest's release.

## Tests

`tests/vm_director_stopped_test.py`: the guest's rule with the real suspension writer, the supervisor's loop with a
stand-in ssh, and the bridge reading status records written by the supervisor.
