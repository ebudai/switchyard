# Switchyard Launcher

`switchyard` is the public project entrypoint. With no arguments it prints
`new...` followed by configured projects. `switchyard --help` is the current
list of public verbs, and each verb's own `--help` is the source for its flags;
the generated copy in `README.md` is checked against that output. Do not keep a
second hand-written verb list here. `switchyard My Project Name` joins all
arguments, matches an existing project case-insensitively by display name or
slug, and runs the idempotent start/resume behavior. A bare project name is
the start/attach form; there is no separate `switchyard <project> attach` verb.
Names printed as recognized commands by `switchyard --help` are reserved, so a
project with one of those slugs collides with the command namespace.

The installed `/usr/local/bin/switchyard` trampoline does not elevate top-level
discoverability commands: no arguments, `--help`, and `--version`. Bare project
names enter the Python launcher directly when the target is reachable; after
registry resolution, cross-owner projects re-exec through the same root policy
before reading tenant-owned config or starting panes. Privileged public
operations are classified by the live target when it is reachable, so adding a
new privileged verb to the source checkout does not require reinstalling the
trampoline. If the target cannot be reached, the trampoline falls back to its
install-time classification list, which is enough to fail politely for known
privileged verbs. The wrapper preflights sudo non-interactively first, so a
non-sudo agent gets a clear failure instead of an unanswerable password prompt.
A sudo-capable human at a TTY still gets the normal sudo prompt for privileged
commands.

`scripts/team-launcher` remains the compatibility wrapper used by existing PGU
pane commands. It starts, attaches, or reloads a project team from a JSON config.
The default PGU config is `config/team-launcher/pgu.json`. PGU starts six
visible roles in a single Konsole layout window and starts `research` as a
detached background tmux session. Each role pane starts in the shared checkout
at `/home/agent/Projects/pgu`; feature work still happens in explicit per-ticket
worktrees created outside the launcher.

A bundled config like this one is used only while no tenant of its slug is
registered. A root registry entry (`/etc/switchyard/projects/<slug>.json`) is
authoritative for its slug and its name: every command resolves the registered
config, `switchyard register` does not count a bundled config as a
registration, and an entry that exists but cannot be used is refused rather
than answered with the bundled config. See
[SYRD-709](syrd-709-registry-authoritative-resolution.md).

The executable wrapper runs as the user who invoked it by default. A project
may opt into a dedicated runtime account with `run_as_user`; when that key is
set and the invoker is different, the wrapper re-execs through
`sudo -u <run_as_user> -H`. The PGU config uses `run_as_user: agent` so Eric's
production launch keeps the existing agent-owned tmux sessions, pane hook
state, and shared checkout. Pane subcommands delegate through that runtime user
before touching tmux, pane hook state, or resume session files, including
detached roles, `attach-role`/`detach-role`, and the viewer path. For runtime
director-controlled display slots, see [runtime presentation](runtime-presentation.md).
In auto layout
mode, KDE/plasma desktops use the separate Konsole layout; known non-KDE
desktops and undetected desktops use the tmux viewer. `--layout separate` still
forces the Konsole layout explicitly. Viewer launches use an internal no-attach
pane mode so parent-launched visible role sessions are ensured without attaching
tmux before the viewer is built. Projects
build viewer windows in a project-scoped `<project>-viewer` tmux session, so
starting or restarting one project does not replace another project's viewer.
Pre-upgrade sessions named only `viewer` are left alone because the old name has
no project identity and cannot be safely adopted or killed automatically. Visible
windows are titled with the project's display name when `project_name` is set in
the config, and fall back to the project slug otherwise. Viewer mode sets tmux
`set-titles` and `set-titles-string` on the project-scoped viewer session, so
the title survives role pane restarts and tmux detach/attach cycles.

Konsole mode names two different things. The window is the project's: the
display name is passed with `--qwindowtitle` and, because Konsole replaces that
as soon as a session reports a title, every pane also reports it as the window
title an escape sequence sets (OSC 2). Konsole shows that instead of the active
split's title when `ShowWindowTitleOnTitleBar` is on, and because every pane
reports the same project name the title bar stays put through every focus
change. That setting is an application preference rather than a profile
property, so it cannot be passed on the command line: the launch writes a
`konsolerc` holding it beside the layout file and puts that directory on
`XDG_CONFIG_DIRS` for the terminal it starts. The entry is marked immutable
(`[$i]`), so it wins over a desktop account that has set the preference the
other way; it is still reached only through the environment given to the
terminal this launch starts, so nothing of the user's configuration is edited
and no other Konsole window is affected.

Anything inside a pane that names the terminal has to agree, because whatever
speaks last is what the caption shows. A display slot is a tmux session with
`set-titles` on, and it used to send `<project> slot <n>: <role>` -- so the
moment its client attached it overwrote the name the pane wrapper had just set,
and the caption read `syrd slot 1: director` as soon as that pane was focused.
Every session that forwards a title now forwards the project's window title, so
each redraw re-asserts it rather than replacing it. The slot's own label is
unaffected: it lives on `status-left` and in the `@switchyard_slot` and
`@switchyard_role` pane options, which is where the viewer reads it for its
pane borders (SYRD-141).

Each split is the role's: its header is that role's presentation label alone,
set from inside the pane with OSC 30, because Konsole's layout parser has no key
for a split's title. The label comes from the workflow document through the
projection and is carried in the generated config as `presentation_label`;
implementers default to `<Role> Developer`, `ops` is shipped as `Ops`, and a
document may name any role's label explicitly (SYRD-141). An earlier attempt put the project name in front of every role
instead, on the understanding that a window had no title of its own; that left
six headers reading `Switchyard -- <Role>` and the window title still followed
whichever pane had focus (SYRD-122, SYRD-139). The wrapper's header is the
configured role's and is set once, so the display slot re-sends the header
through tmux for whatever role it shows now, after the window title it already
sends (SYRD-733). Projects
without `run_as_user` use the invoking user's runtime
pane-state directory and `$HOME/bin` prepended to pane CLI `PATH`; projects
with `run_as_user` prepend that runtime user's `$HOME/bin`, not the invoking
user's private bin directory. Resume session records are durable state under
the runtime user's home, not `/run`.
Real `start` and `reload` launches verify that the selected runtime user has
linger enabled and a `/run/user/<uid>` directory before starting tmux panes. If
host policy denies that setup, the launcher fails before touching panes and
prints the `sudo loginctl enable-linger <user>` command an operator must run.

Project startup also requires an explicit desktop policy, and on a desktop
`switchyard new` generates it: it asks logind which account owns the active
Wayland session and offers screenshots-and-clipboard (the default) or headless.
Choosing the desktop records that owner's approval once, root-owned, and later
projects on the host are provisioned from it without asking. Use
`switchyard new --headless` for a project with no clipboard, on a host with or
without a compositor. With more than one desktop signed in, new asks which, with
no default (`--desktop-gui-user USER` answers it). `--desktop-policy FILE` is the
advanced import of an explicit policy. Existing projects use `switchyard upgrade <project>
--desktop-policy ...` before starting new role processes. The same pre-launch
path installs persistent scoped access and verifies tenant-safe environment;
see [desktop access](desktop-access.md). Upgrading the policy does not restart
working roles. This policy concerns worker clipboard access; the window display
selection below still controls the invoking desktop's Konsole window.

When opening the visible Konsole window, the launcher uses
`PGU_HOST_WAYLAND_DISPLAY` if it is set. Otherwise it resolves the display for
`PGU_TEAM_LAUNCHER_GUI_USER`, or for the invoking user when that variable is
unset:

```bash
env QT_QPA_PLATFORM=wayland \
  QT_LOGGING_RULES=qt.qpa.wayland.warning=false \
  WAYLAND_DISPLAY=/run/user/<uid>/wayland-0 \
  konsole --separate --qwindowtitle "<project name>" --layout ...
```

The commands inside the Konsole layout call `scripts/team-launcher pane ...`
as the same user, so visible panes attach to that user's tmux sessions.
Set `PGU_TEAM_LAUNCHER_BIN_DIR` to override the default `$HOME/bin` PATH
prefix. The launcher deliberately prepends only `$HOME/bin`, not
`$HOME/.local/bin`; pane hooks are installed and referenced by absolute paths.
Set `PGU_TEAM_LAUNCHER_GUI_USER` or
`PGU_TEAM_LAUNCHER_WAYLAND_DISPLAY` when the Konsole display should be resolved
from a different local desktop account or socket name.

## Installing the Entry Point

Switchyard is installed as immutable host-level releases under
`/opt/switchyard`, with `/opt/switchyard/current` as the active symlink and
`/usr/local/bin/switchyard` as a small wrapper to
`/opt/switchyard/current/switchyard`. Run the installer from a fresh clone of
the canonical GitHub repository, not from the active release or a standing operator checkout,
so a bad release cannot remove the tool used to fix it and recovery does not
depend on traversing a user's home directory. The privileged host step is:

```bash
tmpdir="$(mktemp -d)"
git clone https://github.com/ebudai/switchyard.git "$tmpdir"
sudo env \
  SWITCHYARD_SOURCE_REPO="$tmpdir" \
  SWITCHYARD_SOURCE_REF=<audited-commit> \
  SWITCHYARD_SHARED_INSTALL_ROOT=/opt/switchyard \
  SWITCHYARD_INSTALL_PATH=/usr/local/bin/switchyard \
  "$tmpdir/scripts/install-switchyard" --apply
command -v switchyard
sudo env sh -c 'command -v switchyard'
```

The installer exports the requested commit into
`/opt/switchyard/releases/<commit>`, writes `.switchyard-release.json`, canaries
the release directly with `switchyard --version`, and then repoints `current`.
Release modes are the installer's, never the caller's umask: every directory is
0755, every file readable by all and writable by its owner alone, and the
marker is exactly 0644, so a tenant can read it under a root packet's
`umask 077`. Before it activates anything, the installer checks the marker of
every installed release as root and widens one that is too narrow, such as the
0600 an earlier install left. A marker that is a link, another account's,
hard-linked, wider than 0644 or naming another commit refuses the install
instead. See [SYRD-710](syrd-710-release-marker-modes.md).
A release is its commit's archive and nothing else, so nothing run from one
writes bytecode into it: every Python program in the tree sets
`sys.dont_write_bytecode` before it loads tree code, and root's own one-off
imports from a release use `python3 -I -B`. The installer also removes, on every
install, the `__pycache__` directories and `.pyc` files that earlier root-side
imports left in installed releases, each one named. It checks every one first,
before any marker is repaired, and refuses the install, changing nothing, when
a cache or a directory above it is a link, another account's, hard-linked or
writable by others, or a cache holds anything but that account's `.pyc` files
(SYRD-711). Re-running the install for the current commit repairs a host this
way without moving `current` or restarting a board.
Rollback is deliberately just:

```bash
sudo ln -sfn /opt/switchyard/releases/<previous-sha> /opt/switchyard/current
```

That plain symlink operation does not depend on the active release. The
installed wrapper embeds fallback help and version text so `switchyard --help`
and `switchyard --version` still work when `current` is missing or broken;
mutating commands fail with a recovery command that clones
`https://github.com/ebudai/switchyard.git` and runs that clone's installer. `SWITCHYARD_TARGET`
is accepted only for non-privileged
direct execution. Privileged commands and root execution always use the compiled
`/opt/switchyard/current/switchyard` target, so the override cannot become a
root code-execution path.

`/usr/local/bin` is deliberately used because it is on the host's normal shell
`PATH` and should also be present in sudo's `secure_path`. When `sudo -V`
reports a `secure_path`, the installer refuses a system install path that is not
listed there; when sudo reports no such setting, it proceeds. The installed
wrapper lives outside every user's home.

Without a `secure_path`, sudo keeps the `PATH` of whoever runs it, so root can
start a program from a directory of theirs. The installer and `switchyard
install-shared-release` therefore write one sudo rule of root's own,
`/etc/sudoers.d/40-switchyard-secure-path`, before they put a release in place.
It gives a fixed `PATH` to the few programs that Switchyard's grants let an
account start as root, on every host and for every project already installed,
and changes nothing else about sudo. `visudo -c` checks the rule first; one it
refuses is not installed, and the command says so and goes on. Those programs
also name `/usr/bin/python3` in full and set their own environment, from the
project's next upgrade on. A project's grant written from now on carries the
same `PATH`; an upgrade rewrites an older one only for a project whose window
another account opens, and the rule covers the others.

`install-shared-release` runs the code of the release that is current when it
starts. A host that goes from a release older than SYRD-1143 to a newer one that
way has no rule until the command is run once more for the same commit, which is
safe to do. On a host with no `secure_path`, the installer and `sudo
switchyard status` say so and print the line to add with `sudo visudo`, and,
where the rule is missing, the command that writes it (SYRD-1143). Everything
else run with sudo there depends on a `secure_path`.

The wrapper preserves `PYTHONDONTWRITEBYTECODE=1` across that privileged
re-exec, and the Python entrypoints also set `sys.dont_write_bytecode`, so
running privileged Switchyard commands from an operator checkout does not leave
root-owned `__pycache__` files next to imported source modules.

Before any real `start`, `reload`, or direct `pane` launch, the launcher checks
the checkout containing `scripts/team-launcher` against the configured
`worktree_remote`/`worktree_branch` ref. It refuses to start when that launcher
checkout is behind the ref, because otherwise merged launcher/config fixes can
silently fail to reach the live team. `--dry-run` does not perform this fetch or
verification.

## Starting a tenant you do not own

A tenant's owner account exists so the project's files, sessions and board
credentials belong to nobody else. That leaves the human who provisioned it
unable to start their own project, and the two obvious fixes are worse than the
problem: a stored password is a reusable credential, and a broad sudo grant on
the owner account hands over every command the owner could ever run.

Provisioning records that human instead, and installs a narrow bridge for them.
`switchyard <project>`, `switchyard stop <project>` and `switchyard status
<project>` then work from their own account with no password and no `su`.

`switchyard status <project>` is new: the unscoped listing reads every tenant,
so it still takes the root path, but one project can be answered by its own
owner and therefore needs no root at all. That is what makes it reachable over
the bridge. The classifier the `/usr/local/bin/switchyard` trampoline consults
also has to know this -- it escalates *before* any of the routing below runs, so
if it insisted on root for `stop` and `status` the recorded human would meet a
sudo prompt and never reach the bridge at all. It defers only for these verbs,
only in the exact `<verb> <slug>` shape, and only when the installed grant names
the calling account; anything else, including an unknown project or an error
reading the grant, still requires root.

**What is installed.** Two root-owned files per tenant, both privileged
artifacts root installs from its own mirror rather than from the tenant's
provision directory:

| path | mode | what it says |
| --- | --- | --- |
| `/usr/local/lib/switchyard/<project>/control-grant.json` | `0644 root:root` | the project, its owner, the one human who may control it, and the pinned launcher (`/opt/switchyard/current/switchyard`) |
| `/etc/sudoers.d/49-<project>-tenant-control` | `0440 root:root` | that human may run `/usr/local/lib/switchyard/<project>/switchyard-tenant-control` and `.../switchyard-display-attach` as root, `NOPASSWD`, and nothing else |

The grant is world-readable on purpose: the public wrapper reads it to refuse an
unauthorized caller locally, without a password prompt. A username is not a
secret, and nothing else is recorded -- there is no field in it anyone could
replay. No password is created, stored or retrieved anywhere in this path, and
role accounts stay locked for password login.

**What the bridge will do.** `switchyard-tenant-control <project> <operation>`
takes two arguments and nothing else -- no executable, no config path, no source
path, no shell fragment, no environment override, no role identity:

* **Who.** The caller is `SUDO_UID`, which sudo resolves from the kernel rather
  than copying from the environment, so a caller cannot present someone else's
  name. It must equal the `authorized_user` in the grant.
