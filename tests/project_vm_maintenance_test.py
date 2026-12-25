#!/usr/bin/env python3
"""SYRD-1009: `switchyard vm-upgrade <slug>` and `switchyard vm-restart <slug>`, a project VM's upgrade or restart.

The User, 2026-12-08: "that vm restart block is way too big for me to remember. please wrap that in an easy switchyard
vm-upgrade sapi command". The block was `switchyard stop sapi`, the runner's `stop` and `start` as the VM account, a
minute's wait, and `switchyard start sapi`, with `sudo pacman -Syu` in the guest run separately.

- **The whole route, with stand-ins for sudo, systemctl and ssh only:** the host's `switchyard_main` with a believed VM
  status record; root's panes rule as a stand-in sudo that lands in the runner's own `main` (`project_vm.py`) as the VM
  account, with the SUDO_UID sudo sets; a stand-in `systemctl --user` whose start is the guest's boot (its kernel
  becomes the one installed); a stand-in ssh that records each guest script and runs the new ones under bash, with the
  guest's sudo, pacman, uname and nvidia-smi stood in. The tenant control helper's stop and start (SYRD-999's tested
  route) are recorded; the window's opening and closing (SYRD-999's) are recorded on the host.
- **The order of steps,** each step's own record; **a failed upgrade** starts the tenant again with no restart; **a
  guest that never answers** is waited for no longer than the bound, and named; **a start the supervisor refuses**
  ends the wait at once with its reason; **a lease survives** (vm.json byte for byte) and the card is named, or its
  nvidia-smi failure said; **an unknown or host slug, no rule, a caller the VM does not record, extra words** run
  nothing; **root** needs no rule.
"""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
from scripts import project_vm_panes as panes  # noqa: E402
from scripts.ticket_board import board_identity  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
SLUG = "vmup"
LEASE = {"group": "13", "functions": ["0000:01:00.0", "0000:01:00.1"]}


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def write(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def event(tmp: Path, text: str) -> None:
    with open(tmp / "events.log", "a") as log:
        log.write(text + "\n")


# Root's panes rule, stood in: the host's `probe` is refused unless MAINT_RULE says yes;
# else the runner's own main as the VM account, its state
# and status records under this test's directory, with the SUDO_UID sudo sets.
STANDIN_SUDO = '''import json, os, sys
from pathlib import Path
tmp = Path(os.environ["MAINT_TMP"])
args = sys.argv[1:]
with open(tmp / "sudo.log", "a") as log:
    log.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\\n")
if args[-1] == "probe" and os.environ.get("MAINT_RULE") != "yes":
    print("sudo: a password is required", file=sys.stderr)
    sys.exit(1)
if args[:3] != ["-n", "-u", os.environ["MAINT_ACCOUNT"]] or args[3] != os.environ["MAINT_RUNNER"]:
    print("stand-in sudo: not the panes rule: " + repr(args), file=sys.stderr)
    sys.exit(1)
with open(tmp / "events.log", "a") as log:
    if args[-1] != "probe":
        log.write(" ".join(args[4:6] + args[6:]).replace(os.environ["MAINT_SLUG"] + " ", "") + "\\n")
sys.path[:0] = [os.environ["MAINT_SCRIPTS"]]
os.environ["SUDO_UID"] = os.environ["MAINT_SUDO_UID"]
import project_vm, project_vm_attach
project_vm.account_home = lambda: tmp / "vmstate"
project_vm.status.DEFAULT_STATUS_DIR = tmp / "var" / "lib" / "switchyard-vm-status"
project_vm.host_ports.host_board_ports = lambda: {}  # no host tenant's board here
project_vm.gpu.readiness = lambda *a, **k: ""  # supervisor refusal path tested via status record below
project_vm_attach.BOOT_WAIT = float(os.environ.get("MAINT_BOOT_WAIT", "5"))
project_vm_attach.BOOT_POLL = 0.05
sys.exit(project_vm.main(args[4:]))
'''

# systemctl --user, stood in: the unit's stop and start recorded; a start is the guest's boot, onto the kernel installed
# (MAINT_START: "fails" writes the supervisor's refusal; "never" leaves a guest that never answers).
STANDIN_SYSTEMCTL = '''import json, os, sys, time
from pathlib import Path
tmp = Path(os.environ["MAINT_TMP"])
words = sys.argv[1:]
assert words[0] == "--user", words
if words[1] == "is-active":
    sys.exit(3 if (tmp / "down").exists() else 0)
if words[1] == "is-enabled":
    sys.exit(0)
with open(tmp / "events.log", "a") as log:
    log.write("unit " + words[1] + "\\n")
guest = tmp / "guest"
if words[1] == "stop":
    (tmp / "down").write_text("")
elif words[1] == "start":
    mode = os.environ.get("MAINT_START", "")
    if mode == "fails":
        record = {"schema": "switchyard.project-vm-status.v1", "slug": os.environ["MAINT_SLUG"], "state": "failed",
                  "why": "the GPU lease cannot start: the card is not on vfio-pci (0000:01:00.0 on nvidia)\\x1b[2J",
                  "updated_at": time.time() + 1}
        (tmp / "var" / "lib" / "switchyard-vm-status" / (os.environ["MAINT_SLUG"] + ".json")).write_text(json.dumps(record))
    elif mode != "never":
        (tmp / "down").unlink(missing_ok=True)
        (guest / "running").write_text((guest / "installed").read_text())
        record = {"schema": "switchyard.project-vm-status.v1", "slug": os.environ["MAINT_SLUG"], "state": "running",
                  "board": {"answers": True}, "updated_at": time.time() + 1}
        (tmp / "var" / "lib" / "switchyard-vm-status" / (os.environ["MAINT_SLUG"] + ".json")).write_text(json.dumps(record))
'''

# ssh to the guest, stood in: `true` answers unless the VM is down; the tenant's control helper is recorded; the
# new guest scripts run under bash with the guest's own commands stood in.
STANDIN_SSH = '''import json, os, re, shlex, subprocess, sys
from pathlib import Path
tmp = Path(os.environ["MAINT_TMP"])
args = sys.argv[1:]
with open(tmp / "ssh.log", "a") as log:
    log.write(json.dumps(args) + "\\n")
def note(text):
    with open(tmp / "events.log", "a") as log:
        log.write(text + "\\n")
if (tmp / "down").exists():
    sys.exit(255)
at = args.index("switchyard-vm@127.0.0.1")
words = shlex.split(args[at + 1])
assert words[:2] == ["bash", "-c"] and len(words) == 3, words
script = words[2]
if script == "true":
    note("answers")
    sys.exit(0)
if "switchyard-tenant-control" in script:
    verbs = re.findall(r" (stop|start|start-check) </dev/null", script)
    note("tenant " + " ".join(verbs))
    sys.exit(0)
note("upgrade" if "pacman -Syu" in script else "facts")
env = {"PATH": str(tmp / "guestbin") + ":/usr/bin:/bin", "LANG": "C.UTF-8", "GUEST": str(tmp / "guest")}
sys.exit(subprocess.run(["bash", "-c", script], env=env, stdin=subprocess.DEVNULL).returncode)
'''

GUEST_SUDO = '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n'
GUEST_UNAME = '#!/bin/sh\n[ "$1" = -r ] && exec cat "$GUEST/running"\nexit 1\n'
GUEST_PACMAN = '''#!/bin/sh
case "$1" in
  -Q) if [ -n "${2:-}" ]; then grep "^$2 " "$GUEST/packages"; else cat "$GUEST/packages"; fi ;;
  -Syu)
    [ "$2" = --noconfirm ] || { echo "pacman: would ask" >&2; exit 2; }
    echo ":: Synchronizing package databases..."
    echo ":: Starting full system upgrade..."
    if [ -e "$GUEST/upgrade-fails" ]; then echo "error: failed to commit transaction (conflicting files)" >&2; exit 1; fi
    cp "$GUEST/packages.new" "$GUEST/packages"
    cp "$GUEST/kernel.new" "$GUEST/installed"
    echo "(3/3) upgrading linux" ;;
  *) exit 1 ;;
esac
'''
GUEST_NVIDIA = '''#!/bin/sh
if [ -e "$GUEST/nvidia-fails" ]; then
  echo "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver."; exit 9
fi
[ "$1 $2 $3" = "--query-gpu=name,driver_version --format=csv,noheader " ] || { echo "unexpected: $*"; exit 2; }
echo "NVIDIA GeForce RTX 4070, 570.86.16"
'''

# The host's `switchyard` process, as the User (or as root). The window is SYRD-999's: its opening and closing are
# recorded here, and opening it starts the tenant, as `present` does.
DRIVER = '''import os, sys
from pathlib import Path
tmp = Path(os.environ["MAINT_TMP"])
sys.path[:0] = [os.environ["MAINT_ROOT"]]
from scripts import switchyard_dispatch, team_launcher as tl, project_vm_panes as panes
from scripts.ticket_board import board_identity as bi
bi.VM_STATUS_DIR, bi.TRUSTED_OWNER_UID, bi.ANCHOR = tmp / "var" / "lib" / "switchyard-vm-status", os.getuid(), tmp
tl.report_installed_release_version = lambda: None
def note(text):
    with open(tmp / "events.log", "a") as log:
        log.write(text + "\\n")
def opened(slug, *, run, process_launcher=None, print_func=print):
    note("window open")
    return panes._in_vm(slug, panes.vm_project(slug), "start", run=run, print_func=print_func)
def closed(slug, **kw):
    note("window close")
    return 0
panes.open_windows = opened
tl.close_desktop_presentation = closed
if os.environ.get("MAINT_ROOT_CALLER"):
    os.geteuid = lambda: 0
code = switchyard_dispatch.switchyard_main(sys.argv[1:])
print("RETURNED " + str(code))
sys.exit(code)
'''

PACKAGES = "bash 5.2.037-1\nlinux 6.12.1.arch1-1\nnvidia 570.86.10-1\nzlib 1.3.1-2\n"
PACKAGES_NEW = "bash 5.2.037-2\nlibnew 1.0-1\nlinux 6.12.4.arch1-1\nnvidia 570.86.16-1\nzlib 1.3.1-2\n"


def stage(tmp: Path, *, lease: bool = False) -> dict:
    status_dir = tmp / "var" / "lib" / "switchyard-vm-status"
    write(status_dir / f"{SLUG}.json", json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": SLUG,
                                                    "state": "running", "updated_at": time.time()}))
    for path in (tmp, tmp / "var", tmp / "var" / "lib", status_dir):
        path.chmod(0o755)
    info = {"slug": SLUG, "ssh_port": 40022, "board_port": 21527, "forward_ports": [],
            "board_ui_users": [{"account": ME, "uid": os.getuid()}], **({"gpu": LEASE} if lease else {})}
    write(tmp / "vmstate" / "vms" / SLUG / "vm.json", json.dumps(info, indent=1) + "\n")
    write(tmp / "host" / "sudo", f"#!{sys.executable}\n" + STANDIN_SUDO, 0o755)
    write(tmp / "hostbin" / "ssh", f"#!{sys.executable}\n" + STANDIN_SSH, 0o755)
    write(tmp / "hostbin" / "systemctl", f"#!{sys.executable}\n" + STANDIN_SYSTEMCTL, 0o755)
    for name, text in (("sudo", GUEST_SUDO), ("uname", GUEST_UNAME), ("pacman", GUEST_PACMAN),
                       ("nvidia-smi", GUEST_NVIDIA)):
        write(tmp / "guestbin" / name, text, 0o755)
    guest = tmp / "guest"
    write(guest / "packages", PACKAGES)
    write(guest / "packages.new", PACKAGES_NEW)
    write(guest / "running", "6.12.1-arch1-1\n")
    write(guest / "installed", "6.12.1-arch1-1\n")
    write(guest / "kernel.new", "6.12.4-arch1-1\n")
    (tmp / "home").mkdir()
    (tmp / "run").mkdir()
    return {"PATH": f"{tmp / 'hostbin'}:/usr/bin:/bin", "HOME": str(tmp / "home"), "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "XDG_RUNTIME_DIR": str(tmp / "run"), "MAINT_TMP": str(tmp),
            "MAINT_ROOT": str(ROOT), "MAINT_SCRIPTS": str(SCRIPTS), "MAINT_ACCOUNT": ME,
            "MAINT_RUNNER": str(panes.RUNNER), "MAINT_SLUG": SLUG, "MAINT_SUDO_UID": str(os.getuid()),
            "MAINT_RULE": "yes", "SWITCHYARD_SUDO_BIN": str(tmp / "host" / "sudo")}


