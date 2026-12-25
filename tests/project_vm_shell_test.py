#!/usr/bin/env python3
"""SYRD-1005: `switchyard vm <slug> [-- COMMAND...]`, the User's shell in a project's VM as its admin.

- **The whole route, with stand-ins for sudo and ssh only:** the host's `switchyard_main` with a believed VM status
  record; root's panes rule as a stand-in sudo that lands in the runner's own `main` (`project_vm.py`) as the VM
  account, with the SUDO_UID sudo sets; a stand-in ssh that records its argv and runs a remote command under bash.
  `switchyard vm <slug>` reaches the runner's `ssh` verb with exactly its argv -- the VM's pinned options, its port, the
  guest's admin after ssh's own `--` and no remote command -- and `-- COMMAND...` the command shlex-joined, its
  output and exit status passed back.
- **No word is an ssh option on the host:** `-- -oProxyCommand=SCRIPT` (one word, and two) reaches ssh only after a
  `--` before the destination; replayed through the real OpenSSH client, the script does not run (and without that
  `--`, it does: the replay is a real test). The host process becomes the sudo (from `/`), after a `sudo -n -l` of the exact command.
- **Nothing runs:** an unknown, invalid or host-only slug (named `switchyard status`); no panes rule for this caller;
  a caller the VM does not record; a VM that does not answer (SYRD-999's line, its start named, status 75); `-- X` on
  any other pane word; a bad usage.
- **Root** needs no rule: no probe, and the runner lets SUDO_UID 0 in.
- **The door:** the host setup's panes rule renders exactly as before -- one `RUNNER pane *` line per desktop user,
  as the VM account -- and visudo accepts it; `vm` is unprivileged, listed in the help, and shares paste-image's block.
"""

from __future__ import annotations

import json
import os
import pty
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import project_vm_supervisor as supervisor  # noqa: E402
from scripts import project_vm_panes as panes, switchyard_commands, team_launcher  # noqa: E402
from scripts.ticket_board import board_identity  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
SLUG = "vmshell"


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


# Root's panes rule, stood in. The host's `probe` is refused unless SHELL_RULE says yes. Every other call, and an
# allowed probe, `sudo -n -u ACCOUNT RUNNER WORDS...` lands in the runner's own main as the VM account would, its state under this
# test's directory, with the SUDO_UID sudo sets.
STANDIN_SUDO = '''import json, os, sys
from pathlib import Path
tmp = Path(os.environ["SHELL_TMP"])
args = sys.argv[1:]
with open(tmp / "sudo.log", "a") as log:
    log.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\\n")
if args[-1] == "probe" and os.environ.get("SHELL_RULE") != "yes":
    print("sudo: a password is required", file=sys.stderr)
    sys.exit(1)
if args[:3] != ["-n", "-u", os.environ["SHELL_ACCOUNT"]] or args[3] != os.environ["SHELL_RUNNER"]:
    print("stand-in sudo: not the panes rule: " + repr(args), file=sys.stderr)
    sys.exit(1)
sys.path[:0] = [os.environ["SHELL_SCRIPTS"]]
os.environ["SUDO_UID"] = os.environ["SHELL_SUDO_UID"]
import project_vm
project_vm.account_home = lambda: tmp / "vmstate"
sys.exit(project_vm.main(args[4:]))
'''

# ssh to the guest, stood in: its argv recorded; `bash -c true` answers unless the VM is down; no remote command is
# the interactive shell; a remote command runs under bash, as the guest's login shell would run it.
STANDIN_SSH = '''import json, os, subprocess, sys
from pathlib import Path
tmp = Path(os.environ["SHELL_TMP"])
args = sys.argv[1:]
with open(tmp / "ssh.log", "a") as log:
    log.write(json.dumps(args) + "\\n")
if (tmp / "down").exists():
    sys.exit(255)
at = args.index("switchyard-vm@127.0.0.1")
remote = args[at + 1:]
if not remote:
    print("GUEST: an interactive shell, stdin a terminal: " + str(os.isatty(0)))
    sys.exit(0)
sys.exit(subprocess.run(["bash", "-c", remote[0]], env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                        stdin=subprocess.DEVNULL).returncode)
'''

