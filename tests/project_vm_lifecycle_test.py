#!/usr/bin/env python3
"""SYRD-999: `switchyard start|stop|restart <slug>` on the host, for a tenant moved into its project VM.

- **The whole route, with stand-ins for sudo, ssh and the guest's helpers only:** the host's `switchyard_main` with the
  slug archived here (`tenant_placement.moved_to` is "vm") and a believed VM status record; root's panes rule as a
  stand-in sudo that lands in the runner's own `pane` code as the VM account; a stand-in ssh that runs the runner's
  guest script under bash, with the guest's sudo, getent and the tenant's own `switchyard-tenant-control` stood in.
  Each verb reaches the tenant's helper with its slug and verb, and nothing runs on the copy archived here: no
  configuration load, no resume, no suspension, no launch, no crossing to its owner or to root.
- **The window, as a host tenant's bridge does for its User:** a start with no window opens one (the runner's
  `present` is the start); over an open window, the start alone; a stop ends the VM's attach loops and closes the
  window; a restart keeps an open window, its tabs held off by the lock and reattaching after.
- **Root** (`pkexec switchyard start <slug>`): the verb alone, through the same runner, with no window.
- **A VM that does not answer:** refused with the command that starts the VM; nothing reaches the guest.
- **The wrapper:** no root asked for a moved slug; a host tenant's `restart` needs root exactly as its `start`, and
  runs stop, then start, only after a stop that succeeded.
"""

from __future__ import annotations

import io
import json
import os
import pwd
import signal
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import project_vm_attach as attach  # noqa: E402
from scripts import project_vm_panes as panes, switchyard_commands, team_launcher, tenant_restart  # noqa: E402
from scripts.ticket_board import board_identity  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
SLUG = "vmlife"
HELPERS = "/usr/local/lib/switchyard"


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Patched:
    def __init__(self, target, **values):
        self.target, self.values, self.saved = target, values, {}

    def __enter__(self):
        for name, value in self.values.items():
            self.saved[name] = getattr(self.target, name)
            setattr(self.target, name, value)
        return self

    def __exit__(self, *_):
        for name, value in self.saved.items():
            setattr(self.target, name, value)


