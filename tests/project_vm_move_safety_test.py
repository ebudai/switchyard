#!/usr/bin/env python3
"""SYRD-995: to-vm left sapi down twice over. Its final copy raced a role still exiting on the host, and a tenant with
desktop access could not start in its VM, which the move learned only after it had stopped the host copy.

- **The race:** a stand-in tenant process goes on writing a home file for a second after `switchyard stop` returns.
  Without `quiesce` the copies differ; with it the final copy waits, verify passes and the VM copy starts. What
  counts as still running (`LEFTOVERS`, run for real over a fake /proc), the hang guard, and the guest side in to-host.
- **The desktop:** in the project's own VM (`vm_placement.vm_placed`), a recorded Wayland policy launches headless
  with no verify, recovery installs nothing and refuses nothing, and an upgrade installs and removes no grant. On a
  host, or in a VM that does not declare itself the project's, all is as before. Nothing of the tenant's is rewritten.
- **Before the stop:** `readiness` (the VM's `_ready`) names what would refuse the start there; `check` says it, and
  predicts it for a VM that holds no copy yet; to-vm refuses before `stop(host)`.
- **After the stop:** any refusal past `stop(host)` stops and re-archives the VM copy only if it was made ready, takes
  the origin's redirection back only if it was served, and starts the host copy again, or names the command that does.
  to-host starts the VM copy again on a refusal before the host copy is touched.
- **Any failure after the stop (SYRD-996):** a CalledProcessError (carry_board's tar), a ValueError or the operator's
  Ctrl-C is undone the same way, the command said before the undoing starts, and then raised as it was.
"""

from __future__ import annotations

import contextlib
import grp
import importlib.machinery
import importlib.util
import io
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
from scripts import desktop_access, desktop_policy, project_desktop, team_launcher, vm_placement  # noqa: E402

loader = importlib.machinery.SourceFileLoader("migrate", str(SCRIPTS / "switchyard-project-vm-migrate"))
spec = importlib.util.spec_from_loader("migrate", loader)
migrate = importlib.util.module_from_spec(spec)
sys.modules["migrate"] = migrate  # its dataclasses look their module up while it loads
loader.exec_module(migrate)

CHECKS = 0
SSH = ["ssh", "-F", "/dev/null", "-p", "40022", "switchyard-vm@127.0.0.1"]
ORIGIN = migrate.Origin("/data/git/mig.git", 1001, 1001)
T = migrate.Tenant(slug="mig", owner="mig-agent", home="/home/mig-agent", repository="/srv/mig",
                   database="mig_ticket_board", port=25000, units=["mig-ticket-board.service"],
                   accounts=[("mig-agent", 1001, 1001, "/home/mig-agent", "/bin/bash", ["mig-agent"]),
                             ("mig-main", 1002, 1001, "/home/mig-main", "/bin/bash", ["mig-agent"])],
                   groups=[("mig-agent", 1001)], clis=["claude"], origin=ORIGIN, origin_port=29418,
                   desktop="wayland")
WAYLAND = {"mode": "wayland", "gui_user": "syrd995-desk",
           "consent": {"approved": True, "by": "syrd995-desk", "at": "2026-12-06T08:00:00+00:00", "reference": "t"}}
LAUNCH = "/opt/switchyard/current/switchyard"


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


def refusal(call) -> str:
    try:
        call()
    except migrate.MigrationRefusal as why:
        return str(why)
    return ""


# --- the race ----------------------------------------------------------------------------------------------------


WRITER = """import sys, time
end, n = time.monotonic() + 1.0, 0
while time.monotonic() < end:
    n += 1
    with open(sys.argv[1], "w") as handle:
        handle.write(f"still exiting {n}\\n")
    time.sleep(0.05)
"""


class Rooted(migrate.Host):
    """One side of the move as a directory here: every script reads `<root>/home/...` for `/home/...`."""

    def __init__(self, name: str, root: Path) -> None:
        self.name, self.root, self.ssh = name, root, SSH

    def run(self, script, *, input=None, timeout=None):
        return super().run(script.replace("/home/syrd995", f"{self.root}/home/syrd995"), input=input,
                           timeout=timeout)