# The host's `switchyard` process, as the User (or as root).
DRIVER = '''import os, sys
from pathlib import Path
tmp = Path(os.environ["SHELL_TMP"])
sys.path[:0] = [os.environ["SHELL_ROOT"]]
from scripts import switchyard_dispatch, team_launcher as tl
from scripts.ticket_board import board_identity as bi
bi.VM_STATUS_DIR, bi.TRUSTED_OWNER_UID, bi.ANCHOR = tmp / "var" / "lib" / "switchyard-vm-status", os.getuid(), tmp
tl.report_installed_release_version = lambda: None
if os.environ.get("SHELL_ROOT_CALLER"):
    os.geteuid = lambda: 0
code = switchyard_dispatch.switchyard_main(sys.argv[1:])
print("RETURNED " + str(code))
sys.exit(code)
'''


def stage(tmp: Path) -> dict:
    status_dir = tmp / "var" / "lib" / "switchyard-vm-status"
    write(status_dir / f"{SLUG}.json", json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": SLUG,
                                                    "board_port": 1}))
    for path in (tmp, tmp / "var", tmp / "var" / "lib", status_dir):
        path.chmod(0o755)
    write(tmp / "vmstate" / "vms" / SLUG / "vm.json", json.dumps({
        "slug": SLUG, "ssh_port": 40022, "board_port": 21527, "board_ui_users": [{"account": ME, "uid": os.getuid()}]}))
    write(tmp / "host" / "sudo", f"#!{sys.executable}\n" + STANDIN_SUDO, 0o755)
    write(tmp / "hostbin" / "ssh", f"#!{sys.executable}\n" + STANDIN_SSH, 0o755)
    (tmp / "home").mkdir()
    return {"PATH": f"{tmp / 'hostbin'}:/usr/bin:/bin", "HOME": str(tmp / "home"), "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "SHELL_TMP": str(tmp), "SHELL_ROOT": str(ROOT),
            "SHELL_SCRIPTS": str(SCRIPTS), "SHELL_ACCOUNT": ME, "SHELL_RUNNER": str(panes.RUNNER),
            "SHELL_SUDO_UID": str(os.getuid()), "SHELL_RULE": "yes", "SWITCHYARD_SUDO_BIN": str(tmp / "host" / "sudo")}


def logs(tmp: Path) -> tuple[list, list]:
    def lines(name: str) -> list:
        path = tmp / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    return lines("sudo.log"), lines("ssh.log")


def switchyard(tmp: Path, env: dict, *argv: str, tty: bool = False, **changes: str) -> SimpleNamespace:
    for name in ("sudo.log", "ssh.log"):
        (tmp / name).unlink(missing_ok=True)
    command = [sys.executable, "-s", "-B", "-c", DRIVER, *argv]
    if tty:
        primary, secondary = pty.openpty()
        try:
            done = subprocess.run(command, stdin=secondary, capture_output=True, text=True, env={**env, **changes},
                                  cwd=str(tmp / "home"), timeout=120)
        finally:
            os.close(primary)
            os.close(secondary)
    else:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env={**env, **changes}, cwd=str(tmp / "home"), timeout=120)
    sudo, ssh = logs(tmp)
    return SimpleNamespace(code=done.returncode, out=done.stdout, err=done.stderr, sudo=sudo, ssh=ssh,
                           said=done.stdout + done.stderr)


def door(*tail: str, probe: bool = False) -> list[str]:
    return ["-n", "-u", ME, str(panes.RUNNER), "pane", SLUG, *(["probe"] if probe else ["shell", *tail])]


def guest(tmp: Path, *remote: str, tty: bool = False) -> list[str]:
    """The runner's own ssh verb's argv, as project_vm.ssh_vm builds it, without the program name."""
    directory = tmp / "vmstate" / "vms" / SLUG
    return [*supervisor.ssh_options(directory, SLUG), "-o", "ObscureKeystrokeTiming=no", *(["-t"] if tty else []),
            "-p", "40022", "--", "switchyard-vm@127.0.0.1", *remote]


def answered(entry: list) -> bool:
    return entry[-1] == "bash -c true"


# --- the whole route -------------------------------------------------------------------------------------------------