def write(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


# The host's root's panes rule, stood in: `sudo -n -u ACCOUNT RUNNER pane SLUG WORDS...`, landing in the runner's own
# `pane` code (project_vm_attach.main) as the VM account would, with the SUDO_UID sudo sets.
STANDIN_SUDO = '''import json, os, sys
from pathlib import Path
tmp = Path(os.environ["LIFE_TMP"])
with open(tmp / "sudo.log", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:3] != ["-n", "-u", os.environ["LIFE_ACCOUNT"]] or args[3] != os.environ["LIFE_RUNNER"] or args[4] != "pane":
    print("stand-in sudo: not the panes rule: " + repr(args), file=sys.stderr)
    sys.exit(1)
sys.path[:0] = [os.environ["LIFE_SCRIPTS"]]
import project_vm_attach
directory = tmp / "vmstate" / "vms" / args[5]
info = json.loads((directory / "vm.json").read_text())
sys.exit(project_vm_attach.main(directory, info, args[6:], {"SUDO_UID": os.environ["LIFE_SUDO_UID"]}))
'''

# ssh to the guest, stood in: `true` answers unless the VM is down; a script runs under bash as the guest would run it,
# its helpers' directory this test's own and its sudo and getent stood in.
STANDIN_SSH = '''import json, os, shlex, subprocess, sys
from pathlib import Path
tmp = Path(os.environ["LIFE_TMP"])
remote = sys.argv[-1]
with open(tmp / "ssh.log", "a") as log:
    log.write(json.dumps(remote) + "\\n")
if (tmp / "down").exists():
    sys.exit(255)
words = shlex.split(remote)
if words[:2] != ["bash", "-c"] or len(words) != 3:
    sys.exit(97)
script = words[2].replace("/usr/local/lib/switchyard", str(tmp / "helpers"))
env = {"PATH": str(tmp / "guestbin") + ":/usr/bin:/bin", "LIFE_TMP": str(tmp), "LANG": "C.UTF-8",
       "LIFE_HELPER_EXIT": os.environ.get("LIFE_HELPER_EXIT", "0")}
sys.exit(subprocess.run(["bash", "-c", script], env=env, stdin=subprocess.DEVNULL).returncode)
'''

GUEST_SUDO = '''#!/bin/bash
# the guest admin's sudo, stood in: options dropped, the command run as this account
while [ "$#" -gt 0 ]; do case "$1" in -n) shift ;; -u) shift 2 ;; *) break ;; esac; done
exec "$@"
'''

GUEST_GETENT = '''#!/bin/bash
echo "$2:x:1:1::$LIFE_TMP/guesthome:/bin/bash"
'''

# The tenant's own control helper in the guest, stood in: says what it was asked, and a start publishes the window's
# hand-off where the real one does.
GUEST_HELPER = '''#!/bin/bash
echo "$1 $2" >> "$LIFE_TMP/helper.log"
echo "guest: $1 $2 done"
if [ "$2" = start ]; then
  mkdir -p "$LIFE_TMP/guesthome/.local/state/switchyard/projects/$1"
  cp "$LIFE_TMP/handoff.json" "$LIFE_TMP/guesthome/.local/state/switchyard/projects/$1/$1-presentation-handoff.json"
fi
exit "${LIFE_HELPER_EXIT:-0}"
'''

# The host's `switchyard` process, as the User (or as root): everything of the archived copy refused if reached.
DRIVER = '''import json, os, sys
from pathlib import Path
from types import SimpleNamespace
tmp = Path(os.environ["LIFE_TMP"])
sys.path[:0] = [os.environ["LIFE_ROOT"]]
from scripts import command_crossing, project_vm_panes as panes, switchyard_dispatch, team_launcher as tl
from scripts.ticket_board import board_identity as bi
bi.VM_STATUS_DIR, bi.TRUSTED_OWNER_UID, bi.ANCHOR = tmp / "var" / "lib" / "switchyard-vm-status", os.getuid(), tmp
touched = []
def forbidden(name):
    def refuse(*a, **k):
        touched.append(name)
        raise AssertionError(name + " ran for the archived host copy")
    return refuse
for holder in (tl, command_crossing):
    for name in ("_load_switchyard_project_config_for_command", "resume_tenant", "suspend_tenant", "launch_project",
                 "prepare_project_desktop", "present_project_board", "_switchyard_exec_through_tenant_control",
                 "_switchyard_exec_with_root", "load_project_config"):
        if hasattr(holder, name):
            setattr(holder, name, forbidden(name))
tl._resolve_switchyard_project = lambda project: SimpleNamespace(slug=project, config_path=tmp / "nowhere.toml")
if os.environ.get("LIFE_ROOT_CALLER"):
    os.geteuid = lambda: 0
panes.showing = lambda slug, uid: int(os.environ["LIFE_SHOWING"])
tl.close_desktop_presentation = lambda slug, caller, print_func=print: print("CLOSED " + slug + " " + caller) or 0
tl.untrusted_root_executable_reasons = lambda *a, **k: []
tl.write_desktop_layout = lambda path, layout, **k: ""
tl.desktop_state_dir = lambda project, user: tmp
tl.launch_konsole_window = lambda path, **k: print("WINDOW " + str(path)) or 0
code = switchyard_dispatch.switchyard_main(sys.argv[1:])
print("EXIT " + str(code) + " " + json.dumps(touched))
'''


def stage(tmp: Path) -> dict:
    """The host with SLUG archived here and moved to its VM, the VM's state, and the guest's stand-ins."""
    registry = tmp / "registry"
    write(registry / f"{SLUG}.json", json.dumps({
        "schema": "switchyard.project-registry.v1", "slug": SLUG,
        "placement": {"state": "archived", "moved_to": "vm", "at": "2026-12-07T00:00:00Z", "by": "test"}}))
    status_dir = tmp / "var" / "lib" / "switchyard-vm-status"
    write(status_dir / f"{SLUG}.json", json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": SLUG,
                                                    "board_port": 1}))
    for path in (tmp, tmp / "var", tmp / "var" / "lib", status_dir):
        path.chmod(0o755)
    write(tmp / "vmstate" / "vms" / SLUG / "vm.json", json.dumps({
        "slug": SLUG, "ssh_port": 40022, "board_port": 21527, "board_ui_users": [{"account": ME, "uid": os.getuid()}]}))
    write(tmp / "host" / "sudo", f"#!{sys.executable}\n" + STANDIN_SUDO, 0o755)
    write(tmp / "hostbin" / "ssh", f"#!{sys.executable}\n" + STANDIN_SSH, 0o755)
    write(tmp / "guestbin" / "sudo", GUEST_SUDO, 0o755)
    write(tmp / "guestbin" / "getent", GUEST_GETENT, 0o755)
    write(tmp / "helpers" / SLUG / "switchyard-tenant-control", GUEST_HELPER, 0o755)
    write(tmp / "helpers" / SLUG / "control-grant.json", json.dumps({"authorized_user": ME}))
    write(tmp / "handoff.json", json.dumps({
        "schema": team_launcher.PRESENTATION_HANDOFF_SCHEMA, "project": SLUG, "layout": "separate", "slot_count": 2,
        "slot_titles": ["director", "main"]}))
    return {"PATH": f"{tmp / 'hostbin'}:/usr/bin:/bin", "HOME": str(tmp / "home"), "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "LIFE_TMP": str(tmp), "LIFE_ROOT": str(ROOT), "LIFE_SCRIPTS": str(SCRIPTS),
            "LIFE_ACCOUNT": ME, "LIFE_RUNNER": str(panes.RUNNER), "LIFE_SUDO_UID": str(os.getuid()),
            "LIFE_SHOWING": "0", "SWITCHYARD_SUDO_BIN": str(tmp / "host" / "sudo"),
            "SWITCHYARD_PROJECT_REGISTRY_DIR": str(registry)}


