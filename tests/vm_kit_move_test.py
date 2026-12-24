#!/usr/bin/env python3
"""SYRD-1145: what `tests/vm_kit/vm_kit.py check-move` accepts and refuses, without a VM.

`check-move` itself runs in real VMs (docs/syrd-857-test-vm.md). Here:
- PROBE, the script that reads a side, runs for real over real git repositories, with stand-ins for what only root on a
  tenant's machine has: a redirected origin is told from the copy on the disk;
- `wrong_in_vm` and `wrong_on_host` accept the state wanted and name each single thing that is not as wanted;
- `wrong_failure` takes only the failure that was put in, after the daemon was stopped: SYRD-1108's own refusal is not
  one;
- the run, over a model of the two sides: it passes when the move behaves, and stops, saying what the move said, when
  `to-host` refuses as it did before SYRD-1108, undoes too little, or loses the pushed commit. What it broke on the
  host is mended either way, the VM is always taken down, and the logs are kept of a failed run too.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "tests" / "vm_kit"
sys.path.insert(0, str(KIT))
sys.dont_write_bytecode = True  # nothing beside the kit: install copies the stand-ins out of it
import project_move as pm  # noqa: E402

CHECKS = 0
TIP, OLD = "a" * 40, "b" * 40
ROLES = ["app", "audit", "director", "main", "ops"]
#: What SYRD-1108's parent said (the ticket).
BEFORE_1108 = ("switchyard-project-vm-migrate: vmt is stopped on the VM, but its processes still run there: 412 git, "
               "417 git-daemon; a final copy would race them; undone: vmt runs in its VM again\nexit=1\n")


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def in_vm() -> tuple[dict, dict]:
    """(host, VM) as they are when the project lives in its VM."""
    return ({"copy": "archived", "board_unit": "inactive", "expires": "1", "panes": 0, "roles": list(ROLES),
             "daemon": "inactive", "daemon_enabled": "not-found", "daemon_run": "", "redirected": "url.git://x.insteadof y",
             "tip_here": OLD, "tip_by_path": TIP, "tip_served": TIP},
            {"copy": "live", "board_unit": "active", "expires": "", "panes": 6, "roles": list(ROLES), "daemon": "active",
             "daemon_enabled": "enabled", "daemon_run": "run1", "redirected": "", "tip_here": TIP, "tip_by_path": TIP,
             "tip_served": TIP})


def on_host() -> tuple[dict, dict]:
    """(host, VM) as they are once the project is back."""
    return ({"copy": "live", "board_unit": "active", "expires": "", "panes": 6, "roles": list(ROLES), "daemon": "inactive",
             "daemon_enabled": "not-found", "daemon_run": "", "redirected": "", "tip_here": TIP, "tip_by_path": TIP,
             "tip_served": ""},
            {"copy": "archived", "board_unit": "inactive", "expires": "1", "panes": 0, "roles": [], "daemon": "inactive",
             "daemon_enabled": "disabled", "daemon_run": "", "redirected": "", "tip_here": TIP, "tip_by_path": TIP,
             "tip_served": ""})


# --- reading a side ------------------------------------------------------------------------------------------------


def git(*argv: str, cwd: Path | None = None) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv], cwd=cwd, env=env,
                          check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()


def bare_with_a_commit(path: Path, scratch: Path, subject: str) -> str:
    work = scratch / f"work-{subject}"
    git("init", "-q", "--bare", str(path))
    git("init", "-q", str(work))
    git("commit", "-q", "--allow-empty", "-m", subject, cwd=work)
    git("push", "-q", str(path), "HEAD:refs/heads/main", cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


def test_a_side_is_read_as_it_is() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        origin, elsewhere, system = root / "git" / "vmt.git", root / "vm" / "vmt.git", root / "gitconfig"
        origin.parent.mkdir(), elsewhere.parent.mkdir()
        here, there = bare_with_a_commit(origin, root, "here"), bare_with_a_commit(elsewhere, root, "there")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, body in {
                "runuser": 'shift 3; exec "$@"',  # -u ACCOUNT --
                "getent": "echo 'vmt-agent:!:20000:0:99999:7::1:'",
                "pgrep": "printf '11\\n12\\n'",
                "curl": """echo '{"assignments": {"main": {}, "director": {}}}'""",
                "python3": 'case "$*" in *"_state vmt") echo archived;; esac',
                "systemctl": 'case "$1" in is-active) echo inactive; exit 3;; is-enabled) echo disabled; exit 1;; '
                             'show) echo run7;; esac'}.items():
            (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
            (bin_dir / name).chmod(0o755)
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "GIT_CONFIG_SYSTEM": str(system)}

        def probe() -> dict:
            done = subprocess.run([sys.executable, "-", "vmt", "vmt-agent", str(origin), "1", "2"], input=pm.PROBE,
                                  env=env, capture_output=True, text=True)
            check(done.returncode == 0 and done.stdout.startswith("PROBE "), f"the probe answers: {done}")
            return json.loads(done.stdout.removeprefix("PROBE "))

        system.write_text("")
        plain = probe()
        check(plain["tip_here"] == plain["tip_by_path"] == here and plain["redirected"] == "",
              f"with no redirection the path reads the copy on this disk: {plain}")
        check(plain["tip_served"] == "", f"nothing serves the port, so nothing is read there: {plain}")
        check((plain["copy"], plain["expires"], plain["panes"], plain["roles"]) ==
              ("archived", "1", 2, ["director", "main"]), f"its copy, account, panes and roles: {plain}")
        check((plain["daemon"], plain["daemon_enabled"], plain["daemon_run"], plain["board_unit"]) ==
              ("inactive", "disabled", "run7", "inactive"), f"its units, whatever systemctl exits with: {plain}")
        system.write_text(f'[url "{elsewhere}"]\n\tinsteadOf = {origin}\n')
        sent = probe()
        check(sent["tip_by_path"] == there and sent["tip_here"] == here and "insteadof" in sent["redirected"],
              f"redirected, the path reads elsewhere, and the copy on this disk is still told apart: {sent}")
        for judged in (*in_vm(), *on_host()):
            check(set(judged) == set(plain), f"this suite's states have what the probe reads: {set(judged) ^ set(plain)}")


# --- judging what was read -------------------------------------------------------------------------------------------


def refused(judge, state, side: int, key: str, value: object) -> None:
    seen = copy.deepcopy(state())
    seen[side][key] = value
    wrong, where = judge(*seen, TIP), ("host", "VM")[side]
    check(len(wrong) == 1 and wrong[0].startswith(f"{where}: {key} is "),
          f"{judge.__name__}: {where} {key}={value!r} is the one thing named: {wrong}")


def test_the_state_in_the_vm() -> None:
    check(pm.wrong_in_vm(*in_vm(), TIP) == [], f"as wanted: {pm.wrong_in_vm(*in_vm(), TIP)}")
    for key, value in (("copy", "live"), ("board_unit", "active"), ("expires", ""), ("panes", 1), ("redirected", ""),
                       ("tip_by_path", OLD), ("tip_served", ""), ("tip_here", TIP), ("roles", ["main"]), ("roles", [])):
        refused(pm.wrong_in_vm, in_vm, 0, key, value)
    for key, value in (("copy", "archived"), ("board_unit", "failed"), ("expires", "1"), ("panes", 0),
                       ("panes", 1), ("daemon", "inactive"), ("daemon_enabled", "disabled"), ("tip_here", OLD)):
        refused(pm.wrong_in_vm, in_vm, 1, key, value)


def test_the_state_on_the_host() -> None:
    check(pm.wrong_on_host(*on_host(), TIP) == [], f"as wanted: {pm.wrong_on_host(*on_host(), TIP)}")
    for key, value in (("copy", "archived"), ("board_unit", "inactive"), ("expires", "1"), ("panes", 1),
                       ("roles", ["director"]), ("redirected", "url.git://x.insteadof y"), ("tip_here", OLD),
                       ("tip_by_path", OLD), ("tip_served", TIP)):
        refused(pm.wrong_on_host, on_host, 0, key, value)
    for key, value in (("copy", "live"), ("board_unit", "active"), ("expires", ""), ("panes", 2), ("daemon", "active"),
                       ("daemon_enabled", "enabled"), ("tip_served", TIP)):
        refused(pm.wrong_on_host, on_host, 1, key, value)


def test_only_the_failure_put_in_counts() -> None:
    late = "vmt: stopped in the VM; the final copy and the board's rows\nrefused\nexit=1\n"
    before, after = ({"daemon": "active", "daemon_run": run} for run in ("run1", "run2"))
    check(pm.wrong_failure(late, before, after) == [], "refused after the wait, the daemon a new run: as meant")
    check(pm.wrong_failure(late.replace("exit=1", "exit=0"), before, after) == ["it did not fail"], "a move that worked")
    check(pm.wrong_failure(late, before, before) == ["the origin's daemon was never stopped"], "the same run of the daemon")
    check(pm.wrong_failure(late, before, {"daemon": "inactive", "daemon_run": "run1"}) == [],
          "stopped and not started again is the state's fault to name, not a daemon never stopped")
    wrong = pm.wrong_failure(BEFORE_1108, before, before)
    check(len(wrong) == 2 and "before its final copy" in wrong[0], f"SYRD-1108's refusal is not the failure put in: {wrong}")


# --- the run ---------------------------------------------------------------------------------------------------------


class Kit(types.SimpleNamespace):
    """What check_move takes of vm_kit.py, recorded."""

    class KitError(SystemExit):
        pass

    def __init__(self, *, boot_error: BaseException | None = None) -> None:
        super().__init__(done=[], said=[], USER="operator")
        self.boot_error = boot_error

    def say(self, text: str) -> None:
        self.said.append(text)

    def prepared_image(self, kind: str) -> Path:
        self.done.append(f"image {kind}")
        return Path("/nowhere/guest.qcow2")

    def boot_to_check(self, root, name, **how) -> None:
        self.done.append(f"boot {how['prepared_kind']} {how['lifetime']}")
        if self.boot_error:
            raise self.boot_error

    def install(self, root, name, *, repo, commit) -> str:
        self.done.append(f"install {commit}")
        return "c" * 40

    def tenant(self, root, name, slug, *, repo) -> None:
        self.done.append(f"tenant {slug}")

    def logs(self, root, name, dest) -> None:
        self.done.append("logs")

    def down(self, root, name) -> None:
        self.done.append("down")

    def listener_log(self, slug: str) -> str:
        return "/log"


class Model(pm.Move):
    """The run over a model of both sides: what `migrate`, a push and the breakages do to them. `fault` names one way
    the move misbehaves."""

    fault = ""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.host_side, self.vm_side = on_host()
        self.pushed, self.tips, self.broken, self.moves, self.log = "", 0, set(), 0, []
        self.port = 20486

    def set_up(self, image) -> None:
        self.push("host", "before the move")

    def install_in_vm(self, sha) -> None:
        pass

    def probe(self, side: str) -> dict:
        return copy.deepcopy(self.host_side if side == "host" else self.vm_side)

    def settle(self, when, judge, tip, *, wait=0) -> dict:
        return super().settle(when, judge, tip, wait=0)  # a model does not change by waiting

    def push(self, side: str, subject: str) -> str:
        self.tips += 1
        tip = f"{self.tips:040x}"
        if self.fault == "push on the host lost" and "again" in subject:
            return tip
        (self.host_side if side == "host" else self.vm_side)["tip_here"] = tip
        self.serve()
        return tip

    def serve(self) -> None:
        served = self.vm_side["tip_here"] if self.vm_side["daemon"] == "active" else ""
        self.vm_side["tip_served"] = self.host_side["tip_served"] = served
        self.host_side["tip_by_path"] = served if self.host_side["redirected"] else self.host_side["tip_here"]

    def write_and_deliver(self, side, title, role, *, wait=0) -> str:
        self.log.append(f"write {side} {role}")
        return "VMT-2"

    def host(self, script: str, *, timeout: float = 0, check: bool = True) -> str:
        for what, name in (("postgresql.service", "postgres"), ("user@1001.service", "manager")):
            if what in script:
                (self.broken.add if " stop " in script or " mask " in script else self.broken.discard)(name)
                self.log.append(script.split()[2] + " " + name)
                return ""
        if script.startswith("id -u"):
            return "1001\n"
        if "merge-base" in script:
            return "" if self.fault == "commit lost" else "held\n"
        if "/api/tickets/" in script:
            return "" if self.fault == "ticket lost" else '{"title": "made in the VM"}'
        raise AssertionError(f"the model has no answer for: {script}")

    def migrate(self, verb: str, log: str, *, timeout: float = 0) -> str:
        self.log.append(verb)
        if verb == "to-vm":
            tip = self.host_side["tip_here"]
            self.host_side, self.vm_side = in_vm()
            self.host_side["tip_here"] = self.vm_side["tip_here"] = tip
            if self.fault == "to-vm leaves the origin unserved":
                self.vm_side["daemon"] = "inactive"  # the first move back that is undone starts it, as restore_guest does
            self.serve()
            return self.keep(log, "vmt: not verified\nexit=1\n" if self.fault == "to-vm refuses" else "exit=0\n")
        if self.fault == "before SYRD-1108":
            return self.keep(log, BEFORE_1108)
        self.moves += 1
        self.host_side["tip_here"] = self.vm_side["tip_here"]
        if self.broken or self.fault == f"refuses {self.moves}":
            if self.fault == "origin not served again":
                self.vm_side["daemon"] = "inactive"
            else:
                self.vm_side.update(daemon="active", daemon_run=f"run{self.moves + 1}")
            if self.fault == "host copy left unlocked" and "manager" in self.broken:
                self.host_side.update(copy="live", expires="")
            self.serve()
            return self.keep(log, f"vmt: {pm.PAST_THE_WAIT} and the board's rows\nbecause of {self.broken}\nexit=1\n")
        self.host_side, self.vm_side = on_host()
        self.host_side["tip_here"] = self.vm_side["tip_here"] = f"{self.tips:040x}"
        if self.fault == "still redirected":
            self.host_side["redirected"], self.vm_side["daemon"] = "url.git://x.insteadof y", "active"
        self.serve()
        return self.keep(log, "exit=0\n")


def run(fault: str = "", *, evidence: Path | None = None, kit: Kit | None = None) -> tuple[Kit, Model | None, str]:
    kit, made = kit or Kit(), []

    class Faulty(Model):
        def __init__(self, *args) -> None:
            super().__init__(*args)
            self.fault = fault
            made.append(self)

        def guest(self, script, **_how) -> str:
            return "the VM's journal"

    real, pm.Move = pm.Move, Faulty
    try:
        code = pm.check_move(kit, Path("/nowhere"), repo=ROOT, commit="HEAD", name="m", slug="vmt", keep_logs=evidence,
                             lifetime=77)
        check(code == 0, f"a run that ends well exits 0: {code}")
        return kit, made[0], ""
    except SystemExit as refusal:
        return kit, made[0] if made else None, str(refusal)
    finally:
        pm.Move = real


def test_a_move_that_behaves_passes() -> None:
    kit, model, error = run()
    check(error == "", f"it passes: {error}")
    check(kit.done == ["image guest", "boot outer 77", "install HEAD", "tenant vmt", "down"], f"the VM's life: {kit.done}")
    check(model.log == ["to-vm", "write VM app", "stop postgres", "to-host", "start postgres", "mask manager", "to-host",
                        "unmask manager", "to-host", "write host ops"],
          f"to-vm, two broken moves back each mended after, the one that works: {model.log}")
    check(any("passed: to-vm with a served origin" in text for text in kit.said), f"and says so: {kit.said[-1]}")


def test_a_move_into_the_vm_that_misbehaves_stops_the_run_there() -> None:
    """No later step makes up for these: a move back that is undone puts the first right again."""
    for fault, *words in (("to-vm leaves the origin unserved", "after to-vm: ", "VM: daemon is 'inactive'"),
                          ("to-vm refuses", "to-vm failed", "vmt: not verified", "exit=1")):
        kit, model, error = run(fault)
        check(error and all(word in error for word in words), f"{fault}: says {words}: {error}")
        check(model.log == ["to-vm"] and kit.done[-1] == "down", f"{fault}: nothing further is done: {model.log} {kit.done}")
        check(not any("passed" in text for text in kit.said), f"{fault}: nothing is said to have passed: {kit.said}")


def test_a_move_that_misbehaves_stops_the_run() -> None:
    for fault, *words in (
            ("before SYRD-1108", "to-host with the host's Postgres down", "never stopped", "412 git, 417 git-daemon; a "
             "final copy would race them"),
            ("origin not served again", "after to-host failed 1", "VM: daemon is 'inactive'"),
            ("host copy left unlocked", "after to-host failed 2", "host: copy is 'live', not 'archived'"),
            ("refuses 3", "to-host failed", "exit=1"),
            ("still redirected", "after to-host: ", "host: redirected is ", "VM: daemon is 'active'"),
            ("commit lost", "the host's origin does not have"),
            ("ticket lost", "the host's board does not have VMT-2"),
            ("push on the host lost", "after a push on the host: ", "host: tip_here is ")):
        with tempfile.TemporaryDirectory() as tmp:
            kit, model, error = run(fault, evidence=Path(tmp))
            check(error and all(word in error for word in words), f"{fault}: says {words}: {error}")
            check(not any("passed" in text for text in kit.said), f"{fault}: nothing is said to have passed: {kit.said}")
            check(kit.done[-2:] == ["logs", "down"], f"{fault}: the logs are kept, then the VM is taken down: {kit.done}")
            check(not model.broken, f"{fault}: what was broken on the host is mended: {model.broken}")
            kept = {path.name for path in Path(tmp).iterdir()}
            check({"to-vm.log", "to-host-failed-1.log", "vm-journal.log"} <= kept, f"{fault}: evidence kept: {kept}")


def test_the_vm_is_only_taken_down_when_it_was_made() -> None:
    kit, _model, error = run(kit=Kit(boot_error=Kit.KitError("m already exists")))
    check(error == "m already exists" and "down" not in kit.done, f"a boot that failed is not this run's to end: {kit.done}")


def test_a_command_that_hangs_ends_the_run_with_its_words() -> None:
    def hangs(*_args, timeout, **_how):
        raise subprocess.TimeoutExpired(["ssh"], timeout, output=b"vmt: copying while it runs\n")

    kit = Kit()
    kit.live, kit.remote_script = lambda root, name: (Path("/nowhere"), {}), hangs
    try:
        pm.Move(kit, Path("/nowhere"), "m", "vmt", None).migrate("to-vm", "to-vm.log", timeout=5)
        error = ""
    except Kit.KitError as refusal:
        error = str(refusal)
    except subprocess.TimeoutExpired as escaped:
        error = f"not the run's own words: {escaped}"
    check("still running after 5s" in error and "to-vm vmt" in error and "copying while it runs" in error,
          f"what hung and what it had said: {error}")


CREATED = '{"id": "VMT-3"}\nwrote=0\n'
DELIVERED = "INFO Delivered queued notification 9 for VMT-3 to vmt-ops:0.0: {}\n"


def written(created: str = CREATED, *, boards=(), routed: str = "wrote=0\n",
            logs=(DELIVERED,)) -> tuple[str, list[str], str, list[str]]:
    """`write_and_deliver` to ops where creating and routing answer so, and the board and the listener's log read as each
    of `boards` and `logs` in turn, then as the last: the ticket, the scripts run, the error and what was said. The
    clock moves only by the waits, and by two seconds for the creation."""
    scripts, boards, logs, now = [], list(boards), list(logs), [1000.0]

    def host(script: str, **_how) -> str:
        scripts.append(script)
        if "create-ticket" in script:
            now[0] += 2
            return created
        if "/api/board" in script:
            return boards.pop(0) if boards else '{"tickets": []}'
        if " route " in script:
            return routed
        check("/log" in script, f"the listener's log is what is read: {script}")
        return logs.pop(0) if len(logs) > 1 else logs[0]

    kit = Kit()
    move = pm.Move(kit, Path("/nowhere"), "m", "vmt", None)
    move.port, move.host, move.last = 20486, host, now[0] - 700  # the step before it began long ago
    real, pm.time = pm.time, types.SimpleNamespace(monotonic=lambda: now[0],
                                                   sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    try:
        return move.write_and_deliver("host", "made late", "ops", wait=30), scripts, "", kit.said
    except Kit.KitError as error:
        return "", scripts, str(error), kit.said
    finally:
        pm.time = real


def test_a_ticket_must_be_routed_and_reach_its_role() -> None:
    ticket, _scripts, error, _said = written(logs=("", "INFO LISTEN established\n", DELIVERED))
    check(ticket == "VMT-3" and not error, f"a delivery is waited for: {ticket!r} {error}")
    for what, log in (("no line at all", ""),
                      ("another role's pane", DELIVERED.replace("vmt-ops", "vmt-app")),
                      ("another ticket", DELIVERED.replace("VMT-3", "VMT-31")),
                      ("typed and left unsent", "WARNING Notification 9 for VMT-3 is still in vmt-ops:0.0's composer (x); "
                       "parked, not delivered\n"),
                      ("held", "INFO Requeueing queued notification 9 for VMT-3 to vmt-ops:0.0: busy\n")):
        ticket, _scripts, error, _said = written(logs=(log,))
        check(not ticket and "VMT-3 did not reach ops's pane" in error, f"{what} is no delivery: {ticket!r} {error}")
    ticket, scripts, error, _said = written(routed="ticket board said: refused\nwrote=1\n")
    check(not ticket and "could not route VMT-3 to ops" in error and "said: refused" in error,
          f"a refused route ends the run, with its words: {ticket!r} {error}")


def test_a_push_that_fails_ends_the_run() -> None:
    move = pm.Move(Kit(), Path("/nowhere"), "m", "vmt", None)
    move.owner, move.host = "vmt-agent", lambda _script, **_how: "fatal: unable to connect\n"
    try:
        error = f"accepted: {move.push('host', 'x')!r}"
    except Kit.KitError as refusal:
        error = str(refusal)
    check("nothing was pushed on the host" in error and "unable to connect" in error, f"with its words: {error}")


def test_a_ticket_whose_creation_timed_out_is_looked_for_and_not_made_again() -> None:
    late = "Traceback (most recent call last):\n  ...\nTimeoutError: timed out\nwrote=1\n"
    refused = "ticket board said: TimeoutError: timed out in its own words\nwrote=1\n"

    board = '{"tickets": [{"id": "VMT-2", "title": "made in the VM"}, {"id": "VMT-3", "title": "made late"}]}'
    ticket, scripts, error, said = written(late, boards=("", '{"tickets": [{"id": "VMT-2", "title": "made in the VM"}]}',
                                                         board))
    check(ticket == "VMT-3" and not error, f"found on the board once it landed: {ticket!r} {error}")
    check(sum("create-ticket" in script for script in scripts) == 1, "and never made a second time")
    check(any("making VMT-3 passed the client's time limit" in text and "within 8s of being asked for" in text
              for text in said), f"the time said is the ticket's own, not that of the move before it: {said}")
    check(any(" route VMT-3 " in script for script in scripts), "the one that landed is the one routed")
    ticket, _scripts, error, _said = written(late)
    check(not ticket and "is not on the board" in error, f"one that never lands ends the run: {ticket!r} {error}")
    ticket, scripts, error, _said = written(refused, boards=(board,))
    check(not ticket and "could not make a ticket" in error and not any("/api/board" in script for script in scripts),
          f"any other failure is a failure at once: {ticket!r} {error}")
    ticket, scripts, error, _said = written()
    check(ticket == "VMT-3" and not any("/api/board" in script for script in scripts), f"the usual way: {ticket!r} {error}")


def main() -> int:
    test_a_side_is_read_as_it_is()
    test_the_state_in_the_vm()
    test_the_state_on_the_host()
    test_only_the_failure_put_in_counts()
    test_a_move_that_behaves_passes()
    test_a_move_into_the_vm_that_misbehaves_stops_the_run_there()
    test_a_move_that_misbehaves_stops_the_run()
    test_the_vm_is_only_taken_down_when_it_was_made()
    test_a_command_that_hangs_ends_the_run_with_its_words()
    test_a_ticket_must_be_routed_and_reach_its_role()
    test_a_push_that_fails_ends_the_run()
    test_a_ticket_whose_creation_timed_out_is_looked_for_and_not_made_again()
    print(f"vm_kit_move_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