def test_a_shell_reaches_the_runners_ssh_verb_exactly() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "vm", SLUG)
        check(r.code == 0 and "GUEST: an interactive shell, stdin a terminal: False" in r.out and "RETURNED" not in r.out,
              f"the guest's shell, and the host process became the sudo (it never returned): {r.code} {r.said[-1200:]}")
        check([e["argv"] for e in r.sudo] == [door(probe=True), door()],
              f"the probe of the exact command, then the same command through root's panes rule: {r.sudo}")
        check(all(e["cwd"] == "/" for e in r.sudo), f"run from /, which the VM account may enter: {r.sudo}")
        check(len(r.ssh) == 2 and answered(r.ssh[0]) and r.ssh[1] == guest(tmp),
              f"the guest asked whether it answers, then the runner's own ssh verb, its argv exactly, no remote "
              f"command: {r.ssh}")
        r = switchyard(tmp, env, "VM", SLUG, tty=True)
        check(r.code == 0 and r.ssh[1:] == [guest(tmp, tty=True)] and "stdin a terminal: True" in r.out,
              f"from a terminal, the ssh verb's own -t; the word in any case: {r.ssh} {r.said[-800:]}")


def test_a_command_after_the_double_dash_and_its_exit_status() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "vm", SLUG, "--", "printf", "%s|", "a b", "$HOME", "it's")
        check(r.code == 0 and r.out.startswith("a b|$HOME|it's|"),
              f"each word as one, unexpanded, quoted once by the ssh verb: {r.code} {r.said[-800:]}")
        check([e["argv"] for e in r.sudo] == [door("--", "printf", "%s|", "a b", "$HOME", "it's", probe=True),
                                              door("--", "printf", "%s|", "a b", "$HOME", "it's")],
              f"the command after --, through the door unchanged: {r.sudo}")
        check(r.ssh[1:] == [guest(tmp, shlex.join(["printf", "%s|", "a b", "$HOME", "it's"]))],
              f"the runner's ssh verb, the command shlex-joined: {r.ssh}")
        for status in ("0", "1", "7", "42"):
            r = switchyard(tmp, env, "vm", SLUG, "--", "sh", "-c", f"exit {status}")
            check(r.code == int(status) and len(r.ssh) == 2, f"exit {status} comes back as it is: {r.code} {r.ssh}")
        r = switchyard(tmp, env, "vm", SLUG, "--", "ls", "--", "-x")
        check(r.ssh[1:] == [guest(tmp, "ls -- -x")], f"only the first -- is the command's start: {r.ssh}")


def test_root_needs_no_rule() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "vm", SLUG, "--", "true", SHELL_ROOT_CALLER="1", SHELL_SUDO_UID="0", SHELL_RULE="no")
        check(r.code == 0 and [e["argv"] for e in r.sudo] == [door("--", "true")] and r.ssh[1:] == [guest(tmp, "true")],
              f"root: no probe, and the runner lets SUDO_UID 0 in: {r.code} {r.sudo} {r.ssh} {r.said[-600:]}")


def closed_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def replay(tmp: Path, argv: list, ssh: str) -> subprocess.CompletedProcess:
    """The recorded ssh argv, through the real client, to a closed local port: nothing in the VM, nothing remote."""
    argv = list(argv)
    argv[argv.index("-p") + 1] = str(closed_port())
    return subprocess.run([ssh, *argv], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(tmp / "home"), "LANG": "C.UTF-8"})