def switchyard(tmp: Path, env: dict, *argv: str, **changes: str) -> SimpleNamespace:
    for name in ("sudo.log", "ssh.log", "helper.log"):
        (tmp / name).unlink(missing_ok=True)
    done = subprocess.run([sys.executable, "-s", "-B", "-c", DRIVER, *argv], capture_output=True, text=True,
                          env={**env, **changes}, cwd=str(tmp), timeout=120)

    def lines(name: str, decode=json.loads) -> list:
        path = tmp / name
        return [decode(line) for line in path.read_text().splitlines()] if path.exists() else []

    return SimpleNamespace(out=done.stdout, err=done.stderr, sudo=lines("sudo.log"), ssh=lines("ssh.log"),
                           helper=lines("helper.log", str), exit=done.stdout.strip().splitlines()[-1:] or [""])


def pane(verb: str) -> list[str]:
    return ["-n", "-u", ME, str(panes.RUNNER), "pane", SLUG, verb]


# --- the whole route -------------------------------------------------------------------------------------------------


def test_each_verb_reaches_the_tenants_own_helper_in_its_vm_and_nothing_here() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        for argv, showing, sudo, helper, said in (
                (["start", SLUG], "1", [pane("start")], [f"{SLUG} start"], f"guest: {SLUG} start done"),
                (["stop", SLUG], "1", [pane("stop")], [f"{SLUG} stop"], f"CLOSED {SLUG} {ME}"),
                (["restart", SLUG], "1", [pane("restart")], [f"{SLUG} stop", f"{SLUG} start"],
                 f"guest: {SLUG} start done"),
                (["START", SLUG], "1", [pane("start")], [f"{SLUG} start"], "")):
            r = switchyard(tmp, env, *argv, LIFE_SHOWING=showing)
            check(r.exit == ["EXIT 0 []"] and r.sudo == sudo and r.helper == helper and said in r.out,
                  f"{argv}: through root's panes rule as the VM account, to the tenant's own helper in the guest with "
                  f"its slug and verb, its output passed on, and nothing of the copy here: {r.exit} {r.sudo} "
                  f"{r.helper} {r.out[-600:]} {r.err[-1200:]}")
            check(r.ssh[0] == "bash -c true" and all(f"/usr/local/lib/switchyard/{SLUG}/switchyard-tenant-control"
                                                     in s for s in r.ssh[1:]) and len(r.ssh) == 2,
                  f"{argv}: the guest asked first, then one script: {r.ssh}")
        stamp = tmp / "vmstate" / "vms" / SLUG / "pane-present.at"
        check(stamp.is_file() and (tmp / "vmstate" / "vms" / SLUG / "pane-present.lock").is_file(),
              "a start stamps the tabs' lock as a tab's own launch does, so no tab launches the tenant beside it")


