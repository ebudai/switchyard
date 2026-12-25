#!/usr/bin/env python3
"""SYRD-1080: a VM project's start completes a sign-in from the User's terminal, and asks nothing without one.

The whole route, with only its edges stood in: the host's `switchyard <slug>` / `switchyard start <slug>`
(`project_vm_panes`) on a real pty, `sudo` into the runner's `pane` verb (`project_vm_attach`), its `ssh` into the guest
(a stand-in that gives the remote command a pty only for `-tt`, as sshd does), the guest script's `sudo` to the tenant's
control helper, and there the real first-run sign-in phase in a declared project VM, which runs a stand-in `claude`
that reads a pasted code with echo off.

- **With a terminal:** what the User pastes reaches the CLI in the VM, is echoed nowhere, the start goes on, and the
  window opens from facts that came back alone on stdout.
- **Without one** (a script, a tab reattaching): no sign-in is started; the start stops, naming the signed-out CLI and
  the command that signs it in from the host -- and that command works.
"""

from __future__ import annotations

import json
import os
import pty
import pwd
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import tty
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
ME = pwd.getpwuid(os.getuid()).pw_name
SLUG = "vmp"
CODE = "code-1080-Zq7xk2"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


# --- the guest's tenant launch: the real sign-in phase in a declared project VM ------------------------------------

GUEST_LAUNCH = """\
import os, sys, json
sys.dont_write_bytecode = True
sys.path[:0] = [{scripts!r}, {root!r}]
from pathlib import Path
from scripts import first_run_auth, setup_abort, team_launcher, vm_placement

tmp = Path({tmp!r})
home = tmp / "guest-home"
marker = tmp / "etc" / "switchyard" / "project-vm.json"
cpuinfo = tmp / "cpuinfo"
vm_placement.MARKER, vm_placement.CPUINFO, vm_placement.ROOT_UID = marker, cpuinfo, os.getuid()

role = team_launcher.RoleConfig(
    role="director", slot=0, detached=False, tmux_session="vmp-director", target="vmp-director:0.0",
    workdir=str(tmp / "work"), cli=["claude"], model="", model_arg="", effort="", yolo=False, extra_args=[],
    resume_mode="", resume_flag="", resume_subcommand="", fresh_session_per_ticket=False, live_commands=[], env={{}},
)
config = team_launcher.ProjectConfig(
    project="vmp", project_name="vmp", ticket_prefix="VMP", layout=tmp / "layout.json", session_dir=tmp / "sessions",
    board_url="", board_socket="", upstream_report_url="", upstream_report_token_file="", run_as_user={me!r},
    pane_launcher=None, repository=None, control_repository=None, worktree_base=None, worktree_remote="",
    worktree_branch="", roles=[role],
)
try:
    report = first_run_auth.run_first_run_auth_phase(config, owner_user={me!r}, owner_home=home)
except KeyboardInterrupt as exc:
    message, code = setup_abort.interrupted(["vmp"], exc)
    print(message, file=sys.stderr)
    sys.exit(code)
if first_run_auth.stop_before_launch_for_unauthenticated_providers(report):
    sys.exit(1)
state = home / ".local/state/switchyard/projects/vmp"
state.mkdir(parents=True, exist_ok=True)
(state / "vmp-presentation-handoff.json").write_text(json.dumps({{
    "schema": team_launcher.PRESENTATION_HANDOFF_SCHEMA, "project": "vmp", "layout": "separate", "slot_count": 2,
    "slot_titles": ["director", "main"]}}) + "\\n")
print("switchyard: every pane of vmp is up")
"""

#: The CLI: signed in once `auth login` was given the code. It waits for the code with echo off, as Claude masks it.
STANDIN_CLAUDE = """\
#!{python} -I
import json, os, sys, termios
home = os.environ["HOME"]
state, log = os.path.join(home, "claude-signed-in"), os.path.join(home, "claude-calls")
args = sys.argv[1:]
with open(log, "a") as handle:
    handle.write(" ".join(args) + " tty=%d\\n" % os.isatty(0))
if args[:2] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": os.path.exists(state)}}))
    sys.exit(0)
if args[:2] != ["auth", "login"]:
    sys.exit("unexpected: %r" % args)
with open(os.path.join(home, "claude-login.pid"), "w") as handle:
    handle.write(str(os.getpid()))
saved = termios.tcgetattr(0)
quiet = list(saved)
quiet[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, quiet)
sys.stdout.write("Open https://claude.example/oauth/authorize?code=true to sign in\\r\\nPaste code here if prompted > ")
sys.stdout.flush()
code = sys.stdin.readline().strip()
termios.tcsetattr(0, termios.TCSANOW, saved)
if code != {code!r}:
    print("\\r\\nInvalid code")
    sys.exit(1)
open(state, "w").write(code)
print("\\r\\nLogin successful.")
"""