def switchyard(tmp: Path, env: dict, *argv: str, **changes: str) -> SimpleNamespace:
    for name in ("sudo.log", "ssh.log", "events.log"):
        (tmp / name).unlink(missing_ok=True)
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-s", "-B", "-c", DRIVER, *argv], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, env={**env, **changes}, cwd=str(tmp / "home"), timeout=300)
    elapsed = time.monotonic() - started

    def lines(name: str) -> list:
        path = tmp / name
        return path.read_text().splitlines() if path.exists() else []

    return SimpleNamespace(code=done.returncode, out=done.stdout, err=done.stderr, said=done.stdout + done.stderr,
                           sudo=[json.loads(line) for line in lines("sudo.log")], events=lines("events.log"),
                           elapsed=elapsed)


def probe() -> list[str]:
    return ["-n", "-u", ME, str(panes.RUNNER), "pane", SLUG, "probe"]


#: What each host step is, in the events the stand-ins record.
STOP = ["pane stop-panes", "answers", "tenant start-check", "tenant stop", "window close"]  # SYRD-1094 asks first
UPGRADE = ["pane upgrade", "answers", "upgrade"]
REBOOT = ["pane reboot", "answers", "facts", "unit stop", "unit start", "answers", "facts"]
START = ["window open", "pane start", "answers", "tenant start"]


