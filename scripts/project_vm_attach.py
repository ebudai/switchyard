"""A project VM's panes, for the host's window (SYRD-908): the runner's `pane` verb.

A VM project's roles and display sessions live in its VM; its window opens on the host, in the User's desktop. Only
the VM account can reach the guest (its ssh key is that account's), so the User's tabs cross into it through one rule
root's host setup installs (`switchyard-project-vm-host-setup --desktop-user ACCOUNT`):

    ACCOUNT ALL=(<VM account>) NOPASSWD: /opt/switchyard/current/scripts/switchyard-project-vm pane *

and this verb takes nothing else: `pane SLUG present`, or `pane SLUG attach SLOT` (0-5 or viewer), from a caller
(SUDO_UID) this VM records as its User (`board_ui_users`, SYRD-907). So root's rule says who may become the VM
account for this verb, and the VM's own record says whose panes these are.

- **present:** in the guest, through the admin account, the guest's own `switchyard-tenant-control <slug> start` --
  the launch a host tenant's window goes through -- brings the roles and display sessions up there and publishes the
  window's facts for its caller. Those facts, and nothing else, come back on stdout, for the host to check and open.
- **attach:** `ssh -tt -e none -o ObscureKeystrokeTiming=no` into the guest, running the guest's own
  `switchyard-display-attach <slug> <slot>`, which locks the client as it does on a host. OpenSSH 9.5+ sends
  keystrokes on a 20 ms cadence by default to hide typing rhythm; to a VM on the same machine there is no traffic to
  analyse, and the option takes echo from about 15 ms to 0.55 ms (SYRD-901 section 2). `-e none` turns off ssh's
  `~` escapes, which act on whatever reaches the client after a newline: a pasted `~~~` fence would lose a `~`, and a
  line starting `~.` would cut the tab off mid-paste. A host tab passes every byte to tmux, and so does this one.
  The attach is a loop: a clean detach ends it; a VM that went away is waited for, and a display session that is
  not there (a restarted VM) is brought back with one `present`, under a lock in the VM's directory so the window's
  other tabs do not all launch it, before the tab reattaches. So the window comes back by itself after a VM restart.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

import project_vm_lanes as lanes
import project_vm_supervisor as supervisor

SLOT = re.compile(r"[0-5]|viewer")
HELPERS = "/usr/local/lib/switchyard"
HANDOFF_LIMIT = 8192
RECONNECT_EVERY = 2.0
#: How recently a `present` by another tab counts, so a window's tabs reattaching together launch the tenant once.
PRESENT_FRESH = 60.0
SSH_LOST = 255


class PaneRefusal(Exception):
    """Why this caller or these words are not a pane of this VM."""


def check_words(words: list[str]) -> tuple[str, str]:
    """`present` or `attach SLOT`, exactly; nothing else crosses root's rule."""
    if words == ["present"]:
        return "present", ""
    if len(words) == 2 and words[0] == "attach" and SLOT.fullmatch(words[1]):
        return "attach", words[1]
    raise PaneRefusal("a pane is `pane SLUG present` or `pane SLUG attach SLOT` (SLOT 0-5 or viewer), nothing else")


def check_caller(info: dict, environ: dict) -> int:
    """The SUDO_UID sudo set, when it is an account this VM records as its User."""
    raw = str(environ.get("SUDO_UID", "")).strip()
    if not raw.isdigit():
        raise PaneRefusal("a pane is opened through root's sudoers rule for this VM's User (no SUDO_UID here)")
    uid = int(raw)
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


def present_script(slug: str) -> str:
    """In the guest: the tenant's own launch, then the window's facts it published for its caller, on stdout alone."""
    helper = shlex.quote(f"{HELPERS}/{slug}/switchyard-tenant-control")
    return ("set -uo pipefail\n" + _as_authorized(slug)
            + f'out=$(getent passwd "$au" | cut -d: -f6)/.local/state/switchyard/projects/{slug}/'
              f'{slug}-presentation-handoff.json\n'
            + 'sudo -n rm -f "$out"\n'
            + f"run {helper} {shlex.quote(slug)} start </dev/null >&2 || exit $?\n"
            + 'sudo -n cat "$out" && sudo -n rm -f "$out"\n')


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


def present(directory: Path, info: dict, *, run: Callable = subprocess.run) -> tuple[int, str]:
    """(exit, the hand-off text) from the guest's launch; its progress goes to this process's stderr."""
    done = run(ssh_argv(directory, info, present_script(info["slug"]), tty=False), stdin=subprocess.DEVNULL,
               stdout=subprocess.PIPE, text=True)
    text = (done.stdout or "")[:HANDOFF_LIMIT + 1]
    if done.returncode == 0 and len(text) > HANDOFF_LIMIT:
        return 1, ""
    return done.returncode, text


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
           run: Callable = subprocess.run, sleep: Callable = time.sleep) -> int:
    """The tab: attach, and come back after anything but a clean detach."""
    slug, said = info["slug"], ""
    script = attach_script(slug, slot)
    while True:
        code = call(ssh_argv(directory, info, script, tty=True))
        if code == 0:
            return 0
        if code == SSH_LOST:
            if said != "lost":
                _say(f"{slug}'s VM is not answering; this tab reattaches when it is back (close the tab to stop).")
                said = "lost"
            while not guest_answers(directory, info, run=run):
                sleep(RECONNECT_EVERY)
            continue
        # The guest answered and its display attach refused: after a restart the session is not there yet.
        outcome = present_once(directory, info, run=run)
        if said != outcome:
            _say(f"{slug}'s display {slot} was not there (status {code}); {outcome}; reattaching.")
            said = outcome
        sleep(RECONNECT_EVERY)


def main(directory: Path, info: dict, words: list[str], environ: dict | None = None) -> int:
    environ = dict(os.environ if environ is None else environ)
    try:
        action, slot = check_words(words)
        check_caller(info, environ)
    except PaneRefusal as refusal:
        print(f"switchyard-project-vm: {refusal}", file=sys.stderr)
        return 2
    if action == "attach":
        return attach(directory, info, slot)
    code, text = present(directory, info)
    if code != 0:
        print(f"switchyard-project-vm: {info['slug']}'s launch in its VM ended with status {code}", file=sys.stderr)
        return code or 1
    try:
        json.loads(text)
    except ValueError:
        print(f"switchyard-project-vm: {info['slug']}'s VM handed back no window", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0
