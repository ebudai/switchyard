# Privileged actions without a prompt

A tenant's Director upgrades and deploys its own project through the approved
privileged boundary:

```
switchyard privileged-action <project> preview-upgrade commit=<release commit>
switchyard privileged-action <project> upgrade-tenant-release commit=<release commit>
switchyard privileged-action <project> deploy-release commit=<release commit>
```

The preview and the deploy first run the release smoke: the release's own board and
listener, from root's installed tree, on a throwaway database. NOT READY stops them
before anything live changes. After the switch the deploy watches the listener and
reverts or stops one that does not hold (exit 3 REVERTED, exit 1 NOT REVERTED; see
[the release smoke](syrd-854-release-smoke.md)).

Each one runs a single root-owned program, the privileged helper, through
`pkexec`. None of them asks for a password from the tenant's own Director.

## What is prompt-free, and for whom

Each tenant has a polkit rule of its own, `/etc/polkit-1/rules.d/49-<project>-tenant-upgrade.rules`.
It answers yes without a prompt only when all three of these hold:

- **The account is that tenant's owner,** and no other account.
- **The action is one of the tenant's own upgrade actions:** `preview-upgrade`,
  `upgrade-tenant-release`, `deploy-release`, `upgrade-tenant` and
  `rollback-release`.
- **The program is the root-owned privileged helper,** as `pkexec` names it.

Everything else asks for an administrator, as before. That covers installing
the shared release everyone runs (`install-shared-release`), choosing any
earlier staged release for a tenant (`select-shared-release`), and the database
actions.

## Why it is still safe

The rule decides only that the owner's process reaches the helper without a
password. The helper still decides whether the action runs:

- **It runs only for the project's registered control pane.** It walks its
  own ancestry to the pane the command was typed in, and refuses any process
  that is not that pane. That includes another role's pane on the same
  account, and a shell detached from any pane.
- **It acts only on the pinned release commit given,** with fixed arguments,
  never a command line of the caller's.
- **It journals every attempt.** It records who ran it, through which route,
  and how it ended, in `/var/lib/switchyard/rollout/<project>`.

Without the rule, polkit skips the password only when it judges the calling
process to be in an active desktop session. A Director's CLI can run its
commands somewhere polkit does not judge active, such as a tool sandbox. So
the same upgrade asked for a password on one tenant and nothing on another.
The rule removes that difference without widening the shipped policy for
every account.

## Installing it

- **A new tenant** gets the rule from provisioning, beside the board's deploy rule.
- **An existing tenant** gets it from its next root upgrade. That is
  `upgrade-tenant-release`, so the upgrade that installs the rule asks once,
  and later ones do not.

Every upgrade says whether the rule is in place:

- **Run as root,** it confirms the rule, installs a missing one, or replaces
  one whose bytes or mode differ. It never writes through a symlink.
- **Run as the tenant,** it cannot read root's rules directory, so it says so
  in a note and names the root upgrade that installs the rule. It never
  counts that against readiness.

Removing a tenant (`switchyard teardown`) removes its rule.

## Project VMs: root inside, nobody asked

A project placed in its own VM (docs/project-vm-runner.md) is root inside it, with no prompt and no User step: the
User's decision that a VM tenant's Director and every role may install and configure anything there, the VM being the
boundary. When `switchyard new` runs in the VM, when `switchyard-project-vm-migrate to-vm` moves a tenant into it,
when the root upgrade runs there, or on its own with `sudo switchyard upgrade <slug> --only vm-root-grant` (the
repair for a tenant moved in before the move installed it, SYRD-1001), Switchyard installs:
- `/etc/sudoers.d/49-<slug>-vm-root`: the owner and each role account, `ALL=(ALL:ALL) NOPASSWD: ALL`, checked by
  `visudo` before it is put in place;
- `/etc/polkit-1/rules.d/49-<slug>-vm-root.rules`: every action authorised with no prompt for those accounts and
  the VM's admin account `switchyard-vm`.