def test_the_final_copy_waits_for_a_role_still_exiting_after_the_stop() -> None:
    me = pwd.getpwuid(os.getuid())
    group = grp.getgrgid(os.getgid()).gr_name
    t = migrate.Tenant(slug="mig", owner=me.pw_name, home="/home/syrd995", repository="/home/syrd995/Projects/mig",
                       database="mig_ticket_board", port=25000, units=[],
                       accounts=[(me.pw_name, os.getuid(), os.getgid(), "/home/syrd995", "/bin/bash", [group])],
                       groups=[(group, os.getgid())])

    def move(*, waits: bool) -> tuple[str, list[str]]:
        with tempfile.TemporaryDirectory(prefix="syrd995.") as raw:
            host, guest = Rooted("host", Path(raw) / "host"), Rooted("VM", Path(raw) / "vm")
            home = host.root / "home" / "syrd995"
            (home / "Projects" / "mig").mkdir(parents=True)
            (home / ".claude.json").write_text("before the stop\n")
            (home / "Projects" / "mig" / "README").write_text("mig\n")
            writer: list[subprocess.Popen] = []
            steps: list[str] = []

            def stop(side, slug):
                steps.append(f"stop:{side.name}")
                if side is host:  # `switchyard stop` returned; a role's CLI is still writing its state
                    writer.append(subprocess.Popen([sys.executable, "-c", WRITER, str(home / ".claude.json")]))

            def copy(ssh, tenant, **_k):
                there = guest.root / "home"
                shutil.rmtree(there, ignore_errors=True)
                shutil.copytree(host.root / "home", there, symlinks=True)

            def board(*_a, **_k):  # the board's rows take a while; the writer is done by the checks
                if writer:
                    writer[-1].wait(timeout=60)

            def record(name):
                return lambda side=None, *a, **k: steps.append(f"{name}:{getattr(side, 'name', side)}") or "ok"

            alive = lambda side, tenant: ([f"{writer[-1].pid} claude"] if side is host and writer  # noqa: E731
                                          and writer[-1].poll() is None else [])
            with Patched(migrate, preflight=lambda slug, d, say, **_k: (t, host, guest, [], "archived"),
                         ensure_accounts=lambda *a: None, missing_clis=lambda *a: [], ready=lambda *a: (True, []),
                         copy_files=copy, copy_origin=lambda *a, **k: None, stop=stop, carry_board=board,
                         catalog=lambda *a: [], counts=lambda *a: {}, migrations=lambda *a: "m", leftovers=alive,
                         unarchive=record("unarchive"), serve_origin=record("serve"), start=record("start"),
                         archive=record("archive"), unserve_origin=record("unserve"),
                         **({} if waits else {"quiesce": lambda *a, **k: None})):
                why = refusal(lambda: migrate.to_vm("mig", lambda _s: None))
            for process in writer:
                process.wait(timeout=60)
            return why, steps

    raced, steps = move(waits=False)
    check("the copies differ, so nothing was started in the VM" in raced and "/home/syrd995: identity/content" in raced
          and "start:host" in steps and "start:VM" not in steps,
          f"without waiting, the final copy races the exiting role and the copies differ (sapi's): {raced} {steps}")
    waited, steps = move(waits=True)
    check(waited == "" and steps[-2:] == ["start:VM", "archive:host"] and steps.index("stop:host") < steps.index(
          "unarchive:VM"), f"waiting for it, the copies are identical and the VM copy starts: {waited} {steps}")


def test_what_counts_as_still_running_after_the_stop() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd995.") as raw:
        proc = Path(raw) / "proc"
        manager = "0::/user.slice/user-1001.slice/user@1001.service"
        for pid, cgroup, comm in ((11, f"{manager}/init.scope", "systemd"),
                                  (12, f"{manager}/session.slice/pipewire.service", "pipewire"),
                                  (13, f"{manager}/session.slice/dbus-broker.service", "dbus-broker"),
                                  (14, f"{manager}/app.slice/mig-ticket-board-notify-listener.service", "python3"),
                                  (15, "0::/user.slice/user-1001.slice/session-3.scope", "claude"),
                                  (16, f"{manager}/app.slice/tmux-spawn-1.scope", "tmux: server")):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "cgroup").write_text(cgroup + "\n")
            (proc / str(pid) / "comm").write_text(comm + "\n")
        seen = []

        class Fake(migrate.Host):
            name = "host"

            def run(self, script, *, input=None, timeout=None):
                seen.append(script)
                return super().run(script.replace("pgrep -u 1001,1002", "printf '%s\\n' 11 12 13 14 15 16 17")
                                   .replace("/proc/$p/", f"{proc}/$p/"), input=input, timeout=timeout)
        left = migrate.leftovers(Fake(), T)
    check("pgrep -u 1001,1002" in seen[0], f"every account of the tenant's, by uid: {seen[0]}")
    check(left == ["14 python3", "15 claude", "16 tmux: server"],
          f"the user manager and its session services may stay; its listener, a role's CLI, tmux may not, and a "
          f"process gone between the list and its cgroup is not counted: {left}")

    answers = iter([["15 claude"], ["15 claude"], []])
    calls = []
    with Patched(migrate, leftovers=lambda side, t: calls.append(side) or next(answers)):
        migrate.quiesce("host-side", T, pause=0)
    check(calls == ["host-side"] * 3, f"it waits until nothing is left, and no longer: {calls}")
    with Patched(migrate, leftovers=lambda side, t: ["15 claude"]):
        stuck = refusal(lambda: migrate.quiesce(SimpleNamespace(name="host"), T, attempts=3, pause=0))
    check("mig is stopped on the host, but its processes still run there: 15 claude" in stuck
          and "a final copy would race them" in stuck, f"a hang guard, not a time limit: past it, refused: {stuck}")


