#!/usr/bin/env python3
"""SYRD-1108: `to-host` never finished for a project whose origin is served from its VM. The daemon that serves it
(`switchyard-origin-<slug>.service`) runs as the tenant's owner, so the wait for the tenant's processes (`quiesce`)
waited for it too.

The VM's unit, the host's git redirection and the VM's processes are state here; `to_host`, `quiesce`, `leftovers`,
`unserve_origin` and the undoing are the real ones. The move's other steps are stand-ins.

- A move back completes, the origin copied after the daemon stopped, then the daemon off and the redirection gone.
- A move back that fails while the VM copy still runs -- unlocking the host copy and clearing its mark included --
  leaves the daemon running, enabled and redirected to again, and the VM copy started.
- A role's own process is still waited for, and named; the daemon is not.
- The host copy archived again is marked as the VM's (`archive`'s destination), and a daemon whose `systemctl start`
  exits non-zero is said not to be served: the VM here is a real `migrate.Side`, so `check` is honoured (Audit).
"""

from __future__ import annotations

import functools
import importlib.machinery
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]

loader = importlib.machinery.SourceFileLoader("migrate_origin", str(SCRIPTS / "switchyard-project-vm-migrate"))
spec = importlib.util.spec_from_loader("migrate_origin", loader)
migrate = importlib.util.module_from_spec(spec)
sys.modules["migrate_origin"] = migrate  # its dataclasses look their module up while it loads
loader.exec_module(migrate)

CHECKS = 0
UNIT = "switchyard-origin-mig.service"
BY_HAND = f"switchyard vm mig -- sudo systemctl start {UNIT}"
T = migrate.Tenant(slug="mig", owner="mig-agent", home="/home/mig-agent", repository="/srv/mig",
                   database="mig_ticket_board", port=25000, units=["mig-ticket-board.service"],
                   accounts=[("mig-agent", 1001, 1001, "/home/mig-agent", "/bin/bash", ["mig-agent"])],
                   groups=[("mig-agent", 1001)], clis=["claude"],
                   origin=migrate.Origin("/data/git/mig.git", 1001, 1001), origin_port=29418, desktop="")


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class VM(migrate.Side):
    """The VM's side, the real `Side.sh` over a stand-in `run`: a script's exit status counts as it does there."""

    name, ssh = "VM", ["ssh"]

    def __init__(self, move: "Move") -> None:
        self.move = move

    def run(self, script, *, input=None, timeout=None):
        status, out = self.move.guest(script)
        return SimpleNamespace(returncode=status, stdout=out.encode(), stderr=b"")