So inside the VM every privileged path runs as typed:
- `sudo -n` succeeds: `switchyard upgrade`, `deploy-release`, `install-shared-release` and `restart-role` go through
  the wrapper's own `sudo -n`, and a role installs packages or edits /etc with `sudo`;
- `switchyard privileged-action`, every catalogued action including the `auth_admin` ones, is authorised by polkit
  with no prompt. The helper still proves the caller is the registered control pane and journals the run;
- the `pkexec switchyard ...` remedies (`rebind-director`, `break-glass`, `adopt-workflow`, `repair-boundary`) run
  with no prompt.

A VM tenant's Director never asks the User for, and never sets an `operator:` blocker on, a root step inside its own
VM. The VM itself, its forwarding, its size and the GPU stay the User's, on the physical host.

**Only in the project's own VM.** The grant is installed only where root's declaration
`/etc/switchyard/project-vm.json` names the project: the runner's first-boot seed writes it. It is believed only as a
regular file owned by uid 0, writable by nobody else, in root's own directories, read without following a link, on a
machine whose CPU reports a hypervisor (`scripts/vm_placement.py`). Nowhere else does anything install the grant. On
a host tenant nothing changes: the tenant-upgrade rule above, and the operator for everything else.

**What the boundary is.** Inside the VM, separation between roles is advisory: any role can become root, so the
pane proof, the board's peer authority and the publication boundary no longer stop a hostile role there. What keeps
the host safe is the VM:
- no host directory is mounted in the guest;
- no host credential is in it, beyond the tenant's own report token;
- its network reaches neither the host's loopback nor its tailnet services (passt, docs/project-vm-runner.md);
- the host sees it only through the forwarded board port and the runner's status record.

On a VM made before the seed wrote the declaration, the VM account installs it once:
`switchyard-project-vm ssh <slug> -- sudo install -D -m 0644 /dev/stdin /etc/switchyard/project-vm.json`, with the
declaration on stdin: `{"schema": "switchyard.project-vm.v1", "slug": "<slug>"}`.

## The dry run and root-only checks

A tenant's own `switchyard upgrade <project> --dry-run` cannot make checks only
root can make, such as reading the tenant-control sudoers rule. It reports each
one as a note, names `upgrade-tenant-release` as the step that makes it as
root, and does not hold it against readiness. A real upgrade run as the tenant
still stops there, because it would have to install the rule.

## Rolling one tenant back

```
switchyard privileged-action <project> rollback-release commit=<previous release>
```

It returns the tenant to the board release its last upgrade replaced: its
board, its notify listener and its role tooling. That release must still be
staged for the tenant (`<board root>/releases/<commit>`) and installed by root
(`/opt/switchyard/releases/<commit>`). It never changes the host's shared
release or any other tenant. It is pre-authorized like `deploy-release`, from
the control pane, so it works in an outage with nobody there to type a
password.

Migrations are never reversed. The older board and listener run against the
newer schema, so the rollback first reads which migrations the database has
that the older release does not carry. Each must be declared safe for older
code in `scripts/ticket_board/schema_compatibility.py`, and any condition on
that (such as "the research stage is not declared") must hold on the tenant's
database. Otherwise it refuses, names each migration, and changes nothing.
Then root's pin names the older release, `deploy-release` deploys it with its
usual health gates, the release smoke and the listener watch included, and the role
tooling is restaged from it. A deploy that
fails puts the pin back. Every run is journalled, like any privileged action.

An administrator can choose any earlier staged release, not only the last one:

```
switchyard privileged-action <project> select-shared-release commit=<release>
```

They run it from their own terminal and authenticate as an administrator.
The helper asks no pane for this action: the administrator's authentication is
its authority. From a pane, or with no terminal to ask on, it is refused before
anything is asked.

The operator's own form is one command, with the same checks:

```
sudo switchyard deploy-release <project> --commit <release> --rollback [--any-staged]
```