* **What.** One of `start`, `stop`, `status`. Anything else is refused before
  any file is read, so the refusal does not depend on what happens to exist.
  Each verb becomes the command line the CLI actually parses -- `switchyard
  <project>`, `switchyard stop <project>`, `switchyard status <project>` -- and
  those are written out in full rather than appended to the project, because the
  three do not take the project in the same position.
* **Where.** The owner, the launcher and the project all come from the grant.
  The grant must be root-owned and not writable by anyone else, or it is not an
  authority.
* **Pinned, all the way down.** The launcher is the shared release entrypoint
  `/opt/switchyard/current/switchyard`, and *every* component on the way to it
  -- each directory, and each symlink, and each symlink's own chain -- must be
  owned by root and not group- or other-writable. Checking only the final file
  is not enough: the tenant's own deployed tree lives under the owner's home,
  where the owner can replace the `current` symlink or any directory above the
  launcher, so a root-owned JSON string and a root-owned leaf would still leave
  the owner choosing what the authorized human's `switchyard <project>` ran.
  The owner is not trusted here even though the program then runs as the owner:
  being pinned is what the grant promises the human who invoked it. The bridge
  execs the *resolved* path, so the program that runs is the one whose chain was
  just checked.
* **How.** The environment is rebuilt, not inherited -- a caller who chooses
  `PATH`, `PYTHONPATH` or `SWITCHYARD_*` chooses what the owner executes. It
  drops supplementary groups, `setgid`/`setuid`s to the owner, verifies the drop,
  and `execve`s the pinned launcher.
* **Whose screen.** One thing is carried across deliberately:
  `SWITCHYARD_TENANT_CONTROL_CALLER`, the caller's own name, resolved here from
  `SUDO_UID` rather than copied from anything they wrote. The owner account owns
  the project's files and sessions but has no graphical session, so a launcher
  that knows only which account is executing resolves the desktop user to the
  owner, aims the window at the owner's runtime directory where no compositor is
  listening, and opens nothing. The launcher uses this name for the GUI user and
  for the desktop it looks up when choosing a layout, which is what stops
  `sudo switchyard <project>` being the only route to a visible window.

It never runs anything as a role account and never touches the board, so the
distinct role UIDs and the board's peer-credential checks mean exactly what they
did before. An unauthorized local user is refused outright, with no prompt.

`switchyard-display-attach <project> <slot>` is the same shape for the one
other thing that crosses this line: a tab of that person's presentation window
reaching one of the tenant's display sessions. It takes a slot number and
nothing else, builds the session name from the pinned project, checks the same
root-owned grant against the same kernel-resolved caller, and `exec`s
`tmux attach` by exact name after dropping to the owner. It exists so a window
of six tabs does not ask for a password six times as it opens, and so the
alternative — a blanket sudo grant on the owner account — is not needed
(SYRD-65).

Choosing the session is not enough on its own. An attached tmux client inherits
that session's key tables, so a client on the owner's server could reach a
shell in the owner's account with `prefix c`, the tmux command prompt with
`prefix :`, or any other session — another project's, where two share an owner
— with `prefix s`. Before it attaches, the bridge removes both prefixes from
the display session and points it at a key table that has no bindings, which
also takes away any `bind -n` the owner's own `tmux.conf` carries. Every key
then falls through to the pane, so what a person types still reaches the role
and nothing they type reaches tmux. A lock that cannot be applied is a refusal,
not an attach. See [runtime presentation](runtime-presentation.md).

**Who gets recorded.** The human running `switchyard new`, taken from `SUDO_UID`
where present. The tenant's own accounts are never recorded: the owner already
is the owner, and giving a role account a bridge into the owner would erase the
separation the role UIDs exist to create.

**Repair and upgrade.** An installed grant wins over whoever is running the
repair, so `switchyard upgrade` and the role-account migration reinstall the
human already recorded rather than the operator at the keyboard, and a rerun
writes the same bytes. A tenant provisioned before the bridge existed gains one
from a repair. The controller is regenerated by root, never read back from
`plan.json` -- a tenant that could name its own controller could hand its owner
account to anyone.

**Teardown** removes the sudoers rule, the grant and the staged helper, so a
torn-down tenant leaves no part of its bridge behind.

## One presentation window

A launch opens a project's presentation window only when no terminal is showing
it. Before this process would open the window itself, the launch asks the
project's display slots, as their owner, which terminals are attached that
presentation did not create. If any are, the window is already open: the launch
re-points the slots as usual, says "presentation window is already open … not
opening another", and leaves that window, its tabs and every worker session as
they were. So `sudo switchyard resume-provision <slug>`, or another launch, over
a project already on screen leaves exactly one window, whoever runs it: root,
for a tenant another account owns, asks as that owner. With no window showing,
the launch opens one, and the next launch opens none.

The viewer layout opens no window of its own, but a launch used to rebuild
the viewer session every time, and that ended the window of anyone watching it.
Now a launch keeps a viewer that a terminal is attached to, provided it still
shows each display slot in order, and says "viewer is open in N terminal(s);
keeping it". The slots are re-pointed and relabelled in place, and the person's
terminal stays attached. A viewer nobody is watching, or one whose panes no
longer show their slots, is rebuilt as before (SYRD-749). Every launch of the
viewer layout, a kept viewer included, installs the viewer's two observer hooks
(`client-attached`, `client-detached`) on the owner's tmux server afresh
(SYRD-1334). Before this release those hooks used `run-shell -b`, and a client
lost while such a job ran could crash the whole tmux server. A live server keeps
the old hook until the project is launched again. So after upgrading, run one
ordinary launch (`switchyard <project>`), `sudo switchyard resume-provision
<slug>` or `switchyard present bootstrap` for each project that uses the viewer
layout. Each project on a shared tmux server has its own hook index and needs
its own launch. `present show`, `swap`, `hide`, `restore` and `recover` do not
replace the hooks.

Two things still open a window regardless:
- `switchyard present bootstrap`, which is asked for one;
- a launch through the tenant-control bridge, whose window is the caller's to
  open, so it is handed back as before (SYRD-743).

## Who the presentation window runs as

Nothing in a role presentation window runs as root.

A terminal emulator is a shell factory: every tab it opens is a shell owned by
whoever started the emulator, and a pane's tmux client is a child of that shell.
When the client detaches, exits or crashes, the tab falls back to it. A window
opened by a privileged `switchyard` invocation therefore put a root prompt
behind every pane, and anything typed or pasted into a detached tab ran as root.

Two things prevent it, and both have to hold.

A root invocation crosses to the desktop account before any GUI process starts.
The account comes from `TEAM_LAUNCHER_GUI_USER`, else `SUDO_USER`, else
`SWITCHYARD_TENANT_CONTROL_CALLER` (the human the control bridge resolved from
the kernel), else the invoking user. The environment is **emptied** at that transition rather than
filtered: `sudo`'s `env_reset` is the host's policy and not this project's, so a
site whose sudoers keeps variables would carry them across, and `-H` leaves more
set. The command is `env -i` plus exactly `PATH`, `HOME`, `USER`, `LOGNAME`,
`XDG_RUNTIME_DIR`, `QT_QPA_PLATFORM` and `WAYLAND_DISPLAY`; the terminal is named
by absolute path so an emptied environment still resolves it. Nothing else
reaches the desktop process, which is checked by running the launch with a
sentinel variable set and reading the program's actual environment, not its argv.
If no unprivileged account can be identified, no window opens at all: a refused
launch is a recoverable inconvenience and a root terminal is not.

The tab's program is `scripts/switchyard-pane-window`, not the attach command
itself. It runs the pane's client, and when that ends it says why and `exec`s an
inert wait. No shell remains in the process, so the tab has nothing to hand
input to; the same is true of a role whose worktree failed to prepare, and of the
display-slot proxies, which have always ended this way. A pane that cannot run
is a dead tab, never a prompt.

The program also relays the tab's keys when the desktop owner approved the
project's desktop policy: Ctrl-V with an image copied hands that image to the
project and pastes its path into the pane, and every other byte passes through
(SYRD-834, [syrd-834-ctrl-v-hands-over-an-image.md](syrd-834-ctrl-v-hands-over-an-image.md)).

**The window is the process, not what a process's arguments mention.** A
privileged launch reaches the desktop account through `sudo -u <user> -- env -i
... konsole ...`, and `sudo` stays as the parent to relay the exit status. Its
argv names the terminal and the layout, but it is not a terminal: it opens no
tab and there is no shell behind it, and the terminal it started -- the real one,
running as the desktop account -- is a separate process that this scan finds on
its own merits. Counting the wrapper reported a root window that did not exist
and told an operator to replace a window that was already correct. What decides
is the program a process is running, so a shell that started a terminal is not
one either, while the terminal it started still is (SYRD-90).

**The project owner has a GitHub identity, and something selects it.** A key
the account holds is not a key git offers. The account this was found on had a
perfectly good ED25519 key under a nonstandard filename and no `ssh_config`
stanza pointing at it, so git offered nothing and publication failed with
`Permission denied (publickey)` -- which reads like a missing key and was a
missing selection.

Provisioning and every upgrade install both, idempotently: the key is generated
in place by the owner only when it is absent, and a managed block between
`# BEGIN SWITCHYARD MANAGED GITHUB IDENTITY` and its `END` selects it for
`github.com` with `IdentitiesOnly yes` -- otherwise an agent holding other keys
offers those first and GitHub answers for whichever account it recognises. The
block replaces itself and everything outside the markers is preserved, so an
operator's own stanzas survive; it goes first in the file, because ssh takes the
first value it obtains for a keyword. Named keys are the normal case, not the
exception. Nothing reads, copies or prints private key material at any point.

Readiness is then checked rather than assumed, non-interactively and with a
deadline: `ssh -o BatchMode=yes -o ConnectTimeout=5 -T git@github.com`, whose
greeting rather than its exit status is the answer. Ownership and modes are read
back too -- 0700 on the directory, 0600 on the key and the configuration, 0644 on
the public half. A tenant that cannot publish is reported with the other
first-run readiness gates, before work is routed, and the report names the exact
action: the public half to paste, its fingerprint, where GitHub takes it, and the
re-runnable command that repairs everything else (SYRD-74).

**The desktop half belongs to the desktop account.** `switchyard <project>` run
by the human the tenant's control grant names reaches the owner's sessions
through the control bridge, which drops to the project owner. That account owns
the sessions and owns no screen: it cannot write into the caller's private state
directory, and it cannot reach the caller's compositor either. So it does not
try. It does the tenant half, reports two checkable facts on a descriptor the
bridge opened -- how many display slots there are, and which pinned program a tab
runs -- and stops.

The bridge runs that half as a child rather than replacing itself, so root is
still there afterwards to carry the answer back. It validates the answer as root
-- fixed schema, this project, a slot count in range, and a pane program that is
a regular file owned by root and writable by nobody else -- and writes it into
the caller's own state directory, owned by the caller, 0600 inside 0700. Nothing
about that destination comes from the caller: it is derived from the uid the
kernel reported and the pinned project. A child that answers with anything else
is ignored, and the window simply does not open.

The caller then does the rest in its own home and its own session: it checks the
handoff again, builds the layout from its own code, writes it where it already
has permission to write, and starts the terminal as itself -- no privilege to
drop, no password to ask for, and no root wrapper for the window scan to see.
The tenant owner is given no traversal or write access into anybody's home, and
the bridge gained no caller-controlled path, environment or copy channel
(SYRD-90).

**The tab's command is quoted for Konsole, which is not a shell.** A layout's
`Command` is one string, and Konsole splits it itself. It agrees with POSIX
quoting on almost everything and disagrees on exactly one construction: the
`'\''` idiom POSIX uses to put an apostrophe inside a single-quoted word.
Konsole leaves a stray `'` behind and appends it to the **last** argument on the
line.

