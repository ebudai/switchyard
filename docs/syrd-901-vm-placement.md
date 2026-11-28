# SYRD-901: running a project in a KVM VM (research findings)

The question: can a Switchyard project run inside a KVM VM on this host, both new projects and existing Unix-account
tenants migrated into one, with the RTX 4070 passed through to at most one of them, while roles, panes, sign-ins and
resumed sessions work as well as on the host? And what is the smallest implementation that gets there?

**The answer, measured on 2026-11-28:**
- **Without the GPU: yes.** A tenant migrated from one machine into a fresh VM came back whole:
  - the board, at the same release, with its tickets, comments and migrations;
  - every file in its home, with the same owners and modes;
  - the launcher's recorded session ids;
  - a resumed conversation in each of the four agent CLIs, sent to the model with the turn from the old machine in it.
- **Pane latency from the host:** close to local (0.55 ms keystroke echo against 0.10 ms), once one ssh option is
  set (section 2). The VM's overhead is small.
- **The GPU part has not been tried yet.** Binding the 4070 to vfio-pci is the operator's step, and it needs a
  reboot. Its research, the exact operator script and the test plan are in section 4.
- **The smallest implementation** is the board and the roles inside the VM, the User's panes on the host over ssh,
  and a scripted version of the migration measured here (tickets T1-T4, T7 below).

Everything below says what was measured, with the command and the number, or says "not tried" and why.

## How it was measured

Every VM came from the review VM kit (`tests/vm_kit`, SYRD-857/861), with its own state directory. Each one was
powered off and checked gone with `vm_kit.py down` before this was written. No other tenant's home was read; the
migrated tenant was a disposable one made for this spike.

| What | Version |
|---|---|
| Host | CachyOS, kernel 7.3.6-3-cachyos, Ryzen 9 9950X (32 threads), 187 GiB RAM, QEMU 11.1.3, OpenSSH 10.6p2 |
| Guests | Arch Linux cloud image, kernel 7.3.4-arch1-2, PostgreSQL 18.7, Python 3.14.10 |
| Switchyard | 17f3ee55 (installed with `./install`, tenant made with the real `switchyard new`) |
| Agent CLIs | Claude Code 2.1.332, Codex 0.172.0, agy 1.5.17, Hermes 0.15.2 (the host's own packages, copied in) |

The host was quiet before each VM started: load average 0.4-1.7 on 32 threads, and no ocstab stress run in `ps`.
ocstab's OCSTAB-10 usage logger was running (`usage_logger.py ... --until 1796213400`, i.e. until 2026-12-02
07:10 EST). That is a logger, not a stress run, so no VM had to wait.

The migration had two VMs, each with 8 vCPUs and 16 GiB:
- **`src`** plays the host: the tenant `mig` is a Unix account there (uid 1001, `/home/mig-agent`, repository
  `/srv/mig`), made by `switchyard new` with six roles on the kit's stand-in codex.
- **`dst`** plays the project VM.

In `src`, one session was made in each real CLI (below). The tenant was then moved to `dst` and every session
resumed there. The two VMs differ in hostname (`src`/`dst`) and in `/etc/machine-id` (`eb6f6e96…`/`3cb969f1…`).
The uid and the home path are the same.

## 1. Placement shape

**The whole tenant moves into the VM: board, Postgres, listener and role panes. The User's view stays on the host,
over ssh.** The board cannot stay on the host with only the roles in the VM:
- **Role writes need a shared kernel.** The board takes a role's identity from `SO_PEERCRED` on its Unix socket and
  ties it to the registered pane process (`scripts/ticket_board/local_peer_authority.py`, `server.py`). A pane in a
  VM cannot reach a board socket on the host.
- **The database uses peer authentication.** A tenant reaches it through the local socket, with a per-tenant
  `pg_hba` peer line and a `pg_ident` map naming its owner account (`ticket_board/database_auth.py`).

**Host Postgres for a VM board (weighed, not recommended).** The VM can reach the host's 127.0.0.1 as 10.0.2.2 under
QEMU's user networking, so a VM board could in principle use host Postgres over TCP. But:
- peer auth would have to be replaced by passwords or certificates for that tenant;
- it is a host-wide change to the live cluster's `pg_hba`;
- a host Postgres upgrade would again take down every board at once, VM boards included (it has happened once).

