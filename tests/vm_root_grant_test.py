#!/usr/bin/env python3
"""SYRD-906: in a project's own VM its tenant is root with no prompt; on a host nothing of it exists.

- **Believing the declaration** (`vm_placement`): only a regular file owned by root itself, writable by nobody else,
  in root's own directories, read without following a link, naming this project, on a machine with a hypervisor. A
  file the tenant made -- owned by whoever runs the check -- is never believed (the trap of "root or the caller").
- **The grant** (`vm_root_grant`): sudo NOPASSWD and a polkit allow rule for the project's accounts (and the VM's
  admin in the rule), names checked before anything root reads is rendered, written root's way (no link followed,
  staged, `visudo` before the sudoers file is put in place), idempotent, and `''` -- nothing printed, nothing written
  -- wherever the machine is not the project's VM: the host's polkit and operator path is unchanged (its own suites:
  new_project_board, upgrade_phases and project_teardown boundaries, which this leaves as they were).

A suite cannot own files as root, so the root checks are exercised with `vm_placement.ROOT_UID`/`ROOT_GID` pointed
at the suite's own ids, and the real ids are asserted to be root's.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
sys.dont_write_bytecode = True

from scripts import vm_placement, vm_root_grant  # noqa: E402

CHECKS = 0
FLAGS = "processor\t: 0\nflags\t\t: fpu vme de pse tsc msr hypervisor lahf_lm\n"
BARE = "processor\t: 0\nflags\t\t: fpu vme de pse tsc msr lahf_lm\n"


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class AsOwnRoot:
    """Point the root ids at this suite's own, for the length of a case."""

    def __enter__(self):
        self.saved = vm_placement.ROOT_UID, vm_placement.ROOT_GID
        vm_placement.ROOT_UID, vm_placement.ROOT_GID = os.getuid(), os.getgid()
        return self

    def __exit__(self, *_):
        vm_placement.ROOT_UID, vm_placement.ROOT_GID = self.saved


def machine(tmp: Path, *, slug: str = "vmt", cpu: str = FLAGS, mode: int = 0o644) -> tuple[Path, Path]:
    etc = tmp / "etc"
    (etc / "switchyard").mkdir(parents=True)
    etc.chmod(0o755)
    (etc / "switchyard").chmod(0o755)
    marker = etc / "switchyard" / "project-vm.json"
    marker.write_text(vm_placement.marker_text(slug))
    marker.chmod(mode)
    cpuinfo = tmp / "cpuinfo"
    cpuinfo.write_text(cpu)
    return marker, cpuinfo


def test_the_ids_believed_are_roots() -> None:
    check(vm_placement.ROOT_UID == 0 and vm_placement.ROOT_GID == 0, "only uid 0's declaration is ever believed")
    check(vm_placement.MARKER == Path("/etc/switchyard/project-vm.json"), "the declaration's one place")