mefp's project title is `Morfane's Epic Fix Patch`. Its four panes therefore ran
`switchyard-display-attach mefp 0'` -- and `1'`, `2'`, `3'` -- and each exited
`slot must be a number or viewer`, so the window opened with four inert tabs
(SYRD-233 live UAT). `shlex.split` round-trips that same string perfectly, which
is why it was staged for so long without anything noticing.

So a pane command escapes an apostrophe with a backslash rather than closing and
reopening the quote, which both splitters read the same way. That is measured
against the installed Konsole rather than reasoned about: the covering test
writes a real layout, opens a real offscreen Konsole on it, and has each pane
report the argv it actually received.

The same measurement says a control character cannot be carried by any quoting
at all -- Konsole drops a tab even inside quotes, and a newline truncates the
rest of the command line, which would silently take the slot argument with it.
They are collapsed to a space before quoting, so the argument that arrives is
the one the staged command names.

**The layout goes where the terminal can read it.** Konsole is handed a `--layout`
path and opens it as the desktop account. The tenant's project-state directory is
0700 and its files 0600, both owned by the project owner, so a layout written
there is unreadable however it is chowned afterwards -- Konsole reports "A problem
occurred when loading the Layout" and shows a blank window. It belongs under the
desktop account's own state directory, which `desktop_presentation_layout_path()`
decides; both the bootstrap and the ordinary launch ask it, rather than the
ordinary one deriving a path beside the presentation state it happened to be
holding (SYRD-90).

**A legacy tenant is moved onto that path by its upgrade.** A tenant provisioned
before `switchyard new` wrote a `presentation` section has none, and its launch
takes a fallback that writes `<project>-team-layout.json` into the *owner's* own
state directory. That is fine while the desktop account is the owner and cannot
work otherwise: on mefp the owner is `stellaris-agent`, the desktop account is
`eric`, and Konsole running as eric cannot enter `/home/stellaris-agent` at all
(SYRD-233).

So `switchyard upgrade`, once the desktop policy is settled and before any phase
can declare the tenant ready to restart, gives such a tenant the section new
tenants are born with -- built from its own configured slots, so four roles stay
four at the slots they were at, and a gap stays a gap. `--dry-run` says what it
would add and where the window will read its layout from, and writes nothing. A
rerun finds the section and does nothing. The next start then presents through
`_launch_separate`, which stages the layout in the desktop account's own state
directory, and opens one window over the roles that are already running; it does
not start, stop or respawn a worker.

The desktop account is the one the recorded Wayland policy names. That policy
is the tenant's consent for one account's compositor, so the window belongs on
that desktop and not on whichever account the environment says ran the command.

Root's write into that account's tree walks it from the home down without
following anything, and refuses a symlink anywhere in the chain, a directory or
file owned by anyone but that account, a destination that is a symlink, and any
destination other than `~<desktop>/.local/state/switchyard/projects/<project>/`.
The upgrade checks the same things read-only before it changes anything, and
stops -- non-zero, before readiness -- when one fails. Nothing under the
tenant's home is loosened by any of it.

**And it is given the display bridge its window's tabs cross.** A window whose
desktop account is not the tenant owner opens one tab per slot, and each tab runs
`sudo -n /usr/local/lib/switchyard/<project>/switchyard-display-attach <project>
<slot>`. That program admits its caller only when root's `control-grant.json`
names them, and sudo runs it without a password only when
`/etc/sudoers.d/49-<project>-tenant-control` says so. Provisioning installs both;
no root phase of the upgrade ever did, so live mefp's first migrated window opened
four tabs that each exited "sudo: a password is required".

The upgrade now installs them for the pinned desktop account, with the same
commands provisioning uses -- the grant first, the rule through `visudo -c`
before it is live -- and reads both back rather than trusting the exit status.

Both files are judged on their metadata, not only their bytes, and the rule is
opened without following. sudo ignores a file in `sudoers.d` that is group- or
world-writable and will not use one that is not root's, so a rule whose text is
exactly right can still leave every tab asking for a password. A symlink, a rule
another account owns, or one anybody but root can rewrite is **refused and left
alone**: overwriting somebody else's file is not a repair, and writing "the same
bytes" through their symlink is worse. A rule that is root's, that nobody else
can change, and whose text or mode has merely drifted is root-attributable and
is reinstalled to exactly `0440 root:root`. The read-back after an install runs
the same checks, so an install that exits 0 and leaves an unsafe rule is
reported rather than believed.
It does this on **every** upgrade of a tenant whose window crosses accounts, not
only the one that adds the section, because a tenant moved by an earlier run can
still lack it. A grant that already names somebody else is not taken over: the
upgrade stops and says whose it is. A dry run reports the install and writes
nothing; a rerun finds both files present and runs nothing.

The launch checks the half it can see -- the grant is world-readable, the rule is
not -- before it opens anything: a missing grant, or one naming somebody else,
means no window, the reason, `sudo switchyard upgrade <project>` to fix it, and
the roles left running. A caller that arrived through the tenant-control bridge
was admitted by that same grant, and opens its own window.

A tenant nobody has upgraded yet still reaches the fallback. It no longer hands
the terminal a layout the desktop account cannot read: once the workers are up
it says the window was not opened, why, and to run `sudo switchyard upgrade
<project>` and then `switchyard <project>`, and it exits non-zero. The workers
stay up and `switchyard attach <project> <role>` reaches any of them.

A window opened by an earlier release can still be running as root, and the
tenant cannot signal it. `switchyard <project>`, `switchyard status` and
`switchyard upgrade` look for one and refuse to report the project safely
attached while it exists, naming the pids. A terminal is the project's when one
of its own arguments, compared whole, is the project's title, configured layout
or config file, or names `<project>-presentation-layout.json`,
`<project>-konsole-layout.json` or `<project>-team-layout.json` (what releases
before this check opened), so a sibling tenant's window or one on a `.backup`
copy is not counted. `sudo switchyard replace-window
<project>` is the way off it: it stops those GUI processes and opens a
replacement as the desktop account. It never touches a worker session -- losing
a role's session loses that role's work, which is worse than the window -- and it
lists what was running before and after so that is checkable rather than
promised.

**A role whose state stopped being the tenant's is left alone, not restarted.**
Every role records the provider generation its runtime was started against, in
`<session state>/roles/<role>/<role>.provider-state.json`, and a launch ends a
runtime whose record does not match the account's current providers. On live
mefp two of those directories had come to be owned by root, so the tenant could
neither read the record nor write one. An unanswerable question was read as a
stale answer: Main and Ops were killed and respawned, four live panes became
two new pids, and the restart settled nothing, because the replacement runtime
could not record its generation either and the next launch would kill it again.

So the staleness check now separates *no record* -- the ordinary first-run case,
which is fine -- from *the store does not work*: a record that cannot be read,
or a directory that the owner cannot write. A role in the second state is not
judged and not ended. The launch says which path is the problem and who owns it,
that the role is being left running, and that `sudo switchyard upgrade
<project>` is what gives the account its own role state back. Roles whose stores
are healthy are still judged and still restarted in the same run.

**Root gives that state back; nothing is loosened to reach it.** Before it
repatriates any runtime state, the upgrade repairs both layers around the
tenant's session store. It walks the session directory and each role directory
under it, reports every path whose owner is not the project owner, and `chown`s
them back. It also opens, one component at a time from the owner's home, every
directory above the session store (`.local`, `.local/state` and
`<project>-ticket-board` in the standard layout) and gives back each component
whose owner is wrong. It never walks into those parent directories, never
touches the home itself and never names a directory outside it.

Neither repair changes a single mode bit. A tenant home that is 0700 stays
0700; the fix is that the state belongs to the account again. The parent walk
acts only on a plain absolute session-store path below the owner's home, and
refuses a retained `..` traversal before opening a directory. It does not
follow links, and refuses that chain before changing any parent if a component
is a link. The paths are read back afterwards, and an upgrade whose repair did
not take stops non-zero before any phase can declare the tenant ready.
`--dry-run` reports the same paths and changes nothing. A tenant whose state is
already its own is reported as such and nothing is written.

**And the upgrade finishes the record the broken store interrupted.** Giving
the directories back is only half of it. The role is still running, its record
is still absent, and `roles_with_stale_provider_runtime` calls an absent record
stale -- correctly, for a role nobody knows anything about. So the ordinary
`switchyard <project>` that follows the upgrade would end exactly the panes the
first half protected: the restart postponed by one command rather than avoided,
and the live acceptance requirement that every worker pid survives the sequence
failed.

While the store is still provably broken -- before the repair, because
afterwards the evidence is gone and an absent record is indistinguishable from a
role that has never run -- the upgrade captures the roles it can vouch for. A
role qualifies only when all four hold: its store is unusable, it has no record
that can be read at all, its pane has a pid, and that pid's process tree is
running the CLI the role is configured for. Then the ownership is repaired, and
for each captured role the upgrade re-reads the pane, the running command and
the account's generation, and writes the record **as the tenant account** before
reading it back.

**Every one of those pane questions crosses to the project account.** The
command that gets here is `sudo switchyard upgrade <project>`, so this code is
root, and a bare `tmux` from root addresses *root's* server -- where the tenant
has no sessions at all. Asked that way each pane answers "gone", nothing is
ever captured, the upgrade repairs ownership and stops there, and the next
ordinary launch applies the absent-record rule and restarts the very workers
the repair existed to keep. Both the capture and the re-check therefore go
through `role_process_runner_for`, the same boundary the launch already uses to
end a session, so they reach the server the panes are actually on.

Anything that moved in between stops the upgrade rather than seeding a
generation for a runtime nobody looked at: a pane that is a different process, a
pane no longer running that CLI, a provider generation that changed while the
repair ran, a store still unwritable, or a record that does not read back as
what was written. A dry run says which records it would finish and writes
nothing. Nothing here widens SYRD-191's rule -- a role whose store was fine and
whose record is merely missing is still stale, and is still restarted.

**A launch never ends the pane it runs in; it hands that role to a successor
(SYRD-713).** A Director that runs `switchyard <project>` after an upgrade is
itself a stale role, and ending its session ended the command, with nothing left
to start the Director again. Whether a role is the caller's own is decided from
the kernel only: its tmux pane process must be this process's own pane root,
with the same start time. That role is left running while every other role is
ended and started once, then handed over last.

Before the launch stops, starts or changes anything, it arms a successor
executor for that role, outside the pane and in its own session, or it stops
there and changes nothing. A launch stops there when the role has no recorded
conversation the start path would resume, or when the executor does not start,
refuses or does not answer.

The executor acts only on what the kernel shows. Its parent must be exactly the
command that armed it, still running, inside that role's pane. An executor
started any other way is refused, whatever it is told. It holds the role's
successor lock, so a second request for the same role is refused.

At the launch's end the executor is released, or cancelled if the role turned
out not to need a restart. A launch that ends any other way leaves it without a
word, and it ends nothing. Once released, it checks again that the conversation
is unchanged and resumable, ends the predecessor once the command has finished,
and starts the role through the ordinary start path. It records the transaction
complete in `<pane-state>/<role>.successor.json` only when the board registers
a live process other than the predecessor, on that same conversation, resumed.
A successor on any other conversation is recorded failed. The first start waits
for the role's tmux session to be gone, since a start while its server is still
exiting fails. A failed start is tried again after 3 seconds, then after 10, and
the record keeps each failed start's exit and the end of what it said
(`starts`). A role still not back after three starts is recorded stopped. Both
records name the one action that recovers the role: `switchyard recover-display
<project>` for the Director, `sudo switchyard restart-role <project> <role>` for
any other. For a project in its own VM both are run on the host, the second as
`switchyard vm <project> -- sudo switchyard restart-role ...`. A stopped Director is told to the User
by the host's phone bridge (`director_stopped`, docs/user-notifications.md),
since the pane that would have said so is the one gone (SYRD-981). A reload does the same. A stop ends
the caller's own session last. The identity cutover, which stops every role
together, refuses to run from inside a role pane and stops nothing. The board's
current runtime assignments (`/api/runtime-assignments`) list only
registrations whose process is still the one recorded: a pid that is gone, or
reused with another start time, is not served as the role.

**The walk never follows a symlink, and a store root that is one is refused.**
`follow_symlinks=False` on the `chown` protects the last component of a path
and nothing above it. The store roots are paths the tenant controls, and
`Path.is_dir()` follows a symlink while `Path.rglob` enumerates what it points
at, so a walk that treats those roots as directories can be aimed at any tree on
the host and root will chown what it finds there.

So every root -- the session directory and each role directory -- is opened
component by component with `O_NOFOLLOW` from its parent's descriptor, and the
walk below it descends only into entries that `lstat` says are real
directories. A symlink is visited as the link itself and given back as a link;
what it points at is never read, never descended into and never chowned. Each
`chown` goes through the descriptor the path was read through, so nothing can
be swapped in between deciding about a path and changing it. A root that is a
symlink, or is not a directory, is **refused before anything is changed** --
not repaired, and not followed -- and the refusal names it and stops the
upgrade, because a root-run chown pointed out of the tenant's tree is a worse
outcome than an unrepaired store.

The one symlink that is followed is one root itself placed: the link and the
directory holding it are root's, and nobody else can write that directory. That
keeps a host whose layout root built out of symlinks working, while nothing the
tenant can create or swap is ever followed.

**A tab with no pane program is a shell, so the window does not open.** Konsole
falls back to a login shell for a tab whose `command` is missing or not
executable, which is how a migrated mefp window came up as four ordinary
terminals instead of four agent CLIs. `_launch_separate` now checks the program
before it stages a layout: absent or non-executable means no window, the reason,
and the upgrade-then-launch pair that fixes it, with the roles left running and
reachable by `switchyard attach`. A tenant that configures its own pane launcher
is held to the same pinning as any other program root's window runs -- a regular
file owned by root that nobody else can rewrite -- so a tenant-writable program
cannot be what a cross-account tab executes.

## The board's tab

A new project's board opens in the operator's browser once the board answers.
That happens after `switchyard new`, and after the launch that completes an
interrupted `new` through `resume-provision` (SYRD-680, SYRD-942).

Every later launch opens nothing. That means `switchyard <slug>`, `switchyard
start <slug>`, `team-launcher <slug> start`, and the same start through the
control bridge. Each still waits for the board, then prints its address on one
line, `switchyard: <slug>'s board: http://127.0.0.1:<port>/`, and says so if the
board did not answer in time. The board is one click away on that line. No flag
opens a tab otherwise.

Upgrades, cutovers, recoveries, the listener's demand starts and a board service
restart neither open a tab nor print the address: they run the same launch
internals, which never present the board. One command presents a project's board
at most once.

- **The address** is the loopback port named in root's own unit,
  `/etc/systemd/system/<slug>-ticket-board.service`. A board with no root unit
  falls back to its configured `board_url`, but only a loopback one. Either way
  the URL is rebuilt from scheme, host and port, so no path, query or credential
  rides along.
- **Readiness** means `/api/build` answers, within 30 seconds. A board that never
  answers is reported with its address, and the launch still succeeds. That holds
  for a later launch's printed line too.
- **The desktop** is the one the presentation window goes to, reached the same
  way and run as the same account, never as root. Over the control bridge, the
  caller's own process opens the tab, because the owner account has no screen.
- **No browser** (a headless project, a host with no desktop session to reach,
  or no `xdg-open`): the address is printed instead.

`team-launcher <slug> start --dry-run` puts the address and the intended action
in its plan, under `board_tab`, and opens nothing. A later launch's action is
"print the address (not a new project)"; a new project's is "open (new
project)".

## Attaching to a role

`switchyard attach <project> <role>` puts this terminal on a role's live worker.
`switchyard attach <project>` lists the project's roles and which of them there
is anything to attach to.

The name is the whole interface. Nothing about a slot number, a Unix account, or
an internal tmux session name is asked for or printed, because none of them is
stable enough to memorise: during the partial per-role-account migration `tmux
ls` under the project owner showed only `<project>-display-N` proxy sessions
while the worker was on another user's server entirely. The session is resolved
from the same registered assignment that notifications, presentation and write
authority resolve from, so a replacement worker on a recovery target is reached
by the role's own name.

It never escalates, and that is the point rather than a detail. A wrapper that
ran it through `sudo` would leave a privileged shell as the parent of the tmux
client, which is the hazard the presentation window section above describes at
length; `attach` is classified unprivileged so no such parent can exist.

Reaching a worker that runs as a different Unix account -- historical migrated
tenants, which keep one tmux server per role -- goes through the same
preinstalled role-control grant a display slot uses: `sudo -n -u <role account>
/usr/bin/tmux`, which permits tmux as that account and no other program. The
worker's session prefix and key table are taken away first, exactly as a display
slot takes them, so the attached client cannot press prefix-c for a shell in that
account. A role that runs under the project account is reached directly and
nothing is taken away from it.

The client sizes the worker when it is the only one watching, and does not when
a display slot is already showing it, so attaching never resizes what somebody
else can see. Detaching (`Ctrl-b d`) returns the command normally and leaves the
worker running; a role that is not running is reported by name, with
`switchyard present <project> recover <role>` as the way to start it.

## Upgrading a tenant

`switchyard upgrade` is ordered, journaled, and stops at the phases root does
not own. The order exists because the failure modes do.

| phase | owner | what it does |
| --- | --- | --- |
| `artifacts` | root | regenerate what is safe while the current roles keep running |
| `accounts` | operator | run `<project>-role-accounts.sh` to create the per-role accounts, homes, tooling and credentials |
| `identities` | root | `switchyard cutover-roles <project>`: one transaction over workers, trees, configuration, installed units and services |
| `release` | operator | deploy the board release that enforces the per-role table, then `pkexec switchyard release-status <project> --close` to record it |
| `director` | director | `switchyard finish-upgrade <project>`, the one board write only the director may make |

**The reviewed unit goes in before the release deploy, and the restart comes
after it.** `deploy-restart` compares the release's own production unit with the
one installed and refuses when they differ, because a daemon-reload is
deliberately outside the board's deploy grant -- and the identity transaction
exists to change that unit: it adds `SupplementaryGroups=<project>-roles`, the
strict runtime directory mode and the per-role identity table. With the old unit
still installed, the migration is indistinguishable from operator drift, the
deploy classifies it `sensitive unit drift: SupplementaryGroups` and refuses, and
the whole transaction rolls back. Installing the file and reloading systemd
restarts nothing, so the invariant that used to put the binary first still
holds: the old board is never restarted under a unit its release cannot serve,
because the restart arrives with the new binary. The transaction installs the
same three units the printed operator sequence does -- board, canary and
listener -- because the deploy starts the canary through systemd, and it
restarts the board itself only when the deploy did not, so a deploy's own smoke
check, build-id verification and post-deploy runtime check are not thrown away
for a weaker one. A failure at any point restores the previously installed units
along with the release pointer, the configuration and the worktrees.

The order is forced by what each phase leaves true. The identities transaction
ends with every role proved able to write **as its own account**, against the
board that is running at that moment. Only then is it safe to deploy the release
whose board enforces the per-role table, because by then the table and the
processes already agree. The director's write comes last, from its own account,
on a board that recognises it. Moving the director phase earlier does not help:
it would run before its own identity exists, or the cutover would restart it
under an identity the running board does not yet authorize.

Each phase is recorded in `<project>-upgrade.json` beside the configuration, so
an interrupted upgrade resumes rather than repeats and a partial state is
visible rather than inferred. Every phase is idempotent; rerunning is the
supported way to continue.

**A dry run ends on its verdict** (SYRD-685). After every phase's detail,
`switchyard upgrade <project> --dry-run` prints exactly one last line:

```
switchyard: dry-run verdict: READY TO APPLY: pie, release <commit>, moving the board from <commit>. Nothing changed; run the same command without --dry-run to apply it. [verdict=ready project=pie commit=<commit> exit=0]
switchyard: dry-run verdict: NOT READY: pie: the blocking reasons are printed above. Nothing changed. [verdict=not-ready project=pie exit=1]
```