With Postgres inside the VM, migration is one `pg_dump`/`pg_restore` (section 5) and the VM is self-contained.

**Board port.** A board listens on `127.0.0.1:<port>`, where the port is a hash of the slug
(`project_provision.py`), so the same slug gets the same port in the VM. **Measured:**
- the migrated board, read from the host through `ssh -L 127.0.0.1:21527:127.0.0.1:21527`, answered
  `GET /api/tickets/MIG-1` with 200 in 12.5-13.9 ms (3 calls);
- it served the board page (227,756 bytes) in 1.8 ms;
- MIG-1 showed both its comments, one written before the move and one written after it.

Forward the **same** port number. The board UI's confirmations require the `Host` header to be `127.0.0.1:<its own
port>` (`ui_delegation.py`).

**Cross-project reports: not tried.** Their traffic is plain HTTP with a report token, so a forwarded port would
carry it. Two setup steps assume one host, though:
- the parent must be in root's registry (`/etc/switchyard/projects/<slug>.json`), or the client refuses it as "not
  registered on this host";
- root makes the token by reading the parent's `~/.config/<slug>/ticket-board.env` from the same filesystem
  (`upstream_report.py`).

A VM tenant needs a registry entry naming a reachable URL (the host's board is 10.0.2.2:<port> from inside the VM),
and another way to deliver the token (T4). The spike's tenant was made with `--no-upstream-report`.

**What "root inside the VM" removes.** In the VM, the account that runs Switchyard has passwordless sudo, so every
privileged step ran with no prompt:
- `switchyard new` (19.9 s), `stop` (1.2 s) and `start` (7.4 s);
- the restore.

On the host, these are the verbs that go through pkexec or polkit (`ticket_board/privileged_operations.py`):
`deploy-release`, `rollback-release`, `upgrade-tenant`, `install-shared-release`, `harden-database-auth`,
`repair-boundary`, `adopt-conversation`, `break-glass`, `rebind-director` and desktop-access approval.

## 2. Day-to-day feel from the host

**Pane latency, measured.** A probe (`lat.py`) writes one character to an attached tmux client's pty and times how
long until it is drawn: 100 characters per case, into `cat` running in tmux.

| Case | Median | p95 | Max |
|---|---|---|---|
| Local tmux on the host | 0.10 ms | 0.15 ms | 0.21 ms |
| tmux inside the VM, run in the VM | 0.27 ms | 0.37 ms | 0.52 ms |
| `ssh -tt <vm> tmux attach`, default options | 14.1-16.2 ms | 16.6-18.8 ms | 20.0 ms |
| The same over AF_VSOCK instead of QEMU user networking | 16.1 ms | 18.7 ms | 20.8 ms |
| `ssh -tt -o ObscureKeystrokeTiming=no <vm> tmux attach` | **0.55 ms** | 0.73 ms | 0.79 ms |

**OpenSSH's keystroke-timing obfuscation causes the whole delay.** OpenSSH 9.5 and later send keystrokes on a fixed
20 ms cadence by default. Neither the VM nor its network adds much: vsock was no faster. To a VM on the same machine
there is no traffic to analyse, so the host-side pane command should pass `-o ObscureKeystrokeTiming=no` (T2).

**Desktop windows: not tried (the User's desktop is off limits to the spike).** Today, Switchyard opens Konsole on
the User's desktop with `sudo -u <desktop user>`. Each tab runs `switchyard-pane-window`, which runs
`sudo -n switchyard-display-attach <project> <slot>` against the owner's tmux (`gui_window_launch.py`,
`presentation_window_launch.py`). For a VM project the window still opens on the host; only the tab's attach changes,
to ssh into the VM and run the same display attach there (T2). Nothing in the repo attaches over ssh today.

**Ctrl-V and the clipboard: not tried end to end (it needs the User's desktop and clipboard).**
- Text paste (Konsole's Ctrl+Shift+V) is keystrokes through the tab, so it works over ssh unchanged.
- Image paste (SYRD-834) does not carry over. The relay runs as eric in the tab, reads the clipboard with `wl-paste`,
  writes the image under `/run/switchyard-desktop/<uid>/switchyard-paste/<project>/`, grants the tenant read access
  with an ACL, and types that path. A VM cannot see that path. For a VM project the relay has to send the image into
  the VM (for example over the tab's own ssh) and type the VM's path instead (T5). `paste-image` has the same
  dependency.

**Sign-in from inside a VM, measured in `dst` with the real CLIs.** The agent opens no browser today:
`sign_in_link.py` prints the URL as one clickable OSC 8 link in the pane, and the User opens it in the host's browser.
What matters in a VM is where the provider sends the browser back.

| CLI | Measured in the VM | Works from a VM as is? |
|---|---|---|
| Claude Code (`claude auth login`) | prints a `claude.ai/oauth/authorize` URL, then "Paste code here if prompted >" | yes: the code is pasted into the pane |
| Codex (`codex login`, what Switchyard runs) | listens on `127.0.0.1:1455` (`ss -ltnp`) with `redirect_uri=http://127.0.0.1:1455/auth/callback` | **no**: the host's browser is sent to the *host's* port 1455 |
| Codex (`codex login --device-auth`) | prints `https://auth.openai.com/codex/device` and a one-time code | yes |
| agy | a hosted callback page (`antigravity.google/oauth-callback`) shows a code to paste (recorded earlier on this host when an agent account was signed in; not rerun here) | yes |
| Hermes | provider configuration and API keys, no browser | yes |