def test_a_start_with_no_window_opens_it_as_a_host_tenants_start_does() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "start", SLUG)
        check(r.exit == ["EXIT 0 []"] and r.sudo == [pane("present")] and r.helper == [f"{SLUG} start"]
              and f"WINDOW {tmp / f'{SLUG}-presentation-layout.json'}" in r.out,
              f"one launch in the VM, its hand-off taken, the window opened here: {r.sudo} {r.helper} {r.out[-800:]} "
              f"{r.err[-800:]}")
        handoff = tmp / "guesthome" / ".local" / "state" / "switchyard" / "projects" / SLUG / f"{SLUG}-presentation-handoff.json"
        check(not handoff.exists(), "the hand-off is taken, not left for a later window")
        r = switchyard(tmp, env, "restart", SLUG)
        check(r.exit == ["EXIT 0 []"] and r.sudo == [pane("stop"), pane("present")]
              and r.helper == [f"{SLUG} stop", f"{SLUG} start"] and "WINDOW" in r.out,
              f"a restart with no window: stop, then the start that opens it: {r.sudo} {r.helper} {r.err[-800:]}")
        r = switchyard(tmp, env, "restart", SLUG, LIFE_HELPER_EXIT="4")
        check(r.exit == ["EXIT 4 []"] and r.sudo == [pane("stop")] and r.helper == [f"{SLUG} stop"]
              and "WINDOW" not in r.out, f"a stop that failed starts nothing: {r.sudo} {r.helper} {r.exit}")
        r = switchyard(tmp, env, "start", SLUG, LIFE_SHOWING="1")
        check(r.sudo == [pane("start")] and "WINDOW" not in r.out, f"never a second window: {r.sudo} {r.out[-300:]}")
        r = switchyard(tmp, env, "stop", SLUG, LIFE_SHOWING="0", LIFE_HELPER_EXIT="4")
        check(r.exit == ["EXIT 4 []"] and "CLOSED" not in r.out, f"a stop that failed leaves the window: {r.out}")


def test_root_runs_the_verb_alone() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        for verb in ("start", "stop", "restart"):
            r = switchyard(tmp, env, verb, SLUG, LIFE_ROOT_CALLER="1", LIFE_SUDO_UID="0")
            check(r.exit == ["EXIT 0 []"] and r.sudo == [pane(verb)] and "WINDOW" not in r.out and "CLOSED" not in r.out
                  and r.helper == ([f"{SLUG} stop", f"{SLUG} start"] if verb == "restart" else [f"{SLUG} {verb}"]),
                  f"pkexec {verb}: the same runner, root's caller let through for this word, no desktop here: "
                  f"{r.sudo} {r.helper} {r.out[-400:]} {r.err[-800:]}")
        r = switchyard(tmp, env, "start", SLUG, LIFE_SHOWING="1", LIFE_SUDO_UID="4242")
        check(r.exit == ["EXIT 2 []"] and r.ssh == [] and r.helper == [] and "uid 4242 is not a User of" in r.err,
              f"an account the VM does not record as its User runs nothing there: {r.exit} {r.err[-400:]}")


def test_a_vm_that_does_not_answer_runs_nothing_and_names_its_start() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        (tmp / "down").write_text("")
        for argv, showing in ((["start", SLUG], "1"), (["start", SLUG], "0"), (["stop", SLUG], "1"),
                              (["restart", SLUG], "1"), (["restart", SLUG], "0")):
            r = switchyard(tmp, env, *argv, LIFE_SHOWING=showing)
            check(r.exit == [f"EXIT {attach.VM_DOWN} []"] and r.ssh == ["bash -c true"] and r.helper == []
                  and f"{SLUG}'s VM does not answer" in r.err
                  and f"Start it with `sudo -u {ME} /opt/switchyard/current/scripts/switchyard-project-vm start {SLUG}`"
                  in r.err and "nothing was run" in r.err and "--desktop-user" not in r.out + r.err
                  and "CLOSED" not in r.out and "WINDOW" not in r.out,
                  f"{argv} (window {showing}): refused, the VM's start named, nothing in the guest: {r.exit} {r.ssh} "
                  f"{r.err[-600:]} {r.out[-400:]}")
    check(panes.VM_DOWN == attach.VM_DOWN, "the host reads the runner's own status for a VM that does not answer")


