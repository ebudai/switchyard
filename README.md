# Switchyard

Switchyard coordinates local multi-role project work through a shared ticket
board, role launchers, repository policy hooks, and install/deploy helpers.

[GitHub](https://github.com/ebudai/switchyard) is the canonical repository.
See [CONTRIBUTING.md](CONTRIBUTING.md) for pull requests and contribution terms.

To find a current procedure, start with the
[human capability and upgrade index](docs/documentation-map.md). Roles and
automation can use the compact [LLM operations reference](docs/llm-operations.md).
Those pages also mark the boundary between maintained instructions and dated
ticket, design and rollout evidence.

## From Clone To Installed Command

Start with a fresh clone, then run the one installer command:

```bash
git clone https://github.com/ebudai/switchyard.git switchyard
cd switchyard
sudo ./install
```

Run `sudo ./install --dry-run` first to see every command it would run without
changing the system.

The installer supports Debian/Ubuntu (apt) and Arch-family (pacman) hosts, and
stops if it finds neither. It installs host packages, creates the shared
`/opt/switchyard/venv` with `--system-site-packages`, runs the ticket-board
dependency and entry-point checks, and installs the public `switchyard`
command, normally at `/usr/local/bin/switchyard`. It asks nothing of its
own; on Arch-family hosts `pacman` shows its usual installation confirmation,
which is yours to answer. `--yes` is accepted for compatibility. It refreshes package metadata itself on apt hosts but not on
Arch-family ones, where `pacman -Sy` without `-u` would leave a partial
upgrade: run `sudo pacman -Syu` yourself before `sudo ./install`.

Switchyard does not install the agent CLIs. Installing `claude`, `codex`,
`agy`, `hermes`, or `copilot` is yours to do, with that vendor's own installer, for the
user that will own the project. Switchyard detects which ones are present and
walks their sign-in when you create a project, so the installer's final output
points you at `switchyard new` rather than naming a CLI.

### Which version you get

`./install` installs what is checked out, and never pulls, fetches, or reaches
the network. That is deliberate: you get to run the version you chose, whether
that is the tip or a release you have pinned.

Because it never fetches, it can also install code older than you expect
without either of you noticing, so it now says which it is. If your checkout has
diverged from the upstream it tracks, the installer reports the count -- read
from what your last `git fetch` left on disk -- and installs anyway. It does not
tell you to pull. A checkout level with its upstream, which is what a fresh
clone is, prints nothing.

The same applies after installation, in the other direction. `switchyard` runs
from the installed release, so pulling a checkout does not change what runs; the
symptom is a bug you have been told is fixed, still happening. When the running
release is older than the checkout it was installed from, the command says so
and names `sudo ./install`. It never reinstalls on its own. If that checkout has
been moved or deleted, it says nothing rather than guess.

Either notice can be silenced for good, per checkout:

```bash
git -C /path/to/checkout config switchyard.versionNotice false
```

`SWITCHYARD_VERSION_NOTICE=0` silences one invocation, for scripts.

For package details, Arch-family notes, and vendor CLI provenance links, see
[the fresh-machine install list](docs/fresh-machine-install.md).

Operator print mode still exists for the internal release step:
`scripts/install-switchyard --print-commands`.

## Commands

The list below is checked against the same help text printed by
`switchyard --help`.

<!-- switchyard-help:start -->

```text
Usage:
  switchyard
  switchyard <project name or slug>
  switchyard <command> [options]

Commands:
  board-skill      install or verify the portable board skill for every agent CLI
  new              create and provision a new project
  register         register an existing project config
  set-commercial   say whether a project could make money, which decides the models it may use (the User's)
  upgrade          update generated project artifacts and report release drift
  repair-boundary  apply the reviewed repository boundary to a registered tenant
  approve-desktop  record, show or withdraw this host's standing desktop approval
  adopt-workflow   record an existing project's declared workflow as root's own copy
  finish-upgrade   run the director-owned phase of an upgrade from the director's session
  cutover-roles    legacy compatibility command (new runtimes use the project account)
  add-role         add an implementer or auditor role, worktree, pane, and board registration
  worker-pool      plan, apply and run a project's declared pool of interchangeable workers
  ephemeral        switch a project to ephemeral benches of N implementers and auditors, resize, or switch back
  present          map persistent role sessions into stable display slots at runtime
  attach           attach this terminal to a role's live worker by project and role name
  replace-window   replace a root-owned presentation window without stopping any worker
  recover-display  reattach a project's disconnected Director display, as its desktop operator
  rebind-director  replace a Director held by a provider safety hold with a fresh one on another runtime
  break-glass      start a temporary one-operation role on another provider for a provider safety hold
  set-vcs-close-role
                   set which existing project role can mark tickets done
  set-role-runtime change an existing role's agent runtime and reconnect its panes
  reconcile-role-models
                   keep the model each role chose, or its configured one, and restart only those
  restart-role     restart one role's pane cleanly, reconnect its display, and recover a failed start
  agy-credential   show, set, clear, or seed a project's agy credential
  role-prompt      show, set, or clear a role's onboarding prompt
  design-stage     add a designer-owned design stage and the Director's design review
  router-role      turn on or off the Router role that picks Implementation owners
  detective-role   turn on or off the Detective, which judges what a test batch left over
  documentation-gate
                   turn on or off the documentation gate, decided by a Librarian or the Director
  publisher        turn on or off the Publisher, which publishes approved work to the integration branch
  research-stage   turn on or off the research stage: a question, an evidence-reviewed finding, back to you
  plan-gate        turn on or off the plan gate: a designer-owned, audited, User-approved plan you scope from
  onboarding-readiness
                   report whether every registered tenant has migrated director onboarding
  stop             suspend a project: window, sessions, listener and board, reversibly
  start            resume a suspended project in dependency order
  restart          stop a project, then start it again
  teardown         remove the whole tenant after one preview and its slug typed once
  release-status   compare the shared release, deployed board, live build and both journals
  status           list registered projects and pane liveness
  validate-models  check configured role models without starting panes
  paste-image      hand one copied image to a role, as the project's desktop owner
  vm               a shell, or the command after --, in a project's own VM as its admin (the User)
  vm-upgrade       upgrade a project VM's system, restart it, and start its tenant again (the User)
  vm-restart       restart a project VM, its tenant stopped and started around it (the User)
  vm-install-release
                   install a host Switchyard release into a project VM without upgrading its tenant (the User)
  vm-resize        show or change a project VM's memory and CPUs (the User)
  adopt-conversation
                   let the control role resume one legacy conversation of its own
  local-model      preview, install and control the opt-in host-wide local model service

Bare project names start or attach the project. Recognized commands: board-skill, new, register, upgrade, repair-boundary, approve-desktop, adopt-workflow, migrate-workflow, rebind-workflow-panes, rebind-director, set-commercial, break-glass, resume-provision, finish-upgrade, cutover-roles, publication-status, rollout-log, recover-display, privileged-action, install-shared-release, release-status, deploy-release, database-auth, add-role, worker-pool, ephemeral, set-owner-identity, present, attach, replace-window, set-vcs-close-role, set-role-runtime, reconcile-role-models, restart-role, agy-credential, seed-role-credentials, role-prompt, design-stage, router-role, detective-role, documentation-gate, publisher, research-stage, plan-gate, onboarding-readiness, stop, start, restart, teardown, status, validate-models, paste-image, vm, vm-upgrade, vm-restart, vm-install-release, vm-resize, adopt-conversation, local-model.
```

<!-- switchyard-help:end -->

## License

Switchyard is licensed under the GNU Affero General Public License version 3.
See [LICENSE](LICENSE) for the full terms.

The project owner currently holds the project copyright. A commercial license
can be discussed with the project owner if that ever becomes necessary.
