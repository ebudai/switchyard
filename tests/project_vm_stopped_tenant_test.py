#!/usr/bin/env python3
"""SYRD-1000: a project VM's window never starts a tenant stopped in its guest, and a dropped tab leaves its terminal
clean.

- **The record** (`tenant_suspension_record`): `switchyard stop` (`suspend_tenant`) writes `suspended.json` in the
  tenant's own state directory before anything stops; a start (`resume_tenant`) removes it. As root, through the
  owner's descriptor-safe writes; as the owner, in its own tree. The guest's question reads the very path written.
- **The tab** (`project_vm_attach.attach`), a real loop in a child on a pty, with a stand-in ssh that runs the runner's
  guest scripts under bash (the guest's sudo and getent and the tenant's helpers stood in):
  - a VM restart over a tenant stopped in its guest: no `present`, the message once, and the tab reattaches when the
    tenant runs again;
  - a VM restart over a tenant that ran: one `present`, as before;
  - a guest that cannot say: no `present`;
  - each attach that did not end cleanly resets the modes tmux may have set before the tab says anything, and while
    it waits its terminal does not echo; the settings come back after.
"""

from __future__ import annotations

import json
import os
import pwd
import select
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import project_vm_attach as attach  # noqa: E402
from scripts import owner_writes, team_launcher, tenant_suspension_record as record  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
SLUG = "vmstop"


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


# ssh to the guest, stood in. `true` fails while `down` holds a count (the VM restarting); a tab's attach answers the
# next code in `attach-codes`; any other script runs under bash as the guest would run it.
STANDIN_SSH = '''import os, shlex, subprocess, sys
from pathlib import Path
tmp = Path(os.environ["STOP_TMP"])
remote = sys.argv[-1]
words = shlex.split(remote)
def log(what):
    with open(tmp / "ssh.log", "a") as handle:
        handle.write(what + "\\n")
if remote == "bash -c true":
    down = tmp / "down"
    left = int(down.read_text()) if down.exists() else 0
    if left > 0:
        down.write_text(str(left - 1))
        log("guest down")
        sys.exit(255)
    log("guest up")
    sys.exit(0)
script = words[2]
if "switchyard-display-attach" in script:
    codes = (tmp / "attach-codes").read_text().split()
    (tmp / "attach-codes").write_text(" ".join(codes[1:]))
    log("attach " + codes[0])
    if codes[0] != "0":
        sys.stdout.write("\\x1b[?1049h\\x1b[?1000h\\x1b[?1006h")  # what tmux turns on in the tab's terminal
        sys.stdout.flush()
    sys.exit(int(codes[0]))
log("stopped?" if "suspended.json" in script else "present" if "presentation-handoff" in script else "other")
script = script.replace("/usr/local/lib/switchyard", str(tmp / "helpers"))
env = {"PATH": str(tmp / "guestbin") + ":/usr/bin:/bin", "STOP_TMP": str(tmp), "LANG": "C.UTF-8"}
sys.exit(subprocess.run(["bash", "-c", script], env=env, stdin=subprocess.DEVNULL).returncode)
'''

GUEST_SUDO = '''#!/bin/bash
while [ "$#" -gt 0 ]; do case "$1" in -n) shift ;; -u) shift 2 ;; *) break ;; esac; done
exec "$@"
'''

GUEST_GETENT = '''#!/bin/bash
echo "$2:x:1:1::$STOP_TMP/home-$2:/bin/bash"
'''

GUEST_HELPER = '''#!/bin/bash
echo "helper $1 $2" >> "$STOP_TMP/ssh.log"
'''

# The tab, in a child on the pty the test holds: the runner's own `attach`, sped up, its sleeps real.
TAB = '''import os, sys
from pathlib import Path
sys.path[:0] = [os.environ["STOP_SCRIPTS"]]
import project_vm_attach as attach
attach.RECONNECT_EVERY, attach.STOPPED_EVERY = 0.05, float(os.environ["STOP_EVERY"])
tmp = Path(os.environ["STOP_TMP"])
code = attach.attach(tmp / "vm", {"slug": os.environ["STOP_SLUG"], "ssh_port": 40022}, "0")
sys.stdout.write("TAB-ENDED %d\\n" % code)
'''


def stage(tmp: Path, *, owner: str | None = "tenantowner", stopped: bool) -> dict:
    write(tmp / "bin" / "ssh", f"#!{sys.executable}\n" + STANDIN_SSH, 0o755)
    write(tmp / "guestbin" / "sudo", GUEST_SUDO, 0o755)
    write(tmp / "guestbin" / "getent", GUEST_GETENT, 0o755)
    write(tmp / "helpers" / SLUG / "switchyard-tenant-control", GUEST_HELPER, 0o755)
    write(tmp / "helpers" / SLUG / "control-grant.json",
          json.dumps({"authorized_user": ME, **({"owner": owner} if owner else {})}))
    (tmp / "vm").mkdir(exist_ok=True)
    if stopped:
        write(tmp / f"home-{owner}" / ".local" / "state" / "switchyard" / "projects" / SLUG / "suspended.json", "{}")
    return {"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "HOME": str(tmp), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
            "STOP_TMP": str(tmp), "STOP_SCRIPTS": str(SCRIPTS), "STOP_SLUG": SLUG, "STOP_EVERY": "0.4"}