# --- the order of steps ----------------------------------------------------------------------------------------------


def test_vm_upgrade_runs_every_step_in_order_and_says_what_changed() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        vm_json = (tmp / "vmstate" / "vms" / SLUG / "vm.json").read_bytes()
        r = switchyard(tmp, env, "vm-upgrade", SLUG)
        check(r.code == 0 and "RETURNED 0" in r.out, f"it succeeds: {r.code} {r.said[-1500:]}")
        check(r.sudo[0]["argv"] == probe() and [e["argv"] for e in r.sudo].count(probe()) == 1,
              f"the rule is asked about once, before anything: {r.sudo[:4]}")
        check(all(e["cwd"] == "/" for e in r.sudo), f"each crossing is run from /: {r.sudo}")
        check(r.events == STOP + UPGRADE + REBOOT + START,
              f"stop the tenant, upgrade, restart the VM, wait for it, start the tenant: {r.events}")
        check("vm-upgrade vmup: stop the tenant, upgrade the VM's system (pacman -Syu), restart the VM and wait for it "
              "to answer, then start the tenant and open its window" in r.out, f"it says what it will do: {r.out[:600]}")
        check(":: Starting full system upgrade..." in r.err and "(3/3) upgrading linux" in r.err,
              f"pacman's output is shown: {r.err[-800:]}")
        check("packages upgraded: 4" in r.out and "kernel: 6.12.1-arch1-1 -> 6.12.4-arch1-1" in r.out
              and "GPU: none leased to this VM" in r.out and "tenant: started" in r.out,
              f"the summary: packages, kernels, GPU, tenant: {r.out[-800:]}")
        check(r.out.index("vm-upgrade vmup: stop") < r.out.index("done:"), "the plan first, the summary last")
        check("switchyard-project-vm: vmup: stopped" in r.err and "switchyard-project-vm: vmup: started" in r.err,
              f"the runner's own stop and start lines reach the User: {r.err[-600:]}")
        check((tmp / "vmstate" / "vms" / SLUG / "vm.json").read_bytes() == vm_json, "vm.json is untouched")