# --- the order of a move, with stand-in steps --------------------------------------------------------------------


def flow(direction: str, there: str = "archived", *, fail: dict | None = None, problems=(), refusals=(),
         outcome: dict | None = None, saying=None):
    """The steps a move takes, with `fail` naming the steps that raise (`name`, `name:side`, or either with `@n` for
    its n-th call). `outcome`, when given, gets what was raised and every step and line said, in order."""
    steps: list[str] = []
    fail = fail or {}
    calls: dict[str, int] = {}

    def step(name, result=None):
        def run(*args, **kwargs):
            side = next((a.name for a in args if isinstance(a, SimpleNamespace)), "")
            label = f"{name}:{side}" if side else name
            steps.append(label)
            calls[label] = calls.get(label, 0) + 1
            for key in (label, name, f"{label}@{calls[label]}", f"{name}@{calls[label]}"):
                if key in fail:
                    raise fail[key]
            return result
        return run
    host = SimpleNamespace(name="host", sh=lambda script, **_k: steps.append(f"sh:{script.split()[-2:]}"))
    guest = SimpleNamespace(name="VM", ssh=SSH)
    with Patched(migrate, preflight=lambda slug, d, say, **_k: (T, host, guest, [], there),
                 foreign_paths=step("foreign", {}), acl_snapshot=step("acls", ""), copy_files=step("copy"),
                 stop=step("stop"), acl_restore=step("restore", []), carry_board=step("board"),
                 verify=step("verify", list(problems)), unarchive=step("unarchive"), start=step("start", "ok"),
                 archive=step("archive"), ensure_accounts=step("accounts"), missing_clis=step("clis", []),
                 carry_provision_record=step("record"), provision_in_vm=step("provision"),
                 port_freed=step("port"), copy_origin=step("origin"), serve_origin=step("serve"),
                 unserve_origin=step("unserve"), quiesce=step("quiet"), ready=step("ready", (True, list(refusals)))):
        raised = None
        try:
            (migrate.to_vm if direction == "to-vm" else migrate.to_host)("mig", (saying or (lambda say: say))(
                steps.append))
        except BaseException as exc:  # a Ctrl-C too: what the move lets through is what is checked
            raised = exc
    if outcome is not None:
        outcome.update(raised=raised, steps=list(steps))
    elif raised is not None and not isinstance(raised, migrate.MigrationRefusal):
        raise raised
    why = str(raised) if isinstance(raised, migrate.MigrationRefusal) else ""
    return [s for s in steps if not s.startswith("mig: ")], why


def test_the_final_copy_comes_after_the_wait_on_both_sides() -> None:
    steps, why = flow("to-vm")
    stop = steps.index("stop:host")
    check(why == "" and steps[stop + 1] == "quiet:host" and steps[stop + 2:stop + 4] == ["copy", "origin:VM"],
          f"to-vm: the host stopped, waited for, then the final copy: {steps}")
    steps, why = flow("to-host", "live")
    stop = steps.index("stop:VM")
    check(why == "" and steps[stop + 1] == "quiet:VM" and steps[stop + 2:stop + 4] == ["copy", "origin:VM"],
          f"to-host: the VM's copy stopped, waited for, then the final copy: {steps}")


# --- the desktop -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Role:
    role: str
    env: dict[str, str] = field(default_factory=dict)
    unset_env: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    project: str
    run_as_user: str
    desktop_access: object
    roles: list[Role]


def config(policy: object = WAYLAND) -> Config:
    return Config("mig", "mig-agent", policy, [Role("main", {"WAYLAND_DISPLAY": "wayland-1", "KEEP": "1"})])


def placed(answer: bool, asked: list | None = None):
    return Patched(vm_placement, vm_placed=lambda slug, **_k: (asked.append(slug) if asked is not None else None)
                   or answer)


