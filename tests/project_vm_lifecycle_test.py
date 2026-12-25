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
if args[6:] == ["probe"]:
    sys.exit(0)  # the rule is installed; the runner's `probe` does nothing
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
def resolve(project):
    if os.environ.get("LIFE_UNKNOWN"):
        raise SystemExit("switchyard: unknown project '" + project + "'")
    return SimpleNamespace(slug=project, config_path=tmp / "nowhere.toml")
tl._resolve_switchyard_project = resolve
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
                (["restart", SLUG], "1", [pane("restart")], [f"{SLUG} start-check", f"{SLUG} stop", f"{SLUG} start"],
                 f"guest: {SLUG} start done"),
                # SYRD-1085: it loaded the archived configuration, and refused over a role the VM had changed since
                (["recover-display", SLUG], "1", [pane("recover-display")], [f"{SLUG} recover-display"],
                 f"{SLUG}'s Director display was recovered"),
                (["START", SLUG], "1", [pane("start")], [f"{SLUG} start"], "")):
            r = switchyard(tmp, env, *argv, LIFE_SHOWING=showing)
            check(r.exit == ["EXIT 0 []"] and r.sudo == sudo and r.helper == helper and said in r.out,
                  f"{argv}: through root's panes rule as the VM account, to the tenant's own helper in the guest with "
                  f"its slug and verb, its output passed on, and nothing of the copy here: {r.exit} {r.sudo} "
                  f"{r.helper} {r.out[-600:]} {r.err[-1200:]}")
            check(r.ssh[0] == "bash -c true" and all(f"/usr/local/lib/switchyard/{SLUG}/switchyard-tenant-control"
                                                     in s for s in r.ssh[1:]) and len(r.ssh) == (3 if argv[0] == "restart" else 2),
                  f"{argv}: the guest asked first, then one script; a restart asks whether it would start again "
                  f"before it (SYRD-1094): {r.ssh}")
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
        check(r.exit == ["EXIT 0 []"] and r.sudo == [pane("stop-panes"), pane("present")]
              and r.helper == [f"{SLUG} start-check", f"{SLUG} stop", f"{SLUG} start"] and "WINDOW" in r.out,
              f"a restart with no window: stop-panes, then the start that opens it: {r.sudo} {r.helper} {r.err[-800:]}")
        r = switchyard(tmp, env, "restart", SLUG, LIFE_HELPER_EXIT="4")
        check(r.exit == ["EXIT 4 []"] and r.sudo == [pane("stop-panes"), [*pane("stop-panes")[:-1], "probe"]]  # then: is it the rule?
              and r.helper == [f"{SLUG} start-check", f"{SLUG} stop"]  # a check it cannot answer holds nothing
              and "could not check first" in r.err and "WINDOW" not in r.out, f"a stop that failed starts nothing: {r.sudo} {r.helper} {r.exit}")
        r = switchyard(tmp, env, "start", SLUG, LIFE_SHOWING="1")
        check(r.sudo == [pane("start")] and "WINDOW" not in r.out, f"never a second window: {r.sudo} {r.out[-300:]}")
        r = switchyard(tmp, env, "stop", SLUG, LIFE_SHOWING="0", LIFE_HELPER_EXIT="4")
        check(r.exit == ["EXIT 4 []"] and "CLOSED" not in r.out, f"a stop that failed leaves the window: {r.out}")


def test_the_directors_recovery_says_where_its_window_is_and_what_failed() -> None:
    """SYRD-1085, points past the crossing itself, which the table above holds."""
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "recover-display", SLUG, LIFE_SHOWING="0")
        check(r.exit == ["EXIT 0 []"] and r.helper == [f"{SLUG} recover-display"] and "WINDOW" not in r.out
              and f"no window of {SLUG} is open here: `switchyard {SLUG}` opens it" in r.out,
              f"recovered with no window open: it says how to open one, and starts nothing else: {r.helper} {r.out}")
        r = switchyard(tmp, env, "recover-display", SLUG, LIFE_SHOWING="1", LIFE_HELPER_EXIT="4")
        check(r.exit == ["EXIT 4 []"] and "was recovered" not in r.out, f"a recovery that failed says so: {r.out}")
        check(not (tmp / "vmstate" / "vms" / SLUG / "pane-present.at").exists(),
              "a recovery is not a launch, so no tab takes it for one")
        r = switchyard(tmp, env, "recover-display", SLUG, LIFE_SHOWING="1", LIFE_UNKNOWN="1")
        check(r.exit == ["EXIT 0 []"] and r.helper == [f"{SLUG} recover-display"],
              f"a project created in its own VM, with no copy here at all, is recovered the same way: {r.out} {r.err[-500:]}")
        registry = tmp / "registry" / f"{SLUG}.json"
        registry.write_text(json.dumps({"schema": "switchyard.project-registry.v1", "slug": SLUG, "placement": {
            "state": "archived", "moved_to": "host", "at": "2026-12-07T00:00:00Z", "by": "test"}}))
        r = switchyard(tmp, env, "recover-display", SLUG)
        check(r.sudo == [] and "AssertionError" not in r.err and "Recover it on the host" in r.err,
              f"in a VM the project left, the archived copy is not recovered either: {r.out} {r.err[-500:]}")