#: `sudo`, on the host and in the guest: it drops its own flags and runs what it was asked, as this account.
STANDIN_SUDO = """\
#!{python} -I
import os, sys
args = sys.argv[1:]
probe = False
while args and args[0].startswith("-"):
    flag = args.pop(0)
    if flag == "-l":
        probe = True
    elif flag == "-u":
        args.pop(0)
if probe:
    sys.exit(1 if os.environ.get("SUDO_NO_RULE") == "1" else 0)
runner = {runner!r}
if args[0] == runner:
    if os.environ.get("SUDO_NO_RULE") == "1":
        sys.stderr.write("sudo: a password is required\\n")
        sys.exit(1)
    with open({log!r}, "a") as handle:
        handle.write("%s %d\\n" % (args[-1], os.isatty(0)))
    os.execv(sys.executable, [sys.executable, "-B", {driver!r}, *args[1:]])
if args[0] == "python3":
    print({me!r})
    sys.exit(0)
if args[0].endswith("/switchyard-tenant-control"):
    if args[1:] != ["vmp", "start"] and args[1:] != ["vmp", "stop"]:
        sys.exit("unexpected tenant control: %r" % args)
    if args[2] == "stop":
        sys.exit(0)
    os.execv(sys.executable, [sys.executable, "-B", {guest!r}])
os.execvp(args[0], args)
"""

#: `ssh`: the remote command in a pty of its own for `-tt` (sshd's), relayed with this terminal raw. Else it gets no
#: terminal, whatever this side's input is, as from sshd.
STANDIN_SSH = """\
#!{python} -I
import os, pty, select, signal, subprocess, sys, termios, tty
remote = sys.argv[-1]
with open({log!r}, "a") as handle:
    handle.write(("-tt " if "-tt" in sys.argv else "-T ") + str(int(os.isatty(0))) + "\\n")
if "-tt" not in sys.argv:
    sys.exit(subprocess.run(["/bin/sh", "-c", remote], stdin=subprocess.DEVNULL if os.isatty(0) else None).returncode)
pid, master = pty.fork()
if pid == 0:
    os.execv("/bin/sh", ["sh", "-c", remote])
saved = None
if os.isatty(0):
    saved = termios.tcgetattr(0)
    tty.setraw(0)
watch = [master, 0]
try:
    while True:
        ready, _, _ = select.select(watch, [], [], 0.1)
        if master in ready:
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            os.write(1, data)
        if 0 in ready:
            data = os.read(0, 4096)
            if data:
                os.write(master, data)
            else:
                watch.remove(0)
finally:
    if saved is not None:
        termios.tcsetattr(0, termios.TCSADRAIN, saved)
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
"""

#: The runner, as the VM account: the real `pane` verb, with the User and the guest's ssh options stood in.
RUNNER_DRIVER = """\
import os, sys
sys.dont_write_bytecode = True
sys.path[:0] = [{scripts!r}, {root!r}]
import project_vm_attach as attach
import project_vm_lanes as lanes
import project_vm_supervisor as supervisor
from pathlib import Path

lanes.user_lanes = lambda info: {{os.getuid()}}
supervisor.ssh_options = lambda directory, slug: []
info = {{"slug": "vmp", "ssh_port": 40022, "board_port": 21527}}
directory = Path({tmp!r}) / "vmdir"
words = sys.argv[1:]
assert words[:2] == ["pane", "vmp"], words
if words[2:] == ["present-once"]:  # a tab reattaching after a VM restart
    print(attach.present_once(directory, info))
    sys.exit(0)
# As `project_vm.py` calls it, for a VM already up: with the VM's power, and the status its supervisor writes.
sys.exit(attach.main(directory, info, words[2:], environ={{"SUDO_UID": str(os.getuid())}}, start_vm=lambda: None,
                     stop_vm=lambda: None, unit_active=lambda: True, status=lambda: {{"state": "running"}}))
"""