def tab(tmp: Path, env: dict, codes: str, *, down: int, watch: str = "", during=None) -> SimpleNamespace:
    """Run the tab on a fresh pty until it ends; `during` is called with the pty's slave once `watch` is on screen."""
    (tmp / "attach-codes").write_text(codes)
    (tmp / "down").write_text(str(down))
    (tmp / "ssh.log").unlink(missing_ok=True)
    master, slave = os.openpty()
    child = subprocess.Popen([sys.executable, "-s", "-B", "-c", TAB], stdin=slave, stdout=slave, stderr=slave, env=env,
                             cwd=str(tmp))
    out, seen, deadline = b"", None, time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if ready:
                try:
                    out += os.read(master, 65536)
                except OSError:
                    break
            if watch and seen is None and watch.encode() in out:
                seen = during(slave)
            if b"TAB-ENDED" in out and child.poll() is not None:
                break
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
        after = termios.tcgetattr(slave)
        os.close(master)
        os.close(slave)
    log = (tmp / "ssh.log").read_text().split("\n")[:-1] if (tmp / "ssh.log").exists() else []
    return SimpleNamespace(out=out.decode("utf-8", "replace"), raw=out, log=log, seen=seen, after=after,
                           code=child.returncode)


def echoes(attrs) -> bool:
    return bool(attrs[3] & termios.ECHO)


# --- the tab --------------------------------------------------------------------------------------------------------


def test_a_vm_restart_does_not_start_a_tenant_stopped_in_its_guest() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp, stopped=True)
        record_file = tmp / "home-tenantowner" / ".local" / "state" / "switchyard" / "projects" / SLUG / "suspended.json"

        def during(slave):
            # The tenant is started from elsewhere while the tab waits: its record goes, and the tab reattaches.
            quiet = not echoes(termios.tcgetattr(slave))
            record_file.unlink()
            return quiet

        r = tab(tmp, env, "255 1 0", down=2, watch="is stopped in its VM", during=during)
        told = f"{SLUG} is stopped in its VM; `switchyard start {SLUG}` brings it back."
        check("TAB-ENDED 0" in r.out and "present" not in r.log and not any(line.startswith("helper") for line in r.log),
              f"after the VM came back, the tenant stopped in it was not started: {r.log} {r.out[-500:]}")
        check(r.log[:4] == ["attach 255", "guest down", "guest down", "guest up"] and "stopped?" in r.log
              and r.log.index("stopped?") == r.log.index("attach 1") + 1,
              f"the VM restart waited out, then the guest asked before anything else: {r.log}")
        check(r.out.count(told) == 1 and "close the tab to stop" in r.out,
              f"the tab says so once, naming the start: {r.out[-600:]!r}")
        check(r.seen is True, "while it waits, the tab's terminal does not echo what is typed")
        check(echoes(r.after), "and the terminal echoes again after")


def test_a_vm_restart_over_a_running_tenant_brings_it_back_as_before() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp, stopped=False)
        r = tab(tmp, env, "255 1 0", down=1)
        check("TAB-ENDED 0" in r.out and r.log.count("present") == 1 and "helper vmstop start" in r.log
              and r.log.index("stopped?") < r.log.index("present"),
              f"the guest says it was not stopped, so the tenant's own start brings it back, once: {r.log}")
        check("was not there (status 1)" in r.out and "is stopped in its VM" not in r.out, r.out[-400:])


def test_a_guest_that_cannot_say_is_not_started() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp, owner=None, stopped=False)
        r = tab(tmp, env, "1 1 0", down=0)
        check("TAB-ENDED 0" in r.out and "present" not in r.log and r.log.count("stopped?") == 2
              and r.out.count("cannot tell whether vmstop is stopped in its VM") == 1,
              f"no owner in the grant: nothing started, said once, asked again: {r.log} {r.out[-400:]}")