- **READY TO APPLY** only when every phase went through and the upgrade
  answered 0. It names the exact release commit the release phase found:
  either the one it would move the board to, or, for a retained pin, the one
  already deployed, which stays. It says so when the release deploy is
  withheld.
- **NOT READY** in every other case:
  - a phase that stopped the upgrade, whatever it answered;
  - a nonzero finish;
  - a refusal raised from inside a phase. Its own words are printed first, then
    the verdict, which repeats them; it exits 1, as Python would have.

The bracketed tail is for scripts. The exit status and every line above the
verdict are unchanged. An upgrade that applies prints no verdict.

**The release stays pinned across the handoff.** The accounts phase ends by
asking an operator to run a generated script, and that script hands the upgrade
back with `sudo switchyard upgrade <project>` -- no arguments, and `sudo`
scrubs the environment. A `--source-repo`, `--commit-git-dir` or `--deploy-ref`
given to the outer command is therefore recorded, when root runs it, in
`upgrade-source.json` beside root's own journal, and every later phase that was
given nothing reads it back. The generated script names the recorded selection
in its own text so an operator can read what the rerun will deploy before
running it, and the refusal an unresolvable release produces names both ways to
supply a cache. Nothing but root writes that record: a file there that is group-
or world-writable, or that belongs to somebody else, is refused rather than
trusted, because it decides which tree root deploys.

The path recorded is the resolved one. `/opt/switchyard/current` is a symlink
that installing the next shared release moves, so recording that name would pin
nothing: between the accounts phase and the rerun it asks for, `current` can
come to mean a different tree, and the resumed phase would regenerate artifacts
from it while still calling the selection pinned. What is recorded, and what
every later phase works on, is the release the operator was actually looking at.

A pin that cannot be made durable is refused, not warned about. When root cannot
write the record, or writes one that does not read back exactly as written, the
upgrade stops before any phase: nothing is regenerated, no phase is journaled,
and no continuation is produced -- because a handoff that cannot carry the pin is
the incident this exists to prevent. An unprivileged upgrade cannot write root's
record at all; it says so, and the continuation it writes states plainly that no
release was recorded and names the three options the privileged rerun must
carry itself.

An explicit argument always wins, and `--deploy-ref origin/main` counts as one.
Omitting the option and asking for the default branch are different requests, so
the option defaults to nothing rather than to `origin/main`: omitting it takes
the recorded ref, and naming the branch is a deliberate reset back to it. The
record still supplies the source and cache in both cases, and a partial re-pin
merges rather than erasing what it did not mention.

**A rollback reports what came back, not what it stopped.** A transaction that
fails before the workers are restarted never asks them to come back, so it does
not say they failed to; and once the rollback has restarted them, the roles are
probed again -- through the configuration the rollback restored, which names the
project account again -- and the count that ends up in the journal is that
probe's. A session that is still coming up is given a moment rather than
recorded dead. The listener is revalidated at the same point: the units go back
before the workers do, so one that was restored and then lost while the sessions
returned is started again and reported if it stays down.

**A wedged user manager stops the upgrade before it starts.** Everything the
launcher does to the listener goes through the owner's `systemd --user`, and a
manager that is spinning answers nothing -- so an unbounded call inside the
identities transaction would hang with the roles already stopped. Every call to
that manager is therefore bounded, silence is reported as `wedged` rather than
guessed at as "inactive", and the upgrade asks before it does anything. As root
it recovers it: `systemctl restart user@<uid>.service`, wait for the manager to
answer, restart the tenant's listener and read its state back. That restart takes
down only that manager's own units; the role sessions belong to whatever started
them. Unprivileged, the upgrade says which unit needs restarting and stops
without running a phase.

**The configuration is not written before the accounts exist.** A configuration
naming per-role accounts that do not exist is not a migration in progress: those
roles cannot start, and installing the matching authority table would stop the
board recognising the panes that *are* running. If an upgrade finds that state
on a tenant with live sessions it says so and returns those roles to the project
account, which is the identity the running sessions actually have. A freshly
provisioned project is the other case -- it names its accounts before the
operator creates them and has nothing running -- so it is left as provisioned
and simply waits.

**Preparation reads a plan the tenant did not write.** Credentials, homes and
tooling have to be prepared for accounts the active configuration does not name
yet -- naming them early is what breaks the running roles. Root records the
pending accounts, homes and worktrees at
`/etc/switchyard/provision/<project>/pending-identities.json`, and preparation
targets that. `switchyard seed-role-credentials` therefore seeds into the
canonical role homes while the tenant is still running as the project account.

**Nothing changes hands before the workers stop.** The preparation artifact
creates accounts, homes, runtime paths, tooling and credentials, and
deliberately does *not* chown any worktree: handing a tree to the new account
while the old one is still working in it takes write access from a live
implementer mid-task. Ownership moves inside the cutover, after the quiesce.

**Creating the accounts does not move a running worker.** A pane keeps the uid
it started with, so a tenant whose accounts all exist can still be serving every
role from the shared account -- and installing the authority table then rejects
exactly the processes doing the work. `cutover-roles` therefore stops the roles,
moves the configuration, restarts them under their own accounts, reconnects the
presentation and reads back the uid each role's process is *actually* running as
from the kernel. The transaction is: prove the workers are quiescent, transfer the
worktrees, write the configuration, re-render the projection, **stop the owner's
notify listener and prove it stopped**, **switch the board release**, **install**
the generated units -- the board's as a system unit, the listener's as the
owner's user unit in the owner's own home -- reload, restart and health-check the
board, restart every role under its own account without opening a window, read
each role process's uid back from the kernel, have each role make a real write to
the board as itself, reconnect the display slots in place, and only then start the
listener again if it was running before. The release switch is inside it because an old board does not group-own
its runtime directory for the roles group, so strict units in front of an old
binary can leave the role accounts unable to reach the socket at all. If any of that does not hold -- including the display slots
failing to reconnect -- the worktrees go back to the uid and gid they had, the
configuration is restored, the projection is re-rendered, the release pointer and
the previously installed units are put back, the board is
restarted onto them, the listener is returned to exactly the active or inactive
state it was in, and the roles are started as they were. Restoring the file alone would leave the
old workers running without write access to their own repositories; regenerating
a unit without installing it would leave the workers moved and the authority
not. Account existence is
never taken as evidence of process identity.

**Owning a path is not reaching it.** A role's worktree lives beneath an owner
home that is 0710, and a linked worktree's `.git` points into the owner's
control repository, so chowning the leaf leaves the role unable to open either.
Provisioning therefore grants the roles group `--x` on the owner home and on
each directory between it and the control repository -- traversal only, never
read -- and `rwX` with default entries on the control repository itself, which
every role's commit writes objects and refs into. The owner's credential
directories are 0700, are not named in any grant, and stay unreadable.

**The director can run its own commands.** Its configuration is a 0600 file
under that same home, so the entrypoint used to see a foreign owner, escalate to
root, and hand `finish-upgrade` to the one identity it refuses. The configured
director account is granted traversal to the provisioning directory and `rwX`
inside it, with default entries so an atomically written replacement keeps the
contract; `finish-upgrade` is classified unprivileged so the wrapper never
escalates it; and the entrypoint does not escalate an unprivileged command for a
caller that can already read the configuration. The exception is bound to the
account the configuration names, never to a role the caller claims, and the
board still decides authority from the peer uid on its own.

**The control role is what a role can do, not what it is called.** A tenant
chooses its own role names, so a grant bound to the literal name `director`
either misses the real control role or lands on a role that merely borrowed the
name. For a declarative tenant the control role is the active role whose
workflow capabilities include `set_manually_controlled` and `merge`, and it must
resolve to exactly one configured role: zero matches and more than one both
refuse and grant nothing, because a privileged grant is not something to guess
at. Only a tenant with no workflow document falls back to the historical name.

**Containment is by path component, not by string prefix.** `/home/foobar`
starts with `/home/foo`, and a grant computed from that coincidence would be
written against somebody else's home. Every path a grant is derived from is
checked with `PurePath` containment before any command is rendered. A path kept
genuinely elsewhere is an ordinary configuration and simply receives no grant on
the owner's home; a path that shares the home's prefix without sharing its
components is refused, and because the artifact is run as root the refusal is
reported rather than raised.

Component containment is still lexical, so it is not enough on its own:
`/home/foo/../foobar` *is* relative to `/home/foo`, and the interior sliced out
of it begins `/home/foo/..`, which a root-run artifact would grant on `/home`.
Normalizing the path here would mean resolving through directories the tenant
controls, which is its own escape, so a path carrying `..` -- or one that is not
absolute at all -- is refused before any command is derived from it. `.` and
repeated separators name the same directory and are not an escape.

**An ACL cannot name an account that does not exist yet.** The generated
role-accounts script both creates the per-role accounts and grants the ACLs
those accounts need, so the order between the two is the script's own
responsibility. `setfacl` rejects a principal the host does not know, with
`Option -m: Invalid argument near character 3` -- a message that names neither
the account nor the reason -- and under `set -euo pipefail` that aborts the
migration part-way through. Group principals are safe early, because the group
is created in the first few lines; named-user grants are emitted only after the
loop that creates the accounts, and each is preceded by a guard that says which
account is missing rather than leaving setfacl to say nothing useful. The
control role is still resolved from the workflow's capabilities, so the grant
follows whichever role holds them rather than a literal name.

**The script an operator runs as root lives where only root can write it.**
The control-role grant above is `setfacl -R -m u:<control role>:rwX` over the
tenant's provisioning directory, with a default entry so the atomic replacement
each projection makes keeps it -- and that grant has to include write on the
directory, because writing a new file and renaming it into place is how those
projections are written. A directory somebody can write is a directory they can
empty: a `root:root` script inside it can be unlinked and replaced with theirs.
So the two do not share a directory. The projection stays where the control role
can update it unprivileged, and `<project>-role-accounts.sh` is published by
root into `/etc/switchyard/provision/<project>/`, which no tenant can reach. The
tenant-side copy is removed rather than left beside it: a second file of the
same name, executable and writable by a role, is the one somebody would run.

That removal is part of the artifacts phase, so it happens on every upgrade and
not only on one that still has an operator step left. A resume whose accounts
all exist never publishes anything -- there is nothing left for an operator to
run -- and a tenant-side copy left from before would otherwise survive it
untouched, which is the whole finding still sitting there afterwards.

That removal is root deleting a file inside a tree the tenant controls, so the
path is walked component by component with `O_NOFOLLOW` on every one of them,
from the filesystem root, through the same descriptor walk the generated
artifacts are written by. `O_NOFOLLOW` on the directory alone is not enough: it
refuses only that directory's own last component, so an ancestor several levels
up -- `.switchyard`, say -- can be replaced with a symlink, the kernel follows
it, and root unlinks `<project>-role-accounts.sh` in whatever tree it points at.
Any ancestor that is a symlink, or that cannot be opened safely, is a refusal and
nothing is unlinked. Nothing reads the file, parses it or runs it; existence is
asked and the unlink made through the same descriptor, so there is no window
between them, and a stale copy that is itself a symlink is removed as the link
rather than followed. An upgrade that cannot remove it records the phase blocked
and stops rather than reporting success with it still there.

Nothing names that script without the whole path to it being checked first --
the file and every directory above it, up to the filesystem root: owner, mode,
and the POSIX access control entries, which `ls -l` shows only as a trailing
`+`. A named user or group entry that grants write, a default entry that would
give one to the next file written there, a writable or foreign-owned ancestor, a
symlink anywhere along the way, or an access control list that cannot be read at
all are each a refusal. Root that publishes a script it cannot vouch for stops
before handing it to anybody. An unprivileged run publishes nothing at all: it
names root's published copy if there is one, and otherwise names the command
that publishes it.

**Role accounts can reach the board clients.** They cannot traverse the owner's
0710 home, so `ticket-board-write`, `ticket-board-read`, `directorctl` and the
`ticket_board` package they import are staged root-owned under
`/usr/local/lib/switchyard/<project>`, from the pinned shared release rather
than from the board being replaced, and each role's PATH points there. Without
that a role has no board access at all, however correct the authority is.

That staging is part of the artifacts phase, so it happens on every upgrade,
including a resumed one whose accounts already exist. It used to happen only
inside the account-creation script, which such an upgrade skips entirely -- so
the roles kept the previous release's hooks and board clients while the board
moved on under them, and the provenance marker named a release the staged files
had not come from. It stages from the exact selected release rather than from
the `current` symlink, and the identity transaction verifies the result before
it stops anything: every staged executable, every companion module the selected
release's entry points import, the `ticket_board` package, the canonical skills
tree, and a `.switchyard-release.json` that names this release and not another.
`switchyard cutover-roles` reaches that transaction on its own, so the check is
in the transaction rather than only in the phase that usually precedes it.

**Sessions are found under either identity.** A tenant part-way onto per-role
accounts names accounts that do not exist, so every probe through them fails and
the project looks stopped while its sessions are running under the project
account. Liveness is therefore asked of both identities before anything concludes
that there is nothing to preserve.

**An older plan is migrated, not rejected.** The generated `plan.json` gains
fields as the product does, and it was parsed straight into the current strict
shape before anything could regenerate it -- so every already provisioned tenant
became unupgradable the moment a field was added, stopping at `plan.json is
missing provision field 'role_control_sudoers_name'`. The missing fields are now
filled in first, and the rule is derived rather than a growing ladder of
per-field special cases: a field the plan declares a default for takes that
default, and a field without one is a generated name taken from a reference plan
built by the same `build_plan` provisioning uses, from the identity and choices
the document already records.

The distinction matters. A field with a declared default -- `control_user`,
`role_accounts`, `roles_group`, `role_worktrees` -- is one this tenant has not
configured, and its default is the "not configured" state. Filling those from
the reference would install a control bridge nobody asked for and assert a
role-to-account table for accounts that do not exist. Only names are derived.

Migration completes an older plan; it does not invent a tenant. A document
missing any field a plan has always carried -- where its board root, database,
release and logs live -- is refused exactly as before, because completing it
would fabricate a tenant that was never provisioned. Fields added after that
point are absent from that baseline set by construction, so a release that adds
one has no list to update.

Nothing here decides what root installs. Root still renders from its own
root-owned baseline, still regenerates the role table, and still refuses rather
than silently replacing any generated name a tenant document records
differently. Root judges the document as it found it: the tenant's copy is read
once, before the refresh republishes it, so a value the refresh corrects cannot
be laundered past that refusal. `switchyard upgrade --dry-run` reports which
fields it would migrate and writes nothing, at root and as the tenant alike.

**The controller comes from the installed grant, on every pass.** A legacy
tenant reaches its bridge in two passes: the first reconstructs a baseline with
no controller, and the operator's generated script then installs the root-owned
grant for a human. The durable plan has to learn that on the second pass, or the
bridge works until its files need repair and an ordinary upgrade cannot recreate
them. So `control_user` is re-derived on every refresh from the installed grant
alone -- root-owned, not group- or world-writable, or it is not an authority.
Not from the tenant's document, which would let the tenant name its own
controller, and not from whoever ran the upgrade: repairing a bridge and handing
one out are different things, and only the first is what an upgrade does. With
no grant the value is empty, which renders no tenant-control artifacts at all.

**Withholding the authority table is not a compatibility mode.** The board
resolves every local peer through that table, so an empty one grants no role to
anyone. Safety comes from *when* the unit is installed and the release deployed,
not from what the staged unit omits.

**A board that cannot accept the migration is not the director having nothing to
do.** A board predating the phase-one schema returns "not migrated" for the same
call that returns "not migrated" when there was nothing to do. Completion is
therefore read from the board's own workflow document and the local projection,
never from that return value. The board that can accept the migration is already
running by then: the identities transaction switches the release inside itself,
so there is no separate compatibility deploy to print ahead of the director.

