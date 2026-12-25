"""`switchyard <slug>` on the host for a project placed in its own VM: the usual window here, its roles there (SYRD-908).

A host tenant's window opens in two halves: the owner's launch brings the roles and display sessions up and hands back
the window's facts (`desktop_presentation`, schema v2), and the User's own process writes the Konsole layout and opens
it, each tab attaching to one display session through `switchyard-display-attach`. For a VM project the same two halves
meet across the VM boundary, and nothing of the tenant is on the host:

- **Which projects:** a bare `switchyard <slug>` for which the host has no tenant at all, but has the slug's VM status
  record, believed as SYRD-907 believes it (`board_identity._read_vm_record`: from root's /var/lib down, the record its
  directory's holder's -- the VM account root's setup gave it to). A host tenant of the same slug always wins.
- **The owner's half, in the VM:** `sudo -n -u <VM account> switchyard-project-vm pane <slug> present`, through the
  rule the host setup's `--desktop-user` installs. In the guest, the tenant's own `switchyard-tenant-control <slug>
  start` -- the launch a host window goes through -- brings everything up and publishes the window's facts, which come
  back here. When this command has a terminal it is passed through, so a sign-in in the VM can be answered; `start`
  and `restart` pass it the same way (SYRD-1080).
- **The User's half, here:** those facts are checked again (project, layout, slot count, every title as
  `desktop_presentation` checks them; the guest's pane program is not this host's and is never used), and the window
  is this host's own: its root-pinned `switchyard-pane-window` in every tab, running
  `sudo -n -u <VM account> switchyard-project-vm pane <slug> attach <slot>`, which ssh-es into the VM with keystroke
  timing obfuscation off and reattaches by itself after a VM restart (`project_vm_attach`).

**A tenant moved into its VM** (`tenant_placement.moved_to`, SYRD-999): `switchyard start|stop|restart <slug>` on the
host runs that verb there, through the same rule (`sudo -n -u <VM account> switchyard-project-vm pane <slug> <verb>`),
by the tenant's own control helper in the guest (`lifecycle`); nothing runs on the copy archived here. As a host
tenant's do for its User, a start opens the window (`open_windows`, whose launch is the start) and a stop closes it.
`switchyard recover-display <slug>` goes the same way (SYRD-1085): the helper there brings the Director back, and the
tab already attached to its display shows it.

**A shell in the VM** (`switchyard vm <slug> [-- COMMAND...]`, SYRD-1005, `shell_command`): the User's shell in
the slug's VM as its admin, or the one command after `--`, through the same rule
(`sudo -n -u <VM account> switchyard-project-vm pane <slug> shell [-- COMMAND...]`), whose runner checks the caller
against the VM's own record of its User and then runs its own `ssh` verb. Nothing runs for a slug with no VM record
believed here, or when sudo would ask this caller for a password; otherwise this process becomes that sudo, so the
terminal, Ctrl-C and the exit status are the VM's.

**A VM's system upgrade, or its restart** (`switchyard vm-upgrade|vm-restart <slug>`, SYRD-1009,
`maintenance_command`): the tenant stopped as `switchyard stop` stops it (`lifecycle`), the guest's full system upgrade
(`pane <slug> upgrade`; a failure starts the tenant again with no restart), the VM restarted and its guest waited for,
bounded (`pane <slug> reboot`), the tenant started and its window opened, and a summary: packages upgraded, the kernel
before and after, and for a VM holding the GPU lease what nvidia-smi says of the card. Each pane command is probed
first, so nothing is stopped for a caller sudo would ask for a password; `vm-restart` is the same without the upgrade.

Every tab names the project to its pane window, so Ctrl-V hands the clipboard's image across into the VM and types
its guest path there (`switchyard_pane_relay`, `paste_image.to_vm`, SYRD-910); text paste is keystrokes.
"""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from scripts.layout_modes import LAYOUT_MODE_SEPARATE, LAYOUT_MODE_VIEWER
from scripts.ticket_board import board_identity
from scripts.ticket_board.project_provision import SHARED_RELEASE_CURRENT