def test_option_shaped_words_stay_the_remote_command() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        marker = tmp / "ran-on-the-host"
        evil = write(tmp / "evil.sh", f"#!/bin/sh\necho \"$@\" > {marker}\nexit 1\n", 0o755)
        ssh = shutil.which("ssh", path="/usr/bin:/bin")
        for words in ([f"-oProxyCommand={evil}"], [f"-oProxyCommand={evil}", "x"], ["-v"], [f"-o", f"ProxyCommand={evil}"]):
            r = switchyard(tmp, env, "vm", SLUG, "--", *words)
            sent = r.ssh[-1] if r.ssh else []
            at = sent.index("switchyard-vm@127.0.0.1") if "switchyard-vm@127.0.0.1" in sent else -1
            check(len(r.ssh) == 2 and sent == guest(tmp, shlex.join(words)) and at > 0 and sent[at - 1] == "--"
                  and "--" not in sent[:at - 1],
                  f"{words}: ssh's options end at the `--` before the destination, the words its one remote command: "
                  f"{sent}")
            if not ssh:
                continue
            marker.unlink(missing_ok=True)
            replay(tmp, sent, ssh)
            check(not marker.exists(), f"{words}: through the real ssh client, nothing ran on the host")
            if words[0].startswith("-oProxyCommand"):
                bare = sent[:at - 1] + sent[at:]
                replay(tmp, bare, ssh)
                check(marker.exists(), f"{words}: without that `--`, the real client runs it on the host -- so the "
                                       "replay above can see the difference")
        if not ssh:
            print("ssh is not installed here: the replay through the real client was not run")


# --- nothing runs ----------------------------------------------------------------------------------------------------


