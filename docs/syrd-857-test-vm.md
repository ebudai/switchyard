# SYRD-857: a disposable VM for reviewing a release as production runs it

Audit, and the Director at Final Sign-Off, install a candidate in a throwaway
KVM VM before they sign when it changes installation, upgrades, project
provisioning or a database migration; Audit also does when it names a risk only
an installed host would show. Other work is installed once per batch of tickets,
on main ([testing in batches](onboarding/switchyard-director-guide.md#testing-in-batches)).
Each time the candidate is used the way production does: the real
`./install`, a tenant from `switchyard new`, the real board and listener, every
affected `--dry-run`, and the listener's own record of what it delivered. The
kit is `tests/vm_kit/`.

## Using it

From a checkout that holds the candidate (as yourself, never root):

```sh
tests/vm_kit/vm_kit.py check --commit <candidate> --keep-logs <dir>
```

`check` boots a fresh VM, installs the commit, and creates the tenant `vmt`.
Then it requires three things:
- the tenant's board runs a declared workflow;
- `research-stage enable --dry-run` passes from the Director's pane;
- the listener delivers a ticket routed to `main` into `main`'s pane, as its
  log says (`Delivered queued notification ... to vmt-main:0.0`).

It copies the logs out and powers the VM off. It took about two to three
minutes in the recorded runs, plus the image download the first time.

For any other affected `--dry-run`, use a VM of your own:

```sh
tests/vm_kit/vm_kit.py boot review1
tests/vm_kit/vm_kit.py install review1 --commit <candidate>
tests/vm_kit/vm_kit.py tenant review1 vmt
tests/vm_kit/vm_kit.py run review1 --role vmt/director -- switchyard plan-gate enable --dry-run --owner main
tests/vm_kit/vm_kit.py deliveries review1 vmt
tests/vm_kit/vm_kit.py logs review1 <dir>
tests/vm_kit/vm_kit.py down review1
```

`run` also takes `--root` and `--as <account>`. `list` shows the VMs and how
long each has left. The first run downloads the Arch cloud image and checks it
against the mirror's published SHA-256 (`fetch-image` does just that).

## A project moved into its own VM and back (SYRD-1145)

```sh
tests/vm_kit/vm_kit.py check-move --commit <candidate> --keep-logs <dir>
```

**When to run it:**
- for a candidate that changes how projects move or how their VMs run:
  `scripts/switchyard-project-vm-migrate`, `vm_migrate_acl.py`, `tenant_placement.py`,
  `project_vm*.py`, `vm_placement.py`, `vm_root_grant.py`, or what `switchyard start` and
  `stop` do;
- in each batch check, beside `check`, so also before each release.

Allow 10 to 30 minutes, depending on the host's load (28 minutes with it above 100), with both
prepared images (below) already built. Building one adds about 5 minutes. Most of the time is the
moves themselves: each carries the board's tables over some 180 ssh connections. The waits only
catch a hang, and the VM's lifetime is three hours here.

The kit VM plays the host, and the project's VM is nested in it. Everything is the release's
own: `./install` in both, `switchyard new`, `switchyard-project-vm create` and
`switchyard-project-vm-migrate`. The tenant has a bare origin on the host. The steps, and what
each one requires:
1. **`to-vm`, then a commit pushed in the VM.** The project runs in its VM, and
   `switchyard-origin-<slug>.service` serves the origin. The host's git reads the new commit by
   the origin's own path, while the copy on the host's disk does not have it.
2. **Two `to-host` runs that fail after the origin's daemon was stopped.** In the first the host's
   Postgres is down, so the board's rows cannot come back. In the second the owner's user
   manager is masked, so unlocking the host copy fails halfway. After each one the VM copy runs,
   the VM serves the origin (a further commit pushed there is read on the host), and the host
   copy is archived. A `to-host` that fails for any other reason, or before the daemon
   was stopped, ends the run, with what it said.
3. **`to-host` to the end.** The project runs on the host. Its origin there has the commit
   from step 1 and the last one pushed, git is no longer redirected, and a push on the host works.
   The VM copy is archived and serves nothing.

On each side the Director also makes a ticket from its live pane and the listener delivers it, and the
ticket made in the VM is on the host's board afterwards. A ticket made while a notice is being typed
can pass the client's 10-second limit and land later (SYRD-1149). The check then says so, waits for that
ticket and does not make another.

`--keep-logs` keeps the output of every move, each state as it was read from both sides, and
the logs of both VMs, of a failed run too. Like `check`, it always ends with `down`, and the
nested VM goes with the kit VM.

What it does not cover: a repository inside its owner's home, a project with no origin or a network
one, real CLIs resuming their conversations, a second `to-vm`, and a hostile guest (SYRD-912's
own proof did the last three).

## Prepared images for nested proofs (SYRD-927)

A nested proof (a kit VM playing the host, a project VM inside it) spent
about 30 minutes on setup before its first real step, every run. Most of it was
the same each time: packages and the agent CLIs, in both VMs. The kit now
builds those once and caches them as **prepared images**:

```sh
tests/vm_kit/vm_kit.py prepare outer        # print the current image's path, building it if needed
tests/vm_kit/vm_kit.py prepare guest
tests/vm_kit/vm_kit.py boot host1 --prepared outer
tests/vm_kit/vm_kit.py images               # current or stale, size, when built, the CLIs in each
tests/vm_kit/vm_kit.py remove-image --stale # or by name, or --all
```

- **What each one is:**
  - `outer` is the Arch cloud image plus `./install`'s prerequisites,
    `qemu-base`, `libisoburn`, `rsync`, `libcap`, `oniguruma`, `passt` and
    `nftables`, and the agent CLIs.
  - `guest` is the image a project VM is created from
    (`switchyard-project-vm create --image`). It holds the same prerequisites,
    `rsync`, `libcap`, `oniguruma` and the CLIs, on an 8 GiB disk, so any
    `--disk-gib` the runner takes fits.
  - `check --prepared outer` and `boot --prepared KIND` start from them.
- **The CLIs are this host's.** They are packed from the host's installed
  files: what `pacman -Ql` lists for `claude-code`, `antigravity-cli` and
  `openai-codex`, plus Hermes's own tree (`/opt/hermes` and its launcher).
  - Only paths under `/usr` and `/opt` are packed, owned by root, so no home,
    `/etc` or `/var` file can be. A link is packed as a link and never
    followed, so nothing outside can enter under an `/opt` name.
  - A CLI the host lacks is left out, and `prepare` says so.
- **Keyed by their inputs.** The key is a hash of everything the image is made
  from:
  - the base image's SHA-256;
  - the package list;
  - each CLI's version (its pacman version, or a hash of Hermes's tree);
  - the disk it is built on;
  - the recipe itself.

  A changed input gives a new key. A run never uses a stale image: `boot
  --prepared` builds the current one first. One build runs at a time per
  kind, and a second run waits for it.
- **Per run, nothing else changes.** The release is still installed from the
  commit under test, and the tenant is still made fresh. On a prepared image,
  `install` skips the package sync (`pacman -S --needed`, not `-Syu`), because
  its packages are already in, as of the day it was built.
- **An image ages.** Its package database is from the day it was built
  (`images` says how many days ago). Nothing new can be installed from it
  once the mirrors have moved on: a package a proof adds to an old image fails
  to download. `prepare KIND --rebuild` builds it again from today's mirrors.
- **Removing respects a build.** `remove-image` leaves a kind alone while a
  build of it is running, and says so. That build's `.part` and `.overlay` are
  its own. It holds the other kinds' build locks while it removes, so no build
  of theirs starts meanwhile. `images` lists a running build's files as
  "being built", and a dead build's as "incomplete".
- **Where they live.** They are kept in the kit's cache,
  `$XDG_CACHE_HOME/switchyard-test-vm/images/prepared`, whatever `--state-dir`
  a run uses, and never in the repository.

**How an image is built.**
1. A VM boots from the verified base image. The packages are installed, with
   their downloads kept in tmpfs, and the CLIs' tar is unpacked from tmpfs.
2. As root, the build removes what made it that VM:
   - the kit's marker, the ssh host keys, the hostname and cloud-init's
     state, logs and machine id;
   - the journal (journald is moved to `/run` first, so the power-off writes
     nothing to the disk) and the package cache;
   - the `operator` account.
3. It trims the free space (the kit's disks pass trims through) and powers
   itself off. Only a disk from a VM that powered itself off is kept. It is
   flattened into one compressed qcow2.

**How it is checked before it is kept.**
1. The image boots with a fresh seed. It must carry its key in
   `/etc/switchyard-test-vm-prepared`, keep no journal but this boot's own,
   have every package, and every CLI must answer `--version`.
2. Every file on its disk (each name, link target and content) and its whole
   raw disk (what deleted files left) are searched for:
   - every token in this account's credential files (Claude, Codex,
     Antigravity, Hermes, gh, git, netrc) and ssh private keys;
   - the home directory of every account on the host;
   - the build VM's own keys.
3. Any hit refuses the image, naming only what kind of thing it found and
   where, never the thing.

## Every VM is bounded

- **A supervisor owns each VM.** `boot` starts it in a session of its own, and
  qemu runs as its child. qemu gets a parent-death signal, so it never outlives
  the supervisor.
- **Each VM has a lifetime,** one hour by default, three for `check-move` (`--lifetime`). A VM with
  none is refused. At the lifetime, the supervisor presses the virtual power
  button, gives the guest 90 seconds, then stops qemu.
- **Cleanup does not depend on how qemu ended.** Either way, the supervisor
  removes the overlay, the seed and the VM's keys.
- **A signal ends the VM at once.** SIGINT or SIGTERM to the supervisor kills
  qemu straight away, and the supervisor cleans up in well under a second. That
  matters when a wrapper ends: `switchyard-bounded` sends SIGINT, SIGTERM and
  then SIGKILL to everything its command left running, five seconds apart. A
  VM booted under it is gone by the SIGKILL, directory and all, so `list` shows
  nothing. A signal during the lifetime powerdown, while the guest has its 90
  seconds, cuts that wait short the same way. Only when `down` is the one
  signalling does the supervisor leave the directory, for `down` to prove the
  VM gone and report it. If a wrapper's signal removes the directory just as
  `down` is about to mark its own request, `down` sends nothing, waits for the
  supervisor to finish, and says the VM is gone.
- **The state directory must be short.** Each VM's QMP socket sits in it.
  qemu (11.1.3, measured) binds a path of up to 108 bytes, but the kit's own
  QMP client is Python's socket module, which refuses a path with no room left
  for the terminating NUL ("AF_UNIX path too long" from 108 bytes on). So
  `boot` refuses a path over 107 bytes, counted in bytes, not characters (an
  `é` is two). It does so up front, naming the path, its byte length and the
  limit, before anything is made or started. Note that `--state-dir` resolves symlinks, so a short link to a long
  directory does not help.
- **`down` proves the VM is gone.** It powers the guest off, presses the button
  if that fails, and then stops the supervisor. Then it checks that neither
  process it started (the supervisor and qemu) still runs, each confirmed by
  the pid it recorded and its command line, and that the overlay is gone, and
  says both.
- **`check` always ends with `down`** for a VM it created: pass or fail, and
  also when qemu ends or ssh never answers during boot. A boot that fails
  before its supervisor starts (an image `qemu-img` cannot use, no tool to
  build the seed) removes the directory it made, keys and all, and its own
  error is the one reported. A cleanup that fails is reported as well, never
  instead. `down` also removes a VM directory that recorded nothing, and
  `list` shows one as incomplete. It never takes down a
  VM of the same name that was there before it: it refuses that name, and
  `boot` creates a VM's directory atomically, so two runs cannot share one.

## The first-boot seed (SYRD-1269)

The seed is a read-only virtio disk labelled `cidata`, not a CD. cloud-init
looks for it very early, just after the initramfs hands over to the root
filesystem, and switches itself off for that boot when it is not there. A guest
that does that has the default host name, host keys of its own and no
`operator` account.

- **The cause.** A CD's driver (`sr_mod`) is loaded on its own, after the ATA
  ports have been probed. On a loaded host that probe was often late, the
  initramfs handed over first, and the CD appeared only 10 to 27 seconds into
  the boot, after cloud-init had looked. The seed now sits on the root disk's
  own driver, so it is there whenever the root is.
- **Making it happen.** In a booted guest, add `blacklist sr_mod` to a file in
  `/etc/modprobe.d`, run `mkinitcpio -P`, remove the file and run the image's
  clean-up (`prepared.FINALIZE`). Booting that disk with the seed attached as
  `media=cdrom` then loses the seed every time.
- **When it happens anyway.** `boot` watches the serial console. A login prompt
  with no line from cloud-init means the guest came up without its seed: `boot`
  powers it off and says so at once, without waiting out the 300 seconds. It
  does not try again.
- **The console is kept.** When a VM does not come up, its `serial.log` is
  copied to `consoles/<name>.serial.log` in the state directory, and the error
  names that file.

A project VM (`switchyard-project-vm`) attaches its seed the same way, so its
first boot cannot miss it either.

**Effect on the host.** The kit refuses to run as root, and never uses sudo on
the host. It changes nothing on the host except its own directory
(`$XDG_CACHE_HOME/switchyard-test-vm`, or `--state-dir`). It looks at no other
process on the host, and signals only a VM's own supervisor (the supervisor
stops its own qemu), so it cannot reach another VM. Inside the VM it is root,
with no live tenant to reach.