class Move:
    """One `to_host` of a project whose origin is served from its VM. `fail` maps a step to what it raises (`name`,
    `name:side`, or `name@n` for its n-th call); `exits` a `systemctl` verb to the non-zero status it ends with, the
    unit left as it was; `busy` is a role's own process still running in the VM."""

    def __init__(self, *, tenant=T, fail: dict | None = None, busy: list[str] = (), exits: dict | None = None,
                 running: bool = True) -> None:
        self.tenant, self.fail, self.busy, self.exits = tenant, fail or {}, list(busy), exits or {}
        self.enabled = self.redirected = tenant.origin is not None
        self.running = self.enabled and running
        self.archived: list[tuple[str, str]] = []  # (which copy, marked as moved where)
        self.log: list[str] = []
        self.said: list[str] = []
        self.raised: BaseException | None = None
        self.why = ""

    def step(self, name: str, result=None):
        def run(*args, **_kwargs):
            side = next((a.name for a in args if isinstance(a, (SimpleNamespace, migrate.Side))), "")
            label = f"{name}:{side}" if side else name
            self.log.append(label)
            for key in (label, name, f"{name}@{sum(x.split(':')[0] == name for x in self.log)}"):
                if key in self.fail:
                    raise self.fail[key]
            return result
        return run

    def guest(self, script: str) -> tuple[int, str]:
        if "pgrep" in script:  # LEFTOVERS: what runs as the tenant's accounts
            return 0, "\n".join(([f"412 git", "417 git-daemon"] if self.running else []) + self.busy)
        words = script.split()
        if words[0] != "systemctl":
            raise AssertionError(f"FAILED CHECK: an unexpected script in the VM: {script!r}")
        verb = words[1]
        check(UNIT in words, f"the origin's unit: {script!r}")
        self.step(f"unit-{verb}")()
        if verb in self.exits:
            return self.exits[verb], ""
        if verb in ("stop", "disable"):
            self.running = False
            self.enabled = self.enabled and verb == "stop"
        elif verb == "start":
            self.running = True
        else:
            raise AssertionError(f"FAILED CHECK: an unexpected verb in the VM: {script!r}")
        return 0, ""

    def archive(self, side, _tenant, destination: str) -> None:
        self.archived.append((side.name, destination))
        self.step("archive")(side)

    def host(self, script: str, **_kwargs) -> str:
        if script.startswith("git config --system --unset-all url.git://127.0.0.1:29418/mig.git.insteadOf"):
            self.step("unredirect")()
            self.redirected = False
        elif script.endswith("_clear mig"):
            self.step("clear")()
        else:
            raise AssertionError(f"FAILED CHECK: an unexpected script on the host: {script!r}")
        return ""

    def run(self) -> "Move":
        host = SimpleNamespace(name="host", sh=self.host)
        guest = VM(self)
        stubs = dict(preflight=lambda slug, d, say, **_k: (self.tenant, host, guest, [], "live"),
                     foreign_paths=self.step("foreign", {}), acl_snapshot=self.step("acls", ""),
                     copy_files=self.step("copy"), copy_origin=self.step("origin"), stop=self.step("stop"),
                     acl_restore=self.step("restore-acls", []), carry_board=self.step("board"),
                     verify=self.step("verify", []), unarchive=self.step("unarchive"), start=self.step("start", "ok"),
                     archive=self.archive, carry_commercial=self.step("commercial"),
                     port_freed=self.step("port"), lacking_clis=lambda *_a: [],
                     quiesce=functools.partial(migrate.quiesce, attempts=3, pause=0))
        saved = {name: getattr(migrate, name) for name in stubs}
        try:
            for name, value in stubs.items():
                setattr(migrate, name, value)
            migrate.to_host("mig", self.said.append)
        except BaseException as exc:  # a Ctrl-C too
            self.raised, self.why = exc, str(exc)
        finally:
            for name, value in saved.items():
                setattr(migrate, name, value)
        return self

    def served(self) -> bool:
        return self.running and self.enabled and self.redirected


def test_a_move_back_completes_and_the_origin_is_on_the_host() -> None:
    move = Move().run()
    check(move.raised is None, f"to-host finishes with the origin served from the VM: {move.why}")
    check(not move.running and not move.enabled and not move.redirected,
          f"the VM's daemon off and the host's git no longer sent there: {move.log}")
    check("unit-stop" in move.log, f"the daemon is stopped, not disabled, before the copy takes over: {move.log}")
    stopped = move.log.index("unit-stop")
    final = len(move.log) - 1 - move.log[::-1].index("origin:VM")
    check(move.log.index("stop:VM") < stopped < final < move.log.index("unit-disable"),
          f"stopped after the VM copy, the origin copied back after that with what the VM pushed: {move.log}")
    check(move.log.index("clear") < move.log.index("unredirect") < move.log.index("start:host"),
          f"the origin stays the VM's until the host copy takes over: {move.log}")
    check(move.archived == [("VM", "host")], f"the VM's copy archived, as moved to the host: {move.archived}")


def test_a_move_back_that_fails_leaves_the_origin_served_from_the_vm_again() -> None:
    refusal = migrate.MigrationRefusal("no")
    for at in ("unit-stop", "copy@2", "origin@2", "board", "verify", "unarchive:host", "clear"):
        for exc in (refusal, KeyboardInterrupt(), subprocess.TimeoutExpired("ssh", 60)):
            move = Move(fail={at: exc}).run()
            unlocked = at in ("unarchive:host", "clear")
            check(move.raised is not None and move.served() and "start:VM" in move.log and "start:host" not in move.log,
                  f"{at} {exc!r}: the daemon runs, enabled and redirected to, and the VM copy runs: {move.log}")
            check(move.archived == ([("host", "vm")] if unlocked else []),
                  f"{at} {exc!r}: the host copy archived again, as moved to the VM, only if it was unlocked: "
                  f"{move.archived}")
    move = Move(fail={"verify": refusal}).run()
    check(move.why == "no; undone: its origin served from the VM again; mig runs in its VM again", move.why)
    move = Move(fail={"clear": refusal}).run()
    check(move.why == "no; undone: the host copy archived again; its origin served from the VM again; mig runs in its "
          "VM again", move.why)