def test_vm_restart_is_the_same_without_the_upgrade() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "vm-restart", SLUG)
        check(r.code == 0 and r.sudo[0]["argv"] == probe()
              and r.events == STOP + REBOOT + START,
              f"stop, restart, wait, start; no upgrade: {r.code} {r.events} {r.said[-800:]}")
        check("packages upgraded" not in r.out and "kernel: 6.12.1-arch1-1 (unchanged)" in r.out
              and "upgrade the VM's system" not in r.out, f"no upgrade said or done: {r.out[-600:]}")
        (tmp / "down").write_text("")  # a VM already down: its restart is what it needs
        r = switchyard(tmp, env, "vm-restart", SLUG)
        check(r.code == 0 and r.events == ["pane stop-panes", "pane reboot", "unit stop", "unit start", "answers", "facts"]
              + START, f"a VM already down is restarted and its tenant started: {r.code} {r.events} {r.said[-800:]}")


# --- failures --------------------------------------------------------------------------------------------------------


def test_a_failed_upgrade_starts_the_tenant_again_without_a_restart() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        (tmp / "guest" / "upgrade-fails").write_text("")
        r = switchyard(tmp, env, "vm-upgrade", SLUG)
        check(r.code == 1 and r.events == STOP + UPGRADE + START,
              f"stop, the failed upgrade, then the tenant started again; no unit stop or start: {r.code} {r.events}")
        check("system upgrade in its VM failed (status 1); the VM is not restarted. Starting the tenant again" in r.out
              and "error: failed to commit transaction" in r.err and "done:" not in r.out,
              f"said, with pacman's own error: {r.said[-1000:]}")
        check((tmp / "guest" / "running").read_text() == "6.12.1-arch1-1\n", "the guest was not restarted")