#: The host: the User's `switchyard`, its window's opening recorded instead of done.
HOST_DRIVER = """\
import json, os, subprocess, sys
sys.dont_write_bytecode = True
sys.path[:0] = [{scripts!r}, {root!r}]
from pathlib import Path
from scripts import project_vm_panes as panes, team_launcher

tmp = Path({tmp!r})
panes.vm_project = lambda slug: {me!r}
panes.showing = lambda slug, uid, proc=None: int(os.environ.get("SHOWING", "0"))
team_launcher.untrusted_root_executable_reasons = lambda *a, **k: []
team_launcher.desktop_state_dir = lambda slug, user: tmp / "desktop"


def write(output, layout, **k):
    (tmp / "window.json").write_text(json.dumps([leaf["Title"] for leaf in team_launcher._layout_leaves(layout)]))
    return ""


team_launcher.write_desktop_layout = write
team_launcher.launch_konsole_window = lambda *a, **k: (print("WINDOW OPENED"), 0)[1]
words = sys.argv[1:]
if words == ["open"]:
    sys.exit(panes.open_windows("vmp"))
sys.exit(panes.lifecycle("vmp", words[0]))
"""


class Route:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="s1080-"))
        os.chmod(self.tmp, 0o755)
        for sub in ("bin", "vmdir", "desktop", "work", "etc/switchyard", "guest-home/.local/bin"):
            (self.tmp / sub).mkdir(parents=True, exist_ok=True)
        from_scripts = {"scripts": str(ROOT / "scripts"), "root": str(ROOT), "tmp": str(self.tmp), "me": ME}
        sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
        from scripts import project_vm_panes, vm_placement

        (self.tmp / "etc/switchyard/project-vm.json").write_text(vm_placement.marker_text(SLUG))
        (self.tmp / "cpuinfo").write_text("flags\t\t: fpu hypervisor\n")
        # Claude's own first run and the folder's trust are already answered: only the login has ended.
        (self.tmp / "guest-home/.claude.json").write_text(json.dumps(
            {"hasCompletedOnboarding": True, "projects": {str(self.tmp / "work"): {"hasTrustDialogAccepted": True}}}))
        self.write("guest.py", GUEST_LAUNCH.format(**from_scripts))
        self.write("runner.py", RUNNER_DRIVER.format(**from_scripts))
        self.write("host.py", HOST_DRIVER.format(**from_scripts))
        self.write("guest-home/.local/bin/claude", STANDIN_CLAUDE.format(python=sys.executable, code=CODE))
        self.write("bin/sudo", STANDIN_SUDO.format(
            python=sys.executable, runner=str(project_vm_panes.RUNNER), driver=str(self.tmp / "runner.py"),
            guest=str(self.tmp / "guest.py"), me=ME, log=str(self.tmp / "sudo.log")))
        self.write("bin/ssh", STANDIN_SSH.format(python=sys.executable, log=str(self.tmp / "ssh.log")))
        self.write("bin/getent", "#!/bin/sh\necho 'x:x:1:1::%s:/bin/sh'\n" % (self.tmp / "guest-home"))
        self.env = {"PATH": f"{self.tmp}/bin:/usr/bin:/bin", "HOME": str(self.tmp / "guest-home"), "USER": ME,
                    "LOGNAME": ME, "TERM": "xterm-256color", "SWITCHYARD_SUDO_BIN": str(self.tmp / "bin/sudo")}

    def write(self, name: str, text: str) -> None:
        path = self.tmp / name
        path.write_text(text)
        path.chmod(0o755)

    def calls(self) -> list[str]:
        path = self.tmp / "guest-home/claude-calls"
        return path.read_text().splitlines() if path.exists() else []

    def signed_in_with(self) -> str:
        path = self.tmp / "guest-home/claude-signed-in"
        return path.read_text() if path.exists() else ""

    def reset(self) -> None:
        for name in ("guest-home/claude-signed-in", "guest-home/claude-calls", "guest-home/claude-login.pid",
                     "ssh.log", "sudo.log", "window.json", "vmdir/pane-present.at"):
            (self.tmp / name).unlink(missing_ok=True)

    def on_a_terminal(self, argv: list[str], *, code: str = CODE, send: bytes | None = None,
                      seconds: float = 60.0, **env: str):
        """(status, everything the terminal showed): `argv` on a pty of its own; the code is pasted when asked."""
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(self.tmp)
            os.execve(argv[0], argv, {**self.env, **env})
        shown, pasted, deadline = b"", False, time.monotonic() + seconds
        payload = (code.encode() + b"\r") if send is None else send
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 0.1)
                if not ready:
                    done, status = os.waitpid(pid, os.WNOHANG)
                    if done:
                        return os.waitstatus_to_exitcode(status), shown.decode("utf-8", "replace")
                    continue
                try:
                    data = os.read(master, 4096)
                except OSError:
                    data = b""
                if not data:
                    _, status = os.waitpid(pid, 0)
                    return os.waitstatus_to_exitcode(status), shown.decode("utf-8", "replace")
                shown += data
                if not pasted and b"Paste code here" in shown:
                    time.sleep(0.3)  # the person reads it first
                    os.write(master, payload)
                    pasted = True
            raise AssertionError(f"FAILED CHECK: {argv[-1]} did not finish on a terminal; it showed:\n"
                                 f"{shown.decode('utf-8', 'replace')}")
        finally:
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            os.close(master)

    def without_a_terminal(self, argv: list[str], *, seconds: float = 40.0, **env: str):
        child = subprocess.Popen(argv, cwd=self.tmp, env={**self.env, **env}, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            shown, _ = child.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            shown, _ = child.communicate()
            raise AssertionError(f"FAILED CHECK: {argv[-1]} without a terminal did not end; it showed:\n"
                                 f"{shown.decode('utf-8', 'replace')}") from None
        return child.returncode, shown.decode("utf-8", "replace")

    def host(self, *words: str) -> list[str]:
        return [sys.executable, "-B", str(self.tmp / "host.py"), *words]

    def close(self) -> None:
        shutil.rmtree(self.tmp)


def check_no_echo(shown: str) -> None:
    check(CODE not in shown, f"the pasted code is echoed nowhere:\n{shown}")


def test_switchyard_slug_from_a_terminal_takes_the_code_to_the_vm_and_opens_the_window(route: Route) -> None:
    for words, showing in ((("open",), "0"), (("start",), "0")):
        route.reset()
        status, shown = route.on_a_terminal(route.host(*words), SHOWING=showing)
        check(route.signed_in_with() == CODE, f"{words}: the pasted code reached the CLI in the VM:\n{shown}")
        check_no_echo(shown)
        check(status == 0 and "WINDOW OPENED" in shown, f"{words}: the start goes on to the window ({status}):\n{shown}")
        check(json.loads((route.tmp / "window.json").read_text()) == ["director", "main"],
              f"{words}: the window's facts came back alone on stdout:\n{shown}")
        check("refusing" not in shown and '"slot_titles"' not in shown,
              f"{words}: the facts are not shown to the User, nothing is mixed into them:\n{shown}")
        check("auth login tty=1" in route.calls(), f"{words}: the sign-in ran on a terminal: {route.calls()}")


def test_a_start_with_the_window_already_open_and_a_restart_take_the_code_too(route: Route) -> None:
    for verb in ("start", "restart"):
        route.reset()
        status, shown = route.on_a_terminal(route.host(verb), SHOWING="2")
        check(route.signed_in_with() == CODE and status == 0, f"{verb} with the window open ({status}):\n{shown}")
        check_no_echo(shown)
        check(not (route.tmp / "window.json").exists(), f"{verb}: no second window over the one showing")


def test_with_nowhere_to_read_the_question_nothing_is_asked(route: Route) -> None:
    """`switchyard start vmp 2>log` on a terminal: the question would go into the log, so it is not asked."""
    for words, showing in (("open", "0"), ("start", "2")):
        route.reset()
        command = shlex.join(route.host(words)) + f" 2>{shlex.quote(str(route.tmp / 'err.log'))}"
        status, shown = route.on_a_terminal(["/bin/sh", "-c", command], SHOWING=showing)
        told = shown + (route.tmp / "err.log").read_text()
        check(status != 0 and "signed out" in told, f"{words}: stopped and told ({status}):\n{told}")
        check(not any(call.startswith("auth login") for call in route.calls()), f"{words}: nothing asked: {route.calls()}")
        handed = (route.tmp / "sudo.log").read_text().split()
        check(handed[-1] == "0", f"{words}: the host hands the VM no terminal then: {handed}")
    # And the runner looks for itself: with its own stderr away, the terminal it was handed asks nothing.
    route.reset()
    runner = shlex.join([sys.executable, "-B", str(route.tmp / "runner.py"), "pane", SLUG, "present"])
    status, shown = route.on_a_terminal(["/bin/sh", "-c", f"{runner} 2>{shlex.quote(str(route.tmp / 'err.log'))}"])
    check(status != 0 and "signed out" in (route.tmp / "err.log").read_text() and "Paste code here" not in shown,
          f"the runner asks nothing ({status}):\n{shown}")
    check("-tt" not in (route.tmp / "ssh.log").read_text(), "and asks ssh for no terminal")


def _last_nonempty_line(shown: str) -> str:
    cleaned = [re.sub(r"\x1b(?:\][^\x07]*\x07|\[[0-9;?]*[ -/]*[@-~])", "", line).strip() for line in shown.splitlines()]
    lines = [line for line in cleaned if line]
    return lines[-1] if lines else ""


def test_a_sign_in_that_fails_stops_the_start_there(route: Route) -> None:
    for words, showing in (("open", "0"), ("start", "2")):
        route.reset()
        status, shown = route.on_a_terminal(route.host(words), code="not-the-code", SHOWING=showing)
        check(status != 0 and "sign-in not finished" in shown, f"{words}: a refused code stops the start ({status}):\n{shown}")
        told_command(shown)
        check(not (route.tmp / "window.json").exists() and "No such file" not in shown,
              f"{words}: no window, and nothing is read from a launch that stopped:\n{shown}")
        check("has no panes rule" not in shown and "did not open its window" not in shown
              and "ended with status" not in shown,
              f"{words}: wrong code leaves out the sudo hint and closing wrapper:\n{shown}")
        check("On the host, from a terminal, run each command above" in _last_nonempty_line(shown),
              f"{words}: wrong code ends with the VM's own reason and command, not a host wrapper: {_last_nonempty_line(shown)!r}")

    # Ctrl-C during sign-in: ends with the VM's own reason and command, no sudo hint.
    for words, showing in (("open", "0"), ("start", "2")):
        route.reset()
        status, shown = route.on_a_terminal(route.host(words), send=b"\x03", SHOWING=showing)
        check(status != 0, f"{words}: Ctrl-C stops the start ({status}):\n{shown}")
        check("has no panes rule" not in shown and "did not open its window" not in shown
              and "ended with status" not in shown,
              f"{words}: Ctrl-C leaves out the sudo hint and closing wrapper:\n{shown}")
        last = _last_nonempty_line(shown)
        check("aborted (Ctrl-C)" in last and f"switchyard {SLUG}" in last,
              f"{words}: Ctrl-C ends with the VM's own reason and command: {last!r}")

    # setup_abort.interrupted names the host start command only for a start (bare slug or `start <slug>`), not `stop`.
    from scripts import setup_abort, vm_placement

    saved_declared = vm_placement.declared_project
    try:
        vm_placement.declared_project = lambda **k: SLUG
        for start_args in ([SLUG], ["start", SLUG]):
            msg, code = setup_abort.interrupted(start_args, KeyboardInterrupt())
            check(code == 130 and f"switchyard {SLUG}" in msg,
                  f"interrupted({start_args}) in VM names host command: {msg!r}")
        for other_args in (["stop", SLUG], ["add-role", SLUG]):
            msg, code = setup_abort.interrupted(other_args, KeyboardInterrupt())
            check(code == 130 and f"switchyard {SLUG}" not in msg,
                  f"interrupted({other_args}) in VM does not name start command: {msg!r}")
    finally:
        vm_placement.declared_project = saved_declared

    # When sudo really asked for a password (no panes rule), the hint about the panes rule IS still printed.
    for words, showing in (("open", "0"), ("start", "2")):
        route.reset()
        status, shown = route.without_a_terminal(route.host(words), SHOWING=showing, SUDO_NO_RULE="1")
        check(status != 0 and "has no panes rule" in shown and "--desktop-user" in shown,
              f"{words}: missing panes rule still prints the sudo hint ({status}):\n{shown}")

    # Failures without a reason: too-long hand-off prints its own message, and status 3 prints a neutral status line.
    import contextlib
    import io
    from scripts import project_vm_attach as attach, project_vm_panes as panes, team_launcher

    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code, text = attach.present(
            route.tmp / "vmdir", {"slug": SLUG, "ssh_port": 40022},
            run=lambda *a, **k: SimpleNamespace(returncode=0, stdout="x" * (attach.HANDOFF_LIMIT + 10)),
        )
    check(code == 1 and text == "" and f"over {attach.HANDOFF_LIMIT} bytes" in err.getvalue(),
          f"too-long hand-off prints its own message: {code} {err.getvalue()!r}")

    def run_exit_3(argv, **_kwargs):
        return SimpleNamespace(returncode=0 if "-l" in argv else 3, stdout="")

    saved_untrusted = team_launcher.untrusted_root_executable_reasons
    saved_vm_project, saved_showing = panes.vm_project, panes.showing
    try:
        team_launcher.untrusted_root_executable_reasons = lambda *a, **k: []
        panes.vm_project = lambda slug: ME
        panes.showing = lambda slug, uid, proc=None: 0
        for act_name, act in (
            ("open", lambda say: panes.open_windows(SLUG, run=run_exit_3, print_func=say)),
            ("start", lambda say: panes._in_vm(SLUG, ME, "start", run=run_exit_3, print_func=say)),
        ):
            said: list[str] = []
            act(said.append)
            last = said[-1]
            check("status 3" in last and "The reason is above" in last
                  and "has no panes rule" not in last and "--desktop-user" not in last,
                  f"{act_name} exit 3: neutral status line without sudo hint: {said}")
    finally:
        team_launcher.untrusted_root_executable_reasons = saved_untrusted
        panes.vm_project, panes.showing = saved_vm_project, saved_showing


#: One sign-in phase, in this process, with every step a person answers recorded instead of run.
def run_phase(route: Route, *, in_vm: bool, status: dict[str, str]):
    from scripts import first_run_auth, setup_abort, team_launcher, vm_placement

    home = route.tmp / "phase-home"
    home.mkdir(exist_ok=True)
    roles = [SimpleNamespace(role=f"{cli}-role", cli=[cli], model="", env={}, workdir=str(route.tmp / "work"))
             for cli in status]
    config = SimpleNamespace(project=SLUG, roles=roles, desktop_access=None, run_as_user=ME)
    asked: list[str] = []
    steps = [SimpleNamespace(cli=cli, roles=(f"{cli}-role",), command=("setup-" + cli,))
             for cli in status if cli == "claude"]
    manifest = SimpleNamespace(
        missing_cli_roles={}, stale_codex_hook_trust=[], owner_shell_issue=None, provider_setup_steps=steps,
        login_steps=[SimpleNamespace(cli=cli, roles=(f"{cli}-role",), command=("login-" + cli,)) for cli in status],
        folder_trust_steps=[SimpleNamespace(cli=cli, role=f"{cli}-role", roles=(f"{cli}-role",), workdir=route.tmp / "work",
                                            command=(cli,), copilot_home="") for cli in status])

    def recorded(kind):
        def run(**kwargs):
            asked.append(f"{kind} {kwargs.get('cli')}")
            return False

        return run

    announced: list[str] = []
    stand_ins = {"build_first_run_setup_manifest": lambda *a, **k: manifest,
                 "print_first_run_setup_manifest": lambda *a, **k: announced.append("manifest"),
                 "_cli_auth_status": lambda cli, **k: status[cli], "_run_owner_cli_until": recorded("step"),
                 "_run_provider_first_run": recorded("setup"), "_workdir_is_trusted": lambda *a, **k: False}
    saved = {name: getattr(team_launcher, name) for name in stand_ins}
    declared, stdin, said = vm_placement.declared_project, sys.stdin, []
    try:
        for name, value in stand_ins.items():
            setattr(team_launcher, name, value)
        vm_placement.declared_project = lambda **k: SLUG if in_vm else ""
        sys.stdin = open(os.devnull)
        report = first_run_auth.run_first_run_auth_phase(config, owner_user=ME, owner_home=home, print_func=said.append)
        first_run_auth.stop_before_launch_for_unauthenticated_providers(report, print_func=said.append)
        first_run_auth.report_first_run_auth_warnings(report, print_func=said.append)
    finally:
        sys.stdin.close()
        sys.stdin, vm_placement.declared_project = stdin, declared
        for name, value in saved.items():
            setattr(team_launcher, name, value)
    return report, asked, announced, "\n".join(said)


def test_without_a_terminal_no_step_a_person_answers_is_run(route: Route) -> None:
    status = {"claude": "unauthenticated", "codex": "authenticated", "agy": "not_installed", "copilot": "access_denied"}
    report, asked, announced, said = run_phase(route, in_vm=True, status=status)
    check(not asked, f"no sign-in, first run or trust step was started: {asked}")
    check(not announced, f"with no terminal, setup steps that will not be run are not announced: {announced}")
    check(sorted(report.unauthenticated_roles) == ["claude", "copilot"] and sorted(report.missing_cli_roles) == ["agy"]
          and "copilot" in report.access_denied, f"each is reported as what it is: {report}")
    check([cli for cli, _ in report.incomplete_provider_setup] == ["claude"], f"claude's first run is unfinished: {report}")
    check(sorted(cli for cli, _, _ in report.untrusted_roles) == sorted(status), f"untrusted, reported: {report}")
    home = shlex.quote(str(route.tmp / "phase-home"))
    check(f"switchyard vm {SLUG} -- sudo -u {ME} env -C {home} HOME=" in said, f"the command, run in the owner's home: {said}")
    check("login-claude" not in said and said.count(" claude auth login") == 2
          and "sign it in from the host" in said, f"the VM's own login, in the stop and in the warnings: {said}")
    check("setup-claude" not in said, f"a signed-out CLI is told its sign-in once, not its first run too: {said}")
    check(" copilot login --device-code" in said, f"each CLI's own login for a VM, not the host's: {said}")

    report, asked, announced, said = run_phase(route, in_vm=True, status={"claude": "authenticated"})
    check(not asked and not announced and "setup-claude" in said and report.sign_in_commands.keys() == {"claude"},
          f"signed in with its first run unfinished: not announced, command is the first run's: {announced} {said}")


def test_a_host_is_asked_as_before_whatever_its_input(route: Route) -> None:
    report, asked, announced, said = run_phase(route, in_vm=False, status={"claude": "unauthenticated"})
    check(asked == ["step claude", "setup claude", "step claude"], f"sign-in, first run, trust, as before: {asked}")
    check(announced == ["manifest"], f"on a host, setup steps are announced as before: {announced}")
    check(not report.sign_in_commands and not report.unasked_in_vm and "switchyard vm" not in said,
          f"and nothing about a VM: {said}")


def told_command(shown: str) -> list[str]:
    found = re.findall(r"switchyard vm vmp -- (sudo [^\r\n]*claude auth login)", shown)
    check(found, f"the exact command that signs claude in, from the host:\n{shown}")
    return shlex.split(found[0])


def test_without_a_terminal_nothing_is_asked_and_the_command_is_said(route: Route) -> None:
    for words, showing in ((("open",), "0"), (("start",), "2"), (("restart",), "2")):
        route.reset()
        status, shown = route.without_a_terminal(route.host(*words), SHOWING=showing)
        check(status != 0, f"{words}: a start that cannot sign in stops ({status}):\n{shown}")
        check("claude" in shown and "director" in shown and "signed out" in shown,
              f"{words}: which CLI is signed out, and for whom:\n{shown}")
        told_command(shown)
        check(not any(call.startswith("auth login") for call in route.calls()),
              f"{words}: no sign-in process was started: {route.calls()}")
        check(not (route.tmp / "guest-home/claude-login.pid").exists(), f"{words}: none left behind")
        check("-tt" not in (route.tmp / "ssh.log").read_text(), f"{words}: no terminal is asked of ssh")
        check("has no panes rule" not in shown and "did not open its window" not in shown
              and "ended with status" not in shown,
              f"{words}: stopped sign-in leaves out the sudo hint and closing wrapper:\n{shown}")
        check("On the host, from a terminal, run each command above" in _last_nonempty_line(shown),
              f"{words}: stopped sign-in ends with the VM's own reason and command: {_last_nonempty_line(shown)!r}")


def test_pinning_present_once_stale_handoff_and_restart_stop(route: Route) -> None:
    """SYRD-1122: pin the four invariants that were unchecked in SYRD-1080."""
    from scripts import project_vm_attach as attach

    # 1. `present` with a terminal launches the tenant once (replacing handoff_script with present_script fails this).
    scripts_run: list[str] = []

    def fake_run(argv, **_kwargs):
        scripts_run.append(argv[-1])
        return SimpleNamespace(returncode=0, stdout='{"ok": true}')

    code, text = attach.present(route.tmp / "vmdir", {"slug": SLUG, "ssh_port": 40022}, run=fake_run, terminal=True)
    check(code == 0 and text == '{"ok": true}' and len(scripts_run) == 2,
          f"present with terminal runs two ssh commands: {code} {scripts_run}")
    launches = [s for s in scripts_run if "switchyard-tenant-control" in s]
    check(len(launches) == 1 and "switchyard-tenant-control" not in scripts_run[1],
          f"present with terminal launches the tenant once, not in the hand-off read: {scripts_run}")

    # 2. `signing_in_script` removes an old hand-off file before the launch.
    sign_script = attach.signing_in_script(SLUG)
    check(f"{SLUG}-presentation-handoff.json" in sign_script
          and '\nsudo -n rm -f "$out"\n' in sign_script
          and sign_script.index('\nsudo -n rm -f "$out"\n') < sign_script.index("\nrun "),
          f"signing_in_script removes stale hand-off before launch: {sign_script}")

    # 3. `restart` does not give the stop step the terminal (both in lifecycle_script and through host sudo).
    restart_script = attach.lifecycle_script(SLUG, "restart", terminal=True)
    check(f"switchyard-tenant-control {SLUG} stop </dev/null || exit $?" in restart_script,
          f"lifecycle_script(restart, terminal=True) gives stop /dev/null: {restart_script}")
    check(f"switchyard-tenant-control {SLUG} start || exit $?" in restart_script,
          f"lifecycle_script(restart, terminal=True) gives start the terminal: {restart_script}")
    route.reset()
    status, shown = route.on_a_terminal(route.host("restart"), SHOWING="0")
    check(status == 0 and "WINDOW OPENED" in shown, f"restart with no window open ({status}):\n{shown}")
    sudo_lines = (route.tmp / "sudo.log").read_text().splitlines()
    check(sudo_lines == ["stop-panes 0", "present 1"],
          f"restart gives stop-panes no terminal and present the terminal: {sudo_lines}")


def test_a_tab_reattaching_after_a_vm_restart_asks_nothing(route: Route) -> None:
    route.reset()
    runner = [sys.executable, "-B", str(route.tmp / "runner.py"), "pane", SLUG, "present-once"]
    status, shown = route.on_a_terminal(runner)  # a tab has a terminal, and is still not asked
    check("Paste code here" not in shown and "signed out" in shown and "launch ended with status 1" in shown,
          f"the tab is told, not asked ({status}):\n{shown}")
    check(not any(call.startswith("auth login") for call in route.calls()), f"no sign-in process: {route.calls()}")


def test_the_command_it_says_signs_the_cli_in(route: Route) -> None:
    route.reset()
    _, shown = route.without_a_terminal(route.host("open"))
    words = told_command(shown)
    route.reset()
    # `switchyard vm vmp -- COMMAND` is COMMAND in the guest as its admin, on the User's terminal.
    status, ran = route.on_a_terminal([str(route.tmp / "bin/sudo"), *words[1:]], PATH=f"{route.tmp}/bin:/usr/bin:/bin",
                                      HOME="/nonexistent")
    check(status == 0 and route.signed_in_with() == CODE, f"the said command signs in ({status}):\n{ran}")
    check_no_echo(ran)
    status, shown = route.without_a_terminal(route.host("open"))
    check(status == 0 and "WINDOW OPENED" in shown, f"then a start without a terminal goes through ({status}):\n{shown}")


def main() -> int:
    route = Route()
    try:
        for name, test in sorted((n, f) for n, f in globals().items() if n.startswith("test_")):
            test(route)
    finally:
        route.close()
    print(f"project_vm_sign_in_terminal_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
