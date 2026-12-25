#!/usr/bin/env python3
"""A VM project's commands name the host setup exactly when real sudo wants a password (SYRD-1135).

Real sudo, in a user and mount namespace of this suite's own: its sudoers, passwd and /run are a tmpfs's. The host's
functions run as `human`, through a copy of this tree's runner as `vmacct`; only the guest's ssh is stood in.

`sudo -n -l <command>` answers yes to an account with full rights and one unrelated NOPASSWD rule while the command
itself is refused, which is what the commands used to ask.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, pane store or runtime directory, here or in a child
SLUG = "vmsudo"
HUMAN, ACCOUNT = 1000, 1001
WHY = "GUEST: the tenant did not stop: its Director pane is busy"
ASKED = "sudo: a password is required"
CHECKS = 0

# The guest, stood in: it answers, its start check passes, and everything else fails with a reason of its own. One word
# for each command that reached it: `answers`, `start-check`, `stop`, or the command itself.
STANDIN_SSH = """#!/bin/sh
for word; do last=$word; done
case "$last" in
  "bash -c true") echo answers >>{log}; exit 0 ;;
  *start-check*) echo start-check >>{log}; exit 0 ;;
  *" stop </dev/null"*) echo stop >>{log} ;;
  *) echo "$last" >>{log} ;;
esac
echo '{why}' >&2
exit 4
"""

# The host's side, as `human`: the real functions, pointed at this fixture's runner.
DRIVER = """import os, subprocess, sys
from pathlib import Path
sys.dont_write_bytecode = True
sys.path[:0] = [{release!r}]
from scripts import project_vm_panes as panes
panes.RUNNER = Path({runner!r})
panes.vm_project = lambda slug: "vmacct"
act = sys.argv[1]
if act == "probe":
    sys.exit(print(repr(panes.sudo_refusal({slug!r}, "vmacct", run=subprocess.run))))
sys.exit({{
    "vm": lambda: panes.shell_command([{slug!r}, "--", "uname"]),
    "vm-restart": lambda: panes.maintenance_command([{slug!r}], upgrade=False),
    "vm-upgrade": lambda: panes.maintenance_command([{slug!r}], upgrade=True),
    "vm-resize": lambda: panes.resize_command([{slug!r}, "--cpus", "2"]),
    "stop": lambda: panes.lifecycle({slug!r}, "stop", power_vm=False),
    "start": lambda: panes._in_vm({slug!r}, "vmacct", "start", run=subprocess.run, print_func=print),
}}[act]())
"""


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def write(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def stage(tmp: Path) -> None:
    """This namespace's own sudo: a setuid-root copy, with passwd, sudoers and /run that are the fixture's."""
    subprocess.run(["mount", "-t", "tmpfs", "tmpfs", str(tmp)], check=True)
    tmp.chmod(0o755)
    shutil.copytree("/usr/lib/sudo", tmp / "lib", symlinks=True)
    (tmp / "bin").mkdir()
    shutil.copy("/usr/bin/sudo", tmp / "bin" / "sudo")
    os.chown(tmp / "bin" / "sudo", 0, 0)
    (tmp / "bin" / "sudo").chmod(0o4755)
    shutil.copytree("/etc/pam.d", tmp / "etc" / "pam.d")
    for name in ("nsswitch.conf", "ld.so.cache"):
        shutil.copy(f"/etc/{name}", tmp / "etc" / name)
    write(tmp / "etc" / "passwd", "root:x:0:0::/root:/bin/sh\n"
          f"human:x:{HUMAN}:{HUMAN}::{tmp}/human:/bin/sh\nvmacct:x:{ACCOUNT}:{ACCOUNT}::{tmp}/vmacct:/bin/sh\n")
    write(tmp / "etc" / "group", f"root:x:0:\nwheel:x:998:human\nhuman:x:{HUMAN}:\nvmacct:x:{ACCOUNT}:\n")
    write(tmp / "etc" / "shadow", "root:*:1::::::\nhuman:!:1::::::\n", 0o600)
    shutil.copytree(ROOT / "scripts", tmp / "release" / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    subprocess.run(["chmod", "-R", "a+rX", str(tmp / "release")], check=True)
    write(tmp / "bin" / "ssh", STANDIN_SSH.format(log=tmp / "ssh.log", why=WHY), 0o755)
    write(tmp / "ssh.log", "", 0o666)
    write(tmp / "driver.py", DRIVER.format(release=str(tmp / "release"), slug=SLUG,
                                           runner=str(tmp / "release" / "scripts" / "switchyard-project-vm")))
    (tmp / "human").mkdir()
    os.chown(tmp / "human", HUMAN, HUMAN)
    record = tmp / "vmacct" / "vms" / SLUG
    write(record / "vm.json", json.dumps({"slug": SLUG, "ssh_port": 40022, "board_port": 21527,
                                          "board_ui_users": [{"account": "human", "uid": HUMAN}]}))
    for path in (tmp / "vmacct", tmp / "vmacct" / "vms", record, record / "vm.json"):
        os.chown(path, ACCOUNT, ACCOUNT)
    subprocess.run(["mount", "-t", "tmpfs", "tmpfs", "/run"], check=True)
    subprocess.run(["mount", "--bind", str(tmp / "lib"), "/usr/lib/sudo"], check=True)
    subprocess.run(["mount", "--bind", str(tmp / "etc"), "/etc"], check=True)


def sudoers(tmp: Path, *lines: str) -> None:
    write(Path("/etc/sudoers"), "\n".join((f'Defaults secure_path="{tmp}/bin:/usr/bin:/bin"', *lines)) + "\n", 0o440)


def as_human(tmp: Path, *argv: str) -> tuple[int, str, list[str]]:
    """(status, everything said, what reached the guest) for one of `human`'s commands."""
    (tmp / "ssh.log").write_text("")
    done = subprocess.run(
        ["setpriv", "--reuid", str(HUMAN), "--regid", str(HUMAN), "--init-groups", *argv],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp / "human"), "LANG": "C.UTF-8",
             "SWITCHYARD_SUDO_BIN": str(tmp / "bin" / "sudo")},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, cwd="/",
        start_new_session=True)  # no terminal: nothing here may ask for a password
    return done.returncode, done.stdout + done.stderr, (tmp / "ssh.log").read_text().splitlines()