**The release phase is derived, not assumed.** Because the transaction deploys
the release, a successful cutover leaves nothing for an operator to deploy, and
the phase is recorded `done` from the reading that produced the report -- the
deployed sha already matching the pinned ref. The output then says so plainly and
names the director's `finish-upgrade` as the one step left. It is recorded `ready`
only when a deploy really is owed: a tenant already on per-role accounts whose
deployed release differs from the pinned one, or one whose release cannot be read
at all.

**Phase records: two files, one authority.** `<project>-upgrade.json` beside the
configuration is the tenant's readable copy and is published as untrusted
output. Root keeps its own at `/etc/switchyard/provision/<project>/upgrade.json`.
No privileged gate reads either as evidence: the account state comes from the
host, the process identities from the kernel, and the director phase from the
board. A tenant that writes `director: done` into its copy changes nothing.

**Only root writes a phase; everyone else writes an observation.** The tenant
copy is a *projection* of root's journal. Its `phases` are root's, verbatim, and
they are replaced -- not merged -- on every authoritative write, so a phase
somebody else put there does not outlive the next thing root says. An
unprivileged command records what it saw under `observations`, naming itself,
and nothing reads an observation to decide anything.

This is why. `finish-upgrade` refuses to run as root by design, because the
board authorizes the director's write from the caller's uid. Before SYRD-117 it
recorded phases anyway, and those phases could only reach the tenant copy: an
operator upgraded, deployed the board separately, ran `finish-upgrade`, and got
exit 0 with `release: done` in the tenant file while root's journal still said
`ready`. The only record claiming the deployment had finished was the one
written by the command that could not see it.

**The release phase is closed by re-proving the deployment.** Nothing infers it
from a previous command's exit status. `switchyard release-status <project>`
compares four things and changes nothing:

| what | where it comes from |
| --- | --- |
| shared release | the `.switchyard-release.json` marker under `/opt/switchyard/current` |
| deployed release | the tenant board root's `current` link |
| live board build | `build_id` from the running board's `/api/build` (SYRD-777) |
| trusted / tenant journal | root's record, and the tenant's projection of it |

`--close` records `release: done`, and only as root, and only when the running
board reports the build its own `current` link names *and* that release is the
one this upgrade was pinned to. Anything else records the phase non-done with
the reason in `detail`. It deploys nothing, restarts nothing and rolls back
nothing -- which is what makes it the bounded reconciliation for a tenant whose
release is already deployed and whose phase was left `ready` by a Switchyard
that had no way to close it.

The printed deployment sequence ends with that step, wrapped in
`switchyard-record-rollout` like the others, and it comes after the listener is
started: closing before the deploy has finished putting the system back would
be closing over a system mid-repair.

**`switchyard upgrade` says what exit 0 means.** Its last lines name whether the
release phase is still outstanding and, when it is, the exact command that
closes it. Preparing artifacts and deploying a board are different things, and
leaving that to be inferred from a phase table is how an exit-0 upgrade came to
be read as a completed deployment.

**`finish-upgrade` reports the divergence and closes nothing.** It says plainly
that what it wrote is an observation rather than a phase, and it names
`pkexec switchyard release-status <project> --close` as the one supported
action -- or says nothing is outstanding when root's journal already records the
phase done.

**Root does not make the director's board write.** The declarative onboarding
migration is authorized by the board from the caller's uid. Root has no role
there, and manufacturing `TICKET_BOARD_CALLER_ROLE=director` would be
impersonation, so root reports the phase and the director runs `switchyard
finish-upgrade <project>` from their own session. That command refuses to run as
root. If the migration fails, the message says to resolve it: clearing the
director's configured onboarding is not a recovery for an error, and is no
longer offered as one.

**The deploy instruction is withheld until it is safe to follow.** Installing
the generated unit is what makes the role-account table authoritative, so the
release deploy commands are not printed while a tenant's configuration names
accounts that do not all exist. A
tenant that never opted into per-role accounts is consistent as it stands and is
not withheld from ordinary release upgrades.

## Modes

```bash
scripts/team-launcher pgu start
scripts/team-launcher pgu attach
scripts/team-launcher pgu reload
scripts/team-launcher pgu stop
switchyard validate-models otto
switchyard upgrade otto
scripts/team-launcher pgu provision-runtime
scripts/team-launcher pgu deploy-launcher --launcher-repo /home/eric/Projects/pgu
```

`start` is intentionally idempotent. Each visible Konsole pane runs the launcher
in `pane attach-or-start <role>` mode. If `tmux has-session -t pgu-<role>`
succeeds, it attaches to that existing session. It only runs `tmux new-session`
when the role session does not exist. Roles marked `detached` are started
directly by the launcher before Konsole opens and are not assigned a visible
layout pane. The visible Konsole window is then launched in the background so
`start` returns promptly to the invoking shell with a short status line instead
of blocking on the window process. New role sessions are created with the tmux
window name set to the board role (`director`, `main`, `app`, `ops`, `audit`,
`inspector`, `research`), so the status bar keeps a deterministic role label
even after the CLI updates its pane title. The launcher also sets `mouse on`
and `history-limit 200000` on every tmux session it creates, including the
viewer session, so tenant panes can scroll and select text without relying on
an owner's personal `.tmux.conf`. Before opening Konsole or the tmux viewer,
`start` fetches the configured worktree ref. If no role tmux sessions are
running, it also refreshes
the project checkout: shared-checkout projects are checked out to the ref with
`--force` and cleaned with `git clean -fdx`, while control-repository projects
prepare each role worktree. If any role session is already running, `start`
keeps the existing window-reopen/attach behavior but avoids resetting files
under live panes: shared-checkout projects fetch only, and control-repository
projects refresh only roles with no live tmux session. This means `switchyard
pgu` will normally fetch without force-refreshing `/home/agent/Projects/pgu`,
because pgu's panes are normally running; update that shared checkout explicitly
when you need it current. Destructive refresh is intentionally limited to
checkouts with no live panes; use a ticket worktree for implementation work.
A shared checkout refresh failure blocks every role: visible panes print the
checkout error instead of launching the CLI, while detached roles are skipped.

A control-repository role worktree is refreshed only when that loses nothing
(SYRD-555). Before it is touched, the launcher reads it, and leaves it exactly as
it is when:
- its checked-out branch has commits the ref does not (`git rev-list --count <ref>..HEAD`);
- a detached HEAD has commits on no branch and not in the ref;
- it has tracked changes or untracked files.

The role still starts, on that tree. The reason is printed when worktrees are
prepared ("branch pack/8 has 1 commit not in origin/main", with the paths), and
again at the end of the launch. A refresh detaches HEAD at the ref
(`git checkout --detach <ref>`), so no branch is ever moved and a branch keeps
its commits. It never runs `reset --hard`, and never `git clean -x`: ignored
files such as `local.properties`, `.env` and build caches stay.

To discard a stopped role's uncommitted work on purpose, name it:
`switchyard start <project> --discard-worktree-changes <role>` (repeat the flag
for more roles). For that launch only, for that role:
- tracked changes are discarded (`checkout --detach --force`);
- untracked files are removed (`git clean -fd`);
- HEAD may leave a branch that is ahead. The branch keeps its commits.

Ignored files are still kept. A detached HEAD whose commits are on no branch is
still refused: give it a branch first (`git -C <worktree> branch <name>`). A role
the project does not have stops the launch before any worktree or role is touched. A role
whose session is live is not refreshed at all.

`attach` only attaches visible panes to existing sessions and fails if a role
session is missing. Detached roles are checked for existence but remain
detached.

`pane attach-role <role> --slot <n>` surfaces a detached/headless role in a
named free layout slot without rebuilding the whole window layout and without
restarting neighbouring roles. The command updates only that role's config
entry from `detached: true` to the named `slot`, then starts or attaches that
role's own tmux session. If the config update is not permitted, the command
fails before starting the role session. If the tmux session is not already live,
attach-role requires a recorded resume id and refuses rather than starting
fresh; a failed start or unverified resume rolls the config entry back to
detached. If the named slot is occupied or outside the configured layout, the
launcher refuses and says which role owns the slot; it does not evict a
neighbour or grow the grid implicitly. A single launcher window may contain at
most six visible panes, so `attach-role` also refuses to surface a seventh
visible role until another role is detached. `pane detach-role <role>` moves a
visible role back to headless by removing its slot and marking it detached, then
detaches any live tmux clients from that role session without killing the
session. The role's durable session record is not cleared by either operation.
Use detached roles for workers the director rarely interacts with directly; they
continue running as tmux sessions and can be surfaced later with `attach-role`.

When a launcher `pane` command is run from inside another role's pane, inherited
pane identity is treated as caller state, not target state. The launcher strips
pane target, caller-role, pane-session, and pane-state environment
from the spawned role process, then supplies the target role's own values. If an
ambient pane-session id disagrees with the target role's recorded session id,
the launcher refuses before killing or starting a tmux session. No caller-side
environment workaround is needed for launcher pane commands.

For real one-shot CLI probes, also clear `TMUX` and `TMUX_PANE` and point
`TICKET_BOARD_PANE_STATE_DIR` and `TICKET_BOARD_PANE_SESSION_DIR` at throwaway
directories. Current installed hooks pass absolute state/session directories,
so clearing `TICKET_BOARD_PANE_TARGET` and `PGU_PANE_TARGET` is the part that
prevents a probe hook from writing live pane state; the throwaway directories
protect probe setups that still resolve paths from environment:

```bash
TICKET_BOARD_PANE_STATE_DIR="$(mktemp -d)" \
TICKET_BOARD_PANE_SESSION_DIR="$(mktemp -d)" \
env -u TMUX -u TMUX_PANE -u PGU_PANE_TARGET -u TICKET_BOARD_PANE_TARGET \
    -u PGU_PANE_SESSION_ID -u TICKET_BOARD_PANE_SESSION_ID \
    agy --help
```

`reload` kills and recreates each configured role session, then starts the
configured CLI with its recorded resume id when one exists. Before restarting a
running role, the launcher compares the config's `cli` and `model` against the
live pane. The CLI is inferred from the pane process tree, and the model is
read from the live process argv when available, falling back to the latest
SessionStart hook record. If either value differs, reload rewrites only that
role's `cli` and `model` fields atomically so the live choice becomes the new
default for future reloads. Detached roles are also reloaded, but remain
detached instead of attaching to a pane. `reload` fetches the configured
worktree ref for freshness, but does not checkout or clean the shared checkout
before recreating sessions; this preserves files in resumed panes. Resume ids
are read from
`~/.local/state/pgu-ticket-board/pane-sessions/<target>.json` by default. The
SessionStart hook installer writes those durable files, and the launcher exports
a known resume id to the CLI hook environment when recreating a pane. The old
`/run/user/<uid>/pgu-ticket-board/pane-sessions` location is only a one-time
migration source for older records; it is not repopulated after boot.
When the launcher must start a role fresh, it removes the live resume record
from the first-writer-wins path by renaming it to `<target>.json.superseded`
instead of deleting it. The new pane can still claim the live filename, while
the previous conversation id remains available for recovery and diagnosis.

Reload is guarded because it is destructive. Before killing an existing tmux
session, the launcher reads `#{pane_current_command}` for that role target and
requires it to match the configured `live_commands` list, or the configured
`cli` binary name when `live_commands` is omitted. A stale config fails safe and
does not kill the pane. Use `--force` only when intentionally overriding that
guard.

### Three verbs, three depths

There are three ways to make a tenant quieter, and they are not degrees of the
same thing. Reach for the shallowest one that does what you mean.

**Closing the Konsole window is presentation-only.** The workers keep running,
the board keeps serving, the listener keeps delivering. Nothing is lost and
nothing is stopped; you have put the window away. Reopen it with
`switchyard <project>`.

