# Signing in from the start of a VM project (SYRD-1080)

On 2026-12-23 the User ran `switchyard sapi` after sapi's VM had been off for days and its Claude login had ended. The
start printed Claude's sign-in link and "Paste code here if prompted >". The pasted code was echoed in clear text,
reached nobody, and the start hung.

## Cause

The start in the VM ran with `</dev/null` over ssh without a terminal (`project_vm_attach.present_script` and
`lifecycle_script`), and the host passed it `/dev/null` too (`project_vm_panes`). The sign-in phase still started the
CLI, so its output reached the User and their typing reached only their own terminal.

## With a terminal

`switchyard <slug>`, `start` and `restart` pass their terminal through `sudo` into the runner, which runs the guest's
launch over `ssh -tt` (with `-e none`, as a tab's). A terminal carries output and errors on one stream, so the window's
facts, which must come back alone on stdout, are read by a second ssh after the launch. Without a terminal the one-ssh
script runs as before.

## Without one

In a project VM (`vm_placement.declared_project`), a start whose stdin is no terminal runs no step a person answers.
A signed-out CLI, or one whose first run is unfinished, stops the start and is named with the command that signs it in.
A folder not yet trusted is reported as a warning, and its role's pane asks. A tab reattaching after a VM restart has a
terminal but never passes it: nobody asked for a sign-in there.

The command is `switchyard vm <slug> -- sudo -u <owner> env -C <home> HOME=... PATH=... <login>`. It names no login
shell, because the owner's may not be installed in the VM (sapi-agent has `/usr/bin/fish`). It is also added to the
report when a sign-in in the VM was asked and not finished.

Nothing changes on a host: a host tenant's start, and `switchyard new`, sign in as before.

## Tests

`tests/project_vm_sign_in_terminal_test.py` runs the whole route on a real pty: the host command, the runner's `pane`
verb, a stand-in `sudo` and `ssh`, the real sign-in phase in a declared VM, and a stand-in `claude` that reads a code
with echo off.