**Only the VM gets the kit's files.** `boot` picks a free loopback port for the
guest's ssh, but another local account could bind it first. So the kit makes
the guest's ssh host key on the host, seeds it through cloud-init (the guest
generates none of its own), and pins it in a `known_hosts` in the VM's 0700
directory. ssh and scp read no ssh config (`-F /dev/null`) and run with
`StrictHostKeyChecking=yes` against that file alone. A server showing any other key is refused before anything is sent.

## Past sign-in, offline: stand-in CLIs, not a flag

`switchyard new` stops at step 4/5 until each provider says it is signed in
and each worktree is trusted. The kit installs a stand-in `codex`
(`tests/vm_kit/standins/codex`) in the VM, and its tenants run every role on
it. The stand-in:
- reports itself signed in;
- trusts a folder it is opened in, the way Codex records a "yes" to its trust
  prompt;
- stays the pane's foreground process;
- fires the hooks Switchyard installs in `~/.codex/hooks.json`, as Codex does:
  SessionStart once, then UserPromptSubmit and Stop around every line it
  reads. So the board sees the pane go busy and idle, and the listener's
  deliveries are real.

`switchyard new` is unchanged: the whole run, measured at about 30 s, needs no
terminal and no network. A design artifact (`--from`) settles every question,
and the kit also passes the declared workflow (below).

