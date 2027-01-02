# Project VM runner

A project can run inside its own KVM VM on the host instead of as a Unix account on it. This is **opt-in per
project, never the default**. The runner (`scripts/switchyard-project-vm`, SYRD-905) makes, starts and stops a
project's VM, and reports its status to the host. It needs no root once the User has run the one-time host setup.
The research behind it, with measurements, is [SYRD-901](syrd-901-vm-placement.md).

What lives where:
- **In the VM:** the whole tenant: its board, its own Postgres, its listener and its role panes. The VM is the
  security boundary: nothing in it gets write access to the host, the host's credentials or other tenants.
- **On the host:** the dedicated VM account, `switchyard-vm`. It owns every project VM's disk and keys and runs each
  VM as one of its user services. It is not `switchyard-agent`, whose roles all share one uid.
- **Visible from the host, read-only:** the project's board at its own port on `127.0.0.1`, and the runner's status
  records. syrd reads both without root and never connects to a tenant's database.
- **Not visible from the VM:** the host. The guest's network reaches the internet, and the LAN as any machine on it
  would, but never the host's loopback, where every board listens, or its tailnet services (see
  [the guest's network](#the-guests-network)).

## Host setup (the User, once)

```
SHELL=/bin/bash pkexec /opt/switchyard/current/scripts/switchyard-project-vm-host-setup [--account NAME] [--memlock-gib N] [--desktop-user ACCOUNT]... [--report-credential SLUG:PARENT]...
```

Its options are arguments, not environment variables, because pkexec gives the script a fresh environment. It makes
everything host-wide the runner needs, and nothing else:
- **passt**, the guests' network, installed with pacman if it is missing.
- **The VM account** `switchyard-vm`: home `/var/lib/switchyard-vm`, mode 0700, in the `kvm` group, with no login
  shell.
- **Lingering** for that account, so its user manager starts at boot and starts every VM it has enabled. At
  shutdown the user manager stops every VM, and each guest is asked to power off first.
- **A drop-in for its user manager** (`/etc/systemd/system/user@<uid>.service.d/50-switchyard-project-vm.conf`):
  - `LimitMEMLOCK`, 32 GiB by default on first setup (`--memlock-gib`), so qemu may lock a passthrough guest's memory.
    Later runs without `--memlock-gib` keep whatever `LimitMEMLOCK` is already in the drop-in;
  - a stop timeout of 240 s, long enough for every guest to power off.
- **`/var/lib/switchyard-vm-status`:** the account's, mode 0755, holding the status records.
- **With `--desktop-user ACCOUNT`** (repeatable), `/etc/sudoers.d/49-switchyard-project-vm-panes`: that account may
  run the runner's `pane` verb as the VM account, and nothing else, so its windows reach VM projects' panes (below).
  The rule is checked by `visudo` before it is put in place. Run without `--desktop-user`, the script leaves an
  existing rule as it is.
- **With `--report-credential SLUG:PARENT`** (repeatable), `/etc/switchyard/vm-report-credentials/SLUG/PARENT.env`:
  the credential SLUG's VM files reports to PARENT's board with. It is root's, readable by the VM account (below).

`--account` picks another account name. To reverse it, run the same script with `--undo`. That stops lingering,
which stops the account's VMs (each guest asked to power off), and removes the drop-in, the panes rule and the report
credentials. It keeps the account, its
home (the VMs' disks) and the status records, and prints the commands that would remove them.

## Making and running a project's VM

Every command except `status` runs as the VM account:

```
sudo -u switchyard-vm /opt/switchyard/current/scripts/switchyard-project-vm create sapi --cpus 16 --mem-mib 49152 --disk-gib 300 --forward-port 9418 --board-ui-user eric --start
sudo -u switchyard-vm /opt/switchyard/current/scripts/switchyard-project-vm board-ui-user sapi eric
sudo -u switchyard-vm /opt/switchyard/current/scripts/switchyard-project-vm stop sapi
sudo -u switchyard-vm /opt/switchyard/current/scripts/switchyard-project-vm start sapi
sudo -u switchyard-vm /opt/switchyard/current/scripts/switchyard-project-vm ssh sapi [-- COMMAND...]
sudo -u switchyard-vm /opt/switchyard/current/scripts/switchyard-project-vm remove sapi --confirm sapi
```

The User's own shell in a VM is shorter: `switchyard vm sapi` (below, "A shell in the VM").

**`create`** makes the VM under `/var/lib/switchyard-vm/vms/<slug>/`:
- **Its own disk:** a copy of the verified Arch cloud image (or `--image`), resized to `--disk-gib`. It is not an
  overlay, so it stays whatever becomes of the image.
- **A first-boot seed** with the guest's admin account `switchyard-vm`. That account has this VM's ssh key and
  passwordless sudo (the VM is the boundary).
- **An ssh host key** made on the host and given to the guest, pinned in the VM's own `known_hosts`. ssh to the
  guest believes that key and no other.
- **Root's declaration that this is the project's own VM,** `/etc/switchyard/project-vm.json` naming the slug. When
  Switchyard provisions the tenant in the VM, its accounts become root there with no prompt (docs/privileged-actions.md,
  "Project VMs"). Nothing on a host carries it.
- **The user unit** `switchyard-project-vm-<slug>.service`. `create` enables it, so the VM starts at every boot.
  `--start` also starts it now.

`create` writes no tenant into the guest. Installing Switchyard and the project there is done separately.

**`stop`** stops the unit. The supervisor asks the guest to power off (ACPI), waits up to 90 s, and only then stops
qemu. The status record says which of the two ended it. A host shutdown goes the same way. **`remove`** deletes a
stopped VM's disk, keys and unit, and only when it is given the slug again with `--confirm`.

## Sizing and storage

Each VM starts with the `--cpus`, `--mem-mib` and `--disk-gib` passed to `create`. sapi, for example, asks for about
16 vCPUs, 32–64 GB of memory and at least 250 GB of disk (SYRD-917). The disk is a sparse qcow2 file, so it takes host
space only as the guest writes. The cgroup's limits follow the size given.

**Changing memory and CPUs (`switchyard vm-resize`, SYRD-1115).** From the host, the User can inspect or change a
project VM's memory and vCPUs without editing unit files by hand:

```
switchyard vm-resize <slug>
switchyard vm-resize <slug> [--mem-gib N] [--cpus N] [--restart]
```

With no `--mem-gib` or `--cpus`, it prints the VM's current memory, vCPUs, disk, GPU state and its user manager's
`LimitMEMLOCK`. When changing the size, it checks everything before writing anything (and before stopping the VM when
`--restart` is given):

- **Running VM:** refuses a running VM unless `--restart` is passed. With `--restart`, it runs the resize pre-checks
  and the guest's `start-check` (SYRD-1094) first so a project that cannot start again is not stopped; then it stops
  the VM, applies the new size, and starts the VM again. If the post-stop resize is refused, it starts the VM again at
  its old size (or prints `switchyard start <slug>` if starting fails).
- **Host free memory:** refuses if the host's `MemAvailable` is below what a larger VM needs (for a GPU VM, all
  guest RAM is pinned plus `MemoryMax` cgroup headroom; shrinking memory is not held on host free memory).
- **`LimitMEMLOCK` on `user@<uid>.service`:** refuses if the live user manager cannot lock `mem_mib + 1024 MiB`,
  prints the exact `switchyard-project-vm-host-setup --memlock-gib N` and `sudo systemctl restart user@<uid>.service`
  command to raise it (including `--account` when the VM account is not `switchyard-vm`), and names every running VM
  that restarting `user@<uid>.service` would stop (including `<slug>` itself if it is running, advising
  `switchyard stop <slug>` first).

The unit is regenerated by `unit_text` and reloaded (`systemctl --user daemon-reload`), keeping `vm.json`, `MemoryMax`,
`CPUQuota`, and the status record in sync while leaving the GPU lease, disk, and forwarded ports untouched. Changing
the disk's size is not part of `vm-resize`.

The guest's root filesystem is the Arch cloud image's **btrfs**, grown to the disk's size at first boot. It takes
reflink copies (`cp --reflink=always`), which a store such as sapi's runner AssetStore requires, and POSIX ACLs
(`setfacl`). Both were checked in a project VM made by the runner. No separate data disk is needed for either.

## What each VM runs with

The unit's supervisor (`scripts/project_vm_supervisor.py`) starts qemu with:
- **Memory that returns to the host.** The VM has `virtio-balloon-pci,free-page-reporting=on`, so host memory falls
  back when the guest frees it. SYRD-901 measured qemu's RSS at 829 → 3,887 → 797 MiB around a 3 GiB file written
  and deleted.
- **Limits set explicitly:**
  - `RLIMIT_MEMLOCK` is the guest's memory plus 1 GiB by default (`--memlock-mib`). A value above what the account
    may lock is refused before qemu starts, and the reason goes in the status record.
  - No real-time priority and no negative nice (SYRD-895).
  - The cgroup's `MemoryMax`: the guest's memory plus an eighth, at least 1 GiB.
  - `CPUQuota`: one thread per vCPU.

  Check the limits where they really apply: in `/proc/<qemu>/limits` and in qemu's cgroup, not in a login shell. The
  status record carries both.
- **The guest's network through passt** (below), and the guest's ssh as passt's one inbound forward, on the host's
  `127.0.0.1` only, at a port `create` picked.
- **The board's port served at the same number.** The board listens on the guest's loopback, at the port the
  launcher gives its slug. The supervisor listens on the host's `127.0.0.1:<port>` and carries each connection there
  over ssh, keeping who connected on the host (below). The port has to be the same on both sides because the board's
  UI confirmations require `Host: 127.0.0.1:<its own port>` (`ui_delegation._same_origin`). If a host tenant already
  listens on that port, the status record says so and the supervisor keeps trying.
- **Other forwarded services** (`create --forward-port PORT`, repeatable), carried the same way: from the host's
  `127.0.0.1` into the guest's loopback at the same number, for example sapi's git remote for host projects to clone
  from. A forward gives the guest nothing on the host. It gives every account on the host the guest's service, so
  forward only services that are read-only themselves, such as `git daemon` without `receive-pack`. The runner forwards
  TCP and cannot tell a read-only protocol from a writable one.

It also asks the guest, as its admin, whether the tenant's Director is stopped, once a minute, and records the answer in the
status record's `director`, which the host's phone bridge reads (SYRD-1114, `docs/user-notifications.md`).

## The guest's network

A project's tenant is root in its VM by design (decision 6), and the VM is the boundary: nothing in it may reach the
host. QEMU's usual user networking (slirp) breaks that, because it hands the guest the host's `127.0.0.1` as
`10.0.2.2`, and every board on the host listens there. A board takes a request that looks local as the User's, so a
guest could file tickets and comment as the User on syrd's board and every other one (Audit found and reproduced this
in round 1).