**`switchyard stop <project>` is a reversible whole-tenant suspension.** It
closes that project's presentation window, stops its viewer, display and role
sessions, terminates any project process that escaped its pane, stops its
notification listener on the owner's user manager, and stops its board in the
system scope -- in that order, because each consumer has to go before the thing
it consumes. It removes nothing: the board database and its history, the
project's registration and configuration, worktrees, credentials, provider
state, skills, onboarding, resumable session records, releases and the rollout
journal are all exactly as they were. Every step runs even if an earlier one
failed, and what could not be stopped is named rather than summarised; a
partially stopped tenant exits non-zero and says so. To stop the roles' work
while the board, listener and panes stay up, the Director pauses the project
instead (`ticket-board-write pause-work`; see the Director guide's "Pausing all
work").

**`switchyard teardown <project>` removes the whole tenant.** That is a
different question, and it is not reversible by starting anything. It prints one
preview (owner, home and its size, checkout, ticket count, what is running as the
owner, what is kept), asks for the slug to be typed once (`--yes` or `--confirm
<slug>` for a script; with no terminal it refuses), then withdraws the desktop
grant and its ACL entries, stops every process of the owner (linger and its file,
user manager, session, then SIGTERM and SIGKILL), and removes the board, its
database, root's records, the home and last the account, reading back what is
left. Root's rollout journal is kept, re-owned to root. `--keep-home`,
`--keep-user` and `--keep-board-data` keep a part; the old flags are accepted
and change nothing. A home kept with `--keep-home` keeps the commit store
(`~/.local/state/switchyard/projects/<slug>/control.git`) and role worktrees
(`~/<slug>-worktrees`): a later `switchyard new` for the slug warns about them,
and the launch refuses a store whose remote is not the project's repository
rather than fetching from the earlier checkout (SYRD-545, [SYRD-715](syrd-715-control-store-identity.md)).
The Switchyard project's own board, the project running the command, and an
administrator's or another tenant's account are refused ([SYRD-786](syrd-786-whole-tenant-teardown.md)).

`switchyard start <project>` is the other half of `stop`: it starts the board,
then the listener, then restores the sessions and opens the presentation --
forwards through the same dependency order. Unlike the suspension it stops at
the first boundary that fails and says which one, because sessions started
against a board that never came up produce panes that cannot register, and
reporting success over them is worse than the failure. Starting a tenant that is
already running is a clean no-op: units already active are left alone rather
than restarted. `switchyard <project>` recovers a suspended tenant the same way.

`switchyard status` and `switchyard list` distinguish `running`,
`presentation-closed`, `partially-stopped`, `suspended`, and an unregistered
tenant. A probe that could not answer leaves the row's base state standing
rather than inventing a suspension out of silence: "not proved down" and "down"
are different answers. A project whose Director (or User) has paused its work
adds a `WORK PAUSED` line under the table -- mode, since when, by whom, why, and
what is held for whom -- and `--json` carries it as `work_pauses`, keyed by
project; a board that cannot answer adds nothing.

Internal transactions that only need the workers quiescent -- the upgrade and
cutover paths -- use the worker-only stop instead, and must keep doing so. Those
must not take a board down or close somebody's window: the roles change
accounts, the display slots do not, and a rolled-back tenant whose window had
been closed came back with every slot pointing at a viewer no terminal showed.
`scripts/team-launcher <project> stop` is that lower-level session stop, not the
tenant suspension.

Absent role sessions are reported as already stopped and `stop` never runs
`tmux kill-server`, so a second `switchyard stop <project>` is a clean no-op.

`switchyard upgrade <project>` updates safe generated project artifacts and
checks the provisioned tenant board release. For generated projects whose pane
launcher comes from `<project>-ticketboard-live/current`, it reports the old
deployed release, resolves the target release ref (the pinned one, else
`origin/main`), and
prints the ordered listener/unit/`deploy-restart` commands an operator can run
to advance the tenant's `current` symlink.

Those commands do not depend on who printed them. Each one carries its own
run-time decision about whose account runs it: if the process executing it is
already the tenant owner it runs directly, and otherwise it drops to the owner.
That matters because the sequence is rendered by whoever asks and executed by an
operator under `sudo`/`pkexec` through the rollout recorder. Deciding at render
time asked the wrong question -- an unprivileged render emitted the deploy with
no boundary at all, and the recorder then ran it as root, where
`ticket-board-service.sh` resolved its user manager as `/run/user/0` and its
`systemctl --user` calls addressed root's units. The tenant's notification
listener was never stopped and the migrations ran with it live. Only the journal
wrapper is privileged; the deploy itself always runs as the configured tenant
owner, and the script refuses root's user manager for a tenant root does not own
rather than silently operating on the wrong one (SYRD-138).

The unit-install step is printed only when the units it would install come from
the root-owned privileged provision directory. Rendered against a tenant-owned
provision directory it is omitted with an explanation, because that step is
executed by root and its source is a file the tenant account can rewrite: run
`switchyard upgrade <project>` as root to stage a root-owned copy, then render
the sequence again. An installed shared release has no
implicit source repository: name a fetch cache with `--commit-git-dir`, or with
`SWITCHYARD_BARE_REPO`, or pass a GitHub checkout with `--source-repo`. The
first `--commit-git-dir` entry that resolves the deploy ref is the one used;
the environment variable is tried after them. Prefer the argument: the accounts
phase hands the upgrade back through `sudo`, which scrubs the environment, so a
selection that lives only in a variable does not reach the phases that follow
it. As root, a cache that root alone controls is read as root, and another
account's as that account; root's that another account can change is not read. Name a
repository you trust: the board checks the project's commits against it.
A normal fetch cache resolves `origin/main` from `refs/remotes/origin/main`,
ahead of any stale local `main`. Its `remote.origin.fetch` must map GitHub
branches to `refs/remotes/origin/*`; refresh it with
`git --git-dir=<cache> fetch --prune origin`.

Only the argument, or root's own record of one, chooses the tree a shared
release is archived and deployed from. The plan's `commit_git_dir` is a
tenant-writable document and stays what it has always been: the list of
repositories a commit hash is verified against.

`--source-repo` and `--commit-git-dir` replace and persist those choices in
the generated plan, units, and operator commands. With no option, upgrade
preserves the recorded values. Running upgrade again after deployment reports
the release unchanged. Panes still need a separate restart after a release
update to pick up hook installer, hook binary, or pane launcher changes.

**An upgrade and a release deploy leave a tenant as they found it.** Neither
starts a role pane, a pull claimant, notification delivery, or a presentation
window, and neither replaces or duplicates a window that was open.
`switchyard deploy-release <project> --commit <sha>` (the catalogued
`deploy-release`) reads the board unit and the listener first and says whether
the tenant began active, suspended or partly running:

- The listener comes back afterwards only if it was running.
- A board that was stopped serves only for the deploy's health check and the
  close, which re-proves the release against what the running board reports,
  and is then stopped again.
- A board already on the release is started only for the close.

With the listener down and no pane up, nothing can assign work in that
interval. Every exit, failures included, ends by saying whether the tenant
ends as it began, or which component could not be put back; that is also a
failure. So a suspended tenant is deployed and closed without `switchyard
start`, which on MEFP had started the worker pool and let its queue assign work
the user wanted held (SYRD-577).

`switchyard upgrade` also does not run a pending per-role-account cutover for a
tenant with no running role: that transaction restarts every role. It names
`switchyard start <project>` as the explicit step instead.

Resume records are preflighted against each CLI's local transcript store before
the launcher passes them to the CLI. Claude uses the recorded
`payload.transcript_path` when present, otherwise the cwd-scoped
`~/.claude/projects/<cwd-key>/<id>.jsonl` path. Codex uses the recorded
`payload.transcript_path` when present, otherwise
`~/.codex/sessions/**/*-<id>.jsonl`. Agy uses
`~/.gemini/antigravity-cli/conversations/<id>.db` or `brain/<id>`;
`~/.gemini` is its storage path, not a supported launcher CLI name. If the local
store entry is missing, the launcher moves the stale record aside, starts fresh,
and prints an explicit warning instead of passing a doomed resume id.

That preflight does not prove model context survived. The PGU-602 reboot showed
an inspector conversation where agy found the conversation, logged a successful
resume and redraw, but the model still reported no prior context. After a real
reboot or hard interruption, treat agy inspector context as unproven
until the pane itself is asked a context-retention question. Claude and Codex
resume attempts can also still fail after a store preflight; if the launched
tmux session exits immediately, the launcher falls back to a fresh session and
reports the superseded id.

The PGU-613 follow-up diagnostics separated three cases:

- A clean throwaway agy 1.1.19 print-mode conversation resumed with
  `--conversation <id>` and the model returned a sentinel from the previous
  turn.
- A deliberately unknown id exited 0 after printing a warning, then ran with
  `conversationID=""` and created a new conversation.
- The failed PGU-602 inspector id had both
  `conversations/<id>.db` and `brain/<id>` present, the database contained
  step rows, the brain directory contained transcript files, and the 07:04 log
  showed `GetConversationDetail`, `Resuming conversation`, `Streaming
  conversation`, and `Full redraw completed`; despite that, the model answered
  `NO PRIOR CONTEXT`.

So the launcher can guard against missing-store silent fallback, but the real
inspector failure is a lower-level agy context propagation failure after a
successful local resume. When reproducing agy resume behavior from inside
a team pane, isolate the hook environment or the hook can write this pane's live
state through the inherited pane target/session environment: run with
`env -u TMUX -u TMUX_PANE`, set `TICKET_BOARD_PANE_TARGET`,
`TICKET_BOARD_PANE_STATE_DIR`, and `TICKET_BOARD_PANE_SESSION_DIR` to disposable
values, and set `TICKET_BOARD_CALLER_ROLE` explicitly. The board write client
refuses writes when neither `--caller-role` nor `TICKET_BOARD_CALLER_ROLE` is
set.

`provision-runtime` is the non-launching project-user setup check. It enables
linger for the configured `run_as_user`, or for the invoking user when the
project has no dedicated runtime account, and waits for `/run/user/<uid>` to
appear. Use `--runtime-user <user>` to provision a user before a project config
exists or when standing up a sandbox account directly:

```bash
scripts/team-launcher porter provision-runtime --runtime-user otto-agent
```

The normal `start`/`reload` launcher freshness check uses `git ls-remote` and
local read-only comparisons, so it does not write fetched objects into the
launcher checkout during the hot-path probe. If the remote tip is not already in
the local object database the stale warning reports "at least 1 commit" behind;
the exact count is available only when the object already exists locally.
`switchyard status` uses the same no-fetch style for runtime-copy visibility:
after the project liveness table, it reports the invoking checkout, project
checkout, visible role worktrees, and tenant board release when those paths can
be seen. When the invoking launcher is under `/opt/switchyard`, it reports the
shared release commit marker instead of demanding a `.git` checkout. It reports
freshness, staleness, or an unknown reason; it never pulls, resets, or repairs a
checkout.

`deploy-launcher` is the explicit launcher deploy step. It fetches the
configured ref in the launcher checkout, checks out the configured branch,
fast-forwards it to the ref, and verifies it is no longer behind before a later
restart uses it:

```bash
scripts/team-launcher pgu deploy-launcher --launcher-repo /home/eric/Projects/pgu
```

Run it only during an approved restart window for that project. It updates the
checkout that future launcher invocations will execute; it does not restart or
reload any panes by itself. Add `--clean-launcher` only when intentionally
discarding untracked files from that launcher checkout.

Use `--dry-run` to render the Konsole layout and print the plan without opening
Konsole:

```bash
scripts/team-launcher pgu start --dry-run --layout-output /tmp/pgu-team-layout.json
```

## Config Shape

Each project config contains:

- `project`: project name, such as `pgu`.
- `layout`: Konsole JSON layout path, relative to the config file if not
  absolute.
- `run_as_user`: optional dedicated local user for this project. Omit it for
  ordinary invoking-user teams; set it only when an existing deployment must
  remain on a specific user-owned tmux/runtime namespace.
- `session_dir`: optional directory containing per-pane resume session files.
  Generated values are plain absolute paths below the project owner's home. If
  set by hand, use the same shape: upgrade's parent-ownership repair refuses a
  retained `..` component before opening anything.
- `board_url`: optional project ticket-board HTTP URL. Defaults to
  `http://127.0.0.1:8770` for PGU, and otherwise to the same deterministic
  per-project port used by the ticket-board provisioner.
- `board_socket`: optional project ticket-board Unix write socket. Defaults to
  `/run/<project>-ticket-board/ticket-board.sock`.
- `warm_workers`: optional non-negative integer, defaulting to 0. How many idle
  pull workers a launch, or a demand start, keeps running beyond what ready
  work needs. A launch otherwise starts an idle pull worker only for work; see
  [syrd-688-worker-admission.md](syrd-688-worker-admission.md).
- `repository`: optional shared checkout used as the default pane cwd and the
  checkout refreshed by `start`.
- `worktree_base`: legacy optional setting retained for existing configs. It is
  not used as the pane cwd when `repository` is set.
- `worktree_remote`: optional remote for the shared checkout, defaulting to
  `origin`.
- `worktree_branch`: optional branch for the shared checkout, defaulting to
  `main`.
- `roles`: list of role entries.

Each role entry contains:

- `role`: board/team role name.
- `slot`: zero-based terminal leaf in the Konsole layout. Required for visible
  roles and forbidden for detached roles.
- `detached`: optional boolean. When true, the role is started/reloaded as a
  background tmux session and omitted from the Konsole layout.
- `tmux_session`: session name, normally `<project>-<role>`.
- `target`: tmux target, normally `<project>-<role>:0.0`.
- `workdir`: working directory for the tmux session. Omit it for PGU roles so
  they default to the shared `repository` checkout. Duplicate role workdirs are
  allowed only when the duplicate path is the shared checkout.
- `run_as_user`: legacy, optional. The role's own account from the per-role
  account era. While `role_state_isolation` is false, it decides:
  - whose home the role's state is repatriated from on upgrade;
  - which account runs git in the role's worktree;
  - which account the role's pane starts and re-executes as.

  So when root loads the configuration, the value must be one of:
  - blank;
  - the project's owner;
  - the role account root made for this project: `<project>-<role>`, not
    uid 0, a member of `<project>-roles`, and not the board's service account.
    Root's packet puts the board's service account in that group too. Root's
    records name that account: the provisioning record's `service_user`, and
    `User=` in the board and canary units. If they cannot name it, no role
    account is accepted.

  Anything else is refused before anything is read, copied, run or launched.
  That includes another tenant's account, `root` or another name for uid 0,
  another role's account, and a `<project>-<role>` root did not put in that
  group. The refusal names the role, the account and the reason (SYRD-757).

  A `<project>-<role>` with no account behind it is accepted, so an old
  configuration naming accounts root never made can still be upgraded. The
  upgrade then repatriates nothing from it: it does not read `/home/<name>`.

  The project's own `run_as_user` is held to root's records the same way
  (SYRD-663).
- `cli`: argv array for the CLI binary. The only supported CLI names are
  `claude`, `codex`, `agy`, `hermes`, and `copilot` (the standalone GitHub
  Copilot CLI, not the `gh copilot` extension); invalid names, including the retired
  `gemini` launcher name, are rejected while parsing project artifacts or prompt
  answers, before provisioning or launch mutates the project. The configured
  CLI must be executable by the project's owner user, not just installed
  somewhere on the host. First-run presence/auth/model probes, interactive
  setup commands, and pane launches all invoke CLIs with the same explicit
  non-login owner search path: the owner's `~/bin`, the owner's
  `~/.local/bin`, then the stable system path.
- `model`: optional model selector. The launcher passes it with the role's
  `model_arg` at process launch so the pane starts on its configured model.
  First run also probes it, and the probe asks the question that matters for an
  agent rather than whether the model can talk: it leaves a file holding a token
  that exists nowhere else, asks the model to read that file and reply with the
  token, and runs the CLI in that directory with the same permission flags a
  live pane uses, because a probe has nobody to approve a tool call for it. A
  reply carrying the token cannot have been written without a tool call, so a
  model that emits tool calls as prose -- or not at all -- fails preflight with
  a message naming the role and the model, kept distinct from an
  unauthenticated CLI and from an unknown model name. The `model-ok` sentinel
  stays: an exit 0 carrying no usable content is still a failed completion
  (SYRD-111).
- `model_arg`: optional model flag, defaulting to `--model`.
- `effort`: optional effort selector. Claude receives it as `--effort <value>`;
  Agy omits a separate effort flag. A Codex pane asks its installed Codex which
  form it takes: `--effort <value>` where its help lists that flag, else a
  profile of the pane's own (`--profile switchyard-<pane>-<value>`, the file
  `$CODEX_HOME/switchyard-<pane>-<value>.config.toml`), else
  `-c model_reasoning_effort="<value>"`. The `-c` form, which newer versions
  call deprecated, also stays when the role's `extra_args` name a `--profile`,
  when the project's `.codex/config.toml` sets `model_reasoning_effort`, which
  would outrank a profile, or while Codex has a question about trust to ask --
  the folder, or a hook in `hooks.json` that is new or changed -- so that the
  answer lands in the shared `config.toml`, for every role. When hooks change
  while a pane runs on a profile, approve them in `codex` started in a terminal,
  or in that pane once it is restarted: `/hooks` in the pane that was already
  running counts for it alone. The project's account writes the profile at each
  start; settings you change in the pane are kept in it.
