#!/usr/bin/env python3
"""SYRD-1002: in a project's own VM the display bridge is judged for the VM's admin, the account the host's window
crosses into the tenant's sessions as -- not for the host's desktop account its recorded policy names.

sapi's root upgrade in its VM stopped NOT READY: its VM's control grant authorizes `switchyard-vm` (the move records
the VM's admin as the controller, and SYRD-908's tabs run the display attach as the account the grant authorizes),
and its desktop policy, carried untouched for the host copy (SYRD-995), names the User. The check compared the two as
on a host. So every root upgrade of a tenant in its VM was refused, `upgrade-tenant-release` included.

- **In the VM** (`vm_placement.vm_placed`): a grant for the VM's admin with its rule is present, so the upgrade's
  step passes, dry run or not, with the policy naming the User; a missing bridge is installed for the VM's admin, never
  for the User; a grant authorizing anyone else (the User included) still refuses, now naming the VM's admin; a
  launch's own check agrees; the recorded policy is not rewritten.
- **On a host:** exactly as before -- the same grant and policy still refuse.

Every grant and rule is a file this suite writes in its own temporary directory, owned by this account, passed in as
the owner the check expects (display_bridge_boundary_test's way); no sudo, visudo, /etc or real grant is touched.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from scripts import team_launcher as launcher, vm_placement  # noqa: E402
from scripts.ticket_board.project_provision import (  # noqa: E402
    TENANT_CONTROL_GRANT_NAME, tenant_control_sudoers_document)

CHECKS = 0
PROJECT, OWNER, USER, ADMIN = "vmbr", "vmbr-agent", "erica", vm_placement.GUEST_ADMIN
UID, GID = os.getuid(), os.getgid()
POLICY = {"mode": "wayland", "project": PROJECT, "tenant_user": OWNER, "gui_user": USER}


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


def placed(here: bool):
    """This machine as the project's own VM (`here`) or as a host."""
    return Patched(vm_placement, vm_placed=lambda slug: here and slug == PROJECT)


class Bridge:
    def __init__(self, root: Path) -> None:
        self.grants, self.sudoers = root / "grants", root / "sudoers.d"
        self.sudoers.mkdir()
        self.grant = self.grants / PROJECT / TENANT_CONTROL_GRANT_NAME
        self.rule = self.sudoers / f"49-{PROJECT}-tenant-control"
        self.where = dict(grant_root=self.grants, sudoers_dir=self.sudoers, grant_owner_uid=UID, grant_owner_gid=GID)

    def write(self, authorized: str, *, rule: bool = True) -> None:
        self.grant.parent.mkdir(parents=True, exist_ok=True)
        self.grant.write_text(json.dumps({"project": PROJECT, "owner": OWNER, "authorized_user": authorized}))
        self.grant.chmod(0o644)
        if rule:
            if self.rule.exists():
                self.rule.chmod(0o600)
                self.rule.unlink()
            self.rule.write_text(tenant_control_sudoers_document(PROJECT, authorized) + "\n")
            self.rule.chmod(0o440)

    def step(self, config, *, dry_run: bool, runner=None) -> tuple[bool, list[str]]:
        """The upgrade's display-bridge step, called as upgrade_phases calls it: the policy's own desktop account."""
        said: list[str] = []
        ran = launcher.ensure_display_bridge(
            config, gui_user=launcher.pinned_presentation_gui_user(config), dry_run=dry_run,
            runner=runner or (lambda *a, **k: (_ for _ in ()).throw(AssertionError("an install ran"))),
            print_func=said.append, root_check=launcher._privileged_upgrade_check_command(PROJECT, None),
            **self.where)
        return ran, said


def config():
    return SimpleNamespace(project=PROJECT, run_as_user=OWNER, desktop_access=copy.deepcopy(POLICY))


def test_in_its_vm_a_grant_for_the_vms_admin_passes_the_upgrade_with_the_policy_naming_the_user() -> None:
    with tempfile.TemporaryDirectory() as name, placed(True):
        bridge, tenant = Bridge(Path(name)), config()
        bridge.write(ADMIN)
        check(launcher.pinned_presentation_gui_user(tenant) == USER, "the policy still names the host's User")
        state = launcher.display_bridge_state(tenant, gui_user=USER, **bridge.where)
        check(state.action == "present" and ADMIN in state.detail, f"present for the VM's admin: {state}")
        for dry_run in (True, False):
            ran, said = bridge.step(tenant, dry_run=dry_run)
            check(ran is True and said == [],
                  f"dry run {dry_run}: the step passes, says nothing and stops nothing: {ran} {said}")
        check(tenant.desktop_access == POLICY, f"the recorded policy is not rewritten: {tenant.desktop_access}")
        check(launcher.display_bridge_launch_problem(tenant, gui_user=USER, grant_root=bridge.grants,
                                                     grant_owner_uid=UID) == "",
              "a launch in the VM finds nothing wrong with the same bridge")