def test_in_its_own_vm_a_wayland_tenant_launches_headless_and_nothing_of_it_is_rewritten() -> None:
    ran, asked = [], []

    def verify(args, **_k):
        ran.append(args)
        return subprocess.CompletedProcess(args, 0, '{"WAYLAND_DISPLAY": "wayland-9"}', "")
    keys = project_desktop.DESKTOP_ENV_KEYS
    with Patched(team_launcher, _owner_command_args=lambda who, args: ["as", who, *args]):
        with placed(True, asked):
            inside = project_desktop.prepare_project_desktop(config(), runner=verify)
            headless = project_desktop.prepare_project_desktop(config({"mode": "headless"}), runner=verify)
            try:
                project_desktop.prepare_project_desktop(config(None), runner=verify)
                unchosen = ""
            except SystemExit as exc:
                unchosen = str(exc)
        check(ran == [] and inside.desktop_access == {"mode": "headless", "project": "mig", "tenant_user": "mig-agent"}
              and inside.roles[0].env == {"KEEP": "1"} and inside.roles[0].unset_env == keys and "mig" in asked,
              f"in its declared VM: launched headless, nothing verified, the desktop variables unset: {inside} {ran}")
        check(headless.desktop_access["mode"] == "headless" and "Choose a desktop policy" in unchosen,
              f"a headless tenant as before; a tenant with no policy is still refused: {unchosen!r}")
        with placed(False):
            outside = project_desktop.prepare_project_desktop(config(), runner=verify)
        check(len(ran) == 1 and ran[0][:2] == ["as", "mig-agent"] and outside.desktop_access["mode"] == "wayland"
              and outside.roles[0].env["WAYLAND_DISPLAY"] == "wayland-9",
              f"on a host, or a VM not declared the project's: verified as before: {outside}")


def test_recovery_in_its_own_vm_installs_nothing_and_refuses_nothing() -> None:
    plan = SimpleNamespace(project="mig", owner_user="mig-agent")
    with tempfile.TemporaryDirectory(prefix="syrd995.") as raw:
        none_recorded = Path(raw) / "desktop-approval.json"
        installed, said = [], []
        with placed(False):
            policy, objections = desktop_policy.approved_desktop_policy(plan, config(), approval_path=none_recorded)
        check(policy is None and any("no recorded desktop approval" in o for o in objections),
              f"on a host with no approval, refused as before (sapi's refusal in its VM): {objections}")
        with placed(True):
            check(desktop_policy.approved_desktop_policy(plan, config(), approval_path=none_recorded) == (None, []),
                  "in its declared VM: nothing to install and nothing to refuse")
            kept = config()
            configured, ready = desktop_policy.install_recovered_desktop_access(
                plan, kept, Path(raw) / "mig.json", approval_path=none_recorded,
                installer=lambda *a, **k: installed.append(a), print_func=said.append)
        check(ready and configured is kept and configured.desktop_access == WAYLAND and installed == [] and said == [],
              f"resume-provision goes on to start its roles, its recorded policy untouched: {configured} {said}")