For Codex in a VM, either run `codex login --device-auth`, or forward 1455 over the tab's ssh during sign-in (T6).
No sign-in was completed: that would use the User's real accounts.

## 3. Cost

| What | Measured |
|---|---|
| A fresh idle VM (2 vCPUs, 8 GiB), host RSS of qemu after boot | 829 MiB |
| The tenant VM, guest memory used, with the tenant stopped | 570 MiB (Postgres 152 MiB) |
| The tenant VM, guest memory used, tenant running with 6 stand-in roles | 727 MiB (Postgres 228, board service 51, tenant processes 258 MiB) |
| A real role's CLI, measured on the host (this account's own panes) | Claude Code 334 MiB average over 7 processes; agy 352 MiB |
| qemu CPU at idle, over 60 s | 0.9% of one thread (tenant stopped), 3.8% (tenant running) |
| VM disk (qcow2 overlay on the shared base image) | 2.3-2.4 GiB after install, tenant and the CLIs |

A project VM costs about 0.6-0.7 GiB on top of its roles, plus roughly 0.33 GiB per CLI role, as on the host.
Six Claude roles would be about 2.7 GiB.

**Host memory follows the guest's page cache unless the guest gives it back.** Without a balloon, the two tenant
VMs held about 5,050 MiB each on the host while their guests used only 570-727 MiB: the rest was page cache from the
installs. With `-device virtio-balloon-pci,free-page-reporting=on` (a third VM, measured):
- 829 MiB after boot;
- 3,887 MiB after writing a 3 GiB file;
- 797 MiB fifteen seconds after the file was deleted and caches were dropped.

Project VMs should run with free-page reporting (T1).

**Disk for a real tenant.** This account's home, the syrd tenant, is 132 GiB: `.claude` 1.2 GiB, `.codex` 5.3 GiB,
`.gemini` 0.7 GiB, worktrees 27 GiB. A first copy of that size is bound by disk speed, so migration should copy while
the tenant runs and then do a short final pass with it stopped (section 5). The VM's disk must be sized for the home.

## 4. The GPU lease (not tried: it waits for the operator)

**Host facts, read without root:**
- **Its own group:** the RTX 4070 is alone in IOMMU group 13 with its audio function: `01:00.0` VGA `10de:2786` and
  `01:00.1` audio `10de:22bc`.
- **Drivers today:** `nvidia` (driver 620.73.04, VBIOS 95.04.3E.08.BE) holds the VGA function and `snd_hda_intel`
  the audio.