def test_on_a_host_the_same_grant_and_policy_still_refuse() -> None:
    with tempfile.TemporaryDirectory() as name, placed(False):
        bridge, tenant = Bridge(Path(name)), config()
        bridge.write(ADMIN)
        for dry_run in (True, False):
            ran, said = bridge.step(tenant, dry_run=dry_run)
            check(ran is False and len(said) == 1 and f"authorizes {ADMIN}, and the desktop policy names {USER}"
                  in said[0] and "This upgrade stops before declaring it ready" in said[0],
                  f"dry run {dry_run}: refused as before: {ran} {said}")
        problem = launcher.display_bridge_launch_problem(tenant, gui_user=USER, grant_root=bridge.grants,
                                                         grant_owner_uid=UID)
        check(f"the desktop policy names {USER}" in problem, f"and a launch on the host says so: {problem!r}")
        bridge.write(USER)
        ran, said = bridge.step(tenant, dry_run=True)
        check(ran is True and said == [], f"a host bridge for the User passes, as before: {said}")


def test_in_its_vm_a_grant_for_anyone_else_still_refuses_naming_the_vms_admin() -> None:
    for other in (USER, "someone"):
        with tempfile.TemporaryDirectory() as name, placed(True):
            bridge, tenant = Bridge(Path(name)), config()
            bridge.write(other)
            ran, said = bridge.step(tenant, dry_run=True)
            check(ran is False and len(said) == 1 and f"authorizes {other}, and in its project VM the host's window "
                  f"crosses as {ADMIN} (SYRD-908)" in said[0],
                  f"a grant for {other} in the VM is never taken over, and the refusal says why: {said}")


def test_in_its_vm_a_missing_bridge_is_installed_for_the_vms_admin_never_the_user() -> None:
    with tempfile.TemporaryDirectory() as name, placed(True):
        bridge, tenant = Bridge(Path(name)), config()
        ran, said = bridge.step(tenant, dry_run=True)
        check(ran is True and len(said) == 1 and said[0].startswith(f"switchyard: would install the display bridge so "
                                                                    f"{ADMIN} may attach")
              and not bridge.grant.exists(), f"a dry run says it would install it for the VM's admin: {said}")
        scripts: list[str] = []

        def runner(argv, **_k):
            scripts.append(argv[-1])
            bridge.write(ADMIN)  # what the install commands leave
            return subprocess.CompletedProcess(argv, 0, "", "")
        ran, said = bridge.step(tenant, dry_run=False, runner=runner)
        check(ran is True and len(scripts) == 1 and ADMIN in scripts[0] and USER not in scripts[0]
              and said == [f"switchyard: installed the display bridge so {ADMIN} may attach this project's display "
                           f"tabs: {bridge.grant} and {bridge.rule}"],
              f"installed for the VM's admin, never the User, and read back: {said} {scripts}")
        problem = launcher.display_bridge_launch_problem(
            config(), gui_user=USER, grant_root=Path(name) / "none", grant_owner_uid=UID)
        check(problem.startswith(f"no display bridge is installed for {ADMIN}:"),
              f"a launch with none says whose it would be: {problem!r}")

        def failing(argv, **_k):
            return subprocess.CompletedProcess(argv, 1, "", "no")
        bridge.grant.unlink()
        ran, said = bridge.step(tenant, dry_run=False, runner=failing)
        check(ran is False and said[0].startswith(f"switchyard: could not install {PROJECT}'s display bridge for "
                                                  f"{ADMIN} (exit 1)"), f"a failed install names the account: {said}")


def test_with_no_desktop_account_nothing_is_asked_in_the_vm_either() -> None:
    with placed(True):
        state = launcher.display_bridge_state(config(), gui_user="", grant_root=Path("/nonexistent"),
                                              sudoers_dir=Path("/nonexistent"), grant_owner_uid=UID)
        check(state.action == "not needed", f"no window crossing, nothing owed: {state}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"display_bridge_vm_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