def test_only_roots_declaration_on_a_vm_is_believed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        marker, cpuinfo = machine(Path(tmp))
        check(not vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo),
              "a declaration owned by the account running the check -- a tenant's own file -- is not root's")
        with AsOwnRoot():
            check(vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo), "root's declaration on a VM is")
            check(not vm_placement.vm_placed("other", marker=marker, cpuinfo=cpuinfo), "it names one project")
            # The file's own owner, apart from its directories': a declaration someone else owns, in root's
            # directories, is not believed. (A suite cannot make one, so fstat reports a foreign owner for it.)
            real_fstat = os.fstat

            def foreign(descriptor):
                values = list(real_fstat(descriptor))
                values[4] = os.getuid() + 1  # st_uid
                return os.stat_result(values)
            vm_placement.os.fstat = foreign
            try:
                check(not vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo),
                      "a declaration owned by any other account, even in root's directories, is not believed")
            finally:
                vm_placement.os.fstat = real_fstat
            check(not vm_placement.vm_placed("", marker=marker, cpuinfo=cpuinfo), "and never no project")
            (Path(tmp) / "cpuinfo").write_text(BARE)
            check(not vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo),
                  "the same file on a machine with no hypervisor -- a host -- is not believed")
            (Path(tmp) / "cpuinfo").write_text(FLAGS)
            marker.chmod(0o664)
            check(not vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo), "a group-writable one is not")
            marker.chmod(0o644)
            (marker.parent).chmod(0o775)
            check(not vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo),
                  "nor one in a directory another account may write")
            (marker.parent).chmod(0o755)
            marker.parent.parent.chmod(0o775)
            check(not vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo),
                  "nor one whose /etc another account may write: it could replace /etc/switchyard")
            marker.parent.parent.chmod(0o755)
            real = marker.with_name("real.json")
            marker.rename(real)
            marker.symlink_to(real)
            check(not vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo), "a link is never followed")
            marker.unlink()
            for text in ("not json", json.dumps({"slug": "vmt"}), json.dumps({"schema": "other", "slug": "vmt"})):
                marker.write_text(text)
                check(not vm_placement.vm_placed("vmt", marker=marker, cpuinfo=cpuinfo),
                      f"a file that is not the declaration is not believed: {text!r}")
            kit = marker.with_name("switchyard-test-vm")
            kit.write_text("switchyard-test-vm: a disposable review VM; stand-in agent CLIs are allowed here\n")
            check(not vm_placement.vm_placed("vmt", marker=kit, cpuinfo=cpuinfo), "the review kit's marker never counts")
        check(vm_placement.hypervisor_present(cpuinfo) and not vm_placement.hypervisor_present(Path(tmp) / "none"),
              "the hypervisor flag, read from cpuinfo; an unreadable one is none")


def test_the_grant_renders_only_safe_names() -> None:
    sudoers = vm_root_grant.render_sudoers("vmt", ["vmt-agent", "vmt-main", "vmt-agent", ""])
    check([line for line in sudoers.splitlines() if not line.startswith("#")]
          == ["vmt-agent ALL=(ALL:ALL) NOPASSWD: ALL", "vmt-main ALL=(ALL:ALL) NOPASSWD: ALL"],
          f"each account once, root with no password: {sudoers}")
    rule = vm_root_grant.render_rule("vmt", ["vmt-agent"])
    check('["switchyard-vm", "vmt-agent"].indexOf(subject.user) >= 0' in rule and "polkit.Result.YES" in rule
          and "NOT_HANDLED" in rule, f"polkit allows the accounts and the VM's admin, and nobody else: {rule}")
    for bad in ('x"; return polkit.Result.YES; //', "Root", "a b", "../x"):
        try:
            vm_root_grant.render_sudoers("vmt", [bad])
            check(False, f"{bad!r} is refused")
        except ValueError as refusal:
            check("plain account name" in str(refusal), f"an unsafe name is refused before rendering: {refusal}")


def test_off_a_project_vm_nothing_is_said_or_written() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        sudoers, rules = Path(tmp) / "sudoers.d", Path(tmp) / "rules.d"
        sudoers.mkdir()
        rules.mkdir()
        said = vm_root_grant.ensure("vmt", ["vmt-agent"], dry_run=False, euid=0, placed=lambda _s: False,
                                    sudoers_dir=sudoers, rules_dir=rules)
        check(said == "" and not any(sudoers.iterdir()) and not any(rules.iterdir()),
              "on a host the grant says nothing and writes nothing: its polkit and operator path is as it was")
        check(vm_root_grant.teardown_paths("vmt", placed=lambda _s: False) == [], "and teardown removes nothing of it")
        check(vm_root_grant.teardown_paths("vmt", placed=lambda _s: True)
              == [Path("/etc/sudoers.d/49-vmt-vm-root"), Path("/etc/polkit-1/rules.d/49-vmt-vm-root.rules")],
              "in the VM, teardown removes both files")