def test_root_runs_the_verb_alone() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        for verb in ("start", "stop", "restart"):
            r = switchyard(tmp, env, verb, SLUG, LIFE_ROOT_CALLER="1", LIFE_SUDO_UID="0")
            check(r.exit == ["EXIT 0 []"] and r.sudo == [pane(verb)] and "WINDOW" not in r.out and "CLOSED" not in r.out
                  and r.helper == ([f"{SLUG} start-check", f"{SLUG} stop", f"{SLUG} start"] if verb == "restart"
                                   else [f"{SLUG} {verb}"]),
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
                              (["restart", SLUG], "1"), (["restart", SLUG], "0"),
                              (["recover-display", SLUG], "1")):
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
        for verb in ("start", "stop", "recover-display"):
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
    with Patched(attach, lifecycle=lambda d, i, verb, **k: seen.append(verb) or 0, present=lambda *a, **k: (0, ""),
                 vm_down=lambda *a, **k: False, attach=lambda *a, **k: seen.append("attach") or 0), \
            redirect_stderr(io.StringIO()):
        codes = [attach.main(Path("/v"), {"slug": SLUG, **info}, words, {"SUDO_UID": "0"})
                 for words in (["start"], ["stop"], ["stop-panes"], ["restart"], ["present"], ["attach", "0"])]
    check(codes[:4] == [0, 0, 0, 0] and codes[4:] == [2, 2] and seen == ["start", "stop", "stop-panes", "restart"],
          f"root may start, stop, stop-panes and restart the tenant, never open or attach a window: {codes} {seen}")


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
                check(code == 0 and events == ([f"end {SLUG}", "ssh"] if verb == "stop" else
                                               ["ssh", "ssh"] if verb == "restart" else ["ssh"]),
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
        with Patched(switchyard_commands, _runs_elsewhere=lambda argv: argv[1:] == [SLUG]):
            for verb in ("start", "stop", "restart"):
                check(team_launcher.switchyard_invocation_requires_root([verb, SLUG]) is False,
                      f"{verb} {SLUG}: through root's panes rule as this User, no root here")
            check(served == [], f"and the tenant's bridge is not asked: {served}")
            for argv, wanted in ((["start", "host"], True), (["stop", "host"], True), (["restart", "host"], True),
                                 (["start", SLUG, "x"], True), (["upgrade", "host"], True)):
                check(team_launcher.switchyard_invocation_requires_root(argv) is wanted, f"{argv}: as before")
            check(served == [["start", "host"], ["stop", "host"], ["start", "host"], ["start", SLUG, "x"],
                             ["upgrade", "host"]],
                  f"a host tenant's restart is asked of its bridge as its start: {served}")
    with Patched(switchyard_commands, _runs_elsewhere=lambda argv: False), \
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
            elsewhere = switchyard_commands._runs_elsewhere
            check(elsewhere(["start", SLUG]) and not elsewhere(["start", "host"])
                  and not elsewhere(["start", "../x"]) and not elsewhere(["start", ""]),
                  "root's registry decides, and nothing else")
            with Patched(panes, vm_project=lambda slug: ME if slug in ("native", "host") else ""):
                check(elsewhere(["recover-display", "native"]) and not elsewhere(["recover-display", "host"])
                      and not elsewhere(["recover-display", "nosuch"]) and not elsewhere(["upgrade", "native"]),
                      "SYRD-1085: a project created in its own VM is recovered there without root; one with a copy here "
                      "that runs here is not taken for one, whatever VM record is left")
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
        check(tenant_restart.restart_command(["hostp"], run=run) == 0 and ran == [["start", "hostp", "--check"], ["stop", "hostp"], ["start", "hostp"]],
              f"ask whether it would start (SYRD-1094), stop, then start, as three runs of this launcher, each crossing as it would typed: {ran}")
        ran.clear()
        codes["stop"] = 3
        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            code = tenant_restart.restart_command(["hostp"], run=run)
        check(code == 3 and ran == [["start", "hostp", "--check"], ["stop", "hostp"]] and "not started again" in out.getvalue(),
              f"a stop that failed starts nothing: {ran} {out.getvalue()}")
    seen = []
    with Patched(team_launcher, _resolve_switchyard_project=lambda p: SimpleNamespace(slug=SLUG)), \
            Patched(panes, lifecycle=lambda slug, verb, **k: seen.append((slug, verb)) or 0):
        import scripts.tenant_placement as placement
        with Patched(placement, moved_to=lambda slug: "vm"):
            check(tenant_restart.restart_command([SLUG], run=lambda *a, **k: check(False, "no host run")) == 0
                  and seen == [(SLUG, "restart")], f"a moved tenant's restart is its VM's: {seen}")
    check(Path(program).is_file(), f"the launcher it reruns is this release's own `switchyard`: {program}")


# --- SYRD-1028: VM power follows tenant start/stop, boot enablement, GPU lease and start errors ---------------------

POWER_SUDO = '''import json, os, sys
from pathlib import Path
tmp = Path(os.environ["LIFE_TMP"])
args = sys.argv[1:]
with open(tmp / "sudo.log", "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[:3] != ["-n", "-u", os.environ["LIFE_ACCOUNT"]] or args[3] != os.environ["LIFE_RUNNER"] or args[4] != "pane":
    print("stand-in sudo: not the panes rule: " + repr(args), file=sys.stderr)
    sys.exit(1)
sys.path[:0] = [os.environ["LIFE_SCRIPTS"]]
os.environ["SUDO_UID"] = os.environ["LIFE_SUDO_UID"]
import project_vm, project_vm_attach
project_vm.account_home = lambda: tmp / "vmstate"
project_vm.status.DEFAULT_STATUS_DIR = tmp / "var" / "lib" / "switchyard-vm-status"
ports_raw = os.environ.get("LIFE_HOST_PORTS", "{}")
project_vm.host_ports.host_board_ports = lambda: {int(k): v for k, v in json.loads(ports_raw).items()}
if os.environ.get("LIFE_GPU_DEVICES"):
    project_vm.gpu.DEVICES = Path(os.environ["LIFE_GPU_DEVICES"])
project_vm_attach.BOOT_WAIT = float(os.environ.get("LIFE_BOOT_WAIT", "5"))
project_vm_attach.BOOT_POLL = 0.05
# Delayed board readiness: if LIFE_BOARD_AFTER > 0, board answers only after N status reads following boot.
board_after = int(os.environ.get("LIFE_BOARD_AFTER", "0"))
orig_read = project_vm.status.read
reads = [0]
def phased_read(sdir, slug):
    rec = orig_read(sdir, slug)
    if board_after and (tmp / "booting_board").exists():
        reads[0] += 1
        if reads[0] >= board_after:
            (tmp / "booting_board").unlink(missing_ok=True)
            rec = {**rec, "state": "running", "board": {"answers": True}, "updated_at": rec.get("updated_at", 0) + 1}
            project_vm.status.write(sdir, slug, rec)
            with open(tmp / "events.log", "a") as ev:
                ev.write("board ready\\n")
    return rec
project_vm.status.read = phased_read
sys.exit(project_vm.main(args[4:]))
'''

POWER_SYSTEMCTL = '''import json, os, sys, time
from pathlib import Path
tmp = Path(os.environ["LIFE_TMP"])
slug = os.environ["LIFE_SLUG"]
words = sys.argv[1:]
assert words[0] == "--user", words
verb = words[1]
if verb == "is-active":
    sys.exit(0 if (tmp / "hung-active").exists() else (3 if (tmp / "down").exists() else 0))
if verb == "is-enabled":
    sys.exit(0 if (tmp / "enabled").exists() else 1)
with open(tmp / "events.log", "a") as ev:
    ev.write(f"unit {verb}\\n")
sfile = tmp / "var" / "lib" / "switchyard-vm-status" / f"{slug}.json"
if verb == "disable":
    (tmp / "enabled").unlink(missing_ok=True)
elif verb == "enable":
    (tmp / "enabled").write_text("1")
elif verb == "stop":
    (tmp / "down").write_text("")
    sfile.write_text(json.dumps({"schema": "switchyard.project-vm-status.v1", "slug": slug, "state": "stopped",
                                 "board": {}, "updated_at": time.time()}))
elif verb == "start":
    mode = os.environ.get("LIFE_VM_START", "ok")
    if mode == "sup-fail":
        sfile.write_text(json.dumps({"schema": "switchyard.project-vm-status.v1", "slug": slug, "state": "failed",
                                     "why": "passt failed\\x1b[2J", "updated_at": time.time() + 1}))
    elif mode == "board-never":
        (tmp / "down").unlink(missing_ok=True)
        sfile.write_text(json.dumps({"schema": "switchyard.project-vm-status.v1", "slug": slug, "state": "running",
                                     "board": {"answers": False}, "updated_at": time.time() + 1}))
    elif mode == "delayed-board":
        (tmp / "down").unlink(missing_ok=True)
        (tmp / "booting_board").write_text("1")
        sfile.write_text(json.dumps({"schema": "switchyard.project-vm-status.v1", "slug": slug, "state": "running",
                                     "board": {"answers": False}, "updated_at": time.time() + 1}))
    else:
        (tmp / "down").unlink(missing_ok=True)
        sfile.write_text(json.dumps({"schema": "switchyard.project-vm-status.v1", "slug": slug, "state": "running",
                                     "board": {"answers": True}, "updated_at": time.time() + 1}))
'''

POWER_GUEST_HELPER = '''#!/bin/bash
echo "tenant $2" >> "$LIFE_TMP/events.log"
echo "$1 $2" >> "$LIFE_TMP/helper.log"
echo "guest: $1 $2 done"
if [ "$2" = start ]; then
  mkdir -p "$LIFE_TMP/guesthome/.local/state/switchyard/projects/$1"
  cp "$LIFE_TMP/handoff.json" "$LIFE_TMP/guesthome/.local/state/switchyard/projects/$1/$1-presentation-handoff.json"
fi
exit "${LIFE_HELPER_EXIT:-0}"
'''


def _stage_power(tmp: Path, *, gpu_lease: bool = False) -> dict:
    env = stage(tmp)
    (tmp / "run").mkdir(exist_ok=True)
    (tmp / "enabled").write_text("1")
    write(tmp / "host" / "sudo", f"#!{sys.executable}\n" + POWER_SUDO, 0o755)
    write(tmp / "hostbin" / "systemctl", f"#!{sys.executable}\n" + POWER_SYSTEMCTL, 0o755)
    write(tmp / "helpers" / SLUG / "switchyard-tenant-control", POWER_GUEST_HELPER, 0o755)
    status_file = tmp / "var" / "lib" / "switchyard-vm-status" / f"{SLUG}.json"
    status_file.write_text(json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": SLUG, "state": "running",
                                       "board": {"answers": True}, "board_port": 21527, "updated_at": 1.0}))
    info = json.loads((tmp / "vmstate" / "vms" / SLUG / "vm.json").read_text())
    info.update(forward_ports=[], mem_mib=8192, memlock_mib=9216)
    if gpu_lease:
        info["gpu"] = {"group": "13", "functions": ["0000:01:00.0", "0000:01:00.1"]}
    (tmp / "vmstate" / "vms" / SLUG / "vm.json").write_text(json.dumps(info))
    return {**env, "XDG_RUNTIME_DIR": str(tmp / "run"), "LIFE_SLUG": SLUG}