- **Reset:** `reset_method` for `01:00.0` is `flr bus`, so the card offers Function Level Reset. The audio function
  has none of its own, but a bus reset covers both. Neither function gives any sign of the reset trouble some GPUs have
  across VM restarts; that still has to be proved (below).
- **No monitor:** `card1`, the 4070, has all four connectors disconnected. The display runs on `card2`, the Radeon
  610M, through DP-5. `nvidia-smi` reports P8, 30 MiB used, 4.0 W, `display_active` Disabled.
- **Modules:** `vfio-pci` and `vfio_iommu_type1` are built for 7.3.6-3-cachyos. `/dev/vfio/vfio` and
  `/dev/vhost-vsock` are 0666. Looking Glass's `kvmfr` module is not installed.
- **ocstab's module:** `gpu_unlock` is a DKMS "Ampere pre-driver hardware unlock". It is loaded, and GRUB passes it
  `gpu_unlock.targets=0000:01:00.0 gpu_unlock.ad103_experimental=1`.
  `/etc/mkinitcpio.conf.d/zz-gpu-unlock.conf` puts it in the initramfs right before `nvidia`, which `10-chwd.conf`
  adds.

**Binding needs a reboot.** `nvidia` is in the initramfs, and `nvidia_drm` is in use (8 references), so the card
cannot be unbound live without tearing it from under the desktop session. The script below makes `vfio-pci` claim
both functions first at the next boot. Notes on the script:
- the initramfs order becomes `vfio_pci vfio vfio_iommu_type1 gpu_unlock nvidia nvidia_modeset nvidia_uvm
  nvidia_drm`;
- a udev rule gives the VM runner `/dev/vfio/13`;
- a limits.d line lets it pin 32 GiB of guest memory;
- `--undo` removes every file it wrote.

**Decisions for the User before binding:**
- **ocstab's `gpu_unlock` names this card.** With `vfio-pci` bound first, what the "pre-driver unlock" does to a card
  that vfio owns, or that a guest is driving, is unknown. And FLR at each VM start would probably undo any unlock
  anyway. The script leaves GRUB alone unless `DROP_GPU_UNLOCK_TARGET=1` is set. ocstab's tuning of this card and a VM
  lease of it exclude each other.