def test_a_guest_that_never_answers_is_bounded_and_named() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "vm-restart", SLUG, MAINT_START="never", MAINT_BOOT_WAIT="1")
        check(r.code == panes.VM_DOWN and r.events[-1] != "tenant start" and "tenant start" not in r.events[4:],
              f"VM_DOWN, and the tenant is not started: {r.code} {r.events}")
        check("waiting up to 1s for vmup's VM to answer" in r.err
              and "was started but its guest did not answer within 1s" in r.err
              and f"switchyard-project-vm status {SLUG}" in r.err,
              f"the wait and its end are said, naming the VM's status: {r.err[-800:]}")
        check(f"VM restart did not finish (status {panes.VM_DOWN}); the tenant was not started: `switchyard start "
              f"{SLUG}` once its VM answers" in r.out, f"the host names what to do next: {r.out[-600:]}")
        check(r.elapsed < 60, f"bounded: {r.elapsed:.1f}s")


def test_a_start_the_supervisor_refuses_ends_the_wait_with_its_reason() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp, lease=True)
        r = switchyard(tmp, env, "vm-upgrade", SLUG, MAINT_START="fails", MAINT_BOOT_WAIT="120")
        check(r.code == 1 and "tenant start" not in r.events[len(STOP):] and r.elapsed < 60,
              f"ended at once, not at the bound; the tenant not started: {r.code} {r.events} {r.elapsed:.1f}s")
        check("vmup's VM did not start: the GPU lease cannot start: the card is not on vfio-pci (0000:01:00.0 on "
              "nvidia)\\x1b[2J" in r.err and "\x1b" not in r.err, f"the supervisor's reason, printable: {r.err[-600:]}")


