#!/usr/bin/env python3
"""SYRD-1001: a tenant moved into its project VM is root there with no prompt (SYRD-906, decision 6) from its first
start there, and one narrow root step repairs a tenant moved in before the move did it.

- **The move** (`switchyard-project-vm-migrate to-vm`): after the checks that the VM copy can start and before the
  host copy stops, the VM is asked, as root there (`_grant`, `vm_root_grant.for_registered`), to install the grant
  for the registered copy's owner and every role account -- on every move into the VM. A grant not in place refuses
  with the host copy still running; a VM that does not declare itself the slug's is said, not refused. `to-host`
  never asks, so nothing of it is written on the host.
- **The repair** (`switchyard upgrade <slug> --only vm-root-grant`): the grant and no upgrade phase, 0 once it is in
  place, 1 when it is not or this is not the slug's own VM; a dry run writes nothing.

The guest here is a stand-in side that runs the move's own `_grant` verb in this process, over stand-in sudoers and
polkit directories, with root's ids pointed at this suite's own (`vm_root_grant_test`'s way: a suite cannot own files
as root).
"""

from __future__ import annotations

import io
import json
import os
import shlex
import sys
import tempfile
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts"), str(ROOT)]

import project_vm_move_safety_test as safety  # noqa: E402  (its migrate module and stand-in move)
from scripts import team_launcher, vm_placement, vm_root_grant  # noqa: E402

migrate, Patched = safety.migrate, safety.Patched
CHECKS = 0
OWNER, ROLE = "mig-agent", "mig-main"
CONFIG = SimpleNamespace(project="mig", run_as_user=OWNER, roles=[SimpleNamespace(user=OWNER),
                                                                    SimpleNamespace(user=ROLE)])
CONFIG_PATH = Path("/home/mig-agent/.switchyard/provision/mig.json")


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def machine(stack: ExitStack, tmp: Path, *, placed: bool = True, registered: bool = True, rules: bool = True):
    """This process as root in mig's VM (or, `placed=False`, anywhere else): (sudoers dir, rules dir)."""
    sudoers, rules_dir = tmp / "sudoers.d", tmp / "rules.d"
    sudoers.mkdir()
    if rules:
        rules_dir.mkdir()
    stack.enter_context(Patched(vm_placement, ROOT_UID=os.getuid(), ROOT_GID=os.getgid(),
                                vm_placed=lambda slug: placed and slug == "mig"))
    stack.enter_context(Patched(vm_root_grant, SUDOERS_DIR=sudoers, RULES_DIR=rules_dir,
                                visudo_check=lambda _path: ""))
    entries = [SimpleNamespace(slug="mig", config_path=CONFIG_PATH)] if registered else []
    stack.enter_context(Patched(team_launcher, _registry_project_entries=lambda: entries,
                                load_project_config=lambda slug, path: CONFIG if (slug, path) == ("mig", CONFIG_PATH)
                                else (_ for _ in ()).throw(AssertionError(f"another config: {slug} {path}")),
                                role_run_as_user=lambda config, role: role.user))
    return sudoers, rules_dir


class InVM(migrate.Side):
    """The VM: the move's own guest verbs, run here; every script kept."""

    name, ssh = "VM", safety.SSH

    def __init__(self, steps: list[str]) -> None:
        self.steps, self.scripts = steps, []

    def run(self, script, *, input=None, timeout=None):
        self.scripts.append(script)
        argv = shlex.split(script)
        if argv == ["systemctl", "stop", "switchyard-origin-mig.service"]:  # to-host, before its wait (SYRD-1108)
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        check(argv[:4] == ["python3", "-I", "-B", f"{migrate.CURRENT}/scripts/switchyard-project-vm-migrate"],
              f"the VM runs the release's own move script, isolated: {script}")
        self.steps.append(f"vm:{argv[4]}")
        out = io.StringIO()
        with redirect_stdout(out):
            code = migrate.local_verb(argv[4], argv[5])
        return SimpleNamespace(returncode=code, stdout=out.getvalue().encode(), stderr=b"")