So the guest's network is passt, never slirp, with:
- `--map-host-loopback none`: no guest address leads to the host's loopback;
- `--outbound-if4/--outbound-if6 <interface>`: every connection passt makes for the guest is bound to the interface
  of the host's default route. The host's own stack would otherwise carry a guest's connection to any address of the
  host's, its tailnet address included, where the tailnet proxy in front of the boards listens. Measured on this host:
  a socket bound to the outside interface got no answer from `127.0.0.1` and `ENETUNREACH` from the tailnet address,
  where an unbound socket reached both. It still reaches the internet, and other machines on the LAN as any machine
  there can. **Where that interface has no usable IPv6, the guest is IPv4 only** (SYRD-980): `--ipv4-only
  --outbound-if4 <interface>`, and only the IPv4 DNS servers. Usable means a global-scope address on the interface
  (a ULA counts) that is not deprecated, tentative or failed. Through passt `2026_12_04.a39d958` (measured on
  `2026_10_02.cba3570` and `2026_12_04.a39d958`), that was passt's own test: with a link-local address alone, with
  or without an IPv6 default route, or with a deprecated one, `--outbound-if6` exits 1 with "External interface not
  usable". From `2026_12_23.4f22a85`, passt starts in those cases (printing "No IPv6 nameserver available for
  NDP/DHCPv6" without an IPv6 nameserver); the rule stays because older passt still needs it (SYRD-1337). IPv6 is
  never left on and unbound, which would carry the guest's IPv6 to the host's own addresses;
- **an nft rule for the VM account** (SYRD-919, the host setup's `switchyard-project-vm-host-reach.service`): passt runs
  as that account, and none of its connections may go to an address of the host's own but loopback. Without it, a
  bound socket still reaches the host's own LAN address: measured through passt in a kit VM, a guest's root that
  renumbered itself off the host's address it is handed connected to the host's `0.0.0.0` listener, and the listener
  saw the host itself as the peer -- so every service listening on `0.0.0.0` or `[::]` (ssh, LLMNR) was in reach. With
  the rule the same connection is refused, and the guest still reaches the internet. It also drops whatever the account
  sends to a broadcast or multicast address, which the host's own listeners on `0.0.0.0` (LLMNR, KDE Connect's
  discovery) would hear as the host. The rule is applied again each time `nftables.service` starts or restarts, since a
  ruleset that starts with `flush ruleset` would drop it; loading a ruleset by hand (`nft -f /etc/nftables.conf`) needs
  `systemctl start switchyard-project-vm-host-reach.service` after it;
