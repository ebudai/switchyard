# SYRD-1085: commands aimed at a project that moved into its VM

On 2026-12-23 sapi's Director stopped in its VM. `switchyard recover-display sapi`, the command its own message named,
refused from the host because of `main`. It had loaded the copy archived on the host and compared it with the live
board in the VM, whose port the host forwards. Had `main` matched, it could have started a second Director.

## One check

`scripts/archived_copy.py` decides, from root's registry record, whether a command is aimed at a project moved off this
machine. `switchyard_main` asks it once, before any command loads a project, and `team-launcher` asks it too. It
refuses by default. A command is let through only if it is on one of three short lists: it works in the VM already, it
only reads, or its project does not exist yet. Since SYRD-1094 `attach` also goes through, and crosses into the VM
(`docs/syrd-1094-restart-checks-before-it-stops.md`). The privilege wrapper asks the same check, so a refusal never asks for a
password first.

The refusal names the command that does the work, by the way that verb accepts: `sudo` through `switchyard vm`, `pkexec`
for an operator's decision, or the project's own Director pane. `set-role-runtime` is the Director's. Root may only
repair a stopped role's model while the Director is stopped too (SYRD-593), so that form is named beside it, with its
condition, when the command could be that repair.

The check is not in `load_project_config`. The migration reads the archived copy on purpose, in both directions, and so
do the root-side checks around it. Each would have needed an exemption, and an exemption on the loader would hide the
next command that should not have one.

## One role's record does not decide another's

`recover` used to refuse if any role's live record differed from the saved configuration. Now:

- A role on one of its declared provider fallbacks does not differ. The board shows a role's record only while it runs
  its declared runtime or a declared fallback, so if the declared runtime is the configured one, the other CLI is a
  fallback. This holds for `present`, `attach` and `recover` alike.
- For any other difference, a command that acts on one role (`recover`, `attach`, a slot reconnect) refuses only if it
  is that role's. For the others it prints one warning and goes on. A record that points at another project's session is
  never followed.
- `present swap`, `show`, `hide`, `restore` and `focus` write the whole window's layout, so they still hold every role
  to its record.

## Messages

After a failed self-restart the Director's recovery is `switchyard recover-display <slug>`. Every other role's is
`sudo switchyard restart-role <slug> <role>`; it used to name `recover-display`, which recovers only the Director. In a
project's own VM the pane says to run it on the host, and names the form that crosses into the VM.

## The phone notice

The phone notice for a stopped Director did not reach a project in a VM: the bridge skipped it from SYRD-1018 until
SYRD-1114 (`docs/syrd-1114-vm-director-stopped.md`). It names the command this note made work.