def move(direction: str, guest: InVM, there: str = "none") -> tuple[list[str], list[str], str]:
    """`direction` with every step but the VM's grant stood in: (steps, lines said, refusal)."""
    steps, said = guest.steps, []

    def step(name, result=None):
        return lambda *a, **k: steps.append(f"{name}:{a[0].name}" if a and hasattr(a[0], "name") else name) or result
    host = SimpleNamespace(name="host", sh=lambda script, **_k: steps.append("host:" + script.split()[-2]))
    with Patched(migrate, preflight=lambda slug, d, say, **_k: (safety.T, host, guest, [], there),
                 ensure_accounts=step("accounts"), carry_provision_record=step("record"), copy_files=step("copy"),
                 provision_in_vm=step("provision"), stop=step("stop"), copy_origin=step("origin"),
                 carry_commercial=step("commercial"),  # SYRD-1092: its own suite
                 ready=step("ready", (True, [])), lacking_clis=step("clis", []), quiesce=step("quiet"),
                 carry_board=step("board"), verify=step("verify", []), unarchive=step("unarchive"),
                 serve_origin=step("serve"), unserve_origin=step("unserve"), start=step("start", "started"),
                 archive=step("archive"), foreign_paths=step("foreign", {}), acl_snapshot=step("acls", ""),
                 acl_restore=step("restore", []), port_freed=step("port"),
                 restore_host=step("restore_host", "undone")):
        try:
            (migrate.to_vm if direction == "to-vm" else migrate.to_host)("mig", said.append)
            why = ""
        except migrate.MigrationRefusal as refusal:
            why = str(refusal)
    return steps, said, why


def grant_files(sudoers: Path, rules: Path) -> tuple[str, str]:
    target, rule = sudoers / vm_root_grant.sudoers_name("mig"), rules / vm_root_grant.rule_name("mig")
    return (target.read_text() if target.is_file() else ""), (rule.read_text() if rule.is_file() else "")


def test_a_move_into_the_vm_leaves_the_grant_there_for_the_owner_and_every_role() -> None:
    for there in ("none", "archived", "live"):
        with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
            sudoers, rules = machine(stack, Path(name))
            steps, said, why = move("to-vm", InVM([]), there)
            body, rule = grant_files(sudoers, rules)
            check(why == "" and f"{OWNER} ALL=(ALL:ALL) NOPASSWD: ALL" in body
                  and f"{ROLE} ALL=(ALL:ALL) NOPASSWD: ALL" in body
                  and all(f'"{account}"' in rule for account in (OWNER, ROLE, vm_root_grant.GUEST_ADMIN)),
                  f"{there}: the move ends with both files in the VM, naming the owner and the role account: "
                  f"{why} {body!r} {rule!r}")
            target = sudoers / vm_root_grant.sudoers_name("mig")
            check(oct(target.stat().st_mode & 0o777) == oct(vm_root_grant.SUDOERS_MODE),
                  f"{there}: root's sudoers mode: {oct(target.stat().st_mode)}")
            check(steps.index("ready:VM") < steps.index("vm:_grant") < steps.index("stop:host")
                  < steps.index("start:VM") and steps.count("vm:_grant") == 1,
                  f"{there}: asked once, after the checks that its copy can start and before the host copy stops, so "
                  f"its first start there has root: {steps}")
            check(any(f"{OWNER}, {ROLE} are root here with no prompt (installed" in line for line in said),
                  f"{there}: the move says what it installed: {said}")
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        sudoers, rules = machine(stack, Path(name))
        move("to-vm", InVM([]), "archived")
        steps, said, why = move("to-vm", InVM([]), "archived")
        check(why == "" and any("(in place)" in line for line in said),
              f"a grant already there is confirmed, and the move goes on: {why} {said}")