def test_a_moved_slug_with_no_believed_vm_record_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        (tmp / "var" / "lib" / "switchyard-vm-status" / f"{SLUG}.json").chmod(0o666)
        r = switchyard(tmp, env, "start", SLUG)
        check(r.exit == ["EXIT 1 []"] and r.sudo == [] and "holds no record of that VM it believes" in r.out
              and "archived copy here stays stopped" in r.out, f"refused, nothing run anywhere: {r.out} {r.err[-400:]}")
        (tmp / "var" / "lib" / "switchyard-vm-status" / f"{SLUG}.json").chmod(0o644)
        r = switchyard(tmp, env, "start", SLUG, "--discard-worktree-changes", "main")
        check(r.exit == ["EXIT 2 []"] and r.sudo == [] and "in the VM" in r.out,
              f"the discard flag is for the worktrees in the VM: {r.out}")


def test_a_host_tenant_is_left_to_its_own_route() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        (tmp / "registry" / f"{SLUG}.json").write_text(json.dumps({"schema": "switchyard.project-registry.v1",
                                                                  "slug": SLUG}))
        for verb in ("start", "stop"):
            r = switchyard(tmp, env, verb, SLUG)
            check(r.sudo == [] and "_load_switchyard_project_config_for_command" in r.err,
                  f"{verb} of a tenant that runs here loads its configuration as before, and never asks a VM: "
                  f"{r.sudo} {r.err[-300:]}")


# --- the runner's pieces -----------------------------------------------------------------------------------------


def test_the_guest_script_runs_the_tenants_helper_for_each_verb() -> None:
    helper = f"{HELPERS}/{SLUG}/switchyard-tenant-control"
    for verb, steps in (("start", ["start"]), ("stop", ["stop"]), ("restart", ["stop", "start"])):
        script = attach.lifecycle_script(SLUG, verb)
        runs = [line for line in script.splitlines() if line.startswith("run ")]
        check(runs == [f"run {helper} {SLUG} {step} </dev/null || exit $?" for step in steps]
              and f"{HELPERS}/{SLUG}/control-grant.json" in script,
              f"{verb}: as the grant's User, through the tenant's own helper, stopping at the first failure: {runs}")
        check(("presentation-handoff.json" in script) == ("start" in steps),
              f"{verb}: a start takes away the hand-off it wrote, so no window is handed a stale one")


def test_root_is_a_caller_for_the_lifecycle_words_only() -> None:
    info = {"slug": SLUG, "board_ui_users": [{"account": "eric", "uid": 1000}]}
    check(attach.check_caller(info, {"SUDO_UID": "0"}, root=True) == 0, "root, for a lifecycle word")
    for env, root in (({"SUDO_UID": "0"}, False), ({"SUDO_UID": "4242"}, True), ({}, True)):
        try:
            attach.check_caller(info, env, root=root)
            check(False, f"{env} root={root} refused")
        except attach.PaneRefusal:
            check(True, "")
    seen = []
    with Patched(attach, lifecycle=lambda d, i, verb: seen.append(verb) or 0, present=lambda *a, **k: (0, ""),
                 vm_down=lambda *a, **k: False, attach=lambda *a, **k: seen.append("attach") or 0), \
            redirect_stderr(io.StringIO()):
        codes = [attach.main(Path("/v"), {"slug": SLUG, **info}, words, {"SUDO_UID": "0"})
                 for words in (["start"], ["stop"], ["restart"], ["present"], ["attach", "0"])]
    check(codes[:3] == [0, 0, 0] and codes[3:] == [2, 2] and seen == ["start", "stop", "restart"],
          f"root may start, stop and restart the tenant, never open or attach a window as the VM's User: {codes} {seen}")