def command(tmp: Path, act: str) -> tuple[int, str, list[str]]:
    return as_human(tmp, sys.executable, "-B", str(tmp / "driver.py"), act)


def checks(tmp: Path) -> None:
    runner = tmp / "release" / "scripts" / "switchyard-project-vm"
    panes_rule = f"human ALL=(vmacct) NOPASSWD: {runner} pane *"
    wheel = "%wheel ALL=(ALL) ALL"
    unrelated = "human ALL=(root) NOPASSWD: /usr/bin/id"
    refused = {
        "full rights and an unrelated NOPASSWD rule": (wheel, unrelated),
        "the panes rule, overridden by a later line": (panes_rule, wheel),
        "full rights alone": (wheel,),
        "no sudo rights at all": ("root ALL=(ALL) ALL",),
    }
    for case, lines in refused.items():
        sudoers(tmp, *lines)
        code, said, reached = command(tmp, "probe")
        check(code == 0 and said.strip() == repr(ASKED) and reached == [], f"{case}: sudo's own words: {code} {said}")
        for act in ("vm", "vm-restart", "vm-upgrade", "vm-resize"):
            code, said, reached = command(tmp, act)
            check(code == 1 and f"sudo would ask for a password to reach {SLUG}'s VM; nothing was run" in said
                  and f"it said: {ASKED}" in said and "--desktop-user human" in said
                  and f"board-ui-user {SLUG} human" in said and said.count("\n") == 1 and reached == [],
                  f"{case}, {act}: the host setup, that one line, and nothing run: {code} {reached} {said}")
        for act in ("stop", "start"):
            code, said, reached = command(tmp, act)
            check(code == 1 and ASKED in said and "If sudo asked for a password, the host has no panes rule for human"
                  in said and "--desktop-user human" in said and "The reason is above" not in said and reached == [],
                  f"{case}, {act}: refused by sudo, so the host setup is named: {code} {reached} {said}")
        if case == "full rights and an unrelated NOPASSWD rule":  # the ticket's case: listing says yes
            listed = as_human(tmp, str(tmp / "bin" / "sudo"), "-n", "-l", "-u", "vmacct", str(runner), "pane", SLUG,
                              "stop-panes")
            check(listed[0] == 0, f"`sudo -n -l` still answers yes here, so this case is the ticket's: {listed}")

    for case, lines in {"the panes rule alone": (panes_rule,),
                        "full rights, the panes rule after them": (wheel, panes_rule)}.items():
        sudoers(tmp, *lines)
        code, said, reached = command(tmp, "probe")
        check(code == 0 and said.strip() == "''" and reached == [],
              f"{case}: sudo runs the pane word that does nothing, and it does nothing: {code} {reached} {said}")
        code, said, reached = command(tmp, "stop")
        check(code == 4 and WHY in said and "ended with status 4. The reason is above, as its VM gave it" in said
              and "--desktop-user" not in said and "password" not in said,
              f"{case}: a failure in the VM gives the VM's reason and no sudo advice: {code} {said}")
        check(reached == ["answers", "start-check", "stop"],
              f"{case}: the failed command is not run again to find out why: {reached}")
        code, said, reached = command(tmp, "vm")
        check(code == 4 and WHY in said and "--desktop-user" not in said and "password" not in said
              and reached == ["answers", "uname"],
              f"{case}: `switchyard vm` runs its command once and passes its status on: {code} {reached} {said}")


def main() -> int:
    if "--privileged-child" in sys.argv:
        with tempfile.TemporaryDirectory(dir="/tmp") as name:
            tmp = Path(name)
            stage(tmp)
            try:
                checks(tmp)
            finally:
                subprocess.run(["umount", "--lazy", str(tmp)], check=False)
        print(f"project_vm_sudo_prompt_test: {CHECKS} checks ok")
        return 0
    for tool in ("sudo", "unshare", "setpriv", "mount"):
        assert shutil.which(tool), f"{tool} is required; this suite must not silently skip"
    done = subprocess.run(["unshare", "--user", "--map-auto", "--map-root-user", "--mount", sys.executable, "-B",
                           str(Path(__file__).resolve()), "--privileged-child"], text=True, capture_output=True)
    print((done.stdout + done.stderr).strip())
    return done.returncode


if __name__ == "__main__":
    raise SystemExit(main())