def test_an_upgrade_in_its_own_vm_installs_and_removes_no_grant() -> None:
    class Desktop:
        def __init__(self):
            self.calls = []

        def validate_policy(self, raw, *, project, tenant):
            return dict(raw)

        def install(self, policy, *, helper):
            self.calls.append(("install", policy.get("gui_user")))

        def uninstall(self, policy):
            self.calls.append(("uninstall", policy.get("gui_user")))

    with tempfile.TemporaryDirectory(prefix="syrd995.") as raw:
        written, prepared = [], []
        other = {**WAYLAND, "gui_user": "syrd995-other"}
        seams = dict(_load_json=lambda path: dict(other), read_owner_json=lambda who, path: {"project": "mig"},
                     _write_json_atomic=lambda path, payload, **k: written.append((path.name, payload)),
                     prepare_project_desktop=lambda c, **k: prepared.append(c.desktop_access) or c)
        for answer in (True, False):
            fake = Desktop()
            written.clear()
            with Patched(desktop_access, validate_policy=fake.validate_policy, install=fake.install,
                         uninstall=fake.uninstall), Patched(team_launcher, **seams), placed(answer):
                project_desktop.configure_project_desktop(config(), config_path=Path(raw) / "mig.json",
                                                          runner=None)
                project_desktop.configure_project_desktop(config(), config_path=Path(raw) / "mig.json",
                                                          policy_path=Path(raw) / "new.json", runner=None)
            if answer:
                check(fake.calls == [] and [name for name, _p in written] == ["mig.json", "desktop-policy.json"] * 2,
                      f"in its declared VM: no grant installed or removed; the policy recorded as asked: {fake.calls}")
            else:
                check(fake.calls == [("install", "syrd995-desk"), ("uninstall", "syrd995-desk"),
                                     ("install", "syrd995-other")],
                      f"on a host: installed, and replaced, as before: {fake.calls}")
        # A new policy whose launch fails puts the previous grant back on a host; in its own VM there is none to put.
        def fails(c, **_k):
            raise SystemExit("syrd995 prepare failed")
        for answer, expected in ((True, []), (False, [("uninstall", "syrd995-desk"), ("install", "syrd995-other"),
                                                      ("uninstall", "syrd995-other"), ("install", "syrd995-desk")])):
            fake = Desktop()
            with Patched(desktop_access, validate_policy=fake.validate_policy, install=fake.install,
                         uninstall=fake.uninstall), Patched(team_launcher, **{**seams, "prepare_project_desktop": fails}), \
                    placed(answer):
                try:
                    project_desktop.configure_project_desktop(config(), config_path=Path(raw) / "mig.json",
                                                              policy_path=Path(raw) / "new.json", runner=None)
                    failed = ""
                except SystemExit as exc:
                    failed = str(exc)
            check(failed == "syrd995 prepare failed" and fake.calls == expected,
                  f"a failed launch rolled back {'in its VM' if answer else 'on a host'}: {fake.calls}")


# --- before the stop: what would refuse the VM copy's start ------------------------------------------------------


def test_the_vm_says_what_would_refuse_its_start() -> None:
    entry = SimpleNamespace(slug="mig", config_path=Path("/home/mig-agent/mig.json"))

    def answer(entries=(entry,), load=None, prepare=None, declared=True) -> dict:
        def loading(slug, path):
            if load:
                raise load
            return config()

        def preparing(c, **_k):
            if prepare:
                raise prepare
            return c
        with Patched(team_launcher, _registry_project_entries=lambda: list(entries), load_project_config=loading,
                     prepare_project_desktop=preparing), placed(declared):
            return migrate.readiness("mig")
    check(answer() == {"declared": True, "problems": []}, "registered, loads, launches: nothing")
    check(answer(entries=(), declared=False) == {"declared": False, "problems": ["mig is not registered in the VM"]},
          "not registered there")
    check(answer(load=SystemExit("switchyard: mig's configuration does not load"))["problems"]
          == ["switchyard: mig's configuration does not load"], "a configuration that does not load")
    desk = "switchyard: desktop setup incomplete before launch: syrd995-desk has no active Wayland session"
    check(answer(prepare=SystemExit(desk), declared=False) == {"declared": False, "problems": [desk]},
          "the start's own desktop check, as it would refuse")
    out = io.StringIO()
    with Patched(migrate, readiness=lambda slug: {"declared": True, "problems": [f"{slug} x"]}), \
            contextlib.redirect_stdout(out):
        check(migrate.local_verb("_ready", "mig") == 0, "the guest verb")
    check(json.loads(out.getvalue()) == {"declared": True, "problems": ["mig x"]}, f"as one JSON line: {out.getvalue()}")

    class Answers(migrate.Side):
        name = "VM"

        def __init__(self, text):
            self.text, self.scripts = text, []

        def run(self, script, *, input=None, timeout=None):
            self.scripts.append(script)
            return SimpleNamespace(returncode=0, stdout=self.text.encode(), stderr=b"")
    guest = Answers('switchyard: WARNING: something\n{"declared": false, "problems": ["mig is not registered"]}\n')
    check(migrate.ready(guest, T) == (False, ["mig is not registered"])
          and guest.scripts[-1] == "python3 -I -B /opt/switchyard/current/scripts/switchyard-project-vm-migrate "
                                   "_ready mig", f"the host reads the VM's last line: {guest.scripts}")
    for odd in ("", "garbage", '{"declared": "yes", "problems": []}', '["x"]'):
        declared, problems = migrate.ready(Answers(odd), T)
        check(not declared and (problems == [] if odd.startswith('{"declared": "yes"') else
                                any("cannot be read" in p for p in problems)),
              f"an answer that is not one is a refusal, never a pass: {odd!r} {problems}")
    err = io.StringIO()
    with contextlib.redirect_stderr(err), Patched(migrate.os, geteuid=lambda: 0), \
            Patched(migrate, local_verb=lambda verb, slug: 7 if verb == "_ready" else 0):
        check(migrate.main(["_ready", "mig"]) == 7, "main takes `_ready SLUG`")