def test_a_failure_recorded_before_this_start_does_not_end_the_wait() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        status = tmp / "var" / "lib" / "switchyard-vm-status" / f"{SLUG}.json"
        status.write_text(json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": SLUG, "state": "failed",
                                      "why": "an old failure", "updated_at": time.time() - 3600}))
        r = switchyard(tmp, env, "vm-restart", SLUG)
        check(r.code == 0 and r.events == STOP + REBOOT + START and "an old failure" not in r.said,
              f"a failure from before this start is not this start's: {r.code} {r.events} {r.said[-600:]}")


def test_an_upgrade_of_a_vm_that_does_not_answer_runs_nothing_more() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        (tmp / "down").write_text("")
        r = switchyard(tmp, env, "vm-upgrade", SLUG)
        check(r.code == panes.VM_DOWN and r.events == ["pane stop-panes"]
              and "does not answer, so its system cannot be upgraded; nothing else was run" in r.out
              and f"`switchyard vm-restart {SLUG}`" in r.out,
              f"VM_DOWN, said, its restart named, nothing more run: {r.code} {r.events} {r.said[-600:]}")


# --- the GPU lease ---------------------------------------------------------------------------------------------------


def test_a_lease_survives_and_the_card_is_named() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp, lease=True)
        vm_json = (tmp / "vmstate" / "vms" / SLUG / "vm.json").read_bytes()
        r = switchyard(tmp, env, "vm-upgrade", SLUG)
        check(r.code == 0 and "GPU: NVIDIA GeForce RTX 4070, driver 570.86.16" in r.out,
              f"the leased card's name and driver: {r.code} {r.out[-600:]}")
        check((tmp / "vmstate" / "vms" / SLUG / "vm.json").read_bytes() == vm_json,
              "the lease is in vm.json exactly as it was")
        (tmp / "guest" / "nvidia-fails").write_text("")
        r = switchyard(tmp, env, "vm-restart", SLUG)
        check(r.code == 0 and "GPU: nvidia-smi failed in the VM (status 9): NVIDIA-SMI has failed because it couldn't "
              "communicate with the NVIDIA driver." in r.out and "tenant: started" in r.out,
              f"nvidia-smi's failure said plainly; the tenant still started: {r.code} {r.out[-600:]}")
        check((tmp / "vmstate" / "vms" / SLUG / "vm.json").read_bytes() == vm_json, "and the lease is still as it was")


# --- nothing runs ----------------------------------------------------------------------------------------------------


def test_an_unknown_or_host_slug_or_a_bad_usage_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        for argv in (["vm-upgrade", "other"], ["vm-restart", "../vmup"], ["vm-upgrade", "BAD SLUG"]):
            r = switchyard(tmp, env, *argv)
            check(r.code == 1 and r.sudo == [] and r.events == [] and "has no project VM on this host" in r.out
                  and "`switchyard status`" in r.out and "Nothing was run" in r.out,
                  f"{argv}: no VM record believed, nothing run: {r.code} {r.sudo} {r.said[-400:]}")
        for argv in (["vm-upgrade"], ["vm-restart", SLUG, "now"], ["vm-upgrade", "--yes"], ["vm-upgrade", SLUG, "--", "x"]):
            r = switchyard(tmp, env, *argv)
            check(r.code == 2 and r.sudo == [] and r.events == [] and "usage: switchyard vm-" in r.out,
                  f"{argv}: usage, nothing run: {r.code} {r.said[-400:]}")


