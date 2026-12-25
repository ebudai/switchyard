"""A project VM's panes, for the host's window (SYRD-908): the runner's `pane` verb.

A VM project's roles and display sessions live in its VM; its window opens on the host, in the User's desktop. Only
the VM account can reach the guest (its ssh key is that account's), so the User's tabs cross into it through one rule
root's host setup installs (`switchyard-project-vm-host-setup --desktop-user ACCOUNT`):

    ACCOUNT ALL=(<VM account>) NOPASSWD: /opt/switchyard/current/scripts/switchyard-project-vm pane *

and this verb takes nothing else: `pane SLUG present`, `pane SLUG attach SLOT` (0-5 or viewer), `pane SLUG image EXT
[ROLE]`, `pane SLUG start|stop|restart|recover-display` (SYRD-999, below) or `pane SLUG shell [-- COMMAND...]` (SYRD-1005), from a
caller (SUDO_UID) this VM records as its User (`board_ui_users`, SYRD-907). So root's rule says who may become the VM
account for this verb, and the VM's own record says whose panes these are.

- **present:** in the guest, through the admin account, the guest's own `switchyard-tenant-control <slug> start` --
  the launch a host tenant's window goes through -- brings the roles and display sessions up there and publishes the
  window's facts for its caller. Those facts, and nothing else, come back on stdout, for the host to check and open.
  From a terminal (SYRD-1080) the launch runs over `ssh -tt`, so a CLI that must be signed in gets what the User types,
  and the facts are read by a second ssh. The same for `start` and `restart`. A tab reattaching never passes its
  terminal: the guest then asks nothing and says the command that signs the CLI in.
- **attach:** `ssh -tt -e none -o ObscureKeystrokeTiming=no` into the guest, running the guest's own
  `switchyard-display-attach <slug> <slot>`, which locks the client as it does on a host. OpenSSH 9.5+ sends
  keystrokes on a 20 ms cadence by default to hide typing rhythm; to a VM on the same machine there is no traffic to
  analyse, and the option takes echo from about 15 ms to 0.55 ms (SYRD-901 section 2). `-e none` turns off ssh's
  `~` escapes, which act on whatever reaches the client after a newline: a pasted `~~~` fence would lose a `~`, and a
  line starting `~.` would cut the tab off mid-paste. A host tab passes every byte to tmux, and so does this one.
  The attach is a loop: a clean detach ends it; a VM that went away is waited for, and a display session that is
  not there (a restarted VM) is brought back with one `present`, under a lock in the VM's directory so the window's
  other tabs do not all launch it, before the tab reattaches. So the window comes back by itself after a VM restart.
- **start, stop, restart** (SYRD-999): the host's `switchyard start|stop|restart <slug>` for a tenant moved into its
  VM. In the guest, through the admin account, the tenant's own `switchyard-tenant-control <slug> start|stop` -- the
  bridge a host tenant's `switchyard start` goes through for its User -- its output passed through; `restart` is stop
  then start. Before `restart` and `stop-panes` stop or detach anything, the guest's helper is asked `start-check`
  (SYRD-1094): a start that would be refused over a role's model ends here with `START_REFUSED` and its reasons. A guest
  too old to answer is said, and goes on. A start removes the window hand-off it writes, so no window is later handed a stale one. Each holds the
  tabs' `pane-present.lock` throughout, and a start stamps it as a tab's own launch does, so no tab launches the
  tenant beside it and every tab reattaches after it. A stop first ends this account's attach loops for the slug
  (each tab goes inert), since a tab whose display went away launches the tenant again. Root may ask too (SUDO_UID
  0, `pkexec switchyard start <slug>` on the host), for these words only: root is everything already. A guest that
  does not answer runs nothing, here or for `present`, and names the command that starts the VM (status `VM_DOWN`):
  a VM down was stopped on purpose or failed, and a tenant's start does not undo that by itself.
- **recover-display** (SYRD-1085): the host's `switchyard recover-display <slug>`, by the same helper in the guest,
  under the same lock: it brings the Director back on its recorded conversation and reattaches its display, which the
  tab on it then shows. It is no launch, so it leaves the tabs' stamp alone.
- **shell** (SYRD-1005): the host's `switchyard vm SLUG [-- COMMAND...]`, the User's shell in the guest as its admin
  -- root there (decision 6) -- or the one command after `--`, through the runner's own `ssh` verb, its terminal and
  its exit status the caller's. Root may ask too, as for the lifecycle words. A guest that does not answer runs
  nothing (`VM_DOWN`). Only this word takes `-- COMMAND`; with any other the pane refuses and runs nothing. So this
  rule is the door to root in the VM for the User the VM records, and for no other account: its runas is the VM
  account, whose `ssh` reaches only the guest's admin, the words after its `--` and the destination, as its remote
  command, so none of them is an ssh option on the host (`-oProxyCommand=...` would run there).
- **upgrade, reboot** (SYRD-1009): the host's `switchyard vm-upgrade|vm-restart SLUG`, for the caller the VM records
  (or root), as for `shell`; neither takes `-- COMMAND`. `upgrade` runs the guest's full system upgrade as its admin
  (`sudo -n pacman -Syu --noconfirm`), its output on stderr, and prints one JSON line on stdout: the running kernel,
  how many packages it upgraded or installed, and pacman's status, which is the word's. `reboot` is the runner's own
  `stop` then `start` of the VM's unit -- vm.json untouched, so a GPU lease and the supervisor's readiness check at
  the start are as for any start -- then a bounded wait (`BOOT_WAIT`) until the guest answers: a status record that
  turns `failed` after this start ends the wait with its reason, and no answer by the deadline is VM_DOWN, said. Then
  one JSON line: the kernel before and after, and for a leased VM what `nvidia-smi` says of the card. The guest
  scripts are fixed; no word of the caller's reaches ssh.
- **image:** `pane SLUG image EXT [ROLE]`, the image on stdin (SYRD-910): the User's Ctrl-V in a tab, or
  `switchyard paste-image`, handing one clipboard image to the VM. At most `IMAGE_LIMIT` bytes, of a type a provider
  opens and starting as that type does. In the guest, as its admin: the project's handoff directory
  (`vm_placement.PASTE_BASE`/switchyard-paste/<slug>, made by root, the admin's, 0755), its files older than the
  handoff's 15 minutes swept as the owner's access service sweeps them on a host (and every minute by the VM's
  supervisor, SYRD-923), and the image written 0644 under a
  fresh random name. Its guest path is printed, for the tab to type. With ROLE, the same manifest `paste-image` writes
  on a host is written beside it, renamed in last, and the tenant's listener there tells that role
  (`ticket_board.image_handoff`). Nothing in the guest reads the host's clipboard: an image crosses only when the User
  hands one over.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import shlex
import signal
import termios
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

import project_vm_lanes as lanes
import project_vm_release as vm_release
import project_vm_status as vm_status
import project_vm_supervisor as supervisor
import vm_placement

SLOT = re.compile(r"[0-5]|viewer")
#: The tenant's lifecycle verbs a pane takes (SYRD-999, SYRD-1028): `stop` powers the VM off after stopping panes;
#: `stop-panes` stops only the panes inside a running VM (for `restart`, `vm-upgrade`, `vm-restart`);
#: `recover-display` brings the Director back and starts nothing else (SYRD-1085).
LIFECYCLE = ("start", "stop", "stop-panes", "restart", "recover-display")
RUNNER_COMMAND = "/opt/switchyard/current/scripts/switchyard-project-vm"
HELPERS = "/usr/local/lib/switchyard"
HANDOFF_LIMIT = 8192
RECONNECT_EVERY = 2.0
#: How often a tab whose tenant is stopped in its VM looks again (SYRD-1000).
STOPPED_EVERY = 10.0
#: What tmux in the guest may have turned on in the tab's terminal, turned off when its ssh ends other than by a clean
#: detach (SYRD-1000): mouse tracking (1000, 1002, 1003, SGR 1006), focus events, bracketed paste; then the normal
#: screen, and the cursor shown. Left on, the terminal keeps typing mouse reports into a tab nothing reads.
TERMINAL_RESET = "\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1004l\x1b[?2004l\x1b[?1049l\x1b[?25h"
#: How recently a `present` by another tab counts, so a window's tabs reattaching together launch the tenant once.
PRESENT_FRESH = 60.0
SSH_LOST = 255
#: The runner's answer when booting the VM failed (port collision, GPU on loan to host, or supervisor failure); said.
VM_START_FAILED = 74
#: The runner's answer when the guest does not answer: nothing was run (EX_TEMPFAIL; a guest script's own exits are small).
VM_DOWN = 75
#: role_model_selection.START_REFUSED: the start that would follow a stop would be refused, so nothing was stopped.
START_REFUSED = 76
#: paste_image.MAX_IMAGE_BYTES: a handed-over image is refused past this, here as on a host.
IMAGE_LIMIT = 10 * 1024 * 1024
#: What each type a provider opens starts with (paste_image.IMAGE_TYPES' extensions).
IMAGE_SIGNATURES = {"png": (b"\x89PNG\r\n\x1a\n",), "jpg": (b"\xff\xd8\xff",), "gif": (b"GIF87a", b"GIF89a"),
                    "webp": (b"RIFF",), "bmp": (b"BM",)}
IMAGE_MIME = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp"}
ROLE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
HANDOFF_SCHEMA = "switchyard.image-handoff.v1"
HANDOFF_TTL_SECONDS = 15 * 60
#: A VM's maintenance words (SYRD-1009): the guest's system upgrade, and the VM's restart.
MAINTENANCE = ("upgrade", "reboot")
#: How long a restarted VM is waited for until its guest answers, and how often it is asked.
BOOT_WAIT = 300.0
BOOT_POLL = 5.0
#: A kernel release as `uname -r` gives one.
KERNEL = re.compile(r"[A-Za-z0-9._+~-]{1,128}")


class PaneRefusal(Exception):
    """Why this caller or these words are not a pane of this VM."""


def check_words(words: list[str]) -> tuple[str, str]:
    """`present`, `attach SLOT` or one lifecycle verb, exactly; nothing else crosses root's rule."""
    if words == ["present"]:
        return "present", ""
    if len(words) == 2 and words[0] == "attach" and SLOT.fullmatch(words[1]):
        return "attach", words[1]
    if len(words) == 1 and words[0] in LIFECYCLE:
        return words[0], ""
    raise PaneRefusal("a pane is `pane SLUG present`, `pane SLUG attach SLOT` (SLOT 0-5 or viewer), `pane SLUG "
                      "start|stop|restart|recover-display`, `pane SLUG upgrade|reboot`, `pane SLUG install-release COMMIT` or "
                      "`pane SLUG shell [-- COMMAND...]`, nothing else")