def test_a_stop_ends_this_accounts_attach_loops_for_the_slug_alone() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        proc = Path(name)
        lines = {"201": ["/usr/bin/python3", "-I", str(panes.RUNNER), "pane", SLUG, "attach", "0"],
                 "202": ["python3", "/opt/switchyard/releases/x/scripts/switchyard-project-vm", "pane", SLUG, "attach",
                         "viewer"],
                 "203": ["python3", str(panes.RUNNER), "pane", "other", "attach", "0"],
                 "204": ["python3", str(panes.RUNNER), "pane", SLUG, "stop"],
                 "205": ["/bin/sh", "not-the-runner", "pane", SLUG, "attach", "1"],
                 str(os.getpid()): ["python3", str(panes.RUNNER), "pane", SLUG, "attach", "2"]}
        for pid, words in lines.items():
            (proc / pid).mkdir()
            (proc / pid / "cmdline").write_bytes(b"\0".join(w.encode() for w in words) + b"\0")
        (proc / "self").mkdir()
        killed = []
        ended = attach.end_attaches(SLUG, proc=proc, kill=lambda pid, sig: killed.append((pid, sig)))
        check(ended == 2 and sorted(killed) == [(201, signal.SIGTERM), (202, signal.SIGTERM)],
              f"this slug's attach loops, by the runner's name wherever it lives, never another slug's, a lifecycle "
              f"run or this process: {killed}")
        killed.clear()
        check(attach.end_attaches(SLUG, proc=proc, kill=lambda pid, sig: killed.append(pid), uid=os.getuid() + 1) == 0
              and killed == [], f"another account's processes are never signalled: {killed}")


def test_the_runner_holds_the_tabs_lock_and_ends_their_loops_only_for_a_stop() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        directory = Path(name)
        info = {"slug": SLUG, "ssh_port": 1}
        events = []
        locks = []

        def run(argv, **kw):
            events.append("ssh")
            return SimpleNamespace(returncode=0)

        real_flock = attach.fcntl.flock
        with Patched(attach, vm_down=lambda *a, **k: False), \
                Patched(attach.fcntl, flock=lambda f, op: locks.append(Path(f.name).name)), \
                redirect_stderr(io.StringIO()) as err:
            for verb in ("start", "stop", "restart"):
                events.clear()
                code = attach.lifecycle(directory, info, verb, run=run, now=lambda: 1234.0,
                                        end=lambda slug: events.append(f"end {slug}") or 3)
                check(code == 0 and events == ([f"end {SLUG}", "ssh"] if verb == "stop" else ["ssh"]),
                      f"{verb}: the tabs' loops end before a stop and only for one: {events}")
        check(attach.fcntl.flock is real_flock and locks == ["pane-present.lock"] * 3,
              f"each under the tabs' own lock: {locks}")
        check("detached 3 tabs" in err.getvalue(), f"what the stop ended is said: {err.getvalue()}")
        check((directory / "pane-present.at").read_text() == "1234.0", "a start stamps it, as a tab's launch does")
        (directory / "pane-present.at").write_text("1.0")
        with Patched(attach, vm_down=lambda *a, **k: False), redirect_stderr(io.StringIO()):
            attach.lifecycle(directory, info, "stop", run=run, now=lambda: 99.0, end=lambda slug: 0)
            attach.lifecycle(directory, info, "start", run=lambda *a, **k: SimpleNamespace(returncode=4),
                             now=lambda: 99.0, end=lambda slug: 0)
        check((directory / "pane-present.at").read_text() == "1.0", "neither a stop nor a failed start stamps it")


def test_present_asks_the_guest_first() -> None:
    with Patched(attach, guest_answers=lambda *a, **k: False,
                 present=lambda *a, **k: check(False, "no launch on a VM that does not answer")), \
            redirect_stderr(io.StringIO()) as err:
        code = attach.main(Path("/v"), {"slug": SLUG, "board_ui_users": [{"account": ME, "uid": os.getuid()}]},
                           ["present"], {"SUDO_UID": str(os.getuid())})
    check(code == attach.VM_DOWN and "does not answer" in err.getvalue() and "start vmlife`" in err.getvalue(),
          f"a window's launch on a VM down is refused the same way: {code} {err.getvalue()}")