- `--dns <server>`: the host's upstream DNS servers (resolved's list), never its stub on `127.0.0.53` or the
  tailnet's resolver;
- `-t 127.0.0.1/<ssh port>:22`: the guest's ssh, and nothing else, forwarded in.

The supervisor refuses to start a VM, with the reason in its status record, when the host's default route goes
through `lo` or a tailnet interface, when no upstream DNS server is named, or, where the guest is IPv4 only, when
none of them is IPv4. The outside interface and its IPv6 are read when the VM starts, so a host that gains IPv6 gives
it to the guest at the VM's next start, and a VM started on one network and left running after the host moves to
another (Wi-Fi to Ethernet, say) has no network until it restarts. If passt ends, the guest is asked to power off and the unit restarts the VM.

## The board from the host

A board decides who is on the other end of a connection by the kernel's account of it. It lends a Director
operation, and a confirmation, only to the User's own desktop account. It believes the tailnet User's login only on a
connection root owns, because that is Tailscale Serve's. Through one ssh forward every connection would reach the
guest's board owned by the same guest account. So the supervisor reads each connection's owner on the host, as the
board would, and carries it down one of three **lanes**, each its own ssh, logged into the guest as a different
account (`scripts/project_vm_lanes.py`):

| Who connected on the host | Lane | The guest's board sees |
| --- | --- | --- |
| root (Tailscale Serve) | root | root, so the tailnet User's login counts |
| an account `create --board-ui-user` / `board-ui-user` records | that account's | the guest account of the same name |
| anyone else | admin | the guest's admin `switchyard-vm`, as before |

- **The board page** works from the host's browser at `http://127.0.0.1:<port>/`, as for a host board.
- **Confirmations** work from the recorded User's own desktop. The board in the VM must name the same account as its
  board UI user: in the VM, `switchyard new <slug> --board-ui-user eric=<tailnet login>`, or later
  `sudo switchyard upgrade <slug> --board-ui-user eric=<tailnet login>`. Later upgrades keep it without the flag,
  the Director's `upgrade-tenant-release` included (SYRD-1006). The supervisor makes that guest account (no shell,
  no password) at every start.
- **The tailnet:** serve the board's port from the host exactly as for a host board,
  `tailscale serve --bg --https=<port> http://127.0.0.1:<port>`. tailscaled connects as root, the root lane carries
  it, and the guest's board takes the login it names when its record names that login.