def test_check_names_it_and_predicts_it_for_a_first_move() -> None:
    def checked(there, answer, desktop="wayland", here="live"):
        said = []

        class Quiet(migrate.Side):
            def __init__(self, name):
                self.name, self.ssh = name, SSH

            def run(self, script, *, input=None, timeout=None):
                return SimpleNamespace(returncode=0, stdout=b"1\n", stderr=b"")
        with Patched(migrate, preflight=lambda slug, d, say, **_k: (migrate.Tenant(**{**vars(T), "desktop": desktop}),
                                                                    Quiet("host"), Quiet("VM"), [], there),
                     Host=lambda: Quiet("host"), local_state=lambda slug: here, ready=lambda guest, t: answer):
            check(migrate.check("mig", said.append) == 0, f"check reports, and changes nothing: {said}")
        return said[-1]
    line = checked("none", (False, ["mig is not registered in the VM"]))
    check("its start in the VM would be refused, so to-vm stops before the host copy does" in line
          and "does not declare itself mig's" in line and "not registered" not in line,
          f"a first move: the desktop policy its undeclared VM cannot launch, predicted: {line}")
    check(checked("none", (True, ["mig is not registered in the VM"])) == "mig: nothing found that would refuse its "
          "start in the VM", "a declared VM: a Wayland tenant runs headless there")
    check("refused" not in checked("none", (False, []), desktop="headless"), "a headless tenant: nothing")
    line = checked("live", (True, ["switchyard: desktop setup incomplete before launch: no session"]))
    check("would be refused" in line and "desktop setup incomplete" in line, f"a copy there: what it says: {line}")
    check("start in the VM" not in checked("live", (False, ["x"]), here="archived"),
          "moving back to the host: the VM's start is not asked")


def test_to_vm_refuses_before_the_host_stops_when_the_vm_copy_would_not_start() -> None:
    for there in ("none", "archived", "live"):
        steps, why = flow("to-vm", there, refusals=["switchyard: desktop setup incomplete before launch: no session"])
        check("would not start in its VM, so nothing was stopped and the host copy runs as before" in why
              and "desktop setup incomplete" in why and not any(s.startswith("stop:host") for s in steps)
              and not any(s.startswith(("unarchive", "serve", "archive", "start")) for s in steps),
              f"{there}: refused with the host copy live and untouched: {why} {steps}")
    steps, _why = flow("to-vm", "none")
    check(steps.index("provision:VM") < steps.index("ready:VM") < steps.index("stop:host"),
          f"a first move asks after resume-provision, before the host stops: {steps}")


# --- after the stop: a way back ----------------------------------------------------------------------------------


def test_a_refusal_after_the_host_stops_starts_it_again() -> None:
    steps, why = flow("to-vm", problems=["/home/mig-agent: identity/content differ"])
    after = steps[steps.index("stop:host"):]
    check("the copies differ, so nothing was started in the VM" in why and why.endswith("undone: mig runs on the host "
          "again") and after[-1] == "start:host"
          and not any(s.startswith(("unarchive", "serve", "unserve", "archive", "stop:VM")) for s in after),
          f"copies that differ: nothing in the VM to undo, the host copy started again: {why} {after}")
    steps, why = flow("to-vm", fail={"quiet": migrate.MigrationRefusal("mig is stopped on the host, but ...")})
    check(why.startswith("mig is stopped on the host") and steps[-1] == "start:host" and "copy" not in
          steps[steps.index("stop:host"):], f"a side that never got quiet: no final copy, started again: {steps}")
    steps, why = flow("to-vm", fail={"start:VM": migrate.MigrationRefusal("mig did not start on the VM: no")})
    after = steps[steps.index("start:VM"):]
    check(after == ["start:VM", "stop:VM", "archive:VM", "unserve:host", "start:host"]
          and "the VM copy stopped and archived again" in why
          and "the host's git no longer sent to the VM for /data/git/mig.git" in why and "runs on the host again" in why,
          f"a VM copy that did not start: stopped and archived again, the redirection gone, the host started: {why}")
    steps, why = flow("to-vm", fail={"serve": OSError("git config failed")})
    check(steps[steps.index("serve:host"):] == ["serve:host", "stop:VM", "archive:VM", "unserve:host", "start:host"],
          f"a serve that failed half way is taken back too: {steps}")
    steps, why = flow("to-vm", fail={"start:VM": migrate.MigrationRefusal("no"), "archive:VM": OSError("ssh down")})
    check("the VM copy is not archived again (ssh down)" in why and steps[-1] == "start:host",
          f"what could not be undone is said, and the host still started: {why}")
    steps, why = flow("to-vm", fail={"verify": migrate.MigrationRefusal("rows"),
                                     "start:host": migrate.MigrationRefusal("mig did not start on the host: x")})
    check(f"start it there: SHELL=/bin/bash pkexec {LAUNCH} start mig" in why and "mig is stopped on the host" in why,
          f"a host copy that does not start again: the one command that does: {why}")
    steps, why = flow("to-vm", fail={"verify": subprocess.TimeoutExpired("ssh", 60)})
    check(steps[-1] == "start:host" and "undone" in why, f"a timeout is a refusal like any other: {why}")


