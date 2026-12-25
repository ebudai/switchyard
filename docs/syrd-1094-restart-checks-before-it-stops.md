# SYRD-1094: a restart that could not start again stops nothing

On sapi (2026-12-23) `switchyard vm-restart sapi` restarted the VM and then refused to start the project. Six roles
were configured for `claude-opus-5-6` and their conversations last ran `claude-opus-5-5`, although their panes had
been started with `--model claude-opus-5-6` and had done no turn since.

## A pane started on the configured model is that choice

Each launch already writes what it decided into the pane's launch log (`resume_history`, SYRD-569). The entry now
also carries the CLI, model and effort the pane was given. The drift check (`role_model_drift`) reads the latest
launch that left a pane running: if it is a Claude launch newer than the conversation's last turn, a field it gave as
configured is no drift. A role nobody has given work since its model changed no longer blocks a start.

It still does when:
- a model or effort was picked in the pane since that launch (below);
- the latest launch gave something else, or ran another CLI (a provider fallback);
- the pane was started by an earlier release, whose log entries name no model. A role whose model was changed before
  the upgrade, and has had no turn, still needs `reconcile-role-models` once.

## What counts as a pick

Measured with Claude Code 2.1.354, offline, each pick made in an idle pane:

| Pick | What it leaves | Seen |
| --- | --- | --- |
| `/model`, `/effort`, the `/model` picker, its session-only `s` | `<command-name>/model` or `/effort` in the transcript | yes |
| a model set in `/config` | `<command-name>/config`, then output saying `Set model to ...` | yes |
| Alt+P, Enter | no transcript record; `model` or `modelSettings.*.effortLevel` changes in `~/.claude/settings.json` | yes |
| Alt+P, `s` (this session only) | nothing on disk; a line on the screen | **no** |
| Alt+P, Enter, on the model already saved as default | nothing on disk; a line on the screen | **no** |

So a launch also records the account's saved default, and a later check compares it. A settings file that cannot be
read, or is a link, cannot be compared, and holds the role.

**The default is the account's, which the roles share.** A change is credited to another role, and holds nobody else,
when that role's transcript shows a command since this role's launch that saved every value that changed (a
session-only pick saves nothing, and another model or effort than the saved one accounts for nothing). Where the change
is the only sign of a pick, the role is held, and the refusal says that the account's saved default changed since the
role started, that another role's pick can be the reason (an Alt+P pick names no role), and prints the command that
goes on:

```
switchyard reconcile-role-models <slug> --role <role> ... --keep configured
```

with `switchyard vm <slug> -- sudo` before it for a project in its VM. Use it when nobody picked a model in those
roles; `--keep running` would record the old turn, not the new default.

**The two that are not seen.** A role whose last turn ran another model than the configured one, given such a pick
and then restarted before any turn, comes back on its configured model without a word. Before this change that
restart was refused, because of the older turn, not because the pick was seen. Where the last turn ran the configured
model, such a pick was already replaced by a restart before this change. A `/model` pick followed by no turn and no
other command was not seen before either: the check read turns. The Director accepted this gap (SYRD-1094).

## The question before anything stops

`switchyard start <slug> --check` (not listed in help) says whether a start would be refused over a role's model,
for every role, and changes nothing. It exits 76 when it would.

| Command | Where it is asked |
| --- | --- |
| `restart`, `vm-restart`, `vm-upgrade` of a VM project | by the VM's runner, in the guest, before it detaches a tab or stops a pane |
| `restart` of a host project | before its stop |

`switchyard stop` is not held: stopping is what was asked. The runner asks through the guest's tenant control helper
(`start-check`). A helper from an older release does not know the question; that is said, and the restart goes on.
So the check is in force once the host runs this release and the project in the VM has been upgraded to it
(`switchyard upgrade`, which restages the helper): installing the release in the VM is not enough.

Only the model refusal is checked. A start can also stop on a CLI that is missing or not signed in; those are not
asked about in advance.

## Commands typed on the host

The refusal of a project in a VM names `switchyard vm <slug> -- sudo switchyard reconcile-role-models ...`, to be run
on the host. Which other commands cross into a VM (SYRD-1085 has the rule):

| Verb | From the host, for a project in a VM |
| --- | --- |
| `start`, `stop`, `restart`, `recover-display`, `vm`, `vm-upgrade`, `vm-restart`, `vm-install-release`, `paste-image`, a bare `switchyard <slug>` | run there |
| `attach` | run there, on this terminal (new here); refused as below when the host holds no record of the VM |
| `present`, `set-role-runtime` and the other Director's-pane verbs | refused; names the Director's pane |
| `reconcile-role-models`, `restart-role` and every other verb | refused; prints the `switchyard vm` command |
| `status` | a moved project's row says `in-vm` and names the command; its archived copy is no longer read |

A project created in its VM has no copy on the host. `reconcile-role-models`, `restart-role` and `set-role-runtime`
now name the command for it instead of "unknown project"; `attach` runs there.

## The closing message

The missing panes rule was named after any failed start in a VM. It is now named only when sudo would ask for
a password (found by running a no-op pane word with `-n`: SYRD-1135); when the VM already gave its reason (status 1 or Ctrl-C 130) the closing line is omitted so
the VM's reason and command come last, and for other non-zero statuses it gives a neutral note with the status.