- **syrd's read-only reads** (`board_identity.unit_board_address`, used by the board tab, worker-pool status and phone
  notifications) find a VM project's board by this VM's status record, when the host has no board unit for the
  project. The record is believed only when `/var/lib` is root's, the status directory is writable only by its owner
  (root's host setup gave it to the VM account), and the record is that owner's. The prefix is the one the board's
  `/api/diagnostics` names. A unit on the host still wins, and a unit that is there but not root's is refused, never
  passed over.

**Limits.** Each lane's key may only open the board's port in the guest
(`restrict,port-forwarding,permitopen="127.0.0.1:<port>",command="/usr/bin/false"`): no shell, no command, no
other forward. The guest side lives in
`/etc/switchyard/vm-lanes/` and `/etc/ssh/sshd_config.d/40-switchyard-vm-lanes.conf`, and the supervisor writes
both, through the admin account, at every start. If sshd refuses the drop-in, the supervisor removes it. A lane that
is not up hands its connections to the admin lane, which carries less: the page loads, but a confirmation or a
tailnet write is refused until the lane is back. The status record's `forward.lanes` and `forward.carried` say which
lanes are up and how many connections were handed over. The VM account itself is never a board UI user. Inside the
VM, the guest's own root can act as anyone on its board; the lanes keep what matters on the host, which host account
reached the port.

## Panes from the host

`switchyard <slug>` on the host opens a VM project's window as it opens a host tenant's: the same Konsole windows,
one tab per display slot, on the User's desktop. The roles and their display sessions are in the VM. It works for a
slug the host has no tenant of, whose VM status record is believed, as for syrd's reads (above). A host tenant of the
same slug always wins.

**The User's one step.** The VM's ssh key is the VM account's alone, so the User's tabs reach the VM through one
rule: run the host setup once with `--desktop-user eric`. The runner then admits only a User the VM itself records,
`create --board-ui-user eric` or `board-ui-user <slug> eric`, which is the same record the board uses. Without
either, `switchyard <slug>` says which is missing.

**What happens.**
1. **The launch, in the VM:** `sudo -n -u switchyard-vm switchyard-project-vm pane <slug> present`. In the guest, it
   runs the tenant's own `switchyard-tenant-control <slug> start`, the launch a host tenant's window goes through,
   which brings the roles and display sessions up. Only the window's facts come back: the layout, the slot count and
   each slot's title.
   Nobody sits at the VM, so its default layout is not decided by a desktop there: on a machine the declaration
   `/etc/switchyard/project-vm.json` names a project VM (SYRD-906), `auto` with no desktop builds one display session
   per tab, as `separate` does, because the window opens on the host.
2. **The window, on the host:** those facts are checked again here, as the desktop half checks its own. The window is
   the host's own, with the root-pinned `switchyard-pane-window` in every tab. The guest's pane program is never used.
3. **Each tab:** `sudo -n -u switchyard-vm switchyard-project-vm pane <slug> attach <slot>`. It runs
   `ssh -tt -e none -o ObscureKeystrokeTiming=no` into the guest, and there the tenant's own
   `switchyard-display-attach`, which locks the client as it does on a host. OpenSSH 9.5 and later send keystrokes
   on a fixed 20 ms cadence to hide typing rhythm. To a VM on the same machine there is no traffic to analyse, and
   the option takes keystroke echo from about 15 ms to well under 1 ms (SYRD-901, section 2). `-e none` turns off
   ssh's `~` escapes, so a line that starts with `~` (a Markdown `~~~` fence, `~.`, `~?`) reaches the role as typed
   or pasted, as it does in a host tab, rather than being eaten or disconnecting the tab.

**Recovery.** A tab ends only when its client detaches cleanly. If the VM goes away, the tab says so and waits for it.
If the VM comes back without the display session (it restarted), one tab runs `present` again to bring the tenant
up, under a lock in the VM's directory, so the window's other tabs don't all launch it. Every tab then reattaches. A
window already open is not opened again: `switchyard <slug>` counts this account's attached tabs first.

**A tenant stopped in its VM stays stopped** (SYRD-1000). `switchyard stop` writes `suspended.json` in the tenant's
own state directory (`~<owner>/.local/state/switchyard/projects/<slug>/`) before anything stops, and any start
removes it. That holds whoever stops it: root in the guest, the tenant's own Director, the host's
`switchyard stop <slug>`, or a migration. The board and listener units come back at every boot, so only the record
can say the stop was on purpose. Before a tab brings the tenant back, it asks the guest. If the record is there, the
tab says "<slug> is stopped in its VM; `switchyard start <slug>` brings it back" and waits, looking again every 10
seconds, so a start from anywhere brings the whole window back. If the guest cannot say (no grant, no owner), the tab
does not start it either.

**A dropped tab's terminal.** When a tab's ssh ends other than by a clean detach, the tab turns off what tmux may
have left on in its terminal before it says anything: mouse tracking, focus events and bracketed paste. It returns
to the normal screen and shows the cursor. Left on, the terminal keeps printing mouse reports as text. While the tab
waits, its terminal does not echo; what was typed then is discarded before it reattaches.

**Starting, stopping and restarting the tenant.** For a tenant moved into its VM (`switchyard-project-vm-migrate
to-vm`, which archives the host's copy), the host's own `switchyard start|stop|restart <slug>` runs that verb through
the same panes rule as the tabs (`sudo -n -u switchyard-vm switchyard-project-vm pane <slug> ...`), from the User's
shell or as `SHELL=/bin/bash pkexec /opt/switchyard/current/switchyard start <slug>` (root needs no rule, and the
runner lets root through for lifecycle words). Nothing runs on the copy archived here, and the wrapper asks no root for
these verbs on such a slug.
- **VM power follows the tenant (SYRD-1028):**
  - **Stop (`switchyard stop <slug>`):** ends the VM account's attach loops, stops the tenant's panes inside the VM,
    closes the User's window, powers the VM off gracefully through its unit (`stop_vm`, QMP `system_powerdown`, freeing
    any leased GPU), and disables the VM unit at boot so a stopped tenant stays stopped across a host reboot. Because
    the tenant's board, UI, report relay and lanes live inside the VM, stopping the tenant takes them offline too
    (unlike a host tenant, whose board keeps running).
  - **Start (`switchyard start <slug>`, or bare `switchyard <slug>`):** if the VM's unit is not running, checks host
    port collisions and GPU lease readiness (failing immediately and naming the card's current driver if a leased GPU
    is on loan to the host), starts and enables the VM unit so a running tenant comes back after a host reboot, waits
    boundedly until the status record says the VM's board answers and ssh answers, then starts the panes and opens the
    window (unless one is already open, or root ran it).
  - **Restart (`switchyard restart <slug>`):** keeps the VM running and acts on panes only (`stop-panes` / `restart`);
    if the VM is down it returns `VM_DOWN` without booting it. Use `switchyard vm-restart <slug>` to reboot the VM.
- **A restart that could not start again stops nothing (SYRD-1094).** `restart`, `vm-restart` and `vm-upgrade` first
  ask in the VM whether a start would be refused over a role's model or effort. If it would, nothing is detached,
  stopped or restarted, the command exits 76, and it names each role and the two commands that settle it, for example
  `switchyard vm <slug> -- sudo switchyard reconcile-role-models <slug> --keep running`. Run one, then run the restart
  again. `switchyard stop` is not held. The question is answered by the tenant's control helper in the VM, so it is in
  force once the host runs this release **and** the project in the VM has been upgraded to it (`switchyard upgrade`);
  installing the release in the VM is not enough. A VM that cannot answer is said, and the restart goes on unchecked.
  What counts as a changed model is in `docs/syrd-579-role-model-selection.md`.
- **After a host reboot**, a VM that was running at shutdown (unit enabled) boots automatically with its board and
  listener, and its roles wait for a start; a VM stopped with `switchyard stop <slug>` (unit disabled) stays stopped.

**Every other command, for a tenant moved into its VM** (SYRD-1085). The copy archived on the host is as it was at the
move, but its board address still answers, because the host forwards that port to the VM's live board. So no command
acts on it. `switchyard` checks the project once, before any command loads it:

- `switchyard recover-display <slug>` recovers the Director in the VM, through the same panes rule. If its session
  stopped, it comes back on its recorded conversation, and its tab in the open window shows it again.
- `start`, `stop`, `restart`, `vm`, `vm-upgrade`, `vm-restart`, `vm-install-release`, `vm-resize`, `paste-image`,
  `attach` and the bare `switchyard <slug>` already work in the VM. `switchyard attach <slug> [role]` runs on your
  terminal; it refuses, like the commands below, when this host holds no status record of the VM (SYRD-1094).
- `status` lists a moved project as `in-vm` and names the command that says what runs there, `switchyard vm <slug> --
  sudo switchyard status <slug>`; the archived copy is no longer read for it. `rollout-log` still reads root's own
  journal here, and `onboarding-readiness` reads every registered project's board. None of them changes anything.
- Every other command refuses, changes nothing, asks for no password, and prints the exact command that does the work.
  Mostly that is the same one through the VM's shell: `switchyard vm <slug> -- sudo switchyard restart-role <slug>
  main`. Commands that need an operator's approval go through `sudo pkexec` there, and commands only the Director may
  run are named for the Director's own pane. A file you name as an option is read in the VM.
- `team-launcher <slug>` refuses too. Moving the project back (`switchyard-project-vm-migrate to-host`) is a separate
  program and works as before.

A project **created** in its VM has no copy on the host. For it, `attach` goes into the VM, and
`reconcile-role-models`, `restart-role` and `set-role-runtime` refuse and name the command that does the work there
(SYRD-1094).

A command added later is refused for a moved tenant until it is put on one of the lists in `scripts/archived_copy.py`.

**Root in the VM after a move** (decision 6, SYRD-1001). `switchyard-project-vm-migrate to-vm` installs the tenant's
root grant in the VM as root there, for its owner and every role account (`/etc/sudoers.d/49-<slug>-vm-root` and
`/etc/polkit-1/rules.d/49-<slug>-vm-root.rules`), after the checks that its copy can start there and before the host
copy stops. Every move into the VM does it, the first and any later one. A grant that cannot be put in place refuses
the move, with the host copy still running. A move back to the host writes nothing of it on the host, and the
VM's archived copy keeps it, with its accounts locked.

A tenant moved in before this has no root in its VM: its Director stops at a sudo password prompt. The repair is one
command, as root in the VM (from its admin account, `switchyard-vm`), and it runs that step and nothing else of the
upgrade:

```bash
sudo /opt/switchyard/current/switchyard upgrade <slug> --only vm-root-grant [--dry-run]
```

It exits 0 once the grant is in place, and says when it is already there. Anywhere but the slug's own project VM it
writes nothing and exits 1. The tenant's roles need no restart: sudo and polkit read the files at each request.

**Upgrades in the VM** (SYRD-1002). The root upgrade, and `upgrade-tenant-release` run by the tenant's own Director,
check the display bridge a crossing window needs. In the slug's own VM that window is the host's, and its tabs cross
into the tenant's sessions as the VM's admin (`switchyard-vm`), the account the move records in the VM's control
grant. So there the bridge is judged for `switchyard-vm`: its grant and its sudoers rule are present, or are installed
for it. It is never judged for the desktop account the recorded policy names for the host copy, and that policy is
left as it is. A grant naming anyone else still refuses. On a host nothing changed.

**Ctrl-V and `paste-image`.** Ctrl-V in a VM project's tab hands the clipboard's image to the role on screen, as it
does in a host tenant's tab (SYRD-834): the tab's relay, running as the User in the User's session, reads one image
and copies it into the VM, then types its path *there* into the pane as a paste, and the role's CLI attaches it. Text
or nothing on the clipboard leaves the Ctrl-V to the CLI; a refusal shows in the split's header. `switchyard
paste-image <slug> <role>` copies it the same way, and the tenant's listener in the VM tells that role where it is
once its pane is idle. The copy goes through the same sudoers rule as the tabs, as the runner's
`pane <slug> image <ext> [<role>]`, which takes only an image of a type a provider opens, at most 10 MiB, from a User the
VM records. In the VM it lands in `/var/lib/switchyard-paste/<slug>/` (root makes the directory, the VM's admin owns
it, every account there may read it). Each image is removed once it is 15 minutes old, within a minute after:
the VM's supervisor sweeps the directory every minute as the admin, as each copy does first, so what the role is told
("deleted at") holds without another paste. Nothing in the VM reads the host's clipboard: an image crosses only when
the User presses Ctrl-V in its tab or runs `paste-image`. Text paste is keystrokes, so it works as it always did.

**A host tenant of the same name keeps its images.** While this host runs a tenant of a VM's slug itself (registered
and not archived after a move), that tenant's tabs and `switchyard paste-image` never hand an image into the VM: with
no desktop policy, its Ctrl-V stays the CLI's, as before. A tenant moved into its VM is archived on the host, so its
images go to the VM. (The runner's `create` cannot refuse such a slug: `switchyard-project-vm-migrate to-vm` makes the
VM under the running tenant's slug before it archives the host's copy.)

## A shell in the VM

```
switchyard vm sapi
switchyard vm sapi -- systemctl --failed
```

The first opens an interactive shell in sapi's VM as its admin, `switchyard-vm`, who is root there (decision 6). The
second runs that one command there instead and exits with its status (SYRD-1005). The User runs it as themself, with
no password: it goes through the panes rule the host setup's `--desktop-user` installed (above), as
`sudo -n -u switchyard-vm switchyard-project-vm pane sapi shell [-- COMMAND...]`. The runner lets in only a caller
the VM records as its User (`board-ui-user`), or root, then runs its own `ssh` verb, the same as
`sudo -u switchyard-vm switchyard-project-vm ssh sapi`. That verb ends ssh's options with `--` before the guest's
address, so the command is only ever the remote command: a word like `-oProxyCommand=...` is not an ssh option on
the host. So the rule is unchanged, and it reaches nothing but the guest's admin account: no role account, tenant
or other host account. A VM whose record names someone else as its
User refuses.

Nothing runs when:
- **The slug has no project VM** on this host (no status record the host believes). It says so and names
  `switchyard status`.
- **sudo would ask for a password**, because the host has no panes rule for this account. It names the host setup's
  `--desktop-user` and the VM's `board-ui-user`.
- **The VM does not answer** (stopped, or still booting). It names the VM's own start, `sudo -u switchyard-vm
  /opt/switchyard/current/scripts/switchyard-project-vm start sapi` (or `switchyard start sapi` to boot the VM and
  start the tenant).

## Whether sudo would ask for a password

`switchyard vm`, `vm-upgrade`, `vm-restart`, `vm-install-release` and `vm-resize` ask this before they run anything,
and `start`, `attach` and the window's opening ask it after a pane command fails, to choose the advice they give. They
have sudo run `sudo -n -u <VM account> switchyard-project-vm pane <slug> probe`, a word that does nothing, under the
same `pane *` rule (SYRD-1135). `-n` never asks. `sudo -n -l` is not used: it says what an account may run, not whether
it needs a password, and answers yes for any account with full rights and one unrelated NOPASSWD rule.

Only sudo's own `a password is required` (read in the C locale, since sudo translates it) means the rule is missing.
If the probe fails any other way, the command goes on and says for itself what went wrong: a runner that fails, a
release too old to know `probe`, or another refusal of sudo's, such as `requiretty`.

## Upgrading or restarting a VM

```
switchyard vm-upgrade sapi
switchyard vm-restart sapi
```

`vm-upgrade` is the whole routine after a system upgrade changes the guest's kernel or NVIDIA driver, in one command
the User runs as themself with no password (SYRD-1009):

1. it says what it will do;
2. it stops the tenant's panes without powering off the VM (`pane sapi stop-panes`): the window's tabs stop
   reattaching, the tenant's stop record is written and the window closes;
3. it runs the guest's full system upgrade as root there, `pacman -Syu --noconfirm`, showing pacman's output. If the
   upgrade fails it says so, does not restart the VM, and starts the tenant again on the system as it is;
4. it restarts the VM (the runner's own `stop`, then `start`). A GPU lease stays as it is, and the supervisor checks
   the card is ready at the start, as for any start;
5. it waits up to 300 s for the guest to answer. A start the supervisor refuses (the card not ready, say) ends the
   wait at once with its reason; a guest that has not answered by then is said, and the tenant is not started:
   `switchyard start sapi` once it answers;
6. it starts the tenant and opens its window, as `switchyard start sapi` does;
7. it ends with a summary: packages upgraded, the kernel before and after, and for a VM holding the GPU lease the
   card's name and driver from `nvidia-smi` (or, plainly, that nvidia-smi failed).

`vm-restart` is the same without the upgrade, for any other time the VM needs a restart. A VM that is already down
is simply started.

Before step 2, both ask whether the project could start again. If a role's model or effort would refuse that start,
they say which, with the commands that settle it, stop and restart nothing, and exit 76 (see **Starting, stopping and
restarting the tenant** above, including when that check is in force).

Both go through the panes rule, as `switchyard vm` does, as two more exact words: `pane sapi upgrade` and
`pane sapi reboot`. The runner lets in only a caller the VM records as its User, or root, and neither word takes
anything more: the guest scripts are fixed, and nothing the caller types reaches ssh. The rule is asked about first, so
nothing is stopped when sudo would ask for a password. Do not interrupt `vm-upgrade`
while pacman runs: Ctrl-C ends the connection to the guest mid-upgrade.

## Switchyard releases in the VM

A VM tenant's Director hears of a new Switchyard release installed on the host the same way a host tenant's does, and
the User installs that release into the VM in one command before the Director upgrades its tenant (SYRD-1014).

### How a VM tenant hears of a new host release

At the end of `sudo ./install` on the host, and on root's `switchyard-release-notice.timer` (two minutes after boot
and every five minutes, `scripts/release_notice.py --pending`), host root checks both host tenants and project VMs:

- **Discovery:** root reads the trusted VM status records under `/var/lib/switchyard-vm-status` (the same trust check
  as syrd's board reads, `board_identity._read_vm_record`). A host tenant of the same slug still running on the host
  wins; an archived host copy marked `moved_to: "vm"` is handled as the VM tenant it is.
- **No direct host write to the guest database, and no relay widening:** host root invokes the VM runner as the VM
  account (`switchyard-project-vm release-notice <slug> inspect|tell`, not under `pane`). Over the VM's pinned ssh,
  `scripts/vm_release_notice.py` runs as root inside the guest, verifies `vm_placement.vm_placed(<slug>)`, finds the
  tenant's database strictly from guest root's own provision and registry records, proves the guest board's running
  release via `effective_unit(<slug>)`, and records the notice through the guest's own `ticket_board.note_release_available`
  (superuser-only). The reports relay and guest network isolation are untouched, and notices work whether or not the
  VM has a `report-parent`. On a guest running an older release that predates `vm_release_notice.py`, the runner runs
  the same logic against the guest's existing `/opt/switchyard/current` modules.
- **Once per release, real upgrades only:** the host applies the same ancestry rules as for host tenants (SYRD-918,
  SYRD-940, SYRD-943). An equal release, an older release, a release already contained in one the guest board was told
  of, a timer rerun, or a VM restart adds nothing. A stopped VM is listed under `not told` and picked up once it
  starts and the timer runs.

### How a VM tenant takes a new release

Nothing upgrades or restarts the VM or its tenant automatically. The notice names the commits between the guest's
running release and the host's new release, any of the tenant's upstream reports closed on host boards that the
release resolves, and the exact steps:

1. **The User installs the host's release into the VM** (from the host, with no password):

   ```
   switchyard vm-install-release sapi [<commit>]
   ```

   Without `<commit>`, it uses the host's root-verified `/opt/switchyard/current`. It goes through the existing panes
   rule (`pane sapi install-release <commit>`), admitting only a caller the VM records as its User (`board-ui-user`)
   or root. On the host it verifies `/opt/switchyard/releases/<commit>` is root-owned and matches its manifest, then
   streams that release into the guest. Inside the guest, as root, it verifies `vm_placement` before writing anything,
   unpacks into `/opt/switchyard/releases/<commit>` atomically with root ownership and exact modes (leaving an existing
   release directory untouched), and activates `/opt/switchyard/current` and `/usr/local/bin/switchyard` via
   `scripts/install-switchyard --activate-release <commit>`. Nothing of the tenant is upgraded or restarted.
2. **The tenant's Director upgrades and deploys its tenant in the VM**, as for any tenant:

   ```
   switchyard privileged-action sapi preview-upgrade commit=<commit>
   switchyard privileged-action sapi upgrade-tenant-release commit=<commit>
   switchyard privileged-action sapi deploy-release commit=<commit>
   switchyard release-status sapi
   ```

## Reports to a board on the host

A tenant in a VM files reports to its report parent on the host, follows them up, and hears when they close, as a
tenant on the host does (`file-report`, `report-follow-up`, its listener's close notices). Two steps connect it:

```
SHELL=/bin/bash pkexec /opt/switchyard/current/scripts/switchyard-project-vm-host-setup --report-credential vmp:syrd
sudo -u switchyard-vm /opt/switchyard/current/scripts/switchyard-project-vm report-parent vmp syrd
```

The first is the User's: root mints vmp's credential for syrd's board, the same one a host tenant would be given (the
board's binding key, bound to vmp: it files and follows up as vmp and as nothing else). It is refused for a slug the
host has a tenant of, for a slug with no project VM, and for a parent that is not a declared report receiver with a
binding key of its own. The second, as the VM account, records the parent's port and ticket prefix (from root's unit
for it) in the VM; `create --report-parent` does it at creation, and `report-parent vmp --none` removes it. Both take
effect at the VM's next start.

**What crosses.** The guest's network has no way to the host (above), and a plain forward of the parent's port would
give it too much: a request to a board on the host's loopback is the User's, and is handed the board's write token.
So the supervisor carries reports and nothing else. Inside the VM, the parent is at `http://127.0.0.1:<its port>`,
the same URL as on the host, through one ssh `-R` to a relay on a socket only the VM account can open. The relay
passes:
- `GET /api/client-config`, the board's public identity, with any token removed from the answer;
- `POST /api/tickets/actions/file_report` and `/api/tickets/actions/report_follow_up`, JSON of at most 64 KiB;
- `GET /api/report-status`, with only `release`, `installed` and `noticed` commit hashes.

It refuses every other request itself. What it sends on is built from what it checked: the method, the path, the
report token, the body, and a `Host` that is not a loopback name, so the board treats the request as proxied and
gives it no write token. Only the status, the content type and the body come back. It carries at most four
requests at once and refuses one more at once (503), and each request's head and body must arrive within 30 seconds
together, so a guest sending slowly cannot hold the supervisor that also carries the board's lanes.

**In the guest,** once per start, the supervisor gives the tenant its credential (on stdin) and its link, through
the admin account and the guest's own `scripts/vm_report_link.py`, which runs only in that project's own VM (a link
still running after 5 minutes is ended and tried again a minute later, as after a failure; `status` shows it). The
tenant's panes then carry `TICKET_BOARD_REPORT_URL` from their next launch (`switchyard restart-role`). Its registry
record names the parent with `"placement": "host"`, so the report chain ends at that board. A full `switchyard
upgrade` in the guest leaves that credential alone, since only the host can mint it.

**A host tenant of the same slug.** The mint refuses a slug the host has a tenant of, but a tenant can be created on
the host later, under a VM's slug (`switchyard new`, `resume-provision`, or a move back from the VM). The VM's
credential is an HMAC of the parent board's binding key and the slug, checked by recomputing it, so it is the very
credential that host tenant is given, and it stays valid for as long as the parent's binding key does. The guest
already holds its own copy, written at its first link.

What keeps the VM from speaking for that tenant is the supervisor. The relay is the guest's only way to the parent's
board (passt maps nothing to the host's loopback, and the host-reach rule refuses the host's own addresses to the VM
account), and while this host runs a tenant of the VM's slug, the supervisor stands the VM's reports down: the relay
is closed, no link is made and the `-R` ssh ends, and `status` says why. The reports resume once that host copy is
gone or archived.

No step revokes one VM's credential. Removing its file under `/etc/switchyard/vm-report-credentials/` only stops the
supervisor handing it to the guest again; the guest's copy stays valid. What ends it is rotating the parent board's
binding key, which revokes every child's credential, host tenants' too, until each is minted again (no command does
this today), or retiring the VM, so that no guest holds a copy. The host setup's `--undo` is neither: it undoes the
whole setup and stops every VM.

**Close notices.** On the host, a report closed on a commit the reporter's release does not yet contain is left for
the next release notice to name, since ./install reads the board that closed it. A release installed in the VM cannot
read syrd's board, so a VM tenant's listener announces each close from its parent on the host as soon as it sees it,
and says whether its own release contains the fix.

## The GPU lease (SYRD-913)

The RTX 4070 (IOMMU group 13: `01:00.0`, its VGA function, and `01:00.1`, its audio) can be passed through to one
project VM at a time. The Radeon 610M keeps the host's display.

**The User binds the card once,** as root, and reboots:

```
SHELL=/bin/bash pkexec /opt/switchyard/current/scripts/switchyard-project-vm-gpu-bind [--account NAME] [--keep-gpu-unlock]
SHELL=/bin/bash pkexec /opt/switchyard/current/scripts/switchyard-project-vm-gpu-bind --undo
```

- **What the bind writes:**
  - vfio-pci claims both functions by id at boot, ahead of gpu_unlock, nvidia and snd_hda_intel, and first in the
    initramfs;
  - `/dev/vfio/13` belongs to the project VM account alone (`switchyard-vm`, which host-setup makes). Never
    switchyard-agent, whose roles share one uid;
  - every `gpu_unlock.*` parameter leaves `GRUB_CMDLINE_LINUX_DEFAULT`. ocstab no longer uses gpu_unlock, and with no
    `targets` the module does nothing. `--keep-gpu-unlock` leaves GRUB alone.
- **Memory:** what a guest may pin is the account's user manager's `LimitMEMLOCK`, which host-setup sets
  (`--memlock-gib`). The bind sets no limit of its own.
- **`--undo`** gives the card back to nvidia at the next boot. It puts the GRUB line back byte for byte from
  `/etc/default/grub.vfio-4070`. If the line has changed since the bind, it adds back only the parameters the bind
  took out. It removes every file the bind wrote and rebuilds GRUB's config and the initramfs.
  - **An `--undo` that stops part-way is finished by running `--undo` again** (SYRD-1004). This covers
    `grub-mkconfig`, `mkinitcpio` or `udevadm` failing. It says so, and until then the old initramfs, which hands the
    card to vfio-pci, is the one that boots.
  - The GRUB record goes only once grub.cfg is rebuilt. `/etc/default/vfio-4070.undo-pending` stays after the bind's
    files are gone, until the initramfs is rebuilt without them, so the rerun redoes the rebuild.
  - A bind refuses while that file is there.
- **Refusals:** the bind writes nothing unless the card and its audio function are alone in their group, the account
  is host-setup's, and the GRUB line can be read safely.

**The runner leases it,** as the VM account:

```
switchyard-project-vm gpu SLUG lease      # from the VM's next start: stop SLUG, then start SLUG
switchyard-project-vm gpu SLUG release
```

- **One VM at a time.** A lease is refused, naming the holder, while another VM records one. Every lease and release
  holds `lease.lock` in the state directory from reading the records to writing its own, so two leases at once
  cannot both be granted: the second waits, then sees the first (SYRD-1004).
- **A leased VM boots OVMF on q35.**
  - Its firmware variable store is its own copy, kept across starts and leases.
  - The card sits behind one PCIe root port, both functions as one multifunction device, as on the host.
  - The Arch cloud image boots under either firmware, so the firmware follows the lease, and a released VM boots as
    before.
- **Its memory is pinned.** vfio pins every page of the guest, so the VM's `memlock_mib` must cover its memory, and
  the balloon is left out: no page could go back to the host.
- **Streaming on demand.** Sunshine runs in the leased guest when started, and Moonlight runs on the host's desktop.
  The leased VM's passt forwards Sunshine's ports from the host's `127.0.0.1` only: TCP 47984, 47989, 47990 and
  48010, and UDP 47998–48000, which are Moonlight's defaults, so Moonlight connects to `127.0.0.1`. Any host account
  reaches the ports, but pairing takes the PIN Sunshine shows, which the User types. No other VM gets these
  forwards.
  - **Set Sunshine's web-UI credentials before it first runs** (`sunshine --creds USER PASSWORD`): the first visitor
    to an unconfigured web UI chooses its password, and every host account reaches it.
  - **Add the account running Sunshine to the `input` group, and ensure a udev rule grants `/dev/uinput` to `input`**
    (SYRD-1010, SYRD-1011): Sunshine injects keyboard and mouse input only through `/dev/uinput` (creating
    `libvirtualhid` Keyboard, Mouse, Touchscreen and Pen devices, which systemd's `50-udev-default.rules` gives the
    `input` group). A lingering user service has no seat, so `TAG+="uaccess"` on `/dev/uinput` never applies, and
    systemd's own rules give `/dev/uinput` no group (leaving it `root:root 0600` on a fresh Arch guest).
    - Upstream Sunshine's Arch package (`sunshine 2026.914.233613-1`, as installed in sapi's VM) ships
      `/usr/lib/udev/rules.d/60-sunshine.rules` with `GROUP="input", MODE="0660", TAG+="uaccess"` on `/dev/uinput`
      (and `/dev/uhid`), and reloads udev in its install hook.
    - For a Sunshine build or package that ships no such rule, install `/etc/udev/rules.d/60-switchyard-uinput.rules`
      as root in the guest:

      ```
      KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
      ```

      then load the module and apply the rule:

      ```
      udevadm control --reload-rules && modprobe uinput && udevadm trigger --property-match=DEVNAME=/dev/uinput
      ```
  - **Display server and input path** (SYRD-1010, SYRD-1012):
    - **On a headless display with no monitor on the card, Sunshine needs `capture = x11`** in its `sunshine.conf` to
      encode on NVENC. Its default capture looks for a monitor on the card, finds none, and falls back to Vulkan
      encoding.
    - **Prefer headless Xorg with an explicit 60 Hz mode over Xvfb, for game displays as well as streamed ones** (with
      the `nvidia` headless driver, or the `dummy` driver): Xorg reads Sunshine's `uinput` devices through `libinput`,
      so Moonlight's keyboard and mouse work directly. With the `nvidia` driver, Xorg also gives the guest GPU-rendered
      GL, which Xvfb (`llvmpipe` only) does not. In sapi's VM (SYRD-917), headless Xorg on the `nvidia` driver at
      `1280x720@60` launched Stellaris under Proton 11.0 and DXVK v2.7.1 to its live main menu on the RTX 4070 (DXVK
      selected the 4070 at D3D feature level `11_0`, with non-black changing frames).
    - **Xvfb is unsuitable for launching D3D games under Proton/DXVK, and has no input path on its own.** Observed in
      sapi's VM (SYRD-917): on Xvfb, RandR reports a 0 Hz refresh rate, and Proton 11.0's DXVK v2.7.1 crashes with a
      divide-by-zero in `dxgi.dll`, even with `dxgi.forceRefreshRate` set. Xvfb also reads no kernel input devices, so
      Sunshine streams video while Moonlight's keyboard and mouse do nothing. Where Xvfb is still used interactively
      (outside Proton/DXVK), run a bridge that reads Sunshine's `libvirtualhid` evdev devices (readable by the `input`
      group) and replays them into the display through XTEST (`keycode = evdev code + 8` under `xkb` rules `evdev`,
      plus relative and absolute pointer motion, buttons and wheel -- for example, a small `python-evdev` +
      `python-xlib` user service, as verified in sapi's VM).
- **A lease is refused, and nothing recorded,** unless:
  - both functions are on vfio-pci, and the refusal names the bind script if not;
  - `/dev/vfio/13` is this account's to open;
  - the group holds nothing else;
  - the memlock covers the guest's memory;
  - `edk2-ovmf` is installed.
- **At each start the supervisor checks the same things before the network or qemu starts.** It also checks that no
  host socket already holds a stream port where passt binds it (SYRD-1004):
  - a listening TCP socket, or a bound UDP one, on `127.0.0.1`, `0.0.0.0`, `::` or `::ffff:127.0.0.1`;
  - the refusal names the port and the account holding it, read from `/proc/net`, where any account sees every
    socket's uid;
  - the start refuses rather than run without the forwards, and whatever holds the port has to let it go.

  A card given back with `--undo` stops the leased VM there, with the reason in its status record. `release` lets
  it start without the card.
- **After a crash, the VM comes back by itself.** A qemu killed outright ends its supervisor with a failure, and the unit
  restarts it 15 s later. The unit allows five starts in ten minutes (`StartLimitBurst=5`), counting `start`s typed by
  hand, so a VM started more often than that stays down after a crash until `systemctl --user reset-failed` and `start`.
- **The status record carries the lease** (`"gpu": {"functions": […], "group": "13"}`), and `status` prints it.

## Sign-in in the VM

`switchyard new`, run in the VM from a terminal on the host, signs each CLI in as it does on a host: the agent opens no
browser, and Switchyard prints the sign-in link on one line for you to click, so the page opens in your browser on the
host. What decides whether a sign-in can finish there is where the provider sends the browser back, so in a project's
own VM (its root-owned declaration, `vm_placement`) each CLI uses a flow that never waits on the VM's own loopback:

| CLI | Login in a VM | What you do |
|---|---|---|
| Claude Code | `claude auth login`, as on a host | paste the code the page shows |
| agy | its own sign-in, as on a host (its hosted callback page shows a code) | paste that code |
| Codex | `codex login --device-auth` (`codex login` listens on the VM's 127.0.0.1:1455, which your browser cannot reach) | enter the one-time code the terminal shows on the page |
| Copilot | `copilot login --device-code` (its desktop default captures the browser on a loopback callback) | enter the one-time code the terminal shows on the page |
| Hermes | `HERMES_HEADLESS=1 hermes model --manual-paste` (its xAI and Google Gemini OAuth bind 127.0.0.1) | for those providers, paste the address the browser could not load, or the code the page shows; others take an API key or a device code |

A role whose CLI is not signed in names the same command. On a host nothing changes.

A login that ends later (a VM left off for days) is completed by the next start (SYRD-1080):

- **From your terminal,** `switchyard <slug>`, `switchyard start <slug>` and `switchyard restart <slug>` on the host
  ask there, for the sign-in, a CLI's own first run and folder trust. What you type or paste reaches the CLI in the VM,
  shown or masked as that CLI does it, and the start then goes on to open the window.
- **With no terminal** (a tab reattaching after the VM restarted, a script), nothing is asked and no CLI is started.
  A signed-out CLI, or one whose first run is unfinished, stops the start, which names it and prints the command that
  signs it in. That command is for the host, and runs the CLI as the owner without the owner's login shell:

  ```
  switchyard vm <slug> -- sudo -u <slug>-agent env -C <home> HOME=<home> PATH=<path> claude auth login
  ```

  Copy the printed line; it has the real values. A folder not yet trusted does not stop the start: it is reported, and
  the role's own pane asks.

## Status, for any account

```
/opt/switchyard/current/scripts/switchyard-project-vm status [SLUG] [--json]
```

Each VM's supervisor rewrites `/var/lib/switchyard-vm-status/<slug>.json` (mode 0644) every 5 s. A record holds:
- the state;
- qemu's RSS against the guest's size and the cgroup limit;
- qemu's CPU use;
- the last start, and the last stop with how it ended;
- whether the board answered `GET /api/build` through the forward, its build id, and its ticket prefix;
- the forward's state, each lane's, and how many connections each carried or handed over;
- how the guest is networked (passt, its outside interface, whether it has IPv6 (`"ipv6": true|false`), its DNS
  servers);
- the limits from `/proc/<qemu>/limits` and the cgroup.

`status` reports a VM as up only when its record is current. A record from before the host's last boot, one whose
supervisor has stopped updating it, or one whose supervisor no longer runs is reported as down, with the reason and
the last start. `status` reads only these records: it never reaches into a VM or its database.

## Not part of the runner

These come in later tickets:
- migrating a tenant in and back.

All of them are in [SYRD-901's ticket list](syrd-901-vm-placement.md#proposed-implementation-tickets).