def test_a_roles_own_process_is_still_waited_for() -> None:
    move = Move(busy=["15 claude"]).run()
    check("its processes still run there: 15 claude; a final copy would race them" in move.why
          and "git" not in move.why.split("undone:")[0], f"refused, naming the role's and not the daemon: {move.why}")
    check(move.served() and "start:VM" in move.log and move.log.count("copy") == 1,
          f"no final copy, and the origin served again: {move.log}")


def test_a_systemctl_that_exits_non_zero() -> None:
    move = Move(fail={"verify": migrate.MigrationRefusal("rows")}, exits={"start": 1}).run()
    check(f"its origin is not served from the VM (on the VM: status 1); start that: {BY_HAND}" in move.why
          and "served from the VM again" not in move.why and not move.running and "start:VM" in move.log,
          f"a daemon that did not start is never said to be served: {move.why}")
    # The stop before the wait may fail: what counts is whether anything still runs.
    move = Move(exits={"stop": 5}, running=False).run()
    check(move.raised is None and "start:host" in move.log, f"no unit to stop and no daemon: moved: {move.why}")
    move = Move(exits={"stop": 1}).run()
    check("its processes still run there: 412 git, 417 git-daemon" in move.why and "start:host" not in move.log,
          f"a daemon that would not stop is still waited for and named: {move.why}")


def test_what_could_not_be_put_back_is_said_with_the_command() -> None:
    move = Move(fail={"verify": migrate.MigrationRefusal("rows"), "unit-start": OSError("ssh down")}).run()
    check(f"its origin is not served from the VM (ssh down); start that: {BY_HAND}" in move.why
          and "mig runs in its VM again" in move.why and "start:VM" in move.log,
          f"the daemon not started: said with its command, the VM copy still started: {move.why}")
    move = Move(fail={"clear": migrate.MigrationRefusal("held"), "archive:host": OSError("usermod")}).run()
    check("the host copy is not archived again (usermod)" in move.why and move.served() and "start:VM" in move.log,
          f"a host copy not archived again is said, and the rest still done: {move.why}")
    move = Move(fail={"board": KeyboardInterrupt(), "start:VM": KeyboardInterrupt()}).run()
    told = [line for line in move.said if "starting the VM copy again" in line]
    check(len(told) == 1 and told[0].endswith(f"start mig, and its origin: {BY_HAND}"),
          f"cut short twice: both commands were said first: {move.said}")


def test_once_the_host_copy_has_taken_over_the_vm_serves_nothing() -> None:
    move = Move(fail={"start:host": migrate.MigrationRefusal("mig did not start on the host")}).run()
    check(move.why.endswith("the VM copy is left stopped, not archived") and not move.running and not move.redirected
          and "unit-start" not in move.log, f"the origin is the host's by then: {move.why} {move.log}")
    # A VM that stops answering as the daemon is turned off must not leave the host's git sent to it.
    move = Move(fail={"unit-disable": subprocess.TimeoutExpired("ssh", 60)}).run()
    check(move.raised is not None and not move.redirected, f"the redirection went first: {move.log}")


def test_a_project_without_a_served_origin_touches_no_unit() -> None:
    bare = migrate.Tenant(**{**vars(T), "origin": None})
    for fail in ({}, {"verify": migrate.MigrationRefusal("rows")}):
        move = Move(tenant=bare, fail=fail).run()
        check(not any(step.startswith("unit-") for step in move.log) and not any(BY_HAND in s for s in move.said)
              and "origin served" not in move.why, f"{fail}: nothing of an origin: {move.log} {move.why}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_move_origin_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