def _run_power(tmp: Path, env: dict, *argv: str, **changes: str) -> SimpleNamespace:
    (tmp / "events.log").unlink(missing_ok=True)
    r = switchyard(tmp, env, *argv, **changes)
    ev = tmp / "events.log"
    r.events = ev.read_text().splitlines() if ev.exists() else []
    return r


def test_vm_power_follows_tenant_stop_start_restart_and_boot_state() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = _stage_power(tmp)
        # 1. Stop: panes stop BEFORE VM power-off, unit disabled for boot, board offline stated plainly, window closed.
        r = _run_power(tmp, env, "stop", SLUG, LIFE_SHOWING="1")
        check(r.exit == ["EXIT 0 []"] and r.events == ["tenant stop", "unit stop", "unit disable"]
              and (tmp / "down").exists() and not (tmp / "enabled").exists()
              and f"CLOSED {SLUG} {ME}" in r.out and "offline" in (r.out + r.err) and "board" in (r.out + r.err)
              and "report relay" in (r.out + r.err) and "lanes" in (r.out + r.err),
              f"stop powers off VM after panes and disables boot: {r.exit} {r.events} {r.out} {r.err}")

        # 1b. Stopping an already-stopped VM succeeds cleanly and keeps it disabled.
        r = _run_power(tmp, env, "stop", SLUG, LIFE_SHOWING="0")
        check(r.exit == ["EXIT 0 []"] and r.events == ["unit stop", "unit disable"] and not (tmp / "enabled").exists(),
              f"idempotent stop on already-stopped VM: {r.exit} {r.events} {r.err}")

        # 1c. Stopping a VM whose unit is active but whose guest does not answer ssh still powers it off and disables it.
        (tmp / "hung-active").write_text("1")
        (tmp / "enabled").write_text("1")
        try:
            r = _run_power(tmp, env, "stop", SLUG, LIFE_SHOWING="0")
            check(r.exit == ["EXIT 0 []"] and r.events == ["unit stop", "unit disable"]
                  and "guest does not answer, but its VM unit is active" in r.err and not (tmp / "enabled").exists(),
                  f"hung-guest stop still powers off VM: {r.exit} {r.events} {r.err}")
        finally:
            (tmp / "hung-active").unlink(missing_ok=True)

        # 2. Restart while VM is DOWN refuses (VM_DOWN) and NEVER boots the VM.
        for showing in ("0", "1"):
            r = _run_power(tmp, env, "restart", SLUG, LIFE_SHOWING=showing)
            check(r.exit == [f"EXIT {attach.VM_DOWN} []"] and r.events == [] and (tmp / "down").exists(),
                  f"restart on down VM (showing={showing}) never boots it: {r.exit} {r.events}")

        # 3. Start while VM is DOWN (no window -> present): ignores stale pre-start board=True record,
        # boots VM, enables at boot, waits for fresh board=True, then starts panes.
        (tmp / "var" / "lib" / "switchyard-vm-status" / f"{SLUG}.json").write_text(json.dumps({
            "schema": board_identity.VM_STATUS_SCHEMA, "slug": SLUG, "state": "running",
            "board": {"answers": True}, "updated_at": 1.0,
        }))
        r = _run_power(tmp, env, "start", SLUG, LIFE_SHOWING="0", LIFE_VM_START="delayed-board", LIFE_BOARD_AFTER="2")
        check(r.exit == ["EXIT 0 []"]
              and r.events == ["unit start", "unit enable", "board ready", "tenant start"]
              and not (tmp / "down").exists() and (tmp / "enabled").exists() and "WINDOW" in r.out,
              f"start boots VM, waits for board, then starts panes & opens window: {r.exit} {r.events} {r.out} {r.err}")

        # 4. Restart while VM is UP keeps VM running (never touches unit stop/disable) for both window states!
        for showing in ("0", "1"):
            r = _run_power(tmp, env, "restart", SLUG, LIFE_SHOWING=showing)
            check(r.exit == ["EXIT 0 []"] and r.events == ["tenant start-check", "tenant stop", "tenant start"]
                  and not (tmp / "down").exists() and (tmp / "enabled").exists(),
                  f"restart (showing={showing}) keeps VM up: {r.exit} {r.events} {r.err}")

        # 5. Failed tenant stop inside VM must NOT power off or disable the VM!
        r = _run_power(tmp, env, "stop", SLUG, LIFE_SHOWING="1", LIFE_HELPER_EXIT="4")
        check(r.exit == ["EXIT 4 []"] and r.events == ["tenant stop"]
              and not (tmp / "down").exists() and (tmp / "enabled").exists() and "CLOSED" not in r.out,
              f"failed guest stop leaves VM up: {r.exit} {r.events}")

        # 6. Start on an ALREADY-running VM whose unit was disabled skips unit start, re-enables boot, starts panes.
        (tmp / "enabled").unlink(missing_ok=True)
        r = _run_power(tmp, env, "start", SLUG, LIFE_SHOWING="1")
        check(r.exit == ["EXIT 0 []"] and r.events == ["unit enable", "tenant start"] and (tmp / "enabled").exists(),
              f"start on running VM re-enables boot without restarting unit: {r.exit} {r.events}")

        # 7. Root can stop (power off) and start (boot + wait + start panes) with no window.
        r = _run_power(tmp, env, "stop", SLUG, LIFE_ROOT_CALLER="1", LIFE_SUDO_UID="0")
        check(r.exit == ["EXIT 0 []"] and r.events == ["tenant stop", "unit stop", "unit disable"]
              and (tmp / "down").exists() and "CLOSED" not in r.out, f"root stop powers off: {r.exit} {r.events}")
        r = _run_power(tmp, env, "start", SLUG, LIFE_ROOT_CALLER="1", LIFE_SUDO_UID="0")
        check(r.exit == ["EXIT 0 []"] and r.events == ["unit start", "unit enable", "tenant start"]
              and not (tmp / "down").exists() and (tmp / "enabled").exists() and "WINDOW" not in r.out,
              f"root start boots VM and starts tenant: {r.exit} {r.events}")