def test_to_host_starts_the_vm_copy_again_on_a_refusal_before_the_host_is_touched() -> None:
    steps, why = flow("to-host", "live", problems=["rows"])
    check(why.endswith("undone: mig runs in its VM again") and steps[-1] == "start:VM"
          and not any(s.startswith(("unserve", "unarchive", "archive", "start:host")) for s in steps),
          f"copies that differ: the VM copy runs again, the host copy untouched: {why} {steps}")
    steps, why = flow("to-host", "live", fail={"verify": migrate.MigrationRefusal("rows"),
                                               "start:VM": migrate.MigrationRefusal("no")})
    check(f"start it there: switchyard-project-vm ssh mig -- sudo {LAUNCH} start mig" in why,
          f"and when it does not, the command that does: {why}")
    steps, why = flow("to-host", "live", fail={"start:host": migrate.MigrationRefusal("mig did not start on the host")})
    check(why.endswith("the VM copy is left stopped, not archived") and "archive:VM" not in steps,
          f"once the host copy is unlocked, as before: said, the VM copy left as it is: {why}")


HOST_START = f"start it there: SHELL=/bin/bash pkexec {LAUNCH} start mig"
VM_START = f"start it there: switchyard-project-vm ssh mig -- sudo {LAUNCH} start mig"


def failures():
    return (subprocess.CalledProcessError(2, ["tar", "-C", "/var/tmp/x", "-cf", "-", "."]), ValueError("not a number"),
            KeyboardInterrupt())


def test_syrd996_any_failure_after_the_host_stops_starts_it_again_and_is_raised_as_it_was() -> None:
    for at in ("quiet", "copy@2", "board"):
        for exc in failures():
            got: dict = {}
            steps, _why = flow("to-vm", fail={at: exc}, outcome=got)
            raw = got["steps"]
            told = next((i for i, s in enumerate(raw) if HOST_START in s and "putting the host copy back" in s), None)
            after = steps[steps.index("stop:host"):]
            check(got["raised"] is exc, f"{at} {exc!r}: raised as it was, a Ctrl-C still a Ctrl-C: {got['raised']!r}")
            check(after[-1] == "start:host" and told is not None and told < raw.index("start:host")
                  and raw[-1] == "mig: undone: mig runs on the host again"
                  and not any(s.startswith(("unarchive", "serve", "unserve", "archive", "stop:VM")) for s in after),
                  f"{at} {exc!r}: the command said first, then the host copy started again; nothing served, so no "
                  f"redirection taken back: {raw}")
    for exc in failures():
        got = {}
        steps, _why = flow("to-vm", fail={"start:VM": exc}, outcome=got)
        check(got["raised"] is exc and steps[steps.index("start:VM"):] == ["start:VM", "stop:VM", "archive:VM",
                                                                          "unserve:host", "start:host"],
              f"{exc!r} once served: re-archived, the redirection taken back, the host started, then raised: {steps}")
    got = {}
    second = KeyboardInterrupt()
    flow("to-vm", fail={"quiet": KeyboardInterrupt(), "start:host": second}, outcome=got)
    raw = got["steps"]
    check(got["raised"] is second and any(HOST_START in s for s in raw[:raw.index("start:host")])
          and not any("undone" in s for s in raw),
          f"a second Ctrl-C during the undoing ends it, the command already said: {raw}")
    got = {}
    flow("to-vm", fail={"quiet": ValueError("x"), "start:host": subprocess.CalledProcessError(1, ["switchyard"])},
         outcome=got)
    check(isinstance(got["raised"], ValueError) and HOST_START in got["steps"][-1]
          and "CalledProcessError" in got["steps"][-1],
          f"any error starting the host copy again: said, with the command, and the first failure raised: {got}")
    got = {}
    flow("to-vm", fail={"start:VM": ValueError("x"), "unserve": subprocess.CalledProcessError(1, ["git"])},
         outcome=got)
    got2: dict = {}
    flow("to-vm", fail={"start:VM": ValueError("x"), "archive:VM": subprocess.CalledProcessError(1, ["usermod"])},
         outcome=got2)
    check("the VM copy is not archived again (CalledProcessError" in got2["steps"][-1]
          and got2["steps"][-3:-1] == ["unserve:host", "start:host"],
          f"any error re-archiving is said, and the rest still done: {got2['steps']}")
    check("the host's git may still be sent to the VM for /data/git/mig.git" in got["steps"][-1]
          and got["steps"][-2] == "start:host", f"a redirection not taken back is said; the host still started: {got}")