- `compact_at`: optional compaction limit for the role's agy, whether agy is its
  runtime or a fallback, set with `switchyard set-role-runtime --compact-at`;
  `200K` when unset
  ([role runtime](role-runtime.md#where-an-agy-role-compacts-its-conversation)).
- The launcher adds no presentation or output-mode override to any runtime, and
  a Codex pane in particular is launched exactly as the role configures it. An
  earlier repair sent `-c tui.raw_output_mode=true` to Codex roles and was
  withdrawn: raw output prints Markdown fences and emphasis literally, drops the
  colour and the `>`/`*` markers that tell a reply apart from a prompt, and is
  redrawn often enough that a terminal-side selection does not survive the
  mouse release. Codex renders its own transcript and commits finished cells to
  the pane's scrollback, so the wheel reaches them through the `mouse on` that
  the launcher already sets: codex-cli 0.153.4 holds neither the alternate
  screen nor mouse capture, which is the branch of tmux's `WheelUpPane` binding
  that enters copy mode. A presentation slot sets that `mouse on` again each
  time it shows a role, because a session made by `attach-role` or by an older
  release inherits the server's `mouse off`, and then the wheel in the slot does
  nothing; the slot's display table hands the wheel to the pane with
  `send-keys -M` (SYRD-389). A role that wants a different Codex output mode can
  still say so in its own `extra_args` (SYRD-91).
- `yolo`: optional boolean. When true, the launcher appends the appropriate
  bypass-permissions flag for the configured CLI: Agy and Claude use
  `--dangerously-skip-permissions`; Codex uses
  `--dangerously-bypass-approvals-and-sandbox` plus
  `--dangerously-bypass-hook-trust`; Hermes uses `--yolo`; Copilot uses
  `--allow-all`.
  Hermes panes also receive launcher startup flags `--accept-hooks` and
  `--pass-session-id` so the installed pane-state hooks can run non-interactively
  and the agent can see its own resumable session id.
- `extra_args`: optional additional argv entries appended after the yolo flag.
- `fresh_session_per_ticket`: optional boolean, defaulting to false. When true,
  `start`/`reload` ignore a recorded session id for that role, move the previous
  record to the `.superseded` sidecar, and launch a fresh CLI session. Use it
  only for roles where carrying context between tickets is more dangerous than
  losing continuity; it is a role policy, not a CLI policy.
- `ephemeral`: optional boolean, defaulting to false. Projected from the
  workflow document's role entry, so the document is where a director sets it
  and this generated file is where it is recorded. When true, the notify
  listener sends the role's CLI its clear command once before the first
  notification that hands it a given ticket, so the role starts that ticket on
  an empty conversation. That reset is not a launcher behaviour: it happens at
  the ticket boundary in a pane that is already running, and never while another
  ticket the role was handed is still open with it: the next one waits (the
  Director guide's "An ephemeral reviewer finishes one review before it is
  handed the next"). Compare
  `fresh_session_per_ticket`, which is a launcher behaviour and discards the
  recorded session id instead. What the launcher does with it: a detached
  ephemeral role the board's pull policy names as a claimant is started by
  `start` and `attach-or-start` only when it holds work, a ticket needs it, or
  `warm_workers` keeps it warm, and otherwise left stopped with its reason
  (SYRD-688, [syrd-688-worker-admission.md](syrd-688-worker-admission.md)).
- `resume_flag`: flag used by that CLI for context resume.
- `live_commands`: optional command names accepted as the live pane process
  before destructive reload.
- `env`: optional environment variables for the CLI process.

The launcher injects the board wiring into every role process:
`TICKET_BOARD_PROJECT`, `TICKET_BOARD_URL`, `TICKET_BOARD_SOCKET`,
`TICKET_BOARD_CALLER_ROLE`, and `TICKET_BOARD_CALLER_ROLE_MAP`. These generated
values override stale per-role entries so every pane writes to the configured
project board through the write client instead of falling back to PGU defaults.
The write client no longer derives a caller role from the surrounding tmux pane;
transient shells must pass `--caller-role` or set `TICKET_BOARD_CALLER_ROLE`
before performing ticket writes.

Do not put guessed/default roles into a real project config. If a role is not
currently active or its CLI/model assignment is unknown, omit it until the
assignment is verified. The PGU config intentionally omits `perf` because that
pane is not currently running. PGU keeps `research` configured but detached so
the visible launch window remains a six-pane operator layout.

## New Project

Run new-project setup through the zero-parameter surface:

```bash
sudo switchyard new
```

`new` also asks **Is this project commercially viable?** (default no; `--commercial` answers yes, `--non-commercial` answers no). A commercial project
uses no Chinese provider, and only the User changes the setting afterwards, with
`pkexec switchyard set-commercial <project> yes|no --reason "..."`
([the commercial setting](syrd-1092-commercial-setting.md)). For one, `new` also asks, once per account and after the
sign-ins, whether training is off there ([the training check](syrd-1097-training-check.md)).

`new` prompts for project name first, then derived-but-editable slug, agent
name, project path, and the team roles:

```text
Project name: Otto Scheduler
Slug [otto_scheduler]:
Agent user [otto_scheduler-agent]:
Project path [/home/otto_scheduler-agent/Projects/otto_scheduler]:
Include designer role [Y/n]:
Ephemeral benches (optional) [off]:
Include audit role [Y/n]:
Implementer roles:
  ops and the Director are always included; choose any others
  1) main -- core/domain implementation and integration  [default]
  2) app -- application/UI work
  3) research -- investigation, design support, and unknowns
  4) perf -- measurement and performance work
  c) Your roles
Implementer roles [main]: c
Your roles (one or more names, separated by commas or spaces): gameplay, graphics
Implementer roles [gameplay, graphics]:
designer model [Claude Opus 5.6]:
```

Every new project has a Director and an `ops` implementer, so the role question asks only for the others; your own roles are
typed as one list, separated by commas or spaces. Each role, ops included, is then asked its model from one list of distinct
models — which decides its runtime (Claude -> Claude Code, GPT -> Codex, Gemini -> Antigravity, Hermes's own default
and the release's Hermes models (now Qwen4 Max, `qwen/qwen4-max`) -> Hermes) — and its effort, including delay-selected
effort for Antigravity models ([the model list](syrd-1096-model-list.md)). To put a role on a harness the list does
not show - the monthly API credits (`claude-sdk`), GLM through Claude Code (`claude-glm`) or GitHub Copilot
(`copilot`) - pass `--cli` to `switchyard set-role-runtime` or `switchyard add-role`. `switchyard new` does not offer
them. The default project path follows the project name, not the machine
slug; editing the slug to `otto` still defaults to `Projects/otto_scheduler`. The path itself is editable for existing
checkouts or shared locations. If an existing path is not readable and writable by the project agent user, `new` refuses before
creating users or files. If `new` is not run with sudo/root privileges, it fails before creating files or users. The project
name `new` is reserved for the command; a project literally named "New" must be opened by its slug from the project list.

After confirmation, `new` creates the selected agent user, creates the derived
project directory, initializes it as a git repo on the configured worktree branch
when it is not already one, creates the required initial commit, provisions the
board, runs first-run auth checks for the selected CLIs, and launches the
configured panes. It also copies the source checkout's project-agnostic
`docs/onboarding/` packet into the new project at `docs/onboarding/`, stamping
each copied file with the source commit and skipping any existing target files
without clobbering operator edits. `switchyard upgrade` refreshes only copies
that still match their stamped source commit, installs missing onboarding files,
and reports each file as refreshed, installed, or skipped. If the installed
snapshot commit is newer than the invoking checkout, refresh is skipped rather
than downgrading the tenant copy. `upgrade` also warns when the artifact source
checkout is behind its configured remote ref, because generated files reflect
the checkout being run, not the remote tip. Files with local edits or no
provenance header are left untouched. Existing git repos are left
untouched. Pass `--no-git-init` only when the project path already has a
usable repo with a `HEAD`; otherwise `new` refuses instead of launching a
project with broken role worktrees. The default agent user is `<slug>-agent`; a
typed agent-user value is used verbatim. If that user already exists, `new`
warns and asks for explicit confirmation, defaulting to No, before
reusing that account. Pass `--allow-existing-owner-user` to skip that
existing-user confirmation and reuse the account without prompting. In
non-interactive runs, `new` refuses an existing owner user unless that flag is
present. `--yes` is unrelated to this check; it skips the project-plan
confirmation. `director` is a fixed workflow role. `designer` is optional; when
omitted, `new` skips the design phase and does not create a designer pane,
designer onboarding file, or initial design document. `audit` is optional; when
omitted, the generated workflow skips the Audit stage and implementers submit
directly to Final Sign-Off. Implementer role names are supplied as a
comma-separated list and may contain hyphens. The default implementer roles are
`main` and `ops`; conventional names also include `app`, `research`, and `perf`,
but custom names are accepted when they match the role-name rules. The selected role names are
written to both the board provisioning plan and the generated launcher config,
and each role's selected CLI is recorded in the `switchyard.project.v1`
artifact. The artifact still must not preconfigure workflow stages or
transitions. Every new project starts with a declared workflow: the one its plan
describes, composed the way `adopt-workflow` composes one for an older project,
unless `--workflow-config` (or a workflow a non-design artifact carries) gives
one. The options below are added to it ([SYRD-860](syrd-860-declared-by-default.md)).

**Router is a choice here, off by default (SYRD-599).** With two or more
persistent implementers (not when ephemeral benches are chosen), after every
role's model and effort, `new` asks:

```text
Router (optional):
  Router assigns each ticket the Director admits to Implementation to one of your implementers, ...
  1) off -- the Director assigns implementation work; no Router session, no extra cost  [default]
  2) on -- Router assigns implementation work, as one more low-cost model session
Router (optional) [off]:
```

With one implementer the menu is not shown, and `new` says why: every ticket
already has its owner. Choosing `on` asks Router's model and effort; Enter takes claude's Haiku 5.5 at
high effort (SYRD-779), on another runtime its own default model at low effort. Before anything is
created, `new` prints `switchyard: Router: on (...)` or `switchyard: Router: off`.
The choice is recorded in the design artifact as
`project.router = {"enabled": true, "runtime": ..., "model": ..., "effort": ...}`.
An artifact without the field, or with `{"enabled": false}`, means off; one written by hand that leaves out the model or effort gets Router's default for it (SYRD-787).
Noninteractively, `team-launcher <project> design --router-runtime <cli> [--router-model M] [--router-effort E]`
records it; without those flags it is off.

With Router on, Router is added to the project's declared workflow (the one its
plan describes, or your own `--workflow-config`) by the same `with_router`
`switchyard router-role <project> enable` uses, and Router starts detached with
the other roles, its session record reported with theirs. A project with Router
off has no Router role, transition, session or cost. Router's runtime goes through the same agent CLI checks as every role's: the
host-wide check before anything is created, where a runtime only Router uses can be
promoted or switched (a switch drops the old runtime's model and is recorded in
`project.router`), and the owner-account check once the account exists.
`switchyard new --from <artifact>`, given the same `--workflow-config` if the first
run had one, and `switchyard resume-provision` reuse the recorded choice, and
`switchyard upgrade` never turns Router on.
Existing projects use `switchyard router-role <project> enable|disable`.

**The Detective is a choice here too, off by default (SYRD-1231).** After Router, `new` asks
`Detective (optional) [off]:`. It judges what a [test batch](onboarding/switchyard-director-guide.md#testing-in-batches)
left over and files the repairs; without it the Director does. `on` asks its model and effort:
on claude Enter takes Sonnet 5.6 at high effort, on another runtime that runtime's own default. It is recorded as
`project.detective`, in the form of `project.router`, starts detached, and is reused and checked as Router is.
Noninteractively: `team-launcher <project> design --detective-runtime <cli> [--detective-model M] [--detective-effort E]`.
Existing projects use `switchyard detective-role <project> enable|disable`, and after `enable` `switchyard start <project>`,
which starts its session; the other roles keep theirs, and the window may reopen; `switchyard upgrade` never turns it on.

**The documentation gate is a choice here too, off by default (SYRD-624).** After
the Detective, `new` asks:

```text
Documentation gate (optional):
  Lets the Director require documentation review of a ticket before Audit: ...
  1) off -- no gate; the Director covers documentation in its own review  [default]
  2) director -- the gate, decided by the Director; no extra session or cost
  3) librarian -- the gate, decided by a Librarian, as one more model session
Documentation gate (optional) [off]:
```

`director` creates no role and no session. `librarian` asks the Librarian's
model and effort the way every role's are asked. Before anything is
created, `new` prints the choice (`switchyard: Documentation gate: off`, `...: on,
decided by the Director`, or `...: on, decided by a Librarian (...)`). It is
recorded in the design artifact as `project.documentation = {"gate": "director"}`
or `{"gate": "librarian", "runtime": ..., "model": ..., "effort": ...}`; no field,
or `{"gate": "off"}`, means off. Noninteractively, `team-launcher <project> design
--documentation-gate director` or `--librarian-runtime <cli> [--librarian-model M]
[--librarian-effort E]` records it. With the gate on, it is added to the project's
declared workflow (with Router too, when both are chosen) by the same
`with_documentation_gate` that `switchyard documentation-gate <project> enable`
uses. A Librarian takes the window's next free display slot, and runs in the background only when all
six are taken (SYRD-781); its runtime goes through the same agent CLI checks. Off adds no gate, and
`switchyard upgrade` never turns it on. The current operating contract is the
[Librarian guide](onboarding/switchyard-librarian-guide.md), this section and
`switchyard documentation-gate --help`; [SYRD-624](syrd-624-documentation-gate.md)
is historical design and rollout evidence.

**The research stage is a choice here too, off by default (SYRD-842).** After the
documentation gate, `new` asks `Research stage (optional)`: off; one of the
project's persistent implementers by name (when ephemeral benches are off), which
creates no role and no session; or
`researcher`, a new Researcher whose model and effort are asked the way
every role's are. Enter takes agy's `gemini-4-neon-low`
(SYRD-1034, superseding SYRD-889). agy takes no effort flag, so after the `Gemini Neon` row its level is asked
(Enter takes Low, giving `gemini-4-neon-low`). Typing `gemini-4-neon-low` skips that question.
A row of another runtime may be chosen instead. `new` prints the choice
before anything is created. It is
recorded as `project.research = {"stage": "role", "role": <implementer>}` or
`{"stage": "researcher", "runtime": ..., "model": ..., "effort": ...}`; no field,
or `{"stage": "off"}`, means off. Noninteractively, `team-launcher <project>
design --research-role <implementer>` or `--researcher-runtime <cli>
[--researcher-model M] [--researcher-effort E]` records it; `--researcher-runtime
agy` without a model records `gemini-4-neon-low`. The project starts with
a declared workflow carrying the stage, added by the same `with_research_stage`
that `switchyard research-stage <project> enable` uses, after Router and the
documentation gate. A Researcher takes the next free display slot like the
Librarian, and its runtime goes through the same agent CLI checks; `switchyard
upgrade` never turns the stage on. The current procedure is the
[Director guide](onboarding/switchyard-director-guide.md#research-spikes-the-optional-research-stage),
the [Researcher guide](onboarding/switchyard-researcher-guide.md) and
`switchyard research-stage --help`; [SYRD-842](syrd-842-research-stage.md) is
historical design and rollout evidence.

**The plan gate is a choice here too, off by default (SYRD-843, SYRD-1030).**
After the research stage, `new` asks `Plan gate (optional)`: off, an existing
role that owns the plan (the designer, when the project has one, or one of its
persistent implementers when ephemeral benches are off, with no extra session), or a dedicated **Planner** (a persistent
role scoped to `plan_change` tickets whose model and effort are chosen
like the Librarian's and Researcher's, taking the next free display slot or
running detached when all six are taken). It is recorded as `project.plan =
{"owner": <role>}` for an existing owner, or `{"owner": "planner", "runtime":
<cli>, ...}` for a Planner; no field, or `{"owner": "off"}`, means off.
Noninteractively, `team-launcher <project> design --plan-owner <role>` records
an existing owner. The project starts with a declared workflow carrying the
gate, added by the same `with_plan_gate` that `switchyard plan-gate <project>
enable` uses, with the default plan file, decision log and size limit. Ephemeral
benches neither copy nor deactivate a Planner, so projects using benches can run
the plan gate with a Planner. `switchyard upgrade` never turns it on. The
current procedure is the
[Director guide](onboarding/switchyard-director-guide.md#scoping-from-a-plan-the-optional-plan-gate),
the [plan guide](onboarding/switchyard-plan-guide.md) and `switchyard plan-gate
--help`; [SYRD-843](syrd-843-plan-gate.md) is historical design and rollout
evidence.

**Ephemeral benches are a choice here too, off by default (SYRD-915, SYRD-1259).**
Right after `Include designer role` — before `Include audit role` and
`Implementer roles` — `new` asks `Ephemeral benches (optional)`: off, or
ephemeral with a concurrency N (skipped when `--ephemeral` is passed on the
command line). N is offered as 1, 2, 3, 4, 6 or 8, and `--ephemeral
--concurrency N` takes any number from 1 to 64. `--ephemeral` alone means N=1.
`--concurrency` is refused without `--ephemeral`. On, the project runs N
interchangeable implementers (`impl-1` .. `impl-N`) and N auditors (`auditor-1`
.. `auditor-N`) instead of its persistent ones:
- each ticket is worked in a cleared session;
- the workers have no panes until somebody attaches one;
- any free implementer claims the next ticket the Director admits, so nobody
  picks an implementer;
- the auditors share the audit stage.

When ephemeral benches are chosen (interactively or with `--ephemeral`), `new`
skips `Include audit role` (audit is always included as the auditor bench's
template) and skips `Implementer roles` (using the default template roles
internally). It asks one model and effort for all auditors
(`ephemeral auditors`) and one for all implementers (`ephemeral implementers`).
Router is not offered, Research offers only `off` and `researcher`, and Plan
gate offers only `off`, `designer` (when included) and `planner`, so no
incompatible combination can be chosen in the wizard.

The Director, Detective, Librarian, Researcher and Planner are unchanged. The benches replace
the implementers that own only the implementation stage and the reviewers that
own only the audit stage. In a new project that is `main`, `ops` and so on, and
both `audit` and `inspector`, which also reviews at the audit stage. A role that
owns another stage as well keeps it. With `--from`, an artifact that combines
benches with no audit role, a plan gate owned by a deactivated implementer, or
research owned by the only implementer is still refused with nothing created.
It is recorded as `project.benches = {"ephemeral": true, "concurrency": N}`; no
field, or `{"ephemeral": false}`, means off. With `--from`, the artifact's record is the choice, and the flags are
refused. The project starts with a declared workflow carrying both benches and
pull scheduling, composed last, after every other optional stage, by the same
`ephemeral_benches.enable` that `switchyard ephemeral <project> enable` uses. The
launcher config records the concurrency and what switching back would restore
(`ephemeral`), and the implementer bench as its `worker_pool`. `switchyard
upgrade` never turns it on. The current procedure is the
[Director guide](onboarding/switchyard-director-guide.md#ephemeral-benches-n-interchangeable-implementers-and-auditors)
and `switchyard ephemeral --help`.

`add-role` and `set-vcs-close-role`, below, edit a workflow kept as table rows:
a project made before `switchyard new` declared a workflow for every project
([SYRD-860](syrd-860-declared-by-default.md)). On a project that declares its
workflow, which is every project made since, each changes nothing and prints
that project's path with every command filled in. For `add-role`, that is a pool
worker through `switchyard worker-pool`, or a role added to the workflow document.
For `set-vcs-close-role`, it is a stage and `mark_done` changed in the document.
Either document change is applied with `ticket-board-workflow apply`.

`switchyard add-role <project> <role> --cli <cli>` adds another implementer role
after provisioning. `switchyard add-role <project> <role> --audit --cli <cli>`
adds an auditor role instead. Auditor additions widen the Audit stage owners,
audit sign-off/kick-back role lists, board assignee/caller constraints, and
notification target constraint; they do not widen implementation ownership or
implementer operations. A Claude role is configured with the catalog's Claude
default, `claude-opus-5-6`, the model `switchyard new` offers first (SYRD-1042;
in `switchyard new`, agy roles default to `gemini-4-neon-medium`). Choose
another later with `switchyard set-role-runtime <project> <role> --cli claude
--model <model>`. Any other runtime is left to choose its own model in `add-role`; `--model` names one there (at a
terminal with neither `--cli` nor `--model`, the model list is asked, and Enter names none, on codex), and a
commercial project needs it for Hermes, whose own default is not known. By default the command creates a visible role and starts
only that role's tmux session. If the project's layout template is a recognised
generated layout, the command regenerates it for the new visible count. If the
layout is hand-maintained or otherwise unrecognised, the command does not
overwrite it silently: the target slot must already exist, or the command
refuses before mutating config, SQL artifacts, systemd state, or worktrees. The
refusal names the missing layout capacity and the two choices: use `--detached`
to add the role headless, or pass `--relayout` to replace the current layout
with a fresh generated layout. `--relayout` keeps the generated contiguous slot
order, so omit `--slot` unless you are naming the next append slot exactly. For
example, `switchyard add-role mefp audit_gpt --audit --cli agy --detached` adds
a second auditor that can receive Audit-stage tickets, participate in round-robin
audit assignment, and sign off only the audit tickets assigned to it.

`add-role` cannot insert a new pane into an already-running Konsole window. It
starts the new role's tmux session, but newly added visible slots appear after
the project window is relaunched. The command also refuses when the role would
become the seventh visible role in the automatic window. Use `--detached` for
the added role, or detach another visible role first, when the project already
has six visible panes.

`switchyard set-vcs-close-role <project> <role>` changes the terminal close role
of an existing provisioned project whose workflow is table rows, without
re-provisioning. The role must
already exist, so add it first with `add-role` when needed. The command updates
the generated plan, board unit, and workflow SQL, applies the workflow change to
Postgres, and restarts the tenant board so both the HTTP gate and SQL transition
table agree. The built-in `pgu` project rejects this command by design. Both it
and `add-role` install the unit from the text they rendered, never from the
copy they leave in the provision directory, and name its digest in
`root-provenance.json` there (SYRD-607). Run as root, both take everything but
the roles from root's own record of the project, and ask that record and the
board whether the project declares its workflow. A project root has no record of
is refused; `sudo switchyard upgrade <project>` makes one. A plan with a line
break or another control character (a tab excepted) in any value is refused wherever it is read
(SYRD-1143).

Generated Konsole layouts use a single horizontal row for up to four visible
roles, so small teams get tall side-by-side panes. Five or more visible roles
fall back to a balanced row-major grid that spreads panes across rows with a
maximum row width of four. Automatic project creation caps the visible Konsole
window at six panes. When a provisioned role list is longer than six, the first
six roles get slots in the layout and the overflow roles are written as
`detached: true`; the provision output names those auto-detached roles and
reminds the operator to use `attach-role` later or detach another role first.
This is a display cap, not a project role cap. The project config's `layout`
path remains the override for shapes up to the six-pane automatic window limit:
edit or replace that JSON file for a project-specific window shape without
changing the provisioning prompts. True multi-window display needs explicit
window-plus-slot role placement and a director-invoked command to open the
additional role set; the launcher does not split a team across windows
automatically.

The first-run auth phase runs before panes launch. It probes each distinct
selected CLI, detached-role folder trust, and Codex hook trust as the project
owner, then prints one upfront setup manifest before it executes any
interactive command. The manifest states the owner user once, counts missing
CLIs, login steps, folder-trust steps, and Codex hook approvals, and lists the
affected roles for context. CLI login and Claude/agy folder trust are
interactive setup steps that Switchyard can run today; Codex hook approval is a
manual security approval and remains deliberately outside automation. Folder
trust is scoped to the workdir, so it recurs for each new project even when the
owner user is reused.

If any configured CLI is missing for the owner user, `switchyard <project>` and
the final launch step of `switchyard new` stop before opening panes. The
recommended policy is option (c): refuse to launch and tell the operator what
must be installed for which owner user. The top-level `./install` command
intentionally runs vendor CLI installers as the invoking operator, not as root,
and a newly provisioned tenant owner may not exist yet when that install ran.
The vendor commands are per-user shell installers with interactive auth and
setup behavior, so silently running them as a just-created project owner or
pretending they are system-wide is a bigger host policy decision than the
launcher should make during pane startup.

An existing owner user whose login shell no longer exists is reported in that
same first-run manifest, with a `sudo usermod -s <installed-shell> <owner>`
remedy. Switchyard only reads the passwd entry and checks whether the configured
shell is executable; it does not repair existing accounts automatically. That
keeps the existing-user promise intact for operators who deliberately changed a
tenant account shell.

During `switchyard new`, the hook installer seeds Codex hook trust only when
the owner has no existing `~/.codex/hooks.json` and no existing Codex hook
trust records. That covers hooks Switchyard just authored as part of project
creation. If Codex trust records already exist, or any Codex hooks file already
existed before install, seeding is refused and the normal manual `/hooks`
report remains. Claude and agy folder trust is never pre-seeded because it
trusts project-repository contents, not Switchyard-authored hook config. Codex
hook-trust entries are also checked against the installed pane-hook commands.
Codex hook trust is stored per owner user and hook entry, not per pane role, so
missing or stale hashes are reported as distinct approvals needed with affected
Codex roles listed only as context. A new project with no trust records is
reported separately from a hook-content change that requires re-approval.
During `switchyard new`, the same phase also validates every configured role
model with that CLI's one-shot prompt mode before panes start. A failed model
probe happens after the project is created and registered, but before any panes
launch; fix the model in the generated config and rerun `switchyard <project>`.
The warning reports the role, CLI, configured model, and provider error; the
launcher never substitutes a different model. The same check can be run later
with `switchyard validate-models <project>`. Routine `switchyard <project>`
starts do not validate models because the probe is an API call per role and
team startup should not depend on transient provider availability.
Hermes is probed with `hermes config check`, not `hermes auth list`, because
pooled credentials can appear in `auth list` while Hermes still has no resolved
API key and opens its setup prompt. Env/config-resolved API keys are the
runnable shape the launcher accepts. Agy failures include suggestions from
`agy models` when that catalogue is available; Claude, Codex, and Hermes report
that no model list is available and use only the one-shot validation result.

GitHub Copilot CLI (`copilot`, SYRD-634) has no sign-in status command, so its
first-run probe starts it in a private tmux server, in an empty folder trusted
for that run only (`COPILOT_ALLOW_ALL`), reads the screen, and ends it without
typing a prompt: "Please use /login to sign in" is unauthenticated and its ready
input is signed in (`scripts/copilot_runtime.py screen-status`). An account
that signs in but is refused its models -- Copilot prints "Model catalog failed
to load: ... access denied by Copilot policy" above an ordinary ready input,
measured on 1.0.101 -- is not ready either. A drawn input is never taken as
ready on its own: a refusal that arrives late is not drawn at startup at all, so
once the input is up the probe opens Copilot's own model picker (`/model`, a
local command that sends no prompt), again every few seconds until it answers.
Only the open picker is ready; a refusal is `model_access` with Copilot's line,
and no answer before the deadline is `model_unconfirmed`. A runtime switch and
its dry run refuse either, and first run stops before any pane starts, naming
the account and the reason. Sign-in is
`copilot login`, run in the foreground for the person; folder trust is the
CLI's own "Yes, and remember this folder", read back from `trustedFolders` in
`~/.copilot/config.json`. A Copilot role's model is passed as `--model` and its
effort as `--reasoning-effort <level>` only when the installed binary's own
`--help` lists that flag and level; otherwise the launcher says why and passes
nothing. Copilot's recorded model list is its 1.0.101 built-in catalog and is
shown as unverified. Pane-state hooks go in a file of their own,
`~/.copilot/hooks/ticket-board-pane-state.json`, so the owner's hook files and
settings are never rewritten; a sessionStart Copilot calls `new` after `/clear`
is recorded as `clear`. Resume is `copilot --resume <id>`, checked first against
`~/.copilot/session-state/<id>/events.jsonl` (or under `$COPILOT_HOME`). The
board skills install under `~/.copilot/skills`. A Copilot role may set
`COPILOT_HOME` in its `env`: Copilot 1.0.101 then reads hooks, personal skills,
`trustedFolders` and sessions only there, taking the value literally (a relative
one, `~/x` included, is under the role's worktree). Switchyard follows it: the
hook installer and `switchyard board-skill install` take `--copilot-home` for
each such root as well as `~/.copilot`, the first-run trust step runs Copilot
with that `COPILOT_HOME` and reads its answer back from there, and resume is
checked there. Sign-in is the account's (Copilot keeps the token in the system
credential store), so it is probed once. No Copilot credential is copied
into a role's own account. Promoting an npm install promotes the self-contained
platform executable behind `npm-loader.js`, and refuses a Node script with none.

By default every role, including Hermes roles, resumes from the recorded session
id when one is available and passes that id through
`TICKET_BOARD_PANE_SESSION_ID`. A director can opt a specific role into
`fresh_session_per_ticket` when the role should not inherit previous ticket
context. That policy is deliberately explicit: Hermes `/clear` is available for
interactive use, but this ticket did not establish a reliable automatic
ticket-boundary reset protocol that can be delivered to a pane mid-flight and
verified as equivalent to launching without a recorded session id. Until such a
protocol exists, automatic reset means opting the role into a fresh process
session.

Hermes also exposes a built-in `session_search` tool backed by
`$HERMES_HOME/state.db`. Because that database contains indexed content from
every Hermes session under the same home, Switchyard gives each Hermes role its
own durable `HERMES_HOME` under the project state directory. The launcher
symlinks the owner user's shared Hermes auth/config entries, including
`.env`, `auth.json`, `auth.lock`, `config.yaml`, hooks, skills,
`shell-hooks-allowlist.json`, and `shell-hooks-allowlist.json.lock`, into the
per-role home so existing credentials and hook configuration still work. A lock
file is shared whenever the JSON file it guards is shared; otherwise several
Hermes panes would take role-local locks while writing one shared file. Runtime
and memory state, including `state.db`, `sessions`, `logs`, `cache`, and
`memories`, stays private to the role-local home. Claude, Codex, and agy
continue using their existing resume stores and arguments.

The PGU-839 measurement pass used disposable homes. Hermes v0.15.2 can retrieve
prior-session content through the built-in `session_search` tool from
`$HERMES_HOME/state.db`; a shared database found a sentinel message from a
different worker session, while the same search against another role's isolated
home returned zero results. Codex 0.151.0 exposed explicit `resume` by id/name,
`--last`, and picker search over its `CODEX_HOME`/`~/.codex` session records,
but no automatic prior-session search tool in a fresh run. Claude 2.1.251
exposed explicit `--resume`, `--continue`, and resume search over
`~/.claude/projects`, but no fresh-session search tool equivalent to Hermes.
Agy 1.1.22 exposed explicit `--conversation` and `--continue` over its
`~/.gemini/antigravity-cli` conversation store, but no fresh-session search
tool. The isolation change is therefore scoped to Hermes and leaves the other
runtime command lines unchanged.

The same provision path consumes generated and hand-written artifacts:

```bash
sudo switchyard new --from /path/to/porter.project.json --yes
```

The artifact's `repository` is the project checkout opened by the generated team
panes.

`switchyard new` decides the owner and project directory at the start. These
come from the artifact, or from the prompts when there is none. Later the
artifact's directory belongs to that owner, so the owner could rewrite the file
before the database and board phase. That phase therefore uses the owner and
directory decided at the start, not what the file says by then (SYRD-758):

- an artifact that now names another owner, or `root`, is refused, and nothing
  more is created;
- a changed `repository` is ignored;
- root reads the artifact once, without following a link the owner left, and
  takes the plan and the workflow from that read.

Outside the new owner's own roots, root writes `new`'s artifacts by path (the
operator packet, units, the desktop policy, the launcher config). So it writes
them only into a directory nobody but root can change (SYRD-759). That covers
`switchyard new --output-dir D` and `team-launcher <p> new [--execute]
--new-output-dir D`.

- D, or the nearest existing directory above it, must be root's, not a link,
  and writable by nobody else.
- Every directory above that must be root's and not a link. One may be
  writable by others only if it is sticky.
- So root's own temporary directory under `/tmp` passes. A not-yet-existing
  name directly in `/tmp` does not, because anybody could create it first.
- Another tenant's tree, a role account's home, or a link is refused before
  anything is written.

A `--from` artifact outside the owner's roots is written back with the workflow
only under the same condition. Otherwise root says so and leaves the artifact
alone; the workflow is in the configuration anyway.

`team-launcher`'s own commands run as root (`upgrade`, `add-role`,
`set-vcs-close-role`, `stop`, `pane`, and the rest) now ask root's records who
owns the project before reading its configuration, as `switchyard`'s commands
do. A project root holds no record of is refused, and the refusal tells the
operator to run the command as the project's owner.

`new` never makes `root`, or any other account whose uid is 0, a project's
owner (SYRD-763). Every write root makes for an owner relies on the owner not
being root, so an owner of `root` would send each one down its by-path route
as root. Each entry refuses such an owner where it decides it, from a `--from`
artifact or otherwise, before anything is created:

- `switchyard new`: the artifact's owner or the agent user;
- `team-launcher <p> new`: the artifact's owner, `--owner-user`, or the
  default.

The same check also refuses an owner that is not a plain account name
(SYRD-765): a lowercase letter or `_`, then up to 31 lowercase letters,
digits, `_` or `-`. An all-digit name such as `0` names no account to find,
yet `chown`, `install -o` and systemd's `User=` read it as a uid. The refusal
names the value and where it came from.

The generated director role receives onboarding paths in its environment;
the director owns the unprivileged half after the board exists: seed the board,
launch panes, onboard the team, and reshape stages or roles later if needed.