def check_image_words(words: list[str]) -> tuple[str, str]:
    """`image EXT` or `image EXT ROLE`: (EXT, ROLE or '')."""
    if 2 <= len(words) <= 3 and words[0] == "image" and words[1] in IMAGE_SIGNATURES \
            and (len(words) == 2 or ROLE.fullmatch(words[2])):
        return words[1], words[2] if len(words) == 3 else ""
    raise PaneRefusal(f"an image is `pane SLUG image EXT [ROLE]`, EXT one of {', '.join(IMAGE_SIGNATURES)}")


def checked_image(data: bytes, ext: str) -> bytes:
    """The handed-over bytes, when they are one image of that type within the limit."""
    if not data:
        raise PaneRefusal("no image arrived")
    if len(data) > IMAGE_LIMIT:
        raise PaneRefusal(f"that image is larger than the {IMAGE_LIMIT // (1024 * 1024)} MiB limit for a handoff")
    if not data.startswith(IMAGE_SIGNATURES[ext]) or (ext == "webp" and data[8:12] != b"WEBP"):
        raise PaneRefusal(f"what arrived is not a {ext} image")
    return data


def handoff_dir(slug: str) -> str:
    return f"{vm_placement.PASTE_BASE}/switchyard-paste/{slug}"


def sweep_command(slug: str) -> str:
    """In the guest, as its admin: the project's handed-over files older than the handoff's 15 minutes, removed. Run
    before every handoff, and every minute by the VM's supervisor, so an image goes at its time whether or not anything
    is pasted again (SYRD-923), as the owner's access service removes it on a host. GNU find's `-mmin +15` is "more
    than 15 minutes old", to the second (`desktop_access.sweep_handoffs` takes 15 minutes or more)."""
    return (f"find {shlex.quote(handoff_dir(slug))} -maxdepth 1 -type f \\( -name 'paste-*' -o -name '.tmp-paste-*' \\) "
            f"-mmin +{HANDOFF_TTL_SECONDS // 60} -delete")