**Why not a test-tenant flag?** A flag would put a test-only branch into the
product, past the one step that proves a provider can serve a pane, and every
real tenant would carry it. A stand-in leaves the product's path untouched,
so the review exercises exactly the code a real tenant runs.

**Why a stand-in cannot be used by accident on a real tenant:**
- **It is never installed on a host.** It lives under `tests/`, and only the
  kit copies it, into a VM it booted. A release does carry `tests/`, but never
  on any PATH.
- **It refuses to run without the kit's marker.** It needs `/etc/switchyard-test-vm`
  to be a regular file, owned by root, holding exactly the kit's text. It opens
  the path once, without following a link (or waiting on a FIFO), and makes
  every check on that open file. Only the kit's first-boot seed writes that
  file. Anywhere else it exits 3, says it is not a review VM,
  and records nothing: no sign-in, no trust, no config. A suite checks that
  on the host where the suites run.
- **`role_run.py` refuses the same way,** with the same check.

## Running a command as a role

The board accepts a role's write only from that role's live pane: from a process
in the pane's own process tree. A command run with the pane's environment from
anywhere else is refused ("local board writes must come from a live launcher
pane"). So `run --role <slug>/<role>` has `role_run.py` type the command into
the pane as a `!` line, as a CLI's shell escape takes one, and the stand-in runs
it as its own child. Its output and exit status come back to the caller.

The line is typed in one step, after clearing whatever the pane's prompt held, so a notice the
listener is typing at that moment cannot land inside it. The stand-in draws no composer. A
notice that wraps in its pane is never seen whole, and the listener leaves it unsent: prove a delivery
with a notice shorter than the pane is wide.

## What the Director's attempt found

The Director's ad hoc run stopped at the sign-in step, and the tenant then
answered "no workflow configuration is active for this board". The stop was
not the cause. A tenant the kit took all the way through `switchyard new`,
every pane up, answered the same thing, with `/api/workflow` at
`{"revision": 0, "document": null}`.
- **The cause:** without `--workflow-config`, `switchyard new` seeded the legacy
  default workflow (`workflow_seed: default-project`) as table rows, and
  declared no document. A design artifact may not carry one either.
- **What the kit does:** it writes an artifact naming the shipped example
  workflow's roles, every one on the stand-in, and runs `switchyard new` with no
  `--workflow-config`. The board then runs the declared workflow `new` composes
  for that plan, as every new tenant's does.
- **Whether `switchyard new` should declare a workflow by default** was a
  product question for its own ticket. SYRD-860 settled it: `switchyard new`
  now declares the workflow its plan describes, so a tenant made without
  `--workflow-config` takes the composers at once. The kit now makes its tenant
  that way, so `check` proves the default
  ([SYRD-860](syrd-860-declared-by-default.md)).

## What it does not cover

- real providers, models or sign-in flows;
- a desktop, Konsole windows or screenshots (tenants are `--headless`, with
  the tmux viewer);
- distributions other than Arch.

The release smoke (docs/syrd-854-release-smoke.md) stays the quick check of
the release layout. The VM is the check of the whole install.

## Tests

- **`tests/vm_kit_refusals_test.py`** (no KVM, runs in the sweep sandbox):
  - the stand-in and the role runner refuse without the marker, and record
    nothing; each refuses a marker that is not root's, other text, a link and
    a FIFO, and accepts the kit's text owned as required;
  - with the marker, the stand-in signs in, trusts its folder, fires the hooks
    around each line, and runs a `!` line;
  - the kit's artifact and workflow load through the product's own
    validators;
  - names and lifetimes are refused;
  - the cloud-config seeds the host key made on the host and no other, and a
    real `sshd` on loopback is believed only when it shows that key: showing
    another, ssh and scp stop before sending anything;
  - `check` ends with `down` when a fake qemu dies during boot, and refuses,
    untouched, a VM of the same name that was already there;
  - an unusable `--image` or no ISO tool: the real cause is the error, no VM
    directory is left, and a re-run under the same name works; `down` and
    `list` handle a directory that recorded nothing;
  - with a fake qemu: a supervisor powers its VM off at its lifetime, `down`
    stops a running VM and proves it gone, and a supervisor killed outright
    takes its qemu with it;
  - a supervisor sent SIGINT or SIGTERM ends within the wrapper's five
    seconds, leaving no qemu, no directory and nothing in `list`. Replaying
    `switchyard-bounded`'s own signal sequence against a supervisor that a
    boot-like command left behind takes only the SIGINT. `down` still ends
    cleanly when such a signal removes the VM while it is waiting;
  - `boot` refuses a 108-byte QMP socket path before starting qemu or making
    anything, and accepts a 107-byte one. With an `é` in the state directory,
    a path of 107 characters but 108 bytes is refused, and one of 106
    characters and 107 bytes is accepted;
  - a signal during the lifetime powerdown (a fake qemu that answers QMP and
    ignores the power button) ends the VM within the wrapper's five seconds,
    leaving nothing; `down` still ends cleanly when the directory goes just
    before it marks its request.
- **`tests/vm_kit_prepared_test.py`** (no KVM, runs in the sweep sandbox):
  - an image's key changes with each input (the base image, a package, a
    CLI's version, Hermes's tree, a missing CLI, the disk size, the recipe,
    the kind) and not with the packages' order;
  - a directory link is packed as a link, and nothing behind it, inside the
    tree or out of it;
  - only package files under `/usr` and `/opt` are packed, owned by root, with
    nothing listed beside them, and `/etc`, `/home`, `/root`, `/var`, `..` and
    relative paths are refused by name;
  - a changed input builds the current image and never uses the stale one,
    as does an image without its record. `--rebuild` builds again, and three
    runs asking at once build it once. `images` shows each image's age, and
    `remove-image --stale` leaves exactly the current image. While a build of
    a kind runs, it leaves that kind's images and the build's files alone,
    says so, and still cleans the other kind, holding that kind's lock
    throughout so no build of it can start. `images` says "being built" for
    the running build's files and "incomplete" once no build holds the lock;
  - the build keeps only the disk of a VM that powered itself off after its
    clean-up. A failed recipe, a VM that did not power off and an image the
    check refused leave nothing, and the build VM is always taken down;
  - the search finds a token in a file, one across two reads, a home in a file
    name and a token in the raw disk past its holes. It says labels, never
    values. Another key of the same type (the image's own next host key)
    matches nothing;
  - the check refuses an image with the build VM's key in a file, a host home
    in its raw disk, another key's stamp, a journal carried from its build, a
    CLI that doesn't answer or a cut file stream, and always takes its VM
    down. The clean-up moves journald off the disk before removing the journal;
  - `install` on a prepared image runs `pacman -S --needed` with no sync, and
    `boot --prepared` makes its overlay on the current image.
- **`tests/vm_kit_move_test.py`** (no KVM): what `check-move` accepts and refuses. The script
  that reads a side runs over real git repositories; each state is refused for every
  single thing that is not as wanted; and over a model of both sides, a move that
  refuses as it did before SYRD-1108, undoes too little or loses the pushed commit ends the
  run, with the host mended, the logs kept and the VM taken down.
- **`tests/vm_kit_test.py`** (`sweep_requirements`: KVM and the network): the
  whole `check` on the tree's HEAD in a real VM, and nothing left behind.
