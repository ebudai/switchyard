# A batch sweep does not run what only a pane can (SYRD-1207)

A batch sweep runs as a `systemd-run --user` unit. Two suites were red in every
batch and green from a role pane:

| Suite | What the unit lacks |
| --- | --- |
| `ticket_board_deploy_smoke_boundary_test` | a role pane above the run |
| `project_vm_test` | a cpu controller on its cgroup (`memory pids` only, so no `cpu.max`) |

## The rule

`tests/sweep_needs.py` probes both needs. A suite declaring one in
`sweep_requirements.REQUIRES` is not started where it is missing. It is listed
under **could not run here**, is not counted red, and the sweep ends with the
command that runs those suites from a pane, on the same `--root` and
`--against`.

The other declared requirements (root, a second uid, the claude-sdk package, the
claude CLI) behave as before: the suite runs, and a red result is listed under
**could not run here** (SYRD-1064).

The probes read the kernel themselves. The cpu probe does not call the
supervisor's `cgroup_values`, which `project_vm_test` tests: a fault there has to
turn the suite red from a pane, not leave it out.

## What is not tested in a batch

The whole of both suites, not only the case that needs the pane: `project_vm_test`
has many cases that pass in a unit. They are tested when whoever runs the batch
runs the printed command, which the Director guide's "Testing in batches" now
says. Running part of a suite would need the suite to skip its own case, which
is a silent gap in every run that is not a sweep.