def sweep_script(slug: str) -> str:
    """The supervisor's sweep: none to do before the first handoff made the directory."""
    return f"set -u\n[ -d {shlex.quote(handoff_dir(slug))} ] || exit 0\n{sweep_command(slug)}\n"


def image_script(slug: str, stem: str, ext: str, manifest: dict | None) -> str:
    """In the guest, as its admin: the handoff directory, the sweep, the image from stdin, the manifest last."""
    directory = shlex.quote(handoff_dir(slug))
    image = shlex.quote(f"{handoff_dir(slug)}/{stem}.{ext}")
    partial = shlex.quote(f"{handoff_dir(slug)}/.tmp-{stem}.{ext}")  # no name the sweep or the listener reads
    lines = ["set -euo pipefail", "umask 022",
             f"sudo -n install -d -o {vm_placement.GUEST_ADMIN} -g {vm_placement.GUEST_ADMIN} -m 0755 "
             f"{shlex.quote(str(vm_placement.PASTE_BASE) + '/switchyard-paste')} {directory}",
             sweep_command(slug),
             f"cat > {partial}", f"mv {partial} {image}"]
    if manifest is not None:
        staged = shlex.quote(f"{handoff_dir(slug)}/.tmp-{stem}.handoff.json")
        final = shlex.quote(f"{handoff_dir(slug)}/{stem}.handoff.json")
        lines += [f"printf '%s\\n' {shlex.quote(json.dumps(manifest, sort_keys=True))} > {staged}",
                  f"mv {staged} {final}"]
    lines.append(f"printf '%s\\n' {image}")
    return "\n".join(lines) + "\n"


