# SYRD-1108: moving back a project whose origin is served from its VM

`switchyard-project-vm-migrate to-host` never finished for such a project. It stopped the VM copy, waited for the
tenant's processes, and refused after about six minutes with the origin's `git daemon` still listed.

## Cause

`to-vm` serves a bare origin from the VM with `switchyard-origin-<slug>.service`, which runs as the project's owner.
`quiesce` (SYRD-995) waits until nothing of the tenant's accounts runs but the user manager and session services.
`to_host` called it before `unserve_origin`, so the daemon was always still there.

## The order now

1. `switchyard stop` in the VM.
2. `systemctl stop` of the origin's unit. It is not disabled and the host's git is still sent to it: nothing has moved
   yet, and a VM that reboots brings the daemon back.
3. The wait, the final copy (the origin included), the board's rows, the checks.
4. The host copy unlocked and its "moved to the VM" mark cleared. This is where it takes over.
5. `unserve_origin`: the host's redirection removed, then the VM's daemon disabled.
6. The host copy started, the VM copy archived.

`unserve_origin` moved from before step 4 to after it. It also removes the host's redirection first now, so a VM that
stops answering at that point cannot leave the host's git sent to it.

## A move back that fails

Anything that fails in steps 2 to 4 -- a refusal, any error, Ctrl-C -- is undone by `restore_guest`: the host copy
archived again if it was being unlocked, the origin's daemon started, the VM copy started. Each is tried whatever the
one before raised, and what could not be done is said with the command that does it. Before this ticket a failure
unlocking the host copy or clearing its mark undid nothing.

The command said before the undoing starts also names the origin's, so a second Ctrl-C cannot hide it:
`switchyard vm <slug> -- sudo systemctl start switchyard-origin-<slug>.service`.

From step 5 on the host copy is the one that runs, as before: a board port still held or a start that fails leaves the
VM copy stopped and not archived, and the origin is the host's.

## A role's own process

`quiesce` and what it counts are unchanged. A role's CLI still exiting is waited for, and the move refuses if it
stays.

## The other paths named in the ticket

`restore_host` and a retry of `to-vm` stop a served VM copy without calling `quiesce`, and `archive` only disables the
board's units, linger and the accounts' logins. Neither waits for the daemon. The one wait on the VM's side is
`to_host`'s.

## Measured since

`tests/vm_kit/vm_kit.py check-move` (SYRD-1145) runs these moves between a host and a real VM: a round trip with a
served origin, and two moves back that fail after the daemon was stopped ([the review VM](syrd-857-test-vm.md)).
When this change was made, none had been run: `tests/project_vm_move_origin_test.py` holds the unit, the redirection
and the processes as state and runs the real `to_host`, `quiesce`, `leftovers`, `unserve_origin` and `restore_guest`
over them.