RUNNER = Path(SHARED_RELEASE_CURRENT) / "scripts" / "switchyard-project-vm"
PANE_PROGRAM = Path(SHARED_RELEASE_CURRENT) / "scripts" / "switchyard-pane-window"
#: The runner's status when booting the VM failed (port clash, GPU on loan, supervisor failure); it said why.
VM_START_FAILED = 74
#: The runner's status when the guest does not answer and nothing was run (project_vm_attach.VM_DOWN); it said why.
VM_DOWN = 75
#: The runner's status when a start would be refused and nothing was stopped (project_vm_attach.START_REFUSED).
START_REFUSED = 76


def vm_project(slug: str) -> str:
    """The VM account holding this slug's VM status record, believed as syrd's readers believe it; '' for none."""
    try:
        board_identity.unit_name(slug)
        path = board_identity.VM_STATUS_DIR / f"{slug}.json"
        text = board_identity._read_vm_record(path, owner_uid=board_identity.TRUSTED_OWNER_UID,
                                              anchor=board_identity.ANCHOR)
        record = json.loads(text)
        holder = os.stat(board_identity.VM_STATUS_DIR).st_uid
    except (board_identity.BoardIdentityError, OSError, ValueError):
        return ""
    if not isinstance(record, dict) or record.get("schema") != board_identity.VM_STATUS_SCHEMA \
            or record.get("slug") != slug:
        return ""
    try:
        return pwd.getpwuid(holder).pw_name
    except KeyError:
        return ""


def _users_terminal():
    """What a start in the VM reads: the User's terminal when this has one, so a sign-in there can be answered
    (SYRD-1080); else nothing."""
    return None if os.isatty(0) and os.isatty(2) else subprocess.DEVNULL


def validated_handoff(text: str, slug: str) -> tuple[dict[str, Any], str]:
    """The window's facts from the VM, or why they are refused: checked here, as the desktop half checks its own."""
    from scripts import team_launcher as launcher

    try:
        payload = json.loads(text)
    except ValueError:
        return {}, "the VM handed back no window"
    if not isinstance(payload, dict) or payload.get("schema") != launcher.PRESENTATION_HANDOFF_SCHEMA:
        return {}, "the VM's hand-off does not carry this schema"
    if payload.get("project") != slug:
        return {}, f"the VM's hand-off names {payload.get('project')!r} rather than {slug}"
    layout = payload.get("layout", LAYOUT_MODE_SEPARATE)
    if layout not in (LAYOUT_MODE_SEPARATE, LAYOUT_MODE_VIEWER):
        return {}, f"the VM's hand-off names an unknown layout {layout!r}"
    count = payload.get("slot_count")
    if type(count) is not int or not 1 <= count <= launcher.MAX_VISIBLE_PANES_PER_WINDOW:
        return {}, f"the VM's hand-off slot count {count!r} is out of range"
    titles = payload.get("slot_titles")
    if not isinstance(titles, list) or len(titles) != count:
        return {}, "the VM's hand-off does not title every slot"
    for title in titles:
        problem = launcher.presentation_title_problem(title)
        if problem:
            return {}, f"the VM's hand-off is refused: {problem}"
    return {"layout": layout, "slot_count": count, "slot_titles": [str(t) for t in titles]}, ""


def attach_argv(account: str, slug: str, slot: int | str) -> list[str]:
    return [os.environ.get("SWITCHYARD_SUDO_BIN", "sudo"), "-n", "-u", account, str(RUNNER), "pane", slug, "attach",
            str(slot)]


def showing(slug: str, uid: int, proc: Path = Path("/proc")) -> int:
    """How many of this account's tabs are attached to this VM project's panes now (SYRD-743: never a second window).

    Each tab's `switchyard-pane-window` runs as this account with the whole attach on its command line until the attach
    ends (then it execs an inert sleep); the sudo below it is root's in /proc, so each live tab counts once."""
    wanted = [str(RUNNER), "pane", slug, "attach"]
    found = 0
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            words = [w.decode("utf-8", "replace") for w in (entry / "cmdline").read_bytes().split(b"\0")]
        except OSError:
            continue
        if any(words[i:i + 4] == wanted for i in range(len(words))):
            found += 1
    return found