def test_syrd996_to_host_starts_the_vm_copy_again_on_any_failure() -> None:
    for at in ("quiet", "copy@2", "board"):
        for exc in failures():
            got: dict = {}
            steps, _why = flow("to-host", "live", fail={at: exc}, outcome=got)
            raw = got["steps"]
            told = next((i for i, s in enumerate(raw) if VM_START in s and "starting the VM copy again" in s), None)
            check(got["raised"] is exc and steps[-1] == "start:VM" and told is not None
                  and told < raw.index("start:VM") and raw[-1] == "mig: undone: mig runs in its VM again"
                  and not any(s.startswith(("unserve", "unarchive", "archive", "start:host")) for s in steps),
                  f"to-host {at} {exc!r}: the command said first, the VM copy started again, then raised: {raw}")
    got = {}
    second = KeyboardInterrupt()
    flow("to-host", "live", fail={"board": KeyboardInterrupt(), "start:VM": second}, outcome=got)
    check(got["raised"] is second and any(VM_START in s for s in got["steps"]),
          f"to-host: a second Ctrl-C ends it, the command already said: {got['steps']}")
    got = {}
    flow("to-host", "live", fail={"quiet": ValueError("x"), "start:VM": subprocess.CalledProcessError(1, ["ssh"])},
         outcome=got)
    check(isinstance(got["raised"], ValueError) and VM_START in got["steps"][-1]
          and "stopped in its VM (CalledProcessError" in got["steps"][-1],
          f"to-host: any error starting the VM copy again is said, with the command; the first failure raised: {got}")


def dead_pipe(breaks_at: str):
    """A `say` writing to a pipe that dies at the first line holding `breaks_at` (`to-vm sapi | tee log`, tee gone with
    the same Ctrl-C): that line and every one after raise BrokenPipeError (Audit's probe, SYRD-996)."""
    broken = []

    def wrap(say):
        def out(line):
            if breaks_at in line:
                broken.append(line)
            if broken:
                raise BrokenPipeError(32, "Broken pipe")
            say(line)
        return out
    return wrap


def test_syrd996_a_pipe_dead_with_the_failure_never_stops_the_undoing() -> None:
    for direction, there, restart, command in (("to-vm", "archived", "start:host", HOST_START),
                                               ("to-host", "live", "start:VM", VM_START)):
        for exc in (KeyboardInterrupt(), subprocess.CalledProcessError(2, ["tar"])):
            got: dict = {}
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                steps, _why = flow(direction, there, fail={"quiet": exc}, outcome=got,
                                   saying=dead_pipe("did not finish"))
            check(got["raised"] is exc and steps[-1] == restart and command in err.getvalue()
                  and "undone" in err.getvalue(),
                  f"{direction} {exc!r}, its pipe dead: started again, the command on standard error, the failure "
                  f"raised as it was: {got['raised']!r} {steps} {err.getvalue()!r}")
        # The pipe dies on a line said inside the move itself, nothing else failing: a refusal like any OSError.
        got = {}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            steps, why = flow(direction, there, outcome=got, saying=dead_pipe("the final copy"))
        check(isinstance(got["raised"], migrate.MigrationRefusal) and "Broken pipe" in why and "undone" in why
              and steps[-1] == restart and command in err.getvalue(),
              f"{direction}, its pipe dead mid-move: started again, the command on standard error: {why} {steps}")
    got = {}
    class Dead(io.StringIO):  # standard error gone too
        def write(self, _text):
            raise BrokenPipeError(32, "Broken pipe")

    with contextlib.redirect_stderr(Dead()):
        steps, _why = flow("to-vm", fail={"quiet": ValueError("x")}, outcome=got, saying=dead_pipe("did not finish"))
    check(isinstance(got["raised"], ValueError) and steps[-1] == "start:host",
          f"with no standard error either, still started again and raised as it was: {got['raised']!r} {steps}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_move_safety_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