def hand_image(directory: Path, info: dict, ext: str, role: str, data: bytes, caller: int, *,
               run: Callable = subprocess.run, now: Callable = time.time,
               token: Callable[[], str] = lambda: secrets.token_hex(16)) -> str:
    """Copy the image into the guest (and, for a role, its manifest); its guest path."""
    slug, stem = info["slug"], f"paste-{token()}"
    manifest = None
    if role:
        try:
            sender = pwd.getpwuid(caller).pw_name
        except KeyError:
            sender = f"uid {caller}"
        created = now()
        manifest = {"schema": HANDOFF_SCHEMA, "project": slug, "role": role, "image": f"{stem}.{ext}",
                    "mime": IMAGE_MIME[ext], "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                    "from": sender, "created_at": created, "expires_at": created + HANDOFF_TTL_SECONDS}
    done = run(ssh_argv(directory, info, image_script(slug, stem, ext, manifest), tty=False), input=data,
               stdout=subprocess.PIPE, timeout=60)
    path = (done.stdout or b"").decode("utf-8", "replace").strip()
    wanted = f"{handoff_dir(slug)}/{stem}.{ext}"
    if done.returncode != 0 or path != wanted:
        raise PaneRefusal(f"the image did not reach {slug}'s VM (status {done.returncode})")
    return path


def check_caller(info: dict, environ: dict, *, root: bool = False) -> int:
    """The SUDO_UID sudo set, when it is an account this VM records as its User -- or root, when `root` allows it."""
    raw = str(environ.get("SUDO_UID", "")).strip()
    if not raw.isdigit():
        raise PaneRefusal("a pane is opened through root's sudoers rule for this VM's User (no SUDO_UID here)")
    uid = int(raw)
    if root and uid == 0:
        return uid
    if uid not in lanes.user_lanes(info):
        raise PaneRefusal(f"uid {uid} is not a User of {info['slug']}'s VM (switchyard-project-vm board-ui-user "
                          f"{info['slug']} ACCOUNT records one)")
    return uid


def _as_authorized(slug: str) -> str:
    """Shell, run in the guest as its admin: `$run` runs a command as the account the tenant's grant authorizes."""
    grant = shlex.quote(f"{HELPERS}/{slug}/control-grant.json")
    return (f"au=$(sudo -n python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))[\"authorized_user\"])' "
            f"{grant}) || {{ echo 'switchyard: {slug} has no control grant in its VM' >&2; exit 3; }}\n"
            'if [ "$au" = "$(id -un)" ]; then run() { sudo -n "$@"; }; else run() { sudo -n -u "$au" sudo -n "$@"; }; fi\n')


def has_terminal() -> bool:
    """Whether a person can be asked here: their terminal to type on, and to read what is asked (SYRD-1080)."""
    return os.isatty(0) and os.isatty(2)


def _launch(slug: str, *, terminal: bool) -> str:
    """Shell: the tenant's own launch. With a terminal it keeps it, so a CLI signing in gets what the User types."""
    helper = shlex.quote(f"{HELPERS}/{slug}/switchyard-tenant-control")
    return f"run {helper} {shlex.quote(slug)} start" + ("" if terminal else " </dev/null >&2")


def _handoff(slug: str) -> tuple[str, str]:
    """(Shell naming where the launch publishes the window's facts, shell printing them and removing the file)."""
    return (f'out=$(getent passwd "$au" | cut -d: -f6)/.local/state/switchyard/projects/{slug}/'
            f'{slug}-presentation-handoff.json\n', 'sudo -n cat "$out" && sudo -n rm -f "$out"\n')


def present_script(slug: str) -> str:
    """In the guest: the tenant's own launch, then the window's facts it published for its caller, on stdout alone."""
    where, read = _handoff(slug)
    return ("set -uo pipefail\n" + _as_authorized(slug) + where + 'sudo -n rm -f "$out"\n'
            + f"{_launch(slug, terminal=False)} || exit $?\n" + read)


def signing_in_script(slug: str) -> str:
    """In the guest, on a terminal: the launch alone. A terminal carries its errors and its facts on one stream, so
    the facts are read afterwards (`handoff_script`)."""
    where, _read = _handoff(slug)
    return ("set -uo pipefail\n" + _as_authorized(slug) + where + 'sudo -n rm -f "$out"\n'
            + f"{_launch(slug, terminal=True)}\n")


def handoff_script(slug: str) -> str:
    """In the guest: the window's facts the launch before this one published, on stdout alone."""
    where, read = _handoff(slug)
    return "set -uo pipefail\n" + _as_authorized(slug) + where + read


def lifecycle_script(slug: str, verb: str, *, terminal: bool = False) -> str:
    """In the guest: the tenant's own control helper for `verb` (restart: stop, then start), its output passed on.
    A start keeps the User's terminal when there is one, for what it asks."""
    helper = shlex.quote(f"{HELPERS}/{slug}/switchyard-tenant-control")
    steps = ["stop", "start"] if verb == "restart" else [verb]
    script = "set -uo pipefail\n" + _as_authorized(slug)
    for step in steps:
        answered = "" if terminal and step == "start" else " </dev/null"
        script += f"run {helper} {shlex.quote(slug)} {step}{answered} || exit $?\n"
    if "start" in steps:
        script += (f'sudo -n rm -f "$(getent passwd "$au" | cut -d: -f6)/.local/state/switchyard/projects/{slug}/'
                   f'{slug}-presentation-handoff.json"\n')
    return script


def check_script(slug: str) -> str:
    """In the guest: ask the tenant's control helper whether a start would be refused. Only that answer is passed on as
    a status; any other failure -- an older release without the question, say -- is shown and does not hold the stop."""
    helper = shlex.quote(f"{HELPERS}/{slug}/switchyard-tenant-control")
    return ("set -uo pipefail\n" + _as_authorized(slug)
            + f"out=$(run {helper} {shlex.quote(slug)} start-check </dev/null 2>&1); code=$?\n"
            + f'if [ "$code" -eq {START_REFUSED} ]; then printf \'%s\\n\' "$out" >&2; exit {START_REFUSED}; fi\n'
            + f'[ "$code" -eq 0 ] || printf \'%s\\n\' "switchyard: could not check first whether {slug} would start '
              'again (status $code); going on" "$out" >&2\n'
            + "exit 0\n")


def vm_down(directory: Path, info: dict, *, run: Callable = subprocess.run) -> bool:
    """Whether the guest does not answer; if so, said, with the command that starts the VM."""
    if guest_answers(directory, info, run=run):
        return False
    slug, account = info["slug"], pwd.getpwuid(os.getuid()).pw_name
    print(f"switchyard-project-vm: {slug}'s VM does not answer: it is stopped or still booting (`sudo -u {account} "
          f"{RUNNER_COMMAND} status {slug}`); nothing was run. Start it with `sudo -u {account} {RUNNER_COMMAND} start "
          f"{slug}`, then run this again", file=sys.stderr)
    return True


def end_attaches(slug: str, *, proc: Path = Path("/proc"), kill: Callable = os.kill, uid: int | None = None) -> int:
    """End this account's attach loops for `slug`'s tabs, so none launches the tenant again after a stop; how many.

    Each tab's loop is this runner, run as this account by root's panes rule (`pane SLUG attach SLOT`); the tab above
    it, the User's, goes inert when it ends. Only this account's own processes are asked, never this one."""
    me, mine, ended = os.getuid() if uid is None else uid, os.getpid(), 0
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == mine:
            continue
        try:
            if entry.stat().st_uid != me:
                continue
            words = [w.decode("utf-8", "replace") for w in (entry / "cmdline").read_bytes().split(b"\0")]
        except OSError:
            continue
        if any(Path(words[i]).name == "switchyard-project-vm" and words[i + 1:i + 4] == ["pane", slug, "attach"]
               for i in range(len(words))):
            try:
                kill(int(entry.name), signal.SIGTERM)
            except OSError:
                continue
            ended += 1
    return ended


def board_answers(record: dict, *, since: float = 0.0) -> bool:
    """Whether the supervisor's status record says this VM is running and its board answers (fresh since `since`)."""
    if not isinstance(record, dict) or record.get("state") != "running":
        return False
    if since and float(record.get("updated_at") or 0) < since:
        return False
    board = record.get("board")
    return isinstance(board, dict) and board.get("answers") is True


def ensure_vm_up(
    directory: Path,
    info: dict,
    *,
    start_vm: Callable[[], object] | None,
    enable_vm: Callable[[], object] | None = None,
    disable_vm: Callable[[], object] | None = None,
    unit_active: Callable[[], bool] | None = None,
    status: Callable[[], dict] | None = None,
    run: Callable = subprocess.run,
    now: Callable = time.time,
    sleep: Callable = time.sleep,
) -> int:
    """Ensure this VM is running and its guest + board answer before starting tenant panes (SYRD-1028).

    When the unit is already active and the guest already answers, proceeds immediately (ensuring the unit is
    enabled at boot) so a tenant whose board was stopped inside a running VM is resumed by tenant-control rather
    than waiting on a stopped board. When the unit is down, calls `start_vm` (which checks host port collisions
    and GPU lease readiness) and waits boundedly until both the status record reports `board.answers` and ssh
    answers. Returns 0 when ready, VM_START_FAILED on start/supervisor failure, or VM_DOWN on timeout.
    """
    slug = info["slug"]
    if start_vm is None:
        return VM_DOWN if vm_down(directory, info, run=run) else 0
    active = bool(unit_active()) if unit_active is not None else guest_answers(directory, info, run=run)
    if active:
        if enable_vm is not None:
            try:
                enable_vm()
            except SystemExit as stop:
                print(stop.code if isinstance(stop.code, str) else f"switchyard-project-vm: {slug}'s unit enable "
                      f"ended with status {stop.code}", file=sys.stderr)
                return VM_START_FAILED
        if guest_answers(directory, info, run=run):
            return 0
        started, wait_began = 0.0, now()
    else:
        started = wait_began = now()
        try:
            start_vm()
        except SystemExit as stop:
            print(stop.code if isinstance(stop.code, str) else f"switchyard-project-vm: {slug}'s VM did not start "
                  f"(status {stop.code})", file=sys.stderr)
            return VM_START_FAILED
    print(f"switchyard-project-vm: waiting up to {BOOT_WAIT:.0f}s for {slug}'s VM and board to answer", file=sys.stderr)
    while True:
        record = status() if status is not None else {}
        if record.get("state") == "failed" and float(record.get("updated_at") or 0) >= started:
            print(f"switchyard-project-vm: {slug}'s VM did not start: "
                  f"{vm_status.printable(record.get('why') or 'its supervisor recorded a failure')}", file=sys.stderr)
            if not active and disable_vm is not None:
                try:
                    disable_vm()
                except SystemExit:
                    pass
            return VM_START_FAILED
        board_ok = board_answers(record, since=started) if status is not None else True
        if board_ok and guest_answers(directory, info, run=run):
            return 0
        if now() - wait_began >= BOOT_WAIT:
            account = pwd.getpwuid(os.getuid()).pw_name
            if guest_answers(directory, info, run=run) and not board_ok:
                print(f"switchyard-project-vm: {slug}'s VM booted, but its board did not answer within {BOOT_WAIT:.0f}s "
                      f"(`sudo -u {account} {RUNNER_COMMAND} status {slug}`)", file=sys.stderr)
            else:
                print(f"switchyard-project-vm: {slug}'s VM was started but its guest did not answer within "
                      f"{BOOT_WAIT:.0f}s; it may still be booting (`sudo -u {account} {RUNNER_COMMAND} status "
                      f"{slug}`)", file=sys.stderr)
            return VM_DOWN
        sleep(BOOT_POLL)


def _run_lifecycle(directory: Path, info: dict, verb: str, *, terminal: bool, run: Callable) -> int:
    """`verb`'s script in the guest; one that starts the tenant gets the User's terminal when there is one."""
    terminal = terminal and verb in ("start", "restart")
    script = lifecycle_script(info["slug"], verb, terminal=terminal)
    if terminal:
        return run(ssh_argv(directory, info, script, tty=True)).returncode
    return run(ssh_argv(directory, info, script, tty=False), stdin=subprocess.DEVNULL).returncode


def lifecycle(
    directory: Path,
    info: dict,
    verb: str,
    *,
    run: Callable = subprocess.run,
    now: Callable = time.time,
    sleep: Callable = time.sleep,
    end: Callable = end_attaches,
    start_vm: Callable[[], object] | None = None,
    stop_vm: Callable[[], object] | None = None,
    enable_vm: Callable[[], object] | None = None,
    disable_vm: Callable[[], object] | None = None,
    unit_active: Callable[[], bool] | None = None,
    status: Callable[[], dict] | None = None,
    terminal: bool = False,
) -> int:
    """`verb` for the tenant (and VM power for `start`/`stop`, SYRD-1028), under the tabs' lock."""
    slug = info["slug"]
    if verb in ("restart", "stop-panes", "recover-display") or (verb == "stop" and stop_vm is None):
        if vm_down(directory, info, run=run):
            return VM_DOWN
        guest_verb = "stop" if verb == "stop-panes" else verb
        with open(directory / "pane-present.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if verb in ("restart", "stop-panes"):  # SYRD-1094: a start follows, so ask about it before any of this
                checked = run(ssh_argv(directory, info, check_script(slug), tty=False),
                              stdin=subprocess.DEVNULL).returncode
                if checked == START_REFUSED:
                    return checked
            if guest_verb == "stop":
                ended = end(slug)
                if ended:
                    print(f"switchyard-project-vm: detached {ended} tab{'s' if ended != 1 else ''} of {slug}'s window, "
                          "so none starts it again", file=sys.stderr)
            code = _run_lifecycle(directory, info, guest_verb, terminal=terminal, run=run)
            if code == 0 and guest_verb == "restart":  # a launch of the whole tenant, as a tab's own is
                (directory / "pane-present.at").write_text(str(now()))
        return code
    if verb == "stop":
        with open(directory / "pane-present.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ended = end(slug)
            if ended:
                print(f"switchyard-project-vm: detached {ended} tab{'s' if ended != 1 else ''} of {slug}'s window, so "
                      "none starts it again", file=sys.stderr)
            if guest_answers(directory, info, run=run):
                code = run(ssh_argv(directory, info, lifecycle_script(slug, "stop"), tty=False),
                           stdin=subprocess.DEVNULL).returncode
                if code != 0:
                    return code
            elif unit_active is not None and unit_active():
                print(f"switchyard-project-vm: {slug}'s guest does not answer, but its VM unit is active; powering it "
                      "off", file=sys.stderr)
            else:
                print(f"switchyard-project-vm: {slug}'s VM is already stopped; ensuring it stays disabled at boot",
                      file=sys.stderr)
            try:
                stop_vm()
            except SystemExit as stop:
                print(stop.code if isinstance(stop.code, str) else f"switchyard-project-vm: {slug}'s VM did not stop "
                      f"(status {stop.code})", file=sys.stderr)
                return 1
            print(f"switchyard-project-vm: {slug}'s VM is powered off (disabled at boot). Its board, UI, report relay "
                  f"and lanes are inside the VM and are now offline until `switchyard start {slug}`.", file=sys.stderr)
        return 0
    # verb == "start"
    with open(directory / "pane-present.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        up = ensure_vm_up(directory, info, start_vm=start_vm, enable_vm=enable_vm, disable_vm=disable_vm,
                          unit_active=unit_active, status=status, run=run, now=now, sleep=sleep)
        if up != 0:
            return up
        code = _run_lifecycle(directory, info, "start", terminal=terminal, run=run)
        if code == 0:
            (directory / "pane-present.at").write_text(str(now()))
    return code


def upgrade_script() -> str:
    """In the guest, as its admin: the full system upgrade, its output on stderr; what it did as `key=value` lines."""
    return ("set -uo pipefail\n"
            "command -v pacman >/dev/null || { echo 'switchyard: this guest has no pacman: only Arch guests are "
            "upgraded' >&2; exit 3; }\n"
            'before=$(mktemp) && after=$(mktemp) || exit 3\n'
            'trap \'rm -f "$before" "$after"\' EXIT\n'
            'echo "running=$(uname -r)"\n'
            'pacman -Q >"$before" || exit 3\n'
            "sudo -n pacman -Syu --noconfirm </dev/null >&2\n"
            "code=$?\n"
            'pacman -Q >"$after" && echo "upgraded=$(sort "$before" | comm -13 - <(sort "$after") | wc -l)"\n'
            "exit $code\n")


def facts_script(leased: bool) -> str:
    """In the guest: its running kernel, and for a VM holding the GPU lease what nvidia-smi says of the card."""
    script = 'set -uo pipefail\necho "kernel=$(uname -r)"\n'
    if leased:
        script += ('out=$(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>&1)\n'
                   'echo "gpu_status=$?"\necho "gpu=$(printf \'%s\\n\' "$out" | head -n 1)"\n')
    return script


def guest_facts(text: str) -> dict:
    """The `key=value` lines a guest script printed, each checked: anything else is left out."""
    facts: dict = {}
    for line in (text or "").splitlines()[:16]:
        key, _, value = line.partition("=")
        if key in ("running", "kernel") and KERNEL.fullmatch(value):
            facts[key] = value
        elif key in ("upgraded", "gpu_status") and value.strip().isdigit() and len(value.strip()) < 7:
            facts[key] = int(value.strip())
        elif key == "gpu":
            facts[key] = vm_status.printable(value.strip())[:200]
    return facts


def upgrade(directory: Path, info: dict, *, run: Callable = subprocess.run) -> int:
    """`pane SLUG upgrade`: the guest's system upgrade, its output passed on; what it did, as one JSON line."""
    if vm_down(directory, info, run=run):
        return VM_DOWN
    done = run(ssh_argv(directory, info, upgrade_script(), tty=False), stdin=subprocess.DEVNULL,
               stdout=subprocess.PIPE, text=True)
    facts = guest_facts(done.stdout)
    sys.stdout.write(json.dumps({"running": facts.get("running", ""), "upgraded": facts.get("upgraded"),
                                 "status": done.returncode}) + "\n")
    return done.returncode


def reboot(directory: Path, info: dict, *, restart: Callable[[], object], status: Callable[[], dict],
           run: Callable = subprocess.run, now: Callable = time.time, sleep: Callable = time.sleep) -> int:
    """`pane SLUG reboot`: the VM's unit stopped and started, the guest waited for (bounded), then its facts."""
    slug = info["slug"]
    before = ""
    if guest_answers(directory, info, run=run):
        before = guest_facts(run(ssh_argv(directory, info, facts_script(False), tty=False), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, text=True).stdout).get("kernel", "")
    with open(directory / "pane-present.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # no tab brings the tenant back while the VM restarts
        started = now()
        try:
            restart()
        except SystemExit as stop:
            print(stop.code if isinstance(stop.code, str) else f"switchyard-project-vm: {slug}'s restart ended with "
                  f"status {stop.code}", file=sys.stderr)
            return 1
        print(f"switchyard-project-vm: waiting up to {BOOT_WAIT:.0f}s for {slug}'s VM to answer", file=sys.stderr)
        while True:
            record = status()
            if record.get("state") == "failed" and float(record.get("updated_at") or 0) >= started:
                print(f"switchyard-project-vm: {slug}'s VM did not start: "
                      f"{vm_status.printable(record.get('why') or 'its supervisor recorded a failure')}",
                      file=sys.stderr)
                return 1
            if guest_answers(directory, info, run=run):
                break
            if now() - started >= BOOT_WAIT:
                account = pwd.getpwuid(os.getuid()).pw_name
                print(f"switchyard-project-vm: {slug}'s VM was started but its guest did not answer within "
                      f"{BOOT_WAIT:.0f}s; it may still be booting (`sudo -u {account} {RUNNER_COMMAND} status "
                      f"{slug}`)", file=sys.stderr)
                return VM_DOWN
            sleep(BOOT_POLL)
    leased = bool(info.get("gpu"))
    facts = guest_facts(run(ssh_argv(directory, info, facts_script(leased), tty=False), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, text=True).stdout)
    gpu = {"status": facts.get("gpu_status"), "line": facts.get("gpu", "")} if leased else None
    sys.stdout.write(json.dumps({"before": before, "kernel": facts.get("kernel", ""), "gpu": gpu}) + "\n")
    return 0


def attach_script(slug: str, slot: str) -> str:
    """In the guest: the tenant's own display attach for one slot, on the tab's terminal."""
    helper = shlex.quote(f"{HELPERS}/{slug}/switchyard-display-attach")
    return "set -uo pipefail\n" + _as_authorized(slug) + f"run {helper} {shlex.quote(slug)} {shlex.quote(slot)}\n"


def ssh_argv(directory: Path, info: dict, script: str, *, tty: bool) -> list[str]:
    """ssh to the guest's admin with the VM's pinned options; a tab's with a terminal, no `~` escapes and no
    keystroke-timing delay, so what the User types or pastes arrives as it is, and at once."""
    terminal = ["-tt", "-e", "none", "-o", "ObscureKeystrokeTiming=no"] if tty else ["-T"]
    return ["ssh", *supervisor.ssh_options(directory, info["slug"]), *terminal, "-p", str(info["ssh_port"]),
            f"{supervisor.GUEST_USER}@127.0.0.1", f"bash -c {shlex.quote(script)}"]


def present(directory: Path, info: dict, *, run: Callable = subprocess.run,
            terminal: bool = False) -> tuple[int, str]:
    """(exit, the hand-off text) from the guest's launch; its progress goes to this process's stderr. With `terminal`,
    the launch gets it (a CLI may ask to be signed in there), and the facts are read after it."""
    slug, script = info["slug"], None
    if terminal:
        code = run(ssh_argv(directory, info, signing_in_script(slug), tty=True), stdout=sys.stderr).returncode
        if code != 0:
            return code, ""
        script = handoff_script(slug)
    done = run(ssh_argv(directory, info, script or present_script(slug), tty=False), stdin=subprocess.DEVNULL,
               stdout=subprocess.PIPE, text=True)
    text = (done.stdout or "")[:HANDOFF_LIMIT + 1]
    if done.returncode == 0 and len(text) > HANDOFF_LIMIT:
        print(f"switchyard-project-vm: {slug}'s VM handed back a hand-off over {HANDOFF_LIMIT} bytes", file=sys.stderr)
        return 1, ""
    return done.returncode, text


def tenant_stopped_script(slug: str) -> str:
    """In the guest: exit 0 when the tenant's stop record is there, 1 when it is not, 3 when that cannot be told."""
    grant = shlex.quote(f"{HELPERS}/{slug}/control-grant.json")
    return ("set -uo pipefail\n"
            f"owner=$(sudo -n python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))[\"owner\"])' {grant}) "
            "|| exit 3\n"
            'home=$(getent passwd "$owner" | cut -d: -f6)\n[ -n "$home" ] || exit 3\n'
            f'record="$home/.local/state/switchyard/projects/{slug}/suspended.json"\n'
            'if sudo -n sh -c \'test -e "$1" || test -L "$1"\' _ "$record"; then exit 0; fi\n'
            "sudo -n true || exit 3\nexit 1\n")


def tenant_stopped(directory: Path, info: dict, *, run: Callable = subprocess.run) -> bool | None:
    """Whether the tenant was stopped on purpose in its VM (its suspension record, SYRD-1000); None when not told."""
    try:
        code = run(ssh_argv(directory, info, tenant_stopped_script(info["slug"]), tty=False), stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode
    except subprocess.TimeoutExpired:
        return None
    return {0: True, 1: False}.get(code)


def reset_terminal(out=None) -> None:
    """Turn off what tmux may have left on in the tab's terminal; best effort."""
    out = sys.stdout if out is None else out
    try:
        out.write(TERMINAL_RESET)
        out.flush()
    except (OSError, ValueError):
        pass


class QuietInput:
    """While a tab waits: no echo on its terminal; then what was typed is discarded and the settings restored."""

    def __init__(self, fd: int = 0) -> None:
        self.fd, self.saved = fd, None

    def __enter__(self) -> "QuietInput":
        try:
            self.saved = termios.tcgetattr(self.fd)
            quiet = list(self.saved)
            quiet[3] &= ~(termios.ECHO | termios.ECHONL)
            termios.tcsetattr(self.fd, termios.TCSANOW, quiet)
        except (termios.error, OSError, ValueError):
            self.saved = None
        return self

    def __exit__(self, *_exc) -> None:
        if self.saved is None:
            return
        try:
            termios.tcflush(self.fd, termios.TCIFLUSH)
            termios.tcsetattr(self.fd, termios.TCSANOW, self.saved)
        except (termios.error, OSError, ValueError):
            pass


def _say(text: str) -> None:
    sys.stderr.write(f"\r\nswitchyard: {text}\r\n")
    sys.stderr.flush()


def guest_answers(directory: Path, info: dict, *, run: Callable = subprocess.run) -> bool:
    try:
        return run(ssh_argv(directory, info, "true", tty=False), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=30).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def present_once(directory: Path, info: dict, *, run: Callable = subprocess.run, now: Callable = time.time) -> str:
    """Bring the tenant's display sessions back, unless another tab just did; returns what happened."""
    with open(directory / "pane-present.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stamp = directory / "pane-present.at"
        try:
            last = float(stamp.read_text() or 0)
        except (OSError, ValueError):
            last = 0.0
        if now() - last < PRESENT_FRESH:
            return "another tab brought it back"
        code, _ = present(directory, info, run=run)
        stamp.write_text(str(now()))
        return "brought back" if code == 0 else f"its launch ended with status {code}"


def attach(directory: Path, info: dict, slot: str, *, call: Callable = subprocess.call,
           run: Callable = subprocess.run, sleep: Callable = time.sleep, quiet: Callable = QuietInput,
           reset: Callable = reset_terminal) -> int:
    """The tab: attach, and come back after anything but a clean detach -- never starting a tenant stopped on purpose
    in its VM (SYRD-1000), and with the terminal reset and quiet while it waits."""
    slug, said = info["slug"], ""
    script = attach_script(slug, slot)
    while True:
        code = call(ssh_argv(directory, info, script, tty=True))
        if code == 0:
            return 0
        reset()
        with quiet():
            if code == SSH_LOST:
                if said != "lost":
                    _say(f"{slug}'s VM is not answering; this tab reattaches when it is back (close the tab to stop).")
                    said = "lost"
                while not guest_answers(directory, info, run=run):
                    sleep(RECONNECT_EVERY)
                continue
            # The guest answered and its display attach refused: after a restart the session is not there yet -- or
            # the tenant was stopped there, which a VM restart must not undo.
            stopped = tenant_stopped(directory, info, run=run)
            if stopped is not False:
                told = (f"{slug} is stopped in its VM; `switchyard start {slug}` brings it back. This tab reattaches "
                        "when it runs again (close the tab to stop)." if stopped else
                        f"cannot tell whether {slug} is stopped in its VM, so this tab does not start it; it looks "
                        "again (close the tab to stop).")
                if said != told:
                    _say(told)
                    said = told
                sleep(STOPPED_EVERY)
                continue
            outcome = present_once(directory, info, run=run)
            if said != outcome:
                _say(f"{slug}'s display {slot} was not there (status {code}); {outcome}; reattaching.")
                said = outcome
            sleep(RECONNECT_EVERY)


def main(directory: Path, info: dict, words: list[str], environ: dict | None = None, stdin=None, *,
         command: list[str] | None = None, ssh: Callable[[list[str]], int] | None = None,
         restart: Callable[[], object] | None = None, start_vm: Callable[[], object] | None = None,
         stop_vm: Callable[[], object] | None = None, enable_vm: Callable[[], object] | None = None,
         disable_vm: Callable[[], object] | None = None, unit_active: Callable[[], bool] | None = None,
         status: Callable[[], dict] | None = None,
         resize: Callable[[list[str]], int] | None = None) -> int:
    environ = dict(os.environ if environ is None else environ)
    if words == ["shell"] and ssh is not None:  # SYRD-1005: `switchyard vm SLUG`, as the runner's own ssh verb
        try:
            check_caller(info, environ, root=True)
        except PaneRefusal as refusal:
            print(f"switchyard-project-vm: {refusal}", file=sys.stderr)
            return 2
        if vm_down(directory, info):
            return VM_DOWN
        return ssh(command or [])
    if command is not None:
        print("switchyard-project-vm: only `pane SLUG shell` takes `-- COMMAND`; nothing was run", file=sys.stderr)
        return 2
    if len(words) == 1 and words[0] in MAINTENANCE and restart is not None and status is not None:  # SYRD-1009
        try:
            check_caller(info, environ, root=True)
        except PaneRefusal as refusal:
            print(f"switchyard-project-vm: {refusal}", file=sys.stderr)
            return 2
        if words[0] == "upgrade":
            return upgrade(directory, info)
        return reboot(directory, info, restart=restart, status=status)
    if words[:1] == ["install-release"]:  # SYRD-1014: `switchyard vm-install-release SLUG [COMMIT]`
        try:
            check_caller(info, environ, root=True)
            if len(words) != 2 or not vm_release.COMMIT_RE.fullmatch(words[1]):
                raise PaneRefusal("install-release takes exactly one 40-character commit hash: "
                                  "`pane SLUG install-release COMMIT`")
        except PaneRefusal as refusal:
            print(f"switchyard-project-vm: {refusal}", file=sys.stderr)
            return 2
        return vm_release.install_release_in_guest(directory, info, words[1])
    if words[:1] == ["resize"] and resize is not None:  # SYRD-1115: `switchyard vm-resize SLUG [--mem-gib N] [--cpus N]`
        try:
            check_caller(info, environ, root=True)
        except PaneRefusal as refusal:
            print(f"switchyard-project-vm: {refusal}", file=sys.stderr)
            return 2
        return resize(words[1:])
    if words[:1] == ["image"]:
        try:
            ext, role = check_image_words(words)
            caller = check_caller(info, environ)
            data = checked_image((stdin or sys.stdin.buffer).read(IMAGE_LIMIT + 1), ext)
            sys.stdout.write(hand_image(directory, info, ext, role, data, caller) + "\n")
        except (PaneRefusal, subprocess.TimeoutExpired, OSError) as refusal:
            print(f"switchyard-project-vm: {refusal}", file=sys.stderr)
            return 2
        return 0
    try:
        action, slot = check_words(words)
        check_caller(info, environ, root=action in LIFECYCLE)
    except PaneRefusal as refusal:
        print(f"switchyard-project-vm: {refusal}", file=sys.stderr)
        return 2
    if action in LIFECYCLE:
        return lifecycle(directory, info, action, start_vm=start_vm, stop_vm=stop_vm, enable_vm=enable_vm,
                         disable_vm=disable_vm, unit_active=unit_active, status=status, terminal=has_terminal())
    if action == "attach":
        return attach(directory, info, slot)
    if start_vm is None:
        if vm_down(directory, info):
            return VM_DOWN
        code, text = present(directory, info, terminal=has_terminal())
    else:
        with open(directory / "pane-present.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            up = ensure_vm_up(directory, info, start_vm=start_vm, enable_vm=enable_vm, disable_vm=disable_vm,
                              unit_active=unit_active, status=status)
            if up != 0:
                return up
            code, text = present(directory, info, terminal=has_terminal())
            if code == 0:
                (directory / "pane-present.at").write_text(str(time.time()))
    if code != 0:
        if code not in (1, 130):
            print(f"switchyard-project-vm: {info['slug']}'s launch in its VM ended with status {code}", file=sys.stderr)
        return code or 1
    try:
        json.loads(text)
    except ValueError:
        print(f"switchyard-project-vm: {info['slug']}'s VM handed back no window", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0