def lifecycle(slug: str, verb: str, *, discard: list[str] | tuple = (), power_vm: bool = True,
              run: Callable = subprocess.run, process_launcher: Callable | None = None,
              print_func: Callable[[str], None] = print) -> int:
    """`switchyard start|stop|restart|recover-display <slug>` for a tenant moved into its VM: the verb run there, its
    output passed on, its status returned. As the User through root's panes rule, or as root (`pkexec`), which needs no rule.

    SYRD-1028: `stop` (when `power_vm` is True) stops the tenant's panes and then powers the VM off (taking its board,
    UI, report relay and lanes offline, and disabling the VM unit at boot); `start` boots a stopped VM and waits for
    its board before starting the panes; `restart` (and `power_vm=False`, used by `vm-upgrade`/`vm-restart`) keeps the
    VM up and acts on panes only.

    For the User, as a host tenant's start and stop do through its bridge (command_crossing): a start opens the window
    -- `open_windows`, whose `present` is the start -- unless one is open already, whose tabs reattach by themselves;
    a stop closes it, after the VM ended its tabs' loops. Root has no desktop here: the verb alone, and its tabs end."""
    account = vm_project(slug)
    if not account:
        print_func(f"switchyard: {slug} was moved into its project VM, but this host holds no record of that VM it "
                   f"believes ({board_identity.VM_STATUS_DIR}/{slug}.json); nothing was run, and the archived copy here "
                   "stays stopped")
        return 1
    if discard:
        print_func(f"switchyard: {slug} runs in its VM; --discard-worktree-changes is for its worktrees there: run "
                   f"`switchyard start {slug} --discard-worktree-changes ...` in the VM. Nothing was run")
        return 2
    from scripts import team_launcher as launcher

    user = os.geteuid() != 0
    if user and verb in ("start", "restart") and not showing(slug, os.getuid()):
        if verb == "restart":
            code = _in_vm(slug, account, "stop-panes", run=run, print_func=print_func)
            if code != 0:
                return code
        return open_windows(slug, run=run, process_launcher=process_launcher, print_func=print_func)
    pane_verb = "stop-panes" if verb == "stop" and not power_vm else verb
    code = _in_vm(slug, account, pane_verb, run=run, print_func=print_func)
    if code == 0 and user and verb == "stop":
        return launcher.close_desktop_presentation(slug, caller=launcher.current_user_name(), print_func=print_func)
    if code == 0 and verb == "recover-display":
        print_func(f"switchyard: {slug}'s Director display was recovered"
                   + ("" if not user or showing(slug, os.getuid()) else
                      f"; no window of {slug} is open here: `switchyard {slug}` opens it"))
    return code


def _in_vm(slug: str, account: str, verb: str, *, run: Callable, print_func: Callable[[str], None]) -> int:
    if verb == "stop":
        print_func(f"switchyard: {slug} runs in its own VM; stopping its tenant and powering the VM off "
                   "(its board, UI, report relay and lanes are inside the VM and will go offline)")
    elif verb == "stop-panes":
        print_func(f"switchyard: {slug} runs in its own VM; stop there (keeping the VM running)")
    elif verb == "start":
        print_func(f"switchyard: {slug} runs in its own VM; starting its VM if stopped and starting the tenant there")
    else:
        print_func(f"switchyard: {slug} runs in its own VM; {verb} there")
    sys.stdout.flush()
    done = run([os.environ.get("SWITCHYARD_SUDO_BIN", "sudo"), "-n", "-u", account, str(RUNNER), "pane", slug, verb],
               stdin=_users_terminal() if verb in ("start", "restart") else subprocess.DEVNULL)
    if done.returncode == VM_START_FAILED:
        return 1
    if done.returncode == START_REFUSED:
        print_func(f"switchyard: {slug} was not stopped: its start would be refused, for the reasons above")
    elif done.returncode not in (0, VM_DOWN) and os.geteuid() != 0:
        why = _why(slug, account, verb, run=run, code=done.returncode)
        if why:
            print_func(f"switchyard: {slug}'s {verb} in its VM ended with status {done.returncode}. {why}")
    return done.returncode