def test_a_dropped_tab_resets_its_terminal_before_it_says_anything() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp, stopped=False)
        r = tab(tmp, env, "255 0", down=1, watch="is not answering",
                during=lambda slave: not echoes(termios.tcgetattr(slave)))
        reset = attach.TERMINAL_RESET.encode()
        modes = b"\x1b[?1049h\x1b[?1000h\x1b[?1006h"
        check(r.raw.count(reset) == 1 and r.raw.index(modes) < r.raw.index(reset) < r.raw.index(b"is not answering"),
              f"after ssh exited 255 with tmux's modes on, they are reset before the waiting line: {r.raw[-400:]!r}")
        for mode in (b"?1000l", b"?1002l", b"?1003l", b"?1006l", b"?2004l", b"?25h", b"?1049l", b"?1004l"):
            check(mode in reset, f"the reset turns off {mode!r}")
        check(r.seen is True and echoes(r.after), "no echo while the VM is away; echo again after")
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp, stopped=False)
        r = tab(tmp, env, "0", down=0)
        check(attach.TERMINAL_RESET.encode() not in r.raw and "TAB-ENDED 0" in r.out,
              "a clean detach is left as tmux left it")


def test_waiting_input_is_discarded_and_the_settings_restored() -> None:
    master, slave = os.openpty()
    try:
        before = termios.tcgetattr(slave)
        with attach.QuietInput(slave):
            during = termios.tcgetattr(slave)
            os.write(master, b"\x1b[<35;55;44M\n")  # a whole line, so a read would see it if it were kept
        after = termios.tcgetattr(slave)
        os.set_blocking(slave, False)
        try:
            left = os.read(slave, 100)
        except BlockingIOError:
            left = b""
    finally:
        os.close(master)
        os.close(slave)
    check(not echoes(during) and after == before and left == b"",
          f"quiet while waiting, what arrived then discarded, the settings as they were: {left!r}")
    with attach.QuietInput(os.open("/dev/null", os.O_RDONLY)) as quiet:
        check(quiet.saved is None, "no terminal: nothing to quiet, and no error")


# --- the record -----------------------------------------------------------------------------------------------------


def test_the_guest_reads_the_path_a_stop_writes() -> None:
    config = SimpleNamespace(run_as_user=ME, project=SLUG, repository=None)
    path = record.record_path(config, config_path=Path(f"/nonexistent/{SLUG}.json"))
    home = Path(pwd.getpwnam(ME).pw_dir)
    script = attach.tenant_stopped_script(SLUG)
    asked = script.split('record="', 1)[1].split('"', 1)[0].replace("$home", str(home))
    check(path is not None and str(path) == asked,
          f"the guest asks for the file the owner's stop writes: {path} {script}")
    check(record.record_path(SimpleNamespace(run_as_user="", project=SLUG), config_path=Path("/x")) is None,
          "no owner account, no record")


def test_a_stop_writes_the_record_and_a_start_removes_it() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        state = Path(name) / "projects" / SLUG
        config = SimpleNamespace(run_as_user=ME, project=SLUG, repository=None)
        with Patched(team_launcher, default_layout_output_path=lambda c, config_path: state / f"{SLUG}-team-layout.json"):
            check(record.mark(config, config_path=Path("/x")) == "" and (state / "suspended.json").is_file(),
                  "recorded, beside the tenant's layout")
            held = json.loads((state / "suspended.json").read_text())
            check(held["schema"] == record.SCHEMA and held["project"] == SLUG and (state / "suspended.json").stat().st_mode
                  & 0o777 == 0o600, f"as the owner, in its own tree, private: {held}")
            check(record.clear(config, config_path=Path("/x")) == "" and not (state / "suspended.json").exists(),
                  "a start removes it")
            check(record.clear(config, config_path=Path("/x")) == "", "and none to remove is no problem")
            state.chmod(0o500)
            try:
                said = record.mark(config, config_path=Path("/x"))
            finally:
                state.chmod(0o700)
            check("was not recorded" in said and "start it again after the VM restarts" in said, said)
        root = []
        with Patched(team_launcher, default_layout_output_path=lambda c, config_path: state / "layout.json"), \
                Patched(owner_writes, root_writes_for=lambda user: True,
                        write_owner_file=lambda user, path, body, **kw: root.append(("write", user, path, kw)) or True,
                        owner_entry_present=lambda user, path: root.append(("present?", user, path)) or True,
                        remove_root_record=lambda user, path: root.append(("remove", user, path))):
            record.mark(config, config_path=Path("/x"))
            record.clear(config, config_path=Path("/x"))
        check(root == [("write", ME, state / "suspended.json", {"mode": 0o600}), ("present?", ME, state / "suspended.json"),
                       ("remove", ME, state / "suspended.json")],
              f"as root, the owner's descriptor-safe write and removal, never a plain open: {root}")
        with Patched(team_launcher, default_layout_output_path=lambda c, config_path: state / "layout.json"), \
                Patched(owner_writes, root_writes_for=lambda user: True,
                        owner_entry_present=lambda user, path: True,
                        remove_root_record=lambda user, path: (_ for _ in ()).throw(SystemExit("a link at projects"))):
            said = record.clear(config, config_path=Path("/x"))
        check("still there (a link at projects)" in said, f"a removal root refuses is said: {said}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_stopped_tenant_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