def test_no_vm_here_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        for slug in ("hostonly", "nosuch", "Bad-Slug", "../vmshell", "_x"):
            r = switchyard(tmp, env, "vm", slug)
            check(r.code == 1 and r.sudo == [] and r.ssh == [] and "has no project VM on this host" in r.out
                  and "`switchyard status`" in r.out and "Nothing was run" in r.out and "RETURNED 1" in r.out,
                  f"{slug}: said, `switchyard status` named, nothing run: {r.code} {r.sudo} {r.said[-600:]}")
        write(tmp / "var" / "lib" / "switchyard-vm-status" / "other.json",
              json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": "vmshell", "board_port": 1}))
        r = switchyard(tmp, env, "vm", "other")
        check(r.code == 1 and r.sudo == [], f"a record naming another slug is no VM of this one: {r.said[-400:]}")


def test_no_rule_for_this_caller_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        r = switchyard(tmp, env, "vm", SLUG, "--", "true", SHELL_RULE="no")
        check(r.code == 1 and [e["argv"] for e in r.sudo] == [door("--", "true", probe=True)] and r.ssh == []
              and "sudo would ask for a password" in r.out and "nothing was run" in r.out
              and f"--desktop-user {ME}" in r.out and f"board-ui-user {SLUG} {ME}" in r.out,
              f"the probe alone, then the panes rule's setup named: {r.code} {r.sudo} {r.said[-800:]}")


def test_a_caller_the_vm_does_not_record_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        for uid in (str(os.getuid() + 1), ""):
            r = switchyard(tmp, env, "vm", SLUG, "--", "true", SHELL_SUDO_UID=uid)
            check(r.code == 2 and r.ssh == [] and "switchyard-project-vm:" in r.err,
                  f"SUDO_UID {uid!r}: the runner refuses before any ssh: {r.code} {r.ssh} {r.err[-400:]}")


def test_a_vm_that_does_not_answer_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        (tmp / "down").write_text("")
        r = switchyard(tmp, env, "vm", SLUG, "--", "true")
        check(r.code == panes.VM_DOWN and len(r.ssh) == 1 and answered(r.ssh[0])
              and f"{SLUG}'s VM does not answer" in r.err and "nothing was run" in r.err
              and f"switchyard-project-vm start {SLUG}" in r.err,
              f"SYRD-999's line, the VM's start named, status 75, only the guest's liveness asked: {r.code} {r.ssh} "
              f"{r.err[-600:]}")


def test_a_command_on_any_other_pane_word_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        sudo = tmp / "host" / "sudo"
        for words in (["present", "--", "true"], ["attach", "0", "--", "true"], ["start", "--", "true"],
                      ["image", "png", "--", "true"], ["shell", "extra"], ["shell", "extra", "--", "true"],
                      ["shells"]):
            (tmp / "ssh.log").unlink(missing_ok=True)
            done = subprocess.run([str(sudo), "-n", "-u", ME, str(panes.RUNNER), "pane", SLUG, *words],
                                  capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=60)
            check(done.returncode == 2 and not (tmp / "ssh.log").exists() and "switchyard-project-vm:" in done.stderr,
                  f"pane {words}: refused, no ssh: {done.returncode} {done.stderr[-300:]}")
        done = subprocess.run([str(sudo), "-n", "-u", ME, str(panes.RUNNER), "pane", SLUG, "present", "--", "true"],
                              capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=60)
        check("only `pane SLUG shell` takes `-- COMMAND`" in done.stderr, f"said why: {done.stderr[-300:]}")


def test_bad_usage_runs_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = stage(tmp)
        for argv in (["vm"], ["vm", SLUG, "extra"], ["vm", "-h"], ["vm", "--help"], ["vm", SLUG, "--"],
                     ["vm", "--", "true"]):
            r = switchyard(tmp, env, *argv)
            check(r.code == 2 and r.sudo == [] and r.ssh == [] and "usage: switchyard vm <slug> [-- COMMAND...]" in r.out,
                  f"{argv}: usage, nothing run: {r.code} {r.sudo} {r.said[-400:]}")


# --- the door and the command's place ---------------------------------------------------------------------------


def panes_rule_block() -> str:
    text = (SCRIPTS / "switchyard-project-vm-host-setup").read_text()
    match = re.search(r'\n    \{\n(.*?)\n    \} >"\$staged"\n', text, re.S)
    check(match and match.group(1).count("echo") == 4, "the host setup renders its panes rule in one block")
    return match.group(1)


def test_the_host_setups_panes_rule_names_the_runner_and_its_path_and_visudo_takes_it() -> None:
    block = panes_rule_block()
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        rendered = subprocess.run(["bash", "-c", "ACCOUNT=switchyard-vm; "
                                   "RUNNER=/opt/switchyard/current/scripts/switchyard-project-vm; "
                                   "DESKTOP_USERS=(alice bob)\n" + block],
                                  capture_output=True, text=True, check=True).stdout
        lines = [line for line in rendered.splitlines() if not line.startswith("#")]
        check(lines == ['Defaults!/opt/switchyard/current/scripts/switchyard-project-vm '
                        'secure_path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"',
                        "alice ALL=(switchyard-vm) NOPASSWD: /opt/switchyard/current/scripts/switchyard-project-vm pane *",
                        "bob ALL=(switchyard-vm) NOPASSWD: /opt/switchyard/current/scripts/switchyard-project-vm pane *"],
              f"one entry per desktop user, as the VM account, for the runner's pane verb alone -- the door "
              f"`switchyard vm` goes through -- and the PATH sudo gives it (SYRD-1143): {lines}")
        check(str(panes.RUNNER) == "/opt/switchyard/current/scripts/switchyard-project-vm",
              f"the host's command names the runner by the rule's own path: {panes.RUNNER}")
        visudo = shutil.which("visudo") or next((p for p in ("/usr/sbin/visudo", "/usr/bin/visudo")
                                                 if os.access(p, os.X_OK)), "")
        if visudo:
            staged = write(Path(name) / "panes", rendered, 0o440)
            done = subprocess.run([visudo, "-cf", str(staged)], capture_output=True, text=True)
            check(done.returncode == 0, f"visudo accepts the render: {done.stdout} {done.stderr}")
        else:
            print("visudo is not installed here: the render's syntax was not checked")


def test_vm_is_an_unprivileged_listed_command_in_paste_images_block() -> None:
    check("vm" in switchyard_commands.SWITCHYARD_COMMANDS and "vm" in switchyard_commands.SWITCHYARD_UNPRIVILEGED_COMMANDS
          and "vm" not in team_launcher.SWITCHYARD_PRIVILEGED_COMMANDS, "a command, run as typed")
    check(not team_launcher.switchyard_invocation_requires_root(["vm", SLUG])
          and not team_launcher.switchyard_invocation_requires_root(["vm", SLUG, "--", "true"]),
          "the wrapper asks no root for it")
    check(re.search(r"\n  vm +a shell, or the command after --, in a project's own VM as its admin", team_launcher.switchyard_help_text()),
          "`switchyard --help` lists it")
    text = (SCRIPTS / "switchyard_dispatch.py").read_text()
    check(text.count("from scripts import paste_image") == 1 and 'in ("paste-image", "vm", "vm-upgrade", "vm-restart", "vm-install-release", "vm-resize"):' in text,
          "it shares paste-image's block, adding no import to switchyard_main")


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"OK: {len(tests)} tests, {CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