- **Timing:** the reboot interrupts ocstab's OCSTAB-10 logger, which runs until 2026-12-02 07:10 EST.
- **The host loses the 4070.** Anything on the host desktop that uses it (sapi's current Stellaris under Proton, and
  mefp's game if it uses it) falls back to the Radeon 610M. So bind when sapi moves into its VM, not before.
- **Which account runs project VMs** (`VMUSER`; the script defaults to switchyard-agent, for the spike's test).

**How the User sees and drives the game (a decision, none of it tried):**
- **A monitor on the 4070's own output, with its own input.** No software, the lowest latency, a second screen or an
  input switch.
- **Streaming from the guest:** Sunshine in the VM (NVENC on the 4070), Moonlight on the host desktop. The stream is
  on the same machine, and it works headless with a virtual display or a dummy plug.
- **Looking Glass.** It needs the `kvmfr` module on the host (not installed) and a capture application in the guest.
  Whether its capture works for a Linux guest running Proton was not checked.

**Proton/Steam under passthrough: not tried.** The guest runs its own `nvidia` driver (Arch's), and Steam needs the
User's sign-in in the VM.

**Test plan once the card is bound** (one VM, run by `VMUSER`):
1. Boot an OVMF guest (`edk2-ovmf` is installed) with `-device vfio-pci,host=01:00.0,multifunction=on -device
   vfio-pci,host=01:00.1`.
2. Install `nvidia` in the guest. Record `nvidia-smi` and a Vulkan workload.
3. Restart the guest five times, and once kill qemu outright. Each time, `nvidia-smi` must still work in the next
   boot, and `readlink /sys/bus/pci/devices/0000:01:00.0/driver` must stay `vfio-pci` on the host.
4. Stream a session with Sunshine/Moonlight and measure input-to-photon roughly. Start the Steam client; a Proton
   game needs the User's login.
5. Power off, and check the host's view of the card.

### The operator script (the User runs it; ops does not)

```bash
#!/bin/bash
# SYRD-901 operator step (the User runs it; ops does not). Gives the RTX 4070 (IOMMU group 13: 01:00.0 VGA 10de:2786
# and 01:00.1 audio 10de:22bc) to vfio-pci from the next boot, so one VM can lease it. The Radeon 610M keeps the
# display. Nothing changes until the reboot; --undo removes every file this writes (then reboot again).
#
#   SHELL=/bin/bash pkexec bash syrd-901-bind-4070-vfio.sh            # bind at next boot
#   SHELL=/bin/bash pkexec bash syrd-901-bind-4070-vfio.sh --undo     # give it back to nvidia at next boot
#
# Optional: DROP_GPU_UNLOCK_TARGET=1 also removes "gpu_unlock.targets=0000:01:00.0 gpu_unlock.ad103_experimental=1"
# from GRUB_CMDLINE_LINUX_DEFAULT (ocstab's tuning of this card; a backup of /etc/default/grub is kept). Without it the
# GRUB line is untouched and gpu_unlock still names the card.
# VMUSER (default switchyard-agent) is the account allowed to open /dev/vfio/13 and lock guest memory.
set -euo pipefail
GPU=0000:01:00.0 AUD=0000:01:00.1 IDS=10de:2786,10de:22bc VMUSER=${VMUSER:-switchyard-agent}
MP=/etc/modprobe.d/vfio-4070.conf
MK=/etc/mkinitcpio.conf.d/zz-vfio-4070.conf
UD=/etc/udev/rules.d/60-vfio-4070.rules
LM=/etc/security/limits.d/60-vfio-4070.conf
[[ $(id -u) == 0 ]] || { echo "run as root (pkexec)" >&2; exit 1; }

if [[ ${1:-} == --undo ]]; then
    rm -fv "$MP" "$MK" "$UD" "$LM"
    mkinitcpio -P
    udevadm control --reload
    echo "undone: reboot, and the 4070 is nvidia's again"
    exit 0
fi

# Preflight: the card and its group are what this was written for, and nothing of ours is there yet.
[[ "$(cat /sys/bus/pci/devices/$GPU/vendor):$(cat /sys/bus/pci/devices/$GPU/device)" == 0x10de:0x2786 ]] ||
    { echo "$GPU is not the RTX 4070 (10de:2786); refusing" >&2; exit 1; }
group=$(basename "$(readlink /sys/bus/pci/devices/$GPU/iommu_group)")
members=$(ls /sys/bus/pci/devices/$GPU/iommu_group/devices | sort | tr '\n' ' ')
[[ $members == "$GPU $AUD " ]] || { echo "IOMMU group $group holds [$members], not just the 4070; refusing" >&2; exit 1; }
for f in "$MP" "$MK" "$UD" "$LM"; do [[ ! -e $f ]] || { echo "$f already exists; refusing" >&2; exit 1; }; done
id "$VMUSER" >/dev/null

cat > "$MP" <<EOF
# SYRD-901: the RTX 4070 and its audio function go to vfio-pci, before gpu_unlock, nvidia and snd_hda_intel.
options vfio-pci ids=$IDS disable_vga=1
softdep nvidia pre: vfio-pci
softdep gpu_unlock pre: vfio-pci
softdep snd_hda_intel pre: vfio-pci
EOF
cat > "$MK" <<'EOF'
# SYRD-901: vfio-pci loads first in the initramfs, ahead of gpu_unlock and nvidia (10-chwd.conf, zz-gpu-unlock.conf).
MODULES=(vfio_pci vfio vfio_iommu_type1 "${MODULES[@]}")
EOF
cat > "$UD" <<EOF
# SYRD-901: the VM runner may open the 4070's IOMMU group.
SUBSYSTEM=="vfio", KERNEL=="$group", OWNER="$VMUSER", MODE="0600"
EOF
cat > "$LM" <<EOF
# SYRD-901: a passthrough guest's memory is pinned; allow up to 32 GiB.
$VMUSER soft memlock 33554432
$VMUSER hard memlock 33554432
EOF

if [[ ${DROP_GPU_UNLOCK_TARGET:-0} == 1 ]]; then
    cp -a /etc/default/grub "/etc/default/grub.pre-syrd901-$(date +%Y%m%dT%H%M%S)"
    sed -i 's/ gpu_unlock\.targets=0000:01:00\.0 gpu_unlock\.ad103_experimental=1//' /etc/default/grub
    grub-mkconfig -o /boot/grub/grub.cfg
fi

mkinitcpio -P
udevadm control --reload
echo
echo "Done. Reboot, then check (no root needed):"
echo "  readlink /sys/bus/pci/devices/$GPU/driver /sys/bus/pci/devices/$AUD/driver   # both .../vfio-pci"
echo "  ls -l /dev/vfio/$group                                                      # owned by $VMUSER"
echo "  su - $VMUSER -c 'ulimit -l'                                                 # 33554432"
grep -q 'gpu_unlock.targets=0000:01:00.0' /etc/default/grub &&
    echo "Note: GRUB still passes gpu_unlock.targets=0000:01:00.0 (ocstab's tuning of this card)."
exit 0
```

`bash -n` passes. It was not run. The initramfs order was read from the drop-ins as they stand (`zz-vfio-4070.conf`
sorts after `zz-gpu-unlock.conf` and prepends to its result).

## 5. Migrating an account tenant into a VM (measured)

The procedure, as run from `src` to `dst` (both at release 17f3ee55):

1. **Same release in the VM:** `./install` of the same commit.
2. **The same account in the VM, made by hand:**
   ```
   groupadd -g 1001 mig-agent
   useradd -u 1001 -g 1001 -m -d /home/mig-agent -s /bin/bash mig-agent
   loginctl enable-linger mig-agent
   ```
   `switchyard new` refuses an existing account without linger ("refuses to modify an existing owner user"), and asks
   before reusing one. `--allow-existing-owner-user` answers that question.
3. **Root-side state from the product itself:** `sudo switchyard new --from <the tenant's project artifact> --yes
   --headless --allow-existing-owner-user ...` (20.5 s). It makes the board database and roles, the units, sudoers,
   polkit rules, the registry entry and `/srv/<slug>`, and says "using existing user mig-agent (not modifying)".
4. **Stop both sides:** `switchyard stop mig` on the source (1.2 s) and in the VM. Only systemd, sd-pam and
   dbus-broker remained under the account.
5. **The board:** `sudo -u postgres pg_dump -Fc mig_ticket_board` took 0.09 s, making a 3.4 MB dump from a 28 MB
   database. In the VM, `pg_restore --clean --if-exists -d mig_ticket_board` took 0.98 s, rc 0. After it:
   - tickets 0→1 and comments 0→1, with MIG-1's title intact;
   - `schema_migrations` 234 on both sides.
6. **Files:** `rsync -aHAX --numeric-ids --delete` of `/home/mig-agent/` and `/srv/mig/`, VM to VM over ssh with
   `--rsync-path='sudo rsync'`, 54 MiB and 2,955 entries.
   - **Verified identical:** the sorted `owner:group mode path` list (sha256 `d90ec31f…`) and the content hash of every
     file (`b966cd0d…`) match on both machines.
   - **A second pass**, as a final sync would be, moved the 178 changed entries in 0.13 s.
7. **Start in the VM:** `switchyard start mig` took 7.4 s and started the board, the listener and 6 panes.

**Checked after the move, in the VM:**
- **A role write:** the migrated Director pane wrote a comment on MIG-1 and created MIG-2.
- **Deliveries:** the listener delivered MIG-2's routing to `mig-app:0.0` (log line "Delivered queued notification 9
  for MIG-2 to mig-app:0.0"). It also delivered a requeue of MIG-1 to `main`. That is the product's own "queued
  notice(s) again for providers replaced since delivery", because the panes started fresh, the same as on a host
  restart.
- **The board read from the host** through a forwarded port (section 1).

**What the migration has to carry:**
- **Outside the home:** `/srv/<slug>` (the project repository: `config_path` is `/srv/mig/.switchyard/provision/mig.json`).
- **Made by the product's provisioning, not copied:** root's registry `/etc/switchyard/projects/<slug>.json`, the
  board units, sudoers (`49-<slug>-tenant-control`, `<slug>-ticket-board`), the polkit rules
  (`49-<slug>-tenant-upgrade.rules`, `49-<slug>-ticket-board-deploy.rules`) and the database access lines.
- **The uid and gid,** because rsync keeps numeric ids. This tenant had no role accounts. A tenant with role accounts
  or a roles group (`syrd-roles` is gid 941 here) needs those made with the same ids too.
- **The host account stays as the rollback:** stopped, not removed. `switchyard start <slug>` on the host brings it
  back as it was at the copy.

**Not covered by this run:**
- **Report links:** see section 1.
- **A tenant's subuid range:** none were in use.
- **The size of a real tenant:** syrd's home is 132 GiB (section 3). Copy while it runs, then a final pass while
  stopped.

## 6. Session resume after the copy (measured, the User's acceptance check)

A probe (`rp.py`) ran each real CLI as the tenant account, in its real home, in a network namespace with loopback
only. The release's offline fakes (`tests/fixtures/syrd756_probe/fake_models.py`, `agy_mitm.py`) stood in for the
model, so no model was called.

**On `src`:**
- it wrote a fake sign-in where each CLI keeps one;
- it sent "PROBE-FIRST remember the word heron" from `/home/mig-agent/mig-worktrees/main`;
- it quit and recorded the session id.

**On `dst`, after the copy:** it wrote nothing, started the CLI's resume command with that id, sent "PROBE-SECOND …",
and read what reached the model.

| CLI | Resume command (as `role_command.py`) | Session store copied | History drawn | The resumed request held the old turn |
|---|---|---|---|---|
| Claude Code | `claude --resume 93886a96-…` | `.claude/projects/-home-mig-agent-mig-worktrees-main/<id>.jsonl` | yes | yes: `[PROBE-FIRST, PROBE-SECOND]` |
| Codex | `codex resume 01a222dd-…` | `.codex/sessions/2026/11/28/rollout-…-<id>.jsonl` | yes | yes: `[PROBE-FIRST, …, PROBE-SECOND]` |
| Hermes | `hermes --resume 20261128_160512_cf64da` | `$HERMES_HOME/state.db` ("Resumed session … (1 user message)") | yes | yes: `[PROBE-FIRST, PROBE-SECOND]` |
| agy | `agy --conversation=dc8235cc-…` | `.gemini/antigravity-cli/conversations/<id>.db` | yes | yes: `[PROBE-FIRST, PROBE-REPLY, PROBE-SECOND]` |

**What carried over:**
- **The session stores,** keyed by the home path and the absolute working directory (Claude Code's project folder is
  the cwd with `/` replaced by `-`), resumed on another machine.
- **Each copied sign-in file was accepted** on a different hostname and machine-id: Claude Code's
  `.credentials.json`, agy's `antigravity-oauth-token`, Codex's provider config, and Hermes's config.
- **The launcher's recorded role session ids** carried too. On `start`, the launcher looked up exactly the ids the
  source had recorded, e.g. `905b4dca-…` for `main`, at `/home/mig-agent/.codex/sessions/**/*-<id>.jsonl`.
  The kit's stand-in codex keeps no session files, so it fell back to fresh sessions: "recorded codex session … is
  not present …; starting fresh". With a real CLI, that file is what the copy brings (the table above).

**What was not measured:**
- **Real sign-ins:** they would use the User's accounts.
- **Codex's ChatGPT login** (`auth.json`), as opposed to its provider config.
- **Refresh-token rotation.** If a provider rotates refresh tokens, the copy and the original cannot both stay signed
  in: whichever refreshes first leaves the other stale. The host account must therefore stay stopped once the VM runs,
  and a rollback after the VM has refreshed may need a new sign-in on the host.

**Nothing tied to the machine was found.** The repo's resume path reads no hostname or machine-id; it reads only
process start times (`pane_activity_gate.py`).

Two probe defects were found and fixed on the way. Neither was the migration:
- the first Hermes turn was quit before Hermes saved it;
- the first Codex check read Codex's title-generation request instead of the conversation.

The same probe on `src` itself showed both.

## Findings about the kit along the way

- **A wrapper's signals kill a VM.** `boot` run under `switchyard-bounded` lost its VM when the wrapper ended: the
  wrapper signals every process under it, the supervisor included. The supervisor died of `KeyboardInterrupt` in
  `time.sleep` without cleaning up: qemu followed through its parent-death signal, and the overlay and keys were left
  for `down` to remove. Run `boot` outside the wrapper (T9).
- **A long `--state-dir` makes qemu refuse to start.** The QMP socket path went over 108 bytes, qemu exited 1 ("UNIX
  socket path … is too long"), and `boot` said only "qemu ended during boot". `boot` could refuse such a state
  directory up front, with the reason (T9).

## Proposed implementation tickets

Each ticket names its acceptance check. T1-T4 and T7 are the smallest set that moves a GPU-less project, sapi minus
its game, into a VM. T8 adds the GPU.

| # | Ticket | Acceptance check |
|---|---|---|
| T1 | **Project VM runner:** a root-free command that makes, starts and stops a project VM. A supervised qemu runs as a service of the VM runner account (from the kit's supervisor), with no lifetime, virtio-balloon free-page reporting, the board's port forwarded to the host's 127.0.0.1, and an ssh host key pinned as in the kit. | A VM project starts at boot and stops cleanly; host RSS falls back after the guest frees memory, as in section 3; the board answers on the host at its own port. |
| T2 | **Host panes for a VM project:** `switchyard <slug>` on the host opens the same Konsole windows, and each tab ssh-es into the VM (`-tt -o ObscureKeystrokeTiming=no`) and runs the display attach there. | The windows open on the User's desktop; keystroke echo median under 2 ms with the section 2 probe; the Director display recovers after a VM restart. |
| T3 | **The board from the host:** the forwarded port is the same number, so the board page, its confirmations and the tailnet proxy work. | A board confirmation succeeds from the host's browser; the tailnet User reaches the VM board. |
| T4 | **Reports across the boundary:** a registry entry for a VM tenant names a reachable parent URL, and the report token is delivered without root reading across filesystems (for example an exported token file the User carries in). | A VM tenant files a report to syrd's board on the host and receives the close notice. |
| T5 | **Ctrl-V into a VM pane:** the relay copies the image into the VM over the tab's ssh and types the VM's path. `paste-image` does the same. | An image pasted with Ctrl-V in a VM project's tab reaches the role as a readable file. |
| T6 | **Sign-in in a VM:** Codex uses `codex login --device-auth` in a VM project, or the tab forwards 1455 during sign-in. The other CLIs need nothing. | `switchyard new` inside a VM completes all four sign-ins with the User's browser on the host. |
| T7 | **`migrate-to-vm`:** scripts section 5. It checks the release matches; makes the account and groups with the same ids and linger; provisions with `--allow-existing-owner-user`; does a live rsync, then stop, dump, restore, a final rsync and start; and keeps the host account stopped as the rollback, with a documented way back. | The `rp.py` resume check passes for every CLI the tenant uses; board counts and `schema_migrations` match; a role write and a delivery work; rollback to the host account works. |
| T8 | **GPU lease** (after the User binds the card): run section 4's test plan; the VM runner gives group 13 to at most one VM, with OVMF and pinned memory; choose the display path. | Five restarts and one hard kill each come back with a working `nvidia-smi` in the guest; a Proton game runs, seen through the chosen display path. |
| T9 | **Kit hardening:** the supervisor cleans up on SIGINT/SIGTERM from a wrapper; `boot` refuses a state directory whose QMP socket path would pass 107 bytes. | Both cases have a refusal-suite check. |

## Decisions for the User

1. **Where the board lives:** in the VM with its own Postgres (recommended, section 1), or host Postgres over TCP
   with passwords.
2. **When to bind the 4070.** It needs a reboot (ocstab's OCSTAB-10 logger runs until 2026-12-02 07:10 EST), a
   decision on `gpu_unlock.targets`, and the host desktop giving up the 4070 from then on.
3. **How to see the game:** a monitor on the 4070, Sunshine/Moonlight, or Looking Glass.
4. **Which host account runs project VMs** (and so owns `/dev/vfio/13`).
5. **How long the host account stays as the rollback** after the VM is accepted.
