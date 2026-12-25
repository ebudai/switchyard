#!/usr/bin/env python3
"""SYRD-908: a VM project's window on the host, its panes in the VM.

- **The runner's `pane` verb** (`project_vm_attach`), what root's sudoers rule lets the User run as the VM account:
  exactly `present` or `attach SLOT`, from a SUDO_UID the VM records as its User, with no option before it under sudo.
  `present` runs the guest's own tenant-control launch and hands back only what it published; `attach` ssh-es with a
  terminal and keystroke-timing obfuscation off, and reattaches after anything but a clean detach: waiting out a VM
  that went away, and bringing a missing display back with one `present` that a window's other tabs share.
- **The host's window** (`project_vm_panes`): only for a slug the host has no tenant of and whose VM status record is
  believed; the VM's hand-off checked again here; the host's own pane program in every tab, each running the runner's
  attach for its slot; never a second window over one already showing; never as root.
- **The host setup's panes rule:** plain accounts only, never root or the VM account; checked by visudo and staged
  under a name sudo never reads.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pwd
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import project_vm  # noqa: E402
import project_vm_attach as attach  # noqa: E402
import project_vm_lanes as lanes  # noqa: E402
from scripts import project_vm_panes as panes, team_launcher  # noqa: E402
from scripts.ticket_board import board_identity  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
INFO = {"slug": "vmp", "ssh_port": 40022, "board_port": 21527, "board_ui_users": [{"account": "eric", "uid": 1000}]}
DIRECTORY = Path("/v/vms/vmp")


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


def handoff(**changes) -> str:
    document = {"schema": team_launcher.PRESENTATION_HANDOFF_SCHEMA, "project": "vmp", "layout": "separate",
                "slot_count": 3, "pane_program": "/opt/switchyard/current/scripts/switchyard-pane-window",
                "slot_titles": ["director", "main", "audit"]}
    document.update(changes)
    return json.dumps(document) + "\n"


# --- the runner's pane verb --------------------------------------------------------------------------------------


def test_a_pane_is_present_or_attach_slot_and_nothing_else() -> None:
    check(attach.check_words(["present"]) == ("present", ""), "present")
    for slot in ("0", "5", "viewer"):
        check(attach.check_words(["attach", slot]) == ("attach", slot), f"attach {slot}")
    for verb in ("start", "stop", "restart", "recover-display"):  # SYRD-999, SYRD-1085: run in the guest
        check(attach.check_words([verb]) == (verb, ""), verb)
    for words in ([], ["attach"], ["attach", "6"], ["attach", "-1"], ["attach", "00"], ["attach", "0", "x"],
                  ["present", "x"], ["start", "x"], ["stop", "now"], ["status"], ["recover-display", "x"], ["attach", "0;id"],
                  ["ssh"]):
        try:
            attach.check_words(words)
            check(False, f"{words} refused")
        except attach.PaneRefusal:
            check(True, "")


def test_only_the_vms_recorded_user_through_sudo() -> None:
    with Patched(lanes, account_uid=lambda name: {"eric": 1000}[name]):
        check(attach.check_caller(INFO, {"SUDO_UID": "1000"}) == 1000, "the VM's recorded User")
        for environ, said in (({}, "no SUDO_UID"), ({"SUDO_UID": "1001"}, "not a User"), ({"SUDO_UID": "0"}, "not a User"),
                              ({"SUDO_UID": "x"}, "no SUDO_UID")):
            try:
                attach.check_caller(INFO, environ)
                check(False, f"{environ} refused")
            except attach.PaneRefusal as refusal:
                check(said in str(refusal), f"{environ}: {refusal}")
    with Patched(lanes, account_uid=lambda name: {"eric": 1002}[name]):
        try:
            attach.check_caller(INFO, {"SUDO_UID": "1000"})
            check(False, "a renumbered account is refused")
        except attach.PaneRefusal:
            check(True, "")


def test_the_tab_ssh_has_a_terminal_and_no_keystroke_delay() -> None:
    argv = attach.ssh_argv(DIRECTORY, INFO, attach.attach_script("vmp", "2"), tty=True)
    at = argv.index("-tt") if "-tt" in argv else -9
    check(argv[0] == "ssh" and at > 0 and argv[at + 1:at + 5] == ["-e", "none", "-o", "ObscureKeystrokeTiming=no"],
          f"a terminal with no ~ escapes, keystrokes sent as typed and at once: {argv}")
    check(not any(word.startswith("EscapeChar") for word in argv) and argv.count("-e") == 1,
          f"the escape is set once, and nothing in the VM's pinned options turns it back on: {argv}")
    for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", f"UserKnownHostsFile={DIRECTORY / 'known_hosts'}",
                   "HostKeyAlias=switchyard-project-vm-vmp", "IdentitiesOnly=yes"):
        check(option in argv, f"the VM's pinned ssh options: {option}")
    check(argv[argv.index("-p") + 1] == "40022" and argv[-2] == "switchyard-vm@127.0.0.1" and argv[-1].startswith("bash -c "),
          f"to the guest's admin, running one script: {argv[-2:]}")
    quiet = attach.ssh_argv(DIRECTORY, INFO, "true", tty=False)
    check("-T" in quiet and "-tt" not in quiet and "ObscureKeystrokeTiming=no" not in quiet and "-e" not in quiet,
          "present needs no terminal, so ssh reads no escapes from it")


def test_the_guest_scripts_use_the_tenants_own_helpers() -> None:
    present = attach.present_script("vmp")
    check("/usr/local/lib/switchyard/vmp/control-grant.json" in present
          and "run /usr/local/lib/switchyard/vmp/switchyard-tenant-control vmp start </dev/null >&2 || exit $?" in present,
          f"present runs the tenant's own launch, its output kept off stdout: {present}")
    check('/.local/state/switchyard/projects/vmp/vmp-presentation-handoff.json' in present
          and '\nsudo -n rm -f "$out"\n' in present
          and present.index('\nsudo -n rm -f "$out"\n') < present.index("\nrun ")
          and present.rstrip().endswith('sudo -n cat "$out" && sudo -n rm -f "$out"'),
          "a stale hand-off is removed first; stdout is the hand-off it published, then it is consumed")
    check('then run() { sudo -n "$@"; }; else run() { sudo -n -u "$au" sudo -n "$@"; }' in present,
          "as the account the tenant's grant authorizes, through it when that is not the guest's admin")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        stub = Path(tmp) / "sudo"
        stub.write_text('#!/bin/bash\ncase "$*" in *python3*) echo "$AU";; *) echo "$*" >>"$LOG";; esac\n')
        stub.chmod(0o755)
        hops = {}
        for name, au in (("self", ME), ("other", "vmp-control")):
            log = Path(tmp) / f"{name}.log"
            subprocess.run(["/bin/bash", "-c", attach._as_authorized("vmp") + "run /x/helper vmp start\n"], check=True,
                           env={"PATH": f"{tmp}:/usr/bin:/bin", "AU": au, "LOG": str(log)})
            hops[name] = log.read_text().strip()
    check(hops == {"self": "-n /x/helper vmp start", "other": "-n -u vmp-control sudo -n /x/helper vmp start"},
          f"the guest's admin runs the helper itself when the grant names it, and through the named account otherwise: "
          f"{hops}")
    shown = attach.attach_script("vmp", "viewer")
    check(shown.rstrip().endswith("run /usr/local/lib/switchyard/vmp/switchyard-display-attach vmp viewer"),
          f"attach is the tenant's own display attach, which locks the client: {shown}")


def test_the_tab_reattaches_after_anything_but_a_clean_detach() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        directory = Path(tmp)
        codes, calls, slept = [255, 255, 1, 0], [], []
        answers = iter([False, False, True, True])

        def call(argv):
            calls.append(argv)
            check(codes, "the tab attaches again after a clean detach")
            return codes.pop(0)

        def run(argv, **_):
            script = argv[-1]
            if script == "bash -c true":
                return SimpleNamespace(returncode=0 if next(answers) else 255)
            if "suspended.json" in script:  # SYRD-1000: the guest is asked whether the tenant was stopped there
                calls.append(["stopped?"])
                return SimpleNamespace(returncode=1)
            calls.append(["present"])
            return SimpleNamespace(returncode=0, stdout=handoff())

        err = io.StringIO()
        with redirect_stderr(err):
            code = attach.attach(directory, INFO, "0", call=call, run=run, sleep=slept.append,
                                 reset=lambda: calls.append(["reset"]), quiet=contextlib.nullcontext)
        said = err.getvalue()
        check(code == 0 and codes == [], f"a clean detach ends the tab after the reconnects: {code} {codes}")
        attaches = [c for c in calls if c not in (["present"], ["stopped?"], ["reset"])]
        check([c[0] for c in calls if len(c) == 1] == ["reset", "reset", "reset", "stopped?", "present"],
              f"the terminal reset after each attach that did not end cleanly; the guest asked before the launch: "
              f"{calls}")
        check(len(attaches) == 4 and all("-tt" in c and c[c.index("-tt") + 1:c.index("-tt") + 3] == ["-e", "none"]
                                         for c in attaches),
              f"every attach, the reconnects after a lost VM and a missing display included, has no ~ escapes: "
              f"{attaches}")
        check([c for c in calls if c == ["present"]] == [["present"]],
              f"the missing display was brought back once: {calls}")
        check("is not answering; this tab reattaches when it is back" in said and said.count("not answering") == 1
              and "display 0 was not there (status 1); brought back; reattaching" in said,
              f"the tab says what it is waiting for, once: {said}")
        check(len(slept) >= 2, "it waits between tries rather than spinning")
        check((directory / "pane-present.at").is_file(), "the launch leaves its stamp for the window's other tabs")
        stamp = float((directory / "pane-present.at").read_text())
        check(attach.present_once(directory, INFO, run=lambda *a, **k: check(False, "no second launch"),
                                  now=lambda: stamp + 10) == "another tab brought it back",
              "another tab within the minute does not launch it again")
        locked = []
        with Patched(attach.fcntl, flock=lambda handle, how: locked.append((Path(handle.name).name, how))):
            ended = attach.present_once(directory, INFO, run=lambda *a, **k: SimpleNamespace(returncode=4, stdout=""),
                                        now=lambda: stamp + 120)
        check(ended == "its launch ended with status 4", "a later one does, and says how it ended")
        check(locked == [("pane-present.lock", attach.fcntl.LOCK_EX)],
              f"the stamp is read and the launch run under the VM directory's lock, so tabs take turns: {locked}")


def test_present_hands_back_only_a_bounded_answer() -> None:
    ok = attach.present(DIRECTORY, INFO, run=lambda *a, **k: SimpleNamespace(returncode=0, stdout=handoff()))
    check(ok == (0, handoff()), "the hand-off text")
    big = attach.present(DIRECTORY, INFO, run=lambda *a, **k: SimpleNamespace(returncode=0, stdout="x" * 9000))
    check(big == (1, ""), "an answer over its limit is none")


def test_present_hands_back_a_window_or_nothing() -> None:
    env = {"SUDO_UID": "1000"}
    for answer, wanted in (((0, handoff()), 0), ((0, "not json"), 1), ((5, ""), 5)):
        out, err = io.StringIO(), io.StringIO()
        with Patched(attach, present=lambda *a, **k: answer, vm_down=lambda *a, **k: False), redirect_stderr(err), \
                redirect_stdout(out):
            code = attach.main(DIRECTORY, INFO, ["present"], env)
        check(code == wanted and out.getvalue() == (handoff() if wanted == 0 else ""),
              f"{answer}: stdout carries a hand-off and nothing else: {code} {out.getvalue()!r} {err.getvalue()!r}")


def runner(env: dict, *words: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-s", "-B", str(SCRIPTS / "project_vm.py"), *words], capture_output=True,
                          text=True, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", **env})


def test_the_runner_takes_pane_words_alone_through_sudo() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        directory = Path(tmp) / "vms" / "vmp"
        directory.mkdir(parents=True)
        (directory / "vm.json").write_text(json.dumps({**INFO, "board_ui_users": [{"account": ME, "uid": os.getuid()}]}))
        before = runner({"SUDO_UID": str(os.getuid())}, "--state-dir", tmp, "pane", "vmp", "present")
        check(before.returncode == 2 and "no options before `pane`" in before.stderr,
              f"through sudo, no state dir of the caller's choosing: {before.stderr}")
        nobody = runner({}, "--state-dir", tmp, "pane", "vmp", "present")
        check(nobody.returncode == 2 and "no SUDO_UID" in nobody.stderr, f"not through sudo: refused {nobody.stderr}")
        words = runner({}, "--state-dir", tmp, "pane", "vmp", "attach", "7")
        check(words.returncode == 2 and "nothing else" in words.stderr, f"a slot out of range: {words.stderr}")
        missing = runner({}, "--state-dir", tmp, "pane", "nope", "present")
        check(missing.returncode == 2 and "has no project VM here" in missing.stderr, missing.stderr)
        named = runner({}, "--state-dir", tmp, "status", "pane")
        check("no options before" not in named.stderr and "nothing else" not in named.stderr,
              "a VM named pane is still an ordinary argument elsewhere")


# --- the host's window -----------------------------------------------------------------------------------------


def test_the_vms_handoff_is_checked_again_here() -> None:
    good, problem = panes.validated_handoff(handoff(), "vmp")
    check(problem == "" and good == {"layout": "separate", "slot_count": 3, "slot_titles": ["director", "main", "audit"]},
          f"the window's facts, and not the guest's pane program: {good} {problem}")
    for text, said in ((handoff(schema="x"), "schema"), (handoff(project="pgu"), "rather than vmp"),
                       (handoff(layout="tiles"), "unknown layout"), (handoff(slot_count=0), "out of range"),
                       (handoff(slot_count=7, slot_titles=["a"] * 7), "out of range"),
                       (handoff(slot_count=True), "out of range"), (handoff(slot_titles=["a", "b"]), "every slot"),
                       (handoff(slot_titles=["a", "b\x1b]2;x", "c"]), "control character"), ("not json", "no window")):
        check(said in panes.validated_handoff(text, "vmp")[1], f"refused: {said}")


def test_only_a_believed_vm_record_makes_a_slug_a_vm_project() -> None:
    saved = (board_identity.VM_STATUS_DIR, board_identity.TRUSTED_OWNER_UID, board_identity.ANCHOR)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        status_dir = tmp / "var" / "lib" / "switchyard-vm-status"
        status_dir.mkdir(parents=True)
        for path in (tmp, tmp / "var", tmp / "var" / "lib", status_dir):
            path.chmod(0o755)
        record = status_dir / "vmp.json"
        record.write_text(json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": "vmp", "board_port": 1}))
        record.chmod(0o644)
        try:
            board_identity.VM_STATUS_DIR, board_identity.TRUSTED_OWNER_UID, board_identity.ANCHOR = \
                status_dir, os.getuid(), tmp
            check(panes.vm_project("vmp") == ME, "the record's holder, the VM account, by name")
            check(panes.vm_project("other") == "" and panes.vm_project("Bad Slug") == "", "no record, no VM project")
            record.chmod(0o664)
            check(panes.vm_project("vmp") == "", "a record another account may write is not believed")
            record.chmod(0o644)
            record.write_text(json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": "pgu"}))
            check(panes.vm_project("vmp") == "", "a record naming another slug")
            record.write_text(json.dumps({"schema": "switchyard.other.v1", "slug": "vmp"}))
            check(panes.vm_project("vmp") == "", "a document of another schema")
        finally:
            board_identity.VM_STATUS_DIR, board_identity.TRUSTED_OWNER_UID, board_identity.ANCHOR = saved


def test_a_window_already_showing_is_counted_by_its_tabs() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        proc = Path(tmp)
        lines = {"101": ["/bin/sh", "/opt/switchyard/current/scripts/switchyard-pane-window", "--title", "x", "--",
                         "sudo", "-n", "-u", "switchyard-vm", str(panes.RUNNER), "pane", "vmp", "attach", "0"],
                 "102": ["/bin/sh", "pane-window", "--", "sudo", "-n", "-u", "switchyard-vm", str(panes.RUNNER), "pane",
                         "vmp", "attach", "1"],
                 "103": ["sudo", "-n", "-u", "switchyard-vm", str(panes.RUNNER), "pane", "other", "attach", "0"],
                 "104": ["sleep", "infinity"], "self": ["x"]}
        for pid, words in lines.items():
            (proc / pid).mkdir()
            (proc / pid / "cmdline").write_bytes(b"\0".join(w.encode() for w in words) + b"\0")
        check(panes.showing("vmp", os.getuid(), proc) == 2, "two tabs of this project; another project's and an "
                                                           "ended tab do not count")
        check(panes.showing("vmp", os.getuid() + 1, proc) == 0, "another account's tabs are not this window")


def test_the_window_is_this_hosts_with_each_tab_attaching_through_the_runner() -> None:
    opened, written, ran = {}, {}, []

    def run(argv, **kw):
        ran.append(argv)
        return SimpleNamespace(returncode=0, stdout=handoff())

    def write(path, layout, **kw):
        written.update(path=path, layout=layout, **kw)
        return ""

    def konsole(path, **kw):
        opened.update(path=path, **kw)
        return 0

    pinned = []
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, \
            Patched(panes, vm_project=lambda slug: "switchyard-vm", showing=lambda slug, uid: 0,
                    PANE_PROGRAM=SCRIPTS / "switchyard-pane-window"), \
            Patched(team_launcher, untrusted_root_executable_reasons=lambda program, **k: pinned.append(program) or [],
                    write_desktop_layout=write,
                    launch_konsole_window=konsole, desktop_state_dir=lambda project, user: Path(tmp)):
        said = []
        code = panes.open_windows("vmp", run=run, print_func=said.append)
        check(code == 0 and ran == [["sudo", "-n", "-u", "switchyard-vm", str(panes.RUNNER), "pane", "vmp", "present"]],
              f"the VM's half through root's rule, as the VM account: {ran} {said}")
        leaves = list(team_launcher._layout_leaves(written["layout"]))
        check(len(leaves) == 3 and [leaf["Title"] for leaf in leaves] == ["director", "main", "audit"],
              f"one tab per slot, titled as the VM said: {leaves}")
        for slot, leaf in enumerate(leaves):
            check(leaf["Command"].startswith(str(panes.PANE_PROGRAM)) and
                  f"sudo -n -u switchyard-vm {panes.RUNNER} pane vmp attach {slot}" in leaf["Command"]
                  and "--paste-project vmp" in leaf["Command"],
                  f"slot {slot}: this host's pane program, relaying Ctrl-V for vmp (SYRD-910), running the runner's "
                  f"attach for it: {leaf['Command']}")
        check(pinned == [Path(os.path.realpath(panes.RUNNER)), Path(os.path.realpath(panes.PANE_PROGRAM))],
              f"what is pinned to root is the release's own file, the link resolved (a link always fails the walk): "
              f"{pinned}")
        check(written["path"] == Path(tmp) / "vmp-presentation-layout.json" and written["gui_user"] == ME
              and opened.get("gui_user") == ME and opened.get("layout_owner") == ME,
              f"written and opened as this account, on its own desktop (never SUDO_USER's): {written} {opened}")
    with Patched(panes, vm_project=lambda slug: "switchyard-vm", showing=lambda slug, uid: 2), \
            Patched(team_launcher, untrusted_root_executable_reasons=lambda *a, **k: []):
        said = []
        code = panes.open_windows("vmp", run=lambda *a, **k: check(False, "no launch over an open window"),
                                  print_func=said.append)
        check(code == 0 and "already open (2 tabs" in said[-1], f"never a second window: {said}")
    with Patched(panes, vm_project=lambda slug: "switchyard-vm", showing=lambda slug, uid: 0), \
            Patched(team_launcher, untrusted_root_executable_reasons=lambda *a, **k: []):
        said = []
        code = panes.open_windows("vmp", run=lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=panes.SUDO_ASKS),
                                  print_func=said.append)
        check(code == 1 and f"--desktop-user {ME}" in said[-1] and "board-ui-user vmp" in said[-1],
              f"a refused crossing names the User's one step: {said}")
        code = panes.open_windows("vmp", run=lambda *a, **k: SimpleNamespace(returncode=0, stdout=handoff(project="x")),
                                  print_func=said.append)
        check(code == 1 and "refusing vmp's window" in said[-1], "a hand-off that fails the checks opens nothing")
    with Patched(panes, vm_project=lambda slug: "switchyard-vm"), \
            Patched(team_launcher, untrusted_root_executable_reasons=lambda program, **k: ["owned by uid 5"]):
        said = []
        check(panes.open_windows("vmp", run=lambda *a, **k: check(False, "nothing run"), print_func=said.append) == 1
              and "not pinned to root" in said[-1], "programs the tabs run must be root's")
    with Patched(panes.os, geteuid=lambda: 0):
        said = []
        check(panes.open_windows("vmp", print_func=said.append) == 1 and "as yourself" in said[-1], "never as root")


def test_a_viewer_vm_opens_one_terminal_on_its_viewer() -> None:
    launched = {}
    with Patched(panes, vm_project=lambda slug: "switchyard-vm", showing=lambda slug, uid: 0), \
            Patched(team_launcher, untrusted_root_executable_reasons=lambda *a, **k: [],
                    available_presentation_terminal=lambda: ("konsole", "-e", "", "stays"),
                    terminal_launch_args=lambda command, **kw: ["term", *command],
                    launch_presentation_terminal=lambda args, **kw: launched.update(args=args) or 0):
        code = panes.open_windows("vmp", run=lambda *a, **k: SimpleNamespace(
            returncode=0, stdout=handoff(layout="viewer", slot_count=1, slot_titles=["vmp"])), print_func=lambda _s: None)
    check(code == 0 and launched["args"][-4:] == ["pane", "vmp", "attach", "viewer"], f"one terminal: {launched}")


def test_a_launch_in_a_declared_project_vm_builds_one_display_per_tab() -> None:
    from scripts import desktop_detection, vm_placement

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        marker = Path(tmp) / "etc" / "switchyard" / "project-vm.json"
        marker.parent.mkdir(parents=True)
        marker.write_text(vm_placement.marker_text("vmp"))
        guest, host = Path(tmp) / "guest-cpuinfo", Path(tmp) / "host-cpuinfo"
        guest.write_text("flags\t\t: fpu vme hypervisor lahf_lm\n")
        host.write_text("flags\t\t: fpu vme lahf_lm\n")
        mode = {}
        for name, cpu, desktop in (("vm", guest, ""), ("host", host, ""), ("vm-kde", guest, "KDE")):
            with Patched(vm_placement, MARKER=marker, CPUINFO=cpu, ROOT_UID=os.getuid()), \
                    Patched(team_launcher, detected_invoking_desktop=lambda d=desktop, **k: d):
                mode[name] = desktop_detection.resolve_layout_mode("auto", runner=None)
        with Patched(vm_placement, MARKER=Path(tmp) / "none.json", CPUINFO=guest, ROOT_UID=os.getuid()), \
                Patched(team_launcher, detected_invoking_desktop=lambda **k: ""):
            mode["undeclared"] = desktop_detection.resolve_layout_mode("auto", runner=None)
        with Patched(vm_placement, MARKER=marker, CPUINFO=guest, ROOT_UID=os.getuid()):
            explicit = desktop_detection.resolve_layout_mode("viewer", runner=None)
    check(mode == {"vm": "separate", "host": "viewer", "vm-kde": "separate", "undeclared": "viewer"}
          and explicit == "viewer",
          f"no desktop in a declared project VM is separate (its window is the host's); a host, or a VM without the "
          f"declaration, is viewer as before; an explicit mode stands: {mode} {explicit}")


def test_the_bare_launch_takes_a_vm_project_only_when_no_tenant_here_has_the_name() -> None:
    from scripts import switchyard_dispatch

    seen = []
    with Patched(panes, vm_project=lambda slug: "switchyard-vm" if slug == "vmp" else "",
                 open_windows=lambda slug: seen.append(slug) or 0), \
            Patched(team_launcher, _resolve_switchyard_project=lambda s: (_ for _ in ()).throw(
                SystemExit(f"switchyard: unknown project {s!r}"))):
        check(switchyard_dispatch.switchyard_main(["vmp"]) == 0 and seen == ["vmp"], "a VM project opens its window")
        try:
            switchyard_dispatch.switchyard_main(["nope"])
            check(False, "an unknown project is still unknown")
        except SystemExit as unknown:
            check("unknown project 'nope'" in str(unknown.code), str(unknown.code))
    with Patched(panes, vm_project=lambda slug: check(False, "a hint is not passed over") or "x"), \
            Patched(team_launcher, _resolve_switchyard_project=lambda s: (_ for _ in ()).throw(
                SystemExit("switchyard: vmp was being provisioned; resume it: sudo switchyard resume-provision vmp"))):
        try:
            switchyard_dispatch.switchyard_main(["vmp"])
        except SystemExit as hint:
            check("resume-provision" in str(hint.code), "a host tenant half made keeps its own refusal")


# --- the host setup's rule -----------------------------------------------------------------------------------------


def test_the_host_setups_panes_rule() -> None:
    script = SCRIPTS / "switchyard-project-vm-host-setup"
    for words, said in ((["--desktop-user", "root"], "cannot be root or the VM account"),
                        (["--desktop-user", "switchyard-vm"], "cannot be root or the VM account"),
                        (["--desktop-user", "Bad Name"], "plain account name"), (["--desktop-user"], "needs an account")):
        done = subprocess.run(["/bin/bash", str(script), *words], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin"})
        check(done.returncode == 1 and said in done.stderr, f"{words}: {done.stderr}")
    text = script.read_text()
    check('echo "$user ALL=($ACCOUNT) NOPASSWD: $RUNNER pane *"' in text
          and "RUNNER=/opt/switchyard/current/scripts/switchyard-project-vm" in text,
          "each desktop account may run the runner's pane verb as the VM account, and nothing else")
    check("mktemp /etc/sudoers.d/.49-switchyard-project-vm-panes." in text
          and 'if ! visudo -cf "$staged" >/dev/null; then rm -f "$staged"; die' in text
          and 'mv -f "$staged" "$PANES_RULE"' in text and 'rm -fv "$PANES_RULE"' in text
          and 'chmod 0440 "$staged"' in text,
          "staged under a dotted name sudo never reads, root-read-only as sudoers.d wants, checked by visudo, then put "
          "in place; --undo removes it")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_panes_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