def test_vm_start_errors_port_collision_gpu_loan_supervisor_failure_and_board_timeout() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = _stage_power(tmp, gpu_lease=True)
        (tmp / "down").write_text("")
        (tmp / "enabled").unlink(missing_ok=True)

        # 1. GPU on loan to host (nvidia / snd_hda_intel) fails clearly, naming drivers, without starting or enabling VM.
        fake_pci = tmp / "pci"
        for fn, drv in (("0000:01:00.0", "nvidia"), ("0000:01:00.1", "snd_hda_intel")):
            (fake_pci / fn).mkdir(parents=True)
            (fake_pci / fn / "driver").symlink_to(f"/sys/bus/pci/drivers/{drv}")
        r = _run_power(tmp, env, "start", SLUG, LIFE_GPU_DEVICES=str(fake_pci))
        check(r.exit == ["EXIT 1 []"] and r.events == [] and not (tmp / "enabled").exists()
              and "0000:01:00.0 on nvidia" in r.err and "0000:01:00.1 on snd_hda_intel" in r.err
              and "--desktop-user" not in (r.out + r.err) and "WINDOW" not in r.out,
              f"GPU on loan fails clearly naming driver: {r.exit} {r.events} {r.out} {r.err}")

        # 2. Port collision fails clearly before systemctl start/enable and before GPU check.
        r = _run_power(tmp, env, "start", SLUG, LIFE_HOST_PORTS=json.dumps({"21527": "hostapp"}))
        check(r.exit == ["EXIT 1 []"] and r.events == [] and not (tmp / "enabled").exists()
              and "21527" in r.err and "hostapp" in r.err and "--desktop-user" not in (r.out + r.err),
              f"port collision refuses before starting unit: {r.exit} {r.events} {r.err}")

        # Clear GPU lease from vm.json to exercise supervisor failure and board timeout paths.
        vpath = tmp / "vmstate" / "vms" / SLUG / "vm.json"
        info = json.loads(vpath.read_text())
        info.pop("gpu", None)
        vpath.write_text(json.dumps(info))

        # 3. Supervisor failure during boot terminates wait promptly with printable reason and disables unit.
        r = _run_power(tmp, env, "start", SLUG, LIFE_VM_START="sup-fail", LIFE_BOOT_WAIT="60")
        check(r.exit == ["EXIT 1 []"] and r.events == ["unit start", "unit enable", "unit disable"]
              and not (tmp / "enabled").exists() and "passt failed\\x1b[2J" in r.err and "\x1b" not in r.err
              and "tenant start" not in r.events,
              f"supervisor failure stops wait and disables unit: {r.exit} {r.events} {r.err}")

        # 4. Guest boots but board never answers -> bounded timeout (VM_DOWN), no panes started.
        r = _run_power(tmp, env, "start", SLUG, LIFE_VM_START="board-never", LIFE_BOOT_WAIT="0.2")
        check(r.exit == [f"EXIT {attach.VM_DOWN} []"] and "tenant start" not in r.events
              and "board did not answer" in r.err and f"status {SLUG}" in r.err,
              f"board timeout returns VM_DOWN without starting panes: {r.exit} {r.events} {r.err}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_lifecycle_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