def test_in_the_vm_root_installs_it_once_and_nobody_else_can() -> None:
    with tempfile.TemporaryDirectory() as tmp, AsOwnRoot():
        sudoers, rules = Path(tmp) / "sudoers.d", Path(tmp) / "rules.d"
        sudoers.mkdir()
        rules.mkdir()
        kwargs = dict(placed=lambda _s: True, sudoers_dir=sudoers, rules_dir=rules, check=lambda _p: "")
        said = vm_root_grant.ensure("vmt", ["vmt-agent"], dry_run=False, euid=os.getuid() + 1, **kwargs)
        check("`sudo /opt/switchyard/current/switchyard upgrade vmt --only vm-root-grant`" in said
              and not any(sudoers.iterdir()),
              f"anyone but root is told the one root step that installs it, and nothing is written: {said}")
        said = vm_root_grant.ensure("vmt", ["vmt-agent"], dry_run=True, euid=os.getuid(), **kwargs)
        check(said.startswith("switchyard: would install") and not any(sudoers.iterdir()), f"a dry run: {said}")
        said = vm_root_grant.ensure("vmt", ["vmt-agent", "vmt-main"], dry_run=False, euid=os.getuid(), **kwargs)
        target, rule = sudoers / "49-vmt-vm-root", rules / "49-vmt-vm-root.rules"
        check("are root here with no prompt" in said and target.read_text() == vm_root_grant.render_sudoers(
            "vmt", ["vmt-agent", "vmt-main"]) and rule.read_text() == vm_root_grant.render_rule("vmt", ["vmt-agent", "vmt-main"]),
              f"root installs both: {said}")
        check(oct(target.stat().st_mode & 0o777) == "0o440" and oct(rule.stat().st_mode & 0o777) == "0o644"
              and not [p for p in sudoers.iterdir() if p.name.startswith(".")], "with sudo's and polkit's modes, "
                                                                                  "nothing staged left behind")
        again = vm_root_grant.ensure("vmt", ["vmt-agent", "vmt-main"], dry_run=False, euid=os.getuid(), **kwargs)
        check("(in place)" in again, f"a second run finds it in place: {again}")
        staged: list[tuple[Path, bytes]] = []
        refused = vm_root_grant.ensure("vmt", ["vmt-agent"], dry_run=False, euid=os.getuid(),
                                       **{**kwargs, "check": lambda p: staged.append((p, p.read_bytes()))
                                          or "visudo refuses it"})
        check(len(staged) == 1 and staged[0][0].parent == sudoers and staged[0][0].name.startswith(".")
              and staged[0][1] == vm_root_grant.render_sudoers("vmt", ["vmt-agent"]).encode(),
              f"visudo checks the new file staged under a dotted name, which sudo's #includedir never reads, so a "
              f"refused file is never live sudoers: {staged}")
        check("was not installed: visudo refuses it" in refused
              and target.read_text() == vm_root_grant.render_sudoers("vmt", ["vmt-agent", "vmt-main"])
              and not [p for p in sudoers.iterdir() if p.name.startswith(".")],
              f"a sudoers file visudo refuses is never put in place, and the one there stays: {refused}")
        rules_only = Path(tmp) / "no-polkit"
        partial = vm_root_grant.ensure("vmt", ["vmt-agent", "vmt-main"], dry_run=False, euid=os.getuid(),
                                       **{**kwargs, "rules_dir": rules_only})
        check("in place" not in partial and "incomplete" in partial and str(rules_only / "49-vmt-vm-root.rules")
              in partial, f"a grant file whose directory is missing is named, never reported in place: {partial}")
        target.unlink()
        (sudoers / "elsewhere").write_text("x")
        target.symlink_to(sudoers / "elsewhere")
        linked = vm_root_grant.ensure("vmt", ["vmt-agent"], dry_run=False, euid=os.getuid(), **kwargs)
        check("symlink" in linked and (sudoers / "elsewhere").read_text() == "x",
              f"nothing is written through a link: {linked}")


def test_the_accounts_are_the_owner_and_each_role() -> None:
    from types import SimpleNamespace
    from scripts import team_launcher
    saved = team_launcher.role_run_as_user
    try:
        team_launcher.role_run_as_user = lambda config, role: role.user
        config = SimpleNamespace(run_as_user="vmt-agent", roles=[SimpleNamespace(user="vmt-agent"),
                                                                  SimpleNamespace(user="vmt-main"),
                                                                  SimpleNamespace(user="")])
        check(vm_root_grant.config_accounts(config) == ["vmt-agent", "vmt-main"], "the owner and each role account")
    finally:
        team_launcher.role_run_as_user = saved


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"vm_root_grant_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