def test_a_move_back_to_the_host_writes_nothing_of_it() -> None:
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        sudoers, rules = machine(stack, Path(name), placed=False)
        guest = InVM([])
        steps, said, why = move("to-host", guest, "live")
        check(why == "" and guest.scripts == ["systemctl stop switchyard-origin-mig.service"]  # SYRD-1108: no `_grant`
              and not any(sudoers.iterdir()) and not any(rules.iterdir())
              and "start:host" in steps,
              f"to-host never asks for the grant and nothing of it is written: {why} {steps} {guest.scripts}")
        out = io.StringIO()
        with redirect_stdout(out):
            migrate.local_verb("_grant", "mig")
        found = json.loads(out.getvalue())
        check(found == {"state": "elsewhere", "said": ""} and not any(sudoers.iterdir()),
              f"and the verb itself, off the slug's VM (a host), writes nothing: {found}")


def test_a_grant_not_in_place_refuses_before_the_host_stops() -> None:
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        sudoers, _rules = machine(stack, Path(name), rules=False)
        steps, said, why = move("to-vm", InVM([]), "archived")
        check("mig's root grant in its VM is not in place, so nothing was stopped and the host copy runs as before"
              in why and "not written, as its directory does not exist" in why and "rules.d" in why
              and not any(s.startswith(("stop", "start", "unarchive", "archive")) for s in steps),
              f"a directory missing in the VM: refused, the host never stopped: {why} {steps}")
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        sudoers, _rules = machine(stack, Path(name))
        stack.enter_context(Patched(vm_root_grant, visudo_check=lambda path: f"visudo refuses {path.name}"))
        steps, said, why = move("to-vm", InVM([]), "archived")
        check("not in place" in why and "visudo refuses .49-mig-vm-root.new" in why and "stop:host" not in steps
              and not any(sudoers.iterdir()),
              f"the sudoers file is checked by visudo before it is put in place, in the move too: {why} {steps}")
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        machine(stack, Path(name), registered=False)
        steps, said, why = move("to-vm", InVM([]), "archived")
        check("not in place" in why and "mig is not registered in the VM" in why and "stop:host" not in steps,
              f"no registered copy to read the accounts from: refused: {why} {steps}")
    for answer, needle in ((b"", "the VM's answer cannot be read"), (b'{"state": "failed", "said": "x"}\n', ": x"),
                           (b'{"state": "would install", "said": "y"}\n', ": y")):
        guest = safety_side(answer)
        try:
            migrate.root_grant(guest, safety.T, lambda line: None)
            why = ""
        except migrate.MigrationRefusal as refusal:
            why = str(refusal)
        check(needle in why and "nothing was stopped" in why, f"{answer!r}: refused, as the VM said it: {why}")
    said = []
    try:
        migrate.root_grant(safety_side(b'{"state": "elsewhere", "said": ""}\n'), safety.T, said.append)
    except migrate.MigrationRefusal as refusal:
        said.append(f"refused: {refusal}")
    check(said == ["mig: its VM does not declare itself mig's, so it installs no root grant there"],
          f"a VM that is not the slug's declared one: said, and the move goes on: {said}")


def safety_side(answer: bytes):
    class Answering(migrate.Side):
        name = "VM"

        def run(self, script, *, input=None, timeout=None):
            return SimpleNamespace(returncode=0, stdout=answer, stderr=b"")
    return Answering()


def test_every_move_into_the_vm_asks_in_order_and_none_back() -> None:
    for there in ("none", "archived", "live"):
        steps, why = safety.flow("to-vm", there)
        check(why == "" and steps.count("grant:VM") == 1
              and steps.index("ready:VM") < steps.index("grant:VM") < steps.index("stop:host"),
              f"to-vm ({there}): the grant after the checks, before the stop: {steps}")
        steps, why = safety.flow("to-vm", there, fail={"grant": migrate.MigrationRefusal("no grant")})
        check(why == "no grant" and "stop:host" not in steps and not any(s.startswith("start") for s in steps),
              f"to-vm ({there}): a grant refused leaves the host copy running, untouched: {why} {steps}")
    steps, why = safety.flow("to-host", "live")
    check(why == "" and not any(s.startswith("grant") for s in steps), f"to-host: never: {steps}")