def test_no_rule_or_a_caller_the_vm_does_not_record_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "vm-upgrade", SLUG, MAINT_RULE="no")
        check(r.code == 1 and [e["argv"] for e in r.sudo] == [probe()] and r.events == []
              and "sudo would ask for a password" in r.out and "it said: sudo: a password is required" in r.out
              and f"--desktop-user {ME}" in r.out,
              f"no rule: the probe alone, sudo's words shown, nothing stopped: {r.code} {r.sudo} {r.said[-500:]}")
        r = switchyard(tmp, env, "vm-upgrade", SLUG, MAINT_SUDO_UID=str(os.getuid() + 1))
        check(r.code == 2 and r.events == ["pane stop-panes"] and "is not a User of vmup's VM" in r.err
              and "tenant did not stop (status 2); nothing else was run" in r.out,
              f"a caller the VM does not record: refused at the first crossing, nothing else: {r.code} {r.events} "
              f"{r.said[-600:]}")


def test_the_runner_takes_these_words_exactly_and_only_from_its_user() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        sudo = tmp / "host" / "sudo"
        for words, uid, why in ((["upgrade"], str(os.getuid() + 1), "is not a User of"),
                                (["reboot"], "", "no SUDO_UID here"),
                                (["upgrade", "now"], str(os.getuid()), "a pane is"),
                                (["reboot", "--", "-oProxyCommand=touch /tmp/x"], str(os.getuid()), "only `pane SLUG shell`"),
                                (["upgrade", "--", "true"], str(os.getuid()), "only `pane SLUG shell`")):
            for name_ in ("ssh.log", "events.log"):
                (tmp / name_).unlink(missing_ok=True)
            done = subprocess.run([str(sudo), "-n", "-u", ME, str(panes.RUNNER), "pane", SLUG, *words],
                                  env={**env, "MAINT_SUDO_UID": uid}, capture_output=True, text=True, timeout=60)
            ran = (tmp / "events.log").read_text().splitlines()[1:] if (tmp / "events.log").exists() else []
            check(done.returncode == 2 and why in done.stderr and not (tmp / "ssh.log").exists() and ran == [],
                  f"{words} as uid {uid!r}: refused, nothing reached ssh or systemctl: {done.returncode} "
                  f"{done.stderr[-300:]} {ran}")


def test_root_needs_no_rule() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "vm-upgrade", SLUG, MAINT_ROOT_CALLER="1", MAINT_SUDO_UID="0", MAINT_RULE="no")
        root_stop = ["pane stop-panes", "answers", "tenant start-check", "tenant stop"]
        root_start = ["pane start", "answers", "tenant start"]
        check(r.code == 0 and not any("probe" in e["argv"] for e in r.sudo)
              and r.events == root_stop + UPGRADE + REBOOT + root_start,
              f"no probe; SUDO_UID 0 admitted; no window as root: {r.code} {r.events} {r.said[-800:]}")


# --- the command's place ---------------------------------------------------------------------------------------------


def test_both_are_unprivileged_listed_commands_in_paste_images_block() -> None:
    from scripts import switchyard_commands

    for name in ("vm-upgrade", "vm-restart"):
        check(name in switchyard_commands.SWITCHYARD_COMMANDS and name in switchyard_commands.SWITCHYARD_UNPRIVILEGED_COMMANDS
              and name not in switchyard_commands.SWITCHYARD_PRIVILEGED_COMMANDS
              and f"\n  {name}  " in switchyard_commands.switchyard_help_text(),
              f"{name}: a command, unprivileged, in the help")
    text = (SCRIPTS / "switchyard_dispatch.py").read_text()
    check(text.count("from scripts import paste_image") == 1
          and 'in ("paste-image", "vm", "vm-upgrade", "vm-restart", "vm-install-release", "vm-resize"):' in text,
          "they share paste-image's block, adding no import to switchyard_main")


def main() -> int:
    tests = [value for key, value in globals().items() if key.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"OK: {len(tests)} tests, {CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