# --- the wrapper and a host tenant's restart ---------------------------------------------------------------------


def test_the_wrapper_asks_no_root_for_a_moved_slug() -> None:
    served = []
    with Patched(team_launcher, _tenant_control_can_serve=lambda argv: served.append(list(argv)) or False):
        with Patched(switchyard_commands, _moved_into_vm=lambda project: project == SLUG):
            for verb in ("start", "stop", "restart"):
                check(team_launcher.switchyard_invocation_requires_root([verb, SLUG]) is False,
                      f"{verb} {SLUG}: through root's panes rule as this User, no root here")
            check(served == [], f"and the tenant's bridge is not asked: {served}")
            for argv, wanted in ((["start", "host"], True), (["stop", "host"], True), (["restart", "host"], True),
                                 (["start", SLUG, "x"], True), (["upgrade", SLUG], True)):
                check(team_launcher.switchyard_invocation_requires_root(argv) is wanted, f"{argv}: as before")
            check(served == [["start", "host"], ["stop", "host"], ["start", "host"], ["start", SLUG, "x"],
                             ["upgrade", SLUG]],
                  f"a host tenant's restart is asked of its bridge as its start: {served}")
    with Patched(switchyard_commands, _moved_into_vm=lambda project: False), \
            Patched(team_launcher, _tenant_control_can_serve=lambda argv: True):
        check(team_launcher.switchyard_invocation_requires_root(["restart", "host"]) is False,
              "a restart its bridge serves, as a start it serves, needs no root")
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        old = os.environ.get("SWITCHYARD_PROJECT_REGISTRY_DIR")
        os.environ["SWITCHYARD_PROJECT_REGISTRY_DIR"] = name
        try:
            write(Path(name) / f"{SLUG}.json", json.dumps({"schema": "switchyard.project-registry.v1", "placement": {
                "state": "archived", "moved_to": "vm"}}))
            write(Path(name) / "host.json", json.dumps({"schema": "switchyard.project-registry.v1"}))
            check(switchyard_commands._moved_into_vm(SLUG) and not switchyard_commands._moved_into_vm("host")
                  and not switchyard_commands._moved_into_vm("../x") and not switchyard_commands._moved_into_vm(""),
                  "root's registry decides, and nothing else")
        finally:
            if old is None:
                os.environ.pop("SWITCHYARD_PROJECT_REGISTRY_DIR", None)
            else:
                os.environ["SWITCHYARD_PROJECT_REGISTRY_DIR"] = old


def test_a_host_tenants_restart_is_its_stop_then_its_start() -> None:
    ran = []
    codes = {}

    def run(argv, **kw):
        ran.append(argv[1:])
        return SimpleNamespace(returncode=codes.get(argv[1], 0))

    program = str(ROOT / "switchyard")
    with Patched(team_launcher, _resolve_switchyard_project=lambda p: SimpleNamespace(slug="hostp")):
        check(tenant_restart.restart_command(["hostp"], run=run) == 0 and ran == [["stop", "hostp"], ["start", "hostp"]],
              f"stop, then start, as two runs of this launcher, each crossing as it would typed: {ran}")
        ran.clear()
        codes["stop"] = 3
        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            code = tenant_restart.restart_command(["hostp"], run=run)
        check(code == 3 and ran == [["stop", "hostp"]] and "not started again" in out.getvalue(),
              f"a stop that failed starts nothing: {ran} {out.getvalue()}")
    seen = []
    with Patched(team_launcher, _resolve_switchyard_project=lambda p: SimpleNamespace(slug=SLUG)), \
            Patched(panes, lifecycle=lambda slug, verb, **k: seen.append((slug, verb)) or 0):
        import scripts.tenant_placement as placement
        with Patched(placement, moved_to=lambda slug: "vm"):
            check(tenant_restart.restart_command([SLUG], run=lambda *a, **k: check(False, "no host run")) == 0
                  and seen == [(SLUG, "restart")], f"a moved tenant's restart is its VM's: {seen}")
    check(Path(program).is_file(), f"the launcher it reruns is this release's own `switchyard`: {program}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_lifecycle_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