def test_the_command_takes_the_grant_verb_as_root_only() -> None:
    err = io.StringIO()
    with redirect_stderr(err), Patched(migrate.os, geteuid=lambda: 1000):
        code = migrate.main(["_grant", "mig"])
    check(code == 2 and "run it as root" in err.getvalue() and "_grant mig" in err.getvalue(),
          f"`_grant` is one of its words, and root's: {code} {err.getvalue()!r}")


def upgrade(only: str, *, dry_run: bool = False) -> tuple[int, list[str]]:
    said: list[str] = []
    phases = lambda *a, **k: (_ for _ in ()).throw(AssertionError("an upgrade phase ran"))  # noqa: E731
    with Patched(team_launcher, hold_role_selections_for_upgrade=phases, _pin_upgrade_source=phases):
        code = team_launcher.upgrade_project_command(CONFIG, config_path=CONFIG_PATH, dry_run=dry_run, only=only,
                                                     print_func=said.append)
    return code, said


def test_the_repair_is_one_root_step_and_nothing_else() -> None:
    parsed = team_launcher._build_switchyard_upgrade_parser().parse_args(["mig", "--only", "vm-root-grant"])
    check(parsed.only == "vm-root-grant", f"the upgrade takes the step: {parsed}")
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        sudoers, rules = machine(stack, Path(name))
        code, said = upgrade("vm-root-grant", dry_run=True)
        check(code == 0 and any(line.startswith("switchyard: would install mig's project-VM root grant")
                                for line in said)
              and "READY TO APPLY" in said[-1] and not any(sudoers.iterdir()) and not any(rules.iterdir()),
              f"a dry run says what it would install and writes nothing: {code} {said}")
        code, said = upgrade("vm-root-grant")
        body, rule = grant_files(sudoers, rules)
        check(code == 0 and len(said) == 1 and "(installed" in said[0] and OWNER in body and ROLE in body
              and f'"{ROLE}"' in rule, f"as root in the VM: installed for the owner and every role: {code} {said}")
        code, said = upgrade("vm-root-grant")
        check(code == 0 and said[0].endswith("are root here with no prompt (in place)"),
              f"again: in place, and said: {code} {said}")
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        sudoers, _rules = machine(stack, Path(name), rules=False)
        code, said = upgrade("vm-root-grant", dry_run=True)
        check(code == 1 and "NOT READY" in said[-1] and not any(sudoers.iterdir()),
              f"a directory missing: the dry run is not ready, nothing written: {code} {said}")
        code, said = upgrade("vm-root-grant")
        check(code == 1 and "not written, as its directory does not exist" in said[0],
              f"a directory missing: not in place, 1: {code} {said}")
        code, said = upgrade("vm-root-grant", dry_run=True)
        check(code == 1 and "NOT READY" in said[-1], f"and its dry run after is not ready either: {code} {said}")
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        sudoers, rules = machine(stack, Path(name))
        stack.enter_context(Patched(vm_placement, ROOT_UID=os.getuid() + 1))
        code, said = upgrade("vm-root-grant")
        check(code == 1 and "`sudo /opt/switchyard/current/switchyard upgrade mig --only vm-root-grant`" in said[0]
              and not any(sudoers.iterdir()), f"not root: 1, naming the step, nothing written: {code} {said}")
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        sudoers, rules = machine(stack, Path(name), placed=False)
        code, said = upgrade("vm-root-grant")
        check(code == 1 and said[0].startswith("switchyard: this machine is not mig's own project VM")
              and "nothing was written" in said[0] and not any(sudoers.iterdir()) and not any(rules.iterdir()),
              f"anywhere but its VM (a host): 1, and nothing written: {code} {said}")
    code, said = upgrade("no-such-step")
    check(code == 2 and "workflow-projection or vm-root-grant" in said[0], f"the steps named: {said}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_root_grant_move_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