def _why(slug: str, account: str, word: str, *, run: Callable, code: int = 1) -> str:
    """What to say after a pane word failed: the missing panes rule only when sudo would in fact ask for a password
    (SYRD-1094); nothing when the VM already said why (status 1 or Ctrl-C 130, SYRD-1122); otherwise a neutral note."""
    if run([os.environ.get("SWITCHYARD_SUDO_BIN", "sudo"), "-n", "-l", "-u", account, str(RUNNER), "pane", slug, word],
           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/").returncode == 0:
        return "" if code in (1, 130) else "The reason is above, as its VM gave it"
    return _no_rule(slug, account)


def _no_rule(slug: str, account: str) -> str:
    from scripts import team_launcher as launcher

    me = launcher.current_user_name()
    return (f"If sudo asked for a password, the host has no panes rule for {me}: the User runs the host setup once "
            f"with `--desktop-user {me}`, and records the account for the VM: `sudo -u {account} {RUNNER} "
            f"board-ui-user {slug} {me}`")


def shell_command(argv: list[str], *, run: Callable = subprocess.run, execute: Callable = os.execvp,
                  print_func: Callable[[str], None] = print) -> int:
    """`switchyard vm <slug> [-- COMMAND...]` (SYRD-1005): a shell in the slug's project VM as its admin, or one
    command there, through root's panes rule (or as root, which needs none). Returns only when nothing was run."""
    words = list(argv)
    cut = words.index("--") if "--" in words else len(words)
    head, command = words[:cut], words[cut + 1:]
    if len(head) != 1 or head[0].startswith("-") or (cut < len(words) and not command):
        print_func("switchyard: usage: switchyard vm <slug> [-- COMMAND...]: a shell in the project's VM as its admin, "
                   "or the one command after --")
        return 2
    slug = head[0]
    account = vm_project(slug)
    if not account:
        print_func(f"switchyard: {slug!r} has no project VM on this host (no record of one it believes in "
                   f"{board_identity.VM_STATUS_DIR}); `switchyard status` lists this host's projects. Nothing was run")
        return 1
    sudo = os.environ.get("SWITCHYARD_SUDO_BIN", "sudo")
    tail = [account, str(RUNNER), "pane", slug, "shell", *(["--", *command] if command else [])]
    if os.geteuid() != 0 and run([sudo, "-n", "-l", "-u", *tail], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, cwd="/").returncode != 0:
        print_func(f"switchyard: sudo would ask for a password to reach {slug}'s VM; nothing was run. "
                   f"{_no_rule(slug, account)}")
        return 1
    sys.stdout.flush()
    sys.stderr.flush()
    os.chdir("/")  # the VM account may not enter the User's directory
    execute(sudo, [sudo, "-n", "-u", *tail])
    return 1  # an exec that returned (a stand-in); the real one does not


def attach_in_vm(selection: str, words: list[str], *, run: Callable = subprocess.run,
                 execute: Callable = os.execvp, print_func: Callable[[str], None] = print) -> int | None:
    """`switchyard attach <project> [role]` on the host for a project in its VM, run there on this terminal
    (SYRD-1094); None for a project whose roles are on this machine."""
    from scripts import team_launcher as launcher, tenant_placement

    try:
        slug = launcher._resolve_switchyard_project(selection).slug
    except SystemExit:
        if not vm_project(selection):
            raise
        slug = selection  # created in its VM: there is no project of that name here (SYRD-908)
    else:
        if tenant_placement.moved_to(slug) != "vm":
            return None
    return shell_command([slug, "--", "sudo", "switchyard", "attach", slug, *words], run=run, execute=execute,
                         print_func=print_func)


def _facts(text: str) -> dict:
    """The one JSON object a maintenance word printed last on stdout, or {}."""
    lines = (text or "").strip().splitlines()
    try:
        facts = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return {}
    return facts if isinstance(facts, dict) else {}


def _shown(value: object) -> str:
    from scripts.project_vm_status import printable

    return printable(value)[:200] if value not in (None, "") else "unknown"


def maintenance_command(argv: list[str], *, upgrade: bool, run: Callable = subprocess.run,
                        process_launcher: Callable | None = None, print_func: Callable[[str], None] = print) -> int:
    """`switchyard vm-upgrade <slug>` / `switchyard vm-restart <slug>` (SYRD-1009): the tenant stopped, the guest's
    system upgraded (vm-upgrade), the VM restarted and waited for, the tenant started, and what changed said."""
    name = "vm-upgrade" if upgrade else "vm-restart"
    if len(argv) != 1 or argv[0].startswith("-"):
        print_func(f"switchyard: usage: switchyard {name} <slug>: "
                   + ("upgrade a project VM's system and restart it, its tenant stopped and started around that"
                      if upgrade else "restart a project VM, its tenant stopped and started around that"))
        return 2
    slug = argv[0]
    account = vm_project(slug)
    if not account:
        print_func(f"switchyard: {slug!r} has no project VM on this host (no record of one it believes in "
                   f"{board_identity.VM_STATUS_DIR}); `switchyard status` lists this host's projects. Nothing was run")
        return 1
    sudo = os.environ.get("SWITCHYARD_SUDO_BIN", "sudo")
    words = ("stop-panes", "upgrade", "reboot", "start") if upgrade else ("stop-panes", "reboot", "start")
    for word in words if os.geteuid() != 0 else ():
        if run([sudo, "-n", "-l", "-u", account, str(RUNNER), "pane", slug, word], stdin=subprocess.DEVNULL,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/").returncode != 0:
            print_func(f"switchyard: sudo would ask for a password to reach {slug}'s VM; nothing was run. "
                       f"{_no_rule(slug, account)}")
            return 1
    os.chdir("/")  # the VM account may not enter the User's directory
    print_func(f"switchyard: {name} {slug}: stop the tenant, "
               + ("upgrade the VM's system (pacman -Syu), " if upgrade else "")
               + "restart the VM and wait for it to answer, then start the tenant and open its window")

    def door(word: str) -> subprocess.CompletedProcess:
        return run([sudo, "-n", "-u", account, str(RUNNER), "pane", slug, word], stdin=subprocess.DEVNULL,
                   stdout=subprocess.PIPE, text=True)

    def start_again() -> int:
        return lifecycle(slug, "start", run=run, process_launcher=process_launcher, print_func=print_func)

    code = lifecycle(slug, "stop", power_vm=False, run=run, process_launcher=process_launcher, print_func=print_func)
    if code == VM_DOWN and upgrade:
        print_func(f"switchyard: {slug}'s VM does not answer, so its system cannot be upgraded; nothing else was run. "
                   f"`switchyard vm-restart {slug}` restarts it")
        return code
    if code == START_REFUSED:
        print_func(f"switchyard: {name} {slug}: nothing else was run, and its VM was not restarted")
        return code
    if code not in (0, VM_DOWN):
        print_func(f"switchyard: {slug}'s tenant did not stop (status {code}); nothing else was run")
        return code
    upgraded: dict = {}
    if upgrade:
        print_func(f"switchyard: upgrading {slug}'s system in its VM (pacman -Syu --noconfirm); do not interrupt it")
        done = door("upgrade")
        upgraded = _facts(done.stdout)
        if done.returncode != 0:
            print_func(f"switchyard: {slug}'s system upgrade in its VM failed (status {done.returncode}); the VM is not "
                       "restarted. Starting the tenant again on the system as it is")
            start_again()
            return done.returncode
    print_func(f"switchyard: restarting {slug}'s VM")
    done = door("reboot")
    if done.returncode != 0:
        print_func(f"switchyard: {slug}'s VM restart did not finish (status {done.returncode}); the tenant was not "
                   f"started: `switchyard start {slug}` once its VM answers")
        return done.returncode
    after = _facts(done.stdout)
    started = start_again()
    lines = [f"switchyard: {name} {slug} done:"]
    if upgrade:
        lines.append(f"  packages upgraded: {_shown(upgraded.get('upgraded'))}")
    before, kernel = upgraded.get("running") or after.get("before"), after.get("kernel")
    lines.append(f"  kernel: {_shown(before)} -> {_shown(kernel)}" if before != kernel
                 else f"  kernel: {_shown(kernel)} (unchanged)")
    gpu = after.get("gpu")
    if not isinstance(gpu, dict):
        lines.append("  GPU: none leased to this VM")
    elif gpu.get("status") == 0 and "," in str(gpu.get("line", "")):
        card, _, driver = str(gpu["line"]).rpartition(",")
        lines.append(f"  GPU: {_shown(card.strip())}, driver {_shown(driver.strip())}")
    else:
        lines.append(f"  GPU: nvidia-smi failed in the VM (status {_shown(gpu.get('status'))}): {_shown(gpu.get('line'))}")
    lines.append("  tenant: started" if started == 0 else f"  tenant: its start ended with status {started}")
    print_func("\n".join(lines))
    return started


def install_release_command(
    argv: list[str],
    *,
    shared_root: Path | None = None,
    owner_uid: int = 0,
    run: Callable = subprocess.run,
    print_func: Callable[[str], None] = print,
) -> int:
    """`switchyard vm-install-release <slug> [<commit>]` (SYRD-1014): install a host-verified Switchyard release into
    the slug's project VM through root's panes rule (or as root), without upgrading or restarting the tenant."""
    from scripts import project_vm_release as vm_release
    from scripts import release_notice

    if len(argv) not in (1, 2) or any(arg.startswith("-") for arg in argv):
        print_func("switchyard: usage: switchyard vm-install-release <slug> [<commit>]: install a host-installed "
                   "Switchyard release into a project VM (default: the host's current release)")
        return 2
    slug = argv[0]
    root_dir = shared_root if shared_root is not None else vm_release.SHARED_ROOT
    if len(argv) == 2:
        commit = argv[1]
        if not vm_release.COMMIT_RE.fullmatch(commit):
            print_func(f"switchyard: commit must be a 40-character commit hash, not {commit!r}; nothing was run")
            return 2
    else:
        try:
            commit = release_notice.installed_release(root_dir, owner_uid=owner_uid)
        except (OSError, ValueError) as exc:
            print_func(f"switchyard: cannot read this host's installed release ({exc}); nothing was run")
            return 1
    try:
        vm_release.verified_host_release(commit, shared_root=root_dir, owner_uid=owner_uid)
    except vm_release.VmReleaseError as exc:
        print_func(f"switchyard: release {commit} is not installed as a trusted release on this host ({exc}); "
                   "nothing was run")
        return 1
    account = vm_project(slug)
    if not account:
        print_func(f"switchyard: {slug!r} has no project VM on this host (no record of one it believes in "
                   f"{board_identity.VM_STATUS_DIR}); `switchyard status` lists this host's projects. Nothing was run")
        return 1
    sudo = os.environ.get("SWITCHYARD_SUDO_BIN", "sudo")
    tail = [account, str(RUNNER), "pane", slug, "install-release", commit]
    if os.geteuid() != 0 and run([sudo, "-n", "-l", "-u", *tail], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, cwd="/").returncode != 0:
        print_func(f"switchyard: sudo would ask for a password to reach {slug}'s VM; nothing was run. "
                   f"{_no_rule(slug, account)}")
        return 1
    os.chdir("/")  # the VM account may not enter the User's directory
    done = run([sudo, "-n", "-u", *tail], stdin=subprocess.DEVNULL)
    return done.returncode


def resize_command(
    argv: list[str],
    *,
    run: Callable = subprocess.run,
    process_launcher: Callable | None = None,
    print_func: Callable[[str], None] = print,
) -> int:
    """`switchyard vm-resize <slug> [--mem-gib N] [--cpus N] [--restart]` (SYRD-1115): show or change a project VM's
    memory and CPUs, checking every invariant before stopping or changing anything."""
    usage = ("switchyard: usage: switchyard vm-resize <slug> [--mem-gib N] [--cpus N] [--restart]: "
             "show or change a project VM's memory and CPUs")
    if not argv or argv[0].startswith("-"):
        print_func(usage)
        return 2
    slug = argv[0]
    mem_gib: int | None = None
    cpus: int | None = None
    restart = False
    i = 1
    while i < len(argv):
        word = argv[i]
        if word == "--mem-gib":
            if i + 1 >= len(argv) or not argv[i + 1].isdigit() or int(argv[i + 1]) < 1:
                print_func("switchyard: --mem-gib needs a whole number of GiB (>= 1); nothing was changed")
                return 2
            mem_gib = int(argv[i + 1])
            i += 2
        elif word == "--cpus":
            if i + 1 >= len(argv) or not argv[i + 1].isdigit() or int(argv[i + 1]) < 1:
                print_func("switchyard: --cpus needs a whole number (>= 1); nothing was changed")
                return 2
            cpus = int(argv[i + 1])
            i += 2
        elif word == "--restart":
            restart = True
            i += 1
        else:
            print_func(usage)
            return 2
    if restart and mem_gib is None and cpus is None:
        print_func("switchyard: --restart requires --mem-gib or --cpus; nothing was changed")
        return 2
    account = vm_project(slug)
    if not account:
        print_func(f"switchyard: {slug!r} has no project VM on this host (no record of one it believes in "
                   f"{board_identity.VM_STATUS_DIR}); `switchyard status` lists this host's projects. Nothing was run")
        return 1
    sudo = os.environ.get("SWITCHYARD_SUDO_BIN", "sudo")
    resize_args = [
        *(["--mem-gib", str(mem_gib)] if mem_gib is not None else []),
        *(["--cpus", str(cpus)] if cpus is not None else []),
    ]
    probe_tails: list[list[str]] = [[account, str(RUNNER), "pane", slug, "resize", *resize_args]]
    if restart:
        probe_tails.append([account, str(RUNNER), "pane", slug, "stop-panes"])
        probe_tails.append([account, str(RUNNER), "pane", slug, "stop"])
        probe_tails.append([account, str(RUNNER), "pane", slug, "start"])
    for tail in (probe_tails if os.geteuid() != 0 else []):
        if run([sudo, "-n", "-l", "-u", *tail], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL, cwd="/").returncode != 0:
            print_func(f"switchyard: sudo would ask for a password to reach {slug}'s VM; nothing was run. "
                       f"{_no_rule(slug, account)}")
            return 1
    os.chdir("/")  # the VM account may not enter the User's directory
    if not restart:
        return run([sudo, "-n", "-u", account, str(RUNNER), "pane", slug, "resize", *resize_args],
                   stdin=subprocess.DEVNULL).returncode

    # --restart: check memory, LimitMEMLOCK and arguments BEFORE stopping the VM.
    pre = run([sudo, "-n", "-u", account, str(RUNNER), "pane", slug, "resize",
               "--check-only", "--allow-running", *resize_args], stdin=subprocess.DEVNULL)
    if pre.returncode != 0:
        return pre.returncode
    # SYRD-1094: ask the guest whether a start would be refused before stopping panes or powering off the VM.
    checked = lifecycle(slug, "stop", power_vm=False, run=run, process_launcher=process_launcher,
                        print_func=print_func)
    if checked == START_REFUSED:
        print_func(f"switchyard: vm-resize {slug}: nothing else was run, and its VM was not stopped or resized")
        return checked
    if checked not in (0, VM_DOWN):
        print_func(f"switchyard: {slug}'s tenant did not stop cleanly (status {checked}); its VM size was not "
                   f"changed (start it again with: switchyard start {slug})")
        return checked
    stopped = lifecycle(slug, "stop", power_vm=True, run=run, process_launcher=process_launcher,
                        print_func=print_func)
    if stopped not in (0, VM_DOWN):
        print_func(f"switchyard: {slug}'s VM did not stop (status {stopped}); its size was not changed, but its "
                   f"tenant was already stopped (bring it back with: switchyard start {slug})")
        return stopped
    done = run([sudo, "-n", "-u", account, str(RUNNER), "pane", slug, "resize", *resize_args],
               stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        print_func(f"switchyard: {slug}'s resize was refused after stopping its VM (status {done.returncode}); "
                   "starting it again at its old size")
        restarted = lifecycle(slug, "start", run=run, process_launcher=process_launcher, print_func=print_func)
        if restarted != 0:
            print_func(f"switchyard: {slug}'s VM did not start again at its old size (status {restarted}); "
                       f"start it with: switchyard start {slug}")
        return done.returncode
    return lifecycle(slug, "start", run=run, process_launcher=process_launcher, print_func=print_func)


def open_windows(slug: str, *, run: Callable = subprocess.run, process_launcher: Callable | None = None,
                 print_func: Callable[[str], None] = print) -> int:
    from scripts import team_launcher as launcher

    if os.geteuid() == 0:
        print_func(f"switchyard: {slug} runs in its own VM; open its window as yourself, its User: `switchyard {slug}`")
        return 1
    account = vm_project(slug)
    if not account:
        print_func(f"switchyard: unknown project {slug!r}")
        return 1
    me = launcher.current_user_name()
    for program in (RUNNER, PANE_PROGRAM):
        # Through /opt/switchyard/current, root's link to the live release: the release's own file is what is pinned,
        # and that walk requires /opt/switchyard, where the link lives, to be root's too. The tabs keep the link's
        # name, so the panes rule matches it and a window outlives an upgrade.
        reasons = launcher.untrusted_root_executable_reasons(Path(os.path.realpath(program)), owner_uid=0, runner=run)
        if reasons:
            print_func(f"switchyard: not opening {slug}'s window: {program} is not pinned to root: {reasons[0]}")
            return 1
    already = showing(slug, os.getuid())
    if already:
        print_func(f"switchyard: {slug}'s window is already open ({already} tab{'s' if already != 1 else ''} attached "
                   "to its VM); not opening another")
        return 0
    print_func(f"switchyard: {slug} runs in its own VM; starting it there and opening its window here")
    sys.stdout.flush()
    done = run([os.environ.get("SWITCHYARD_SUDO_BIN", "sudo"), "-n", "-u", account, str(RUNNER), "pane", slug,
                "present"], stdin=_users_terminal(), stdout=subprocess.PIPE, text=True)
    if done.returncode == VM_START_FAILED:  # SYRD-1028: the runner already said why the VM did not start
        return 1
    if done.returncode == VM_DOWN:  # SYRD-999: the VM said why, and named its start
        return done.returncode
    if done.returncode != 0:
        why = _why(slug, account, "present", run=run, code=done.returncode)
        if why:
            print_func(f"switchyard: {slug}'s VM did not open its window (status {done.returncode}). {why}")
        return 1
    handoff, problem = validated_handoff(done.stdout or "", slug)
    if problem:
        print_func(f"switchyard: refusing {slug}'s window: {problem}")
        return 1
    if handoff["layout"] == LAYOUT_MODE_VIEWER:
        terminal = launcher.available_presentation_terminal()
        if terminal is None:
            print_func(launcher.missing_terminal_refusal(slug))
            return 1
        args = launcher.terminal_launch_args(attach_argv(account, slug, "viewer"), terminal=terminal,
                                             gui_user=me, window_title=slug)
        return launcher.launch_presentation_terminal(args, project=slug, terminal=terminal,
                                                     process_launcher=process_launcher, runner=run,
                                                     print_func=print_func)
    layout = launcher._new_project_layout_payload(handoff["slot_count"])
    for slot, leaf in enumerate(launcher._layout_leaves(layout)):
        title = handoff["slot_titles"][slot]
        leaf["Command"] = launcher.inert_pane_command(PANE_PROGRAM, attach_argv(account, slug, slot), title=title,
                                                      window_title=slug, paste_project=slug)
        leaf["WorkingDirectory"] = str(Path.home())
        leaf["Title"] = title
    output = launcher.desktop_state_dir(slug, me) / f"{slug}-presentation-layout.json"
    refusal = launcher.write_desktop_layout(output, layout, gui_user=me, runner=run, project=slug)
    if refusal:
        print_func(f"switchyard: cannot open {slug}'s window: {refusal}")
        return 1
    # This process is the User's own and never root (refused above): the window is for this account's desktop, named
    # outright -- left to the default, a `sudo -u` hop's SUDO_USER would choose another account's Wayland socket.
    return launcher.launch_konsole_window(output, project=slug, window_title=slug, gui_user=me, runner=run,
                                          process_launcher=process_launcher, layout_owner=me)
