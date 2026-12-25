#!/usr/bin/env python3
"""SYRD-911: in a project's own VM, every CLI's sign-in completes with the User's browser on the host.

- **`login_command`** (`provider_auth_status`, exported by the launcher): on a machine `vm_placement` declares a
  project's VM, codex `login --device-auth`, copilot `login --device-code` and hermes `HERMES_HEADLESS=1 hermes model
  --manual-paste`: none waits on the VM's loopback. Claude and agy, and every CLI anywhere else, keep the table.
- **Its readers:** `switchyard new`'s login steps (`build_first_run_setup_manifest`), a role's not-logged-in blocker,
  and the sign-in instruction's note for a VM.
- **The declaration decides, nothing else:** the real `vm_placement` (root's marker and a hypervisor flag) with a
  marker and cpuinfo of the suite's own.
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
from scripts import first_run_auth, first_run_setup, provider_auth_status, team_launcher, vm_placement  # noqa: E402

CHECKS = 0
# Switchyard's own programs are named by path, on any machine (SYRD-1098).
TABLE = {cli: [str(ROOT / "scripts" / cli), *command[1:]] if cli in ("claude-sdk", "claude-glm") else list(command)
         for cli, command in team_launcher.FIRST_RUN_AUTH_LOGIN_COMMANDS.items()}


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


class Machine:
    """A machine of the suite's own: a project VM's declaration and a CPU flag, or neither."""

    def __init__(self, *, declared: bool, hypervisor: bool = True) -> None:
        self.declared, self.hypervisor = declared, hypervisor

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        root = Path(self.tmp.name)
        marker = root / "etc" / "switchyard" / "project-vm.json"
        marker.parent.mkdir(parents=True)
        if self.declared:
            marker.write_text(vm_placement.marker_text("vmp"))
        cpuinfo = root / "cpuinfo"
        cpuinfo.write_text("flags\t\t: fpu" + (" hypervisor" if self.hypervisor else "") + "\n")
        self.patch = Patched(vm_placement, MARKER=marker, CPUINFO=cpuinfo, ROOT_UID=os.getuid())
        self.patch.__enter__()
        return self

    def __exit__(self, *exc):
        self.patch.__exit__(*exc)
        self.tmp.cleanup()


def test_in_a_project_vm_no_login_waits_on_the_vms_loopback() -> None:
    with Machine(declared=True):
        check(team_launcher.login_command("codex") == ["codex", "login", "--device-auth"], "codex: the device code")
        check(team_launcher.login_command("copilot") == ["copilot", "login", "--device-code"], "copilot: the device code")
        check(team_launcher.login_command("hermes") == ["env", "HERMES_HEADLESS=1", "hermes", "model", "--manual-paste"],
              "hermes: xAI's and Gemini's loopback OAuth take a pasted callback instead")
        for cli in ("claude", "agy"):
            check(team_launcher.login_command(cli) == TABLE[cli], f"{cli} pastes a code already: its own login")
        check(team_launcher.login_command("nope") == [], "no login for a CLI with none")
        command = team_launcher.login_command("codex")
        command.append("x")
        check(team_launcher.login_command("codex") == ["codex", "login", "--device-auth"], "a copy, never the table")
    for machine in (Machine(declared=False), Machine(declared=True, hypervisor=False)):
        with machine:
            for cli in TABLE:
                check(team_launcher.login_command(cli) == TABLE[cli],
                      f"a host, or a declaration on no VM: {cli}'s login as ever")
    check(team_launcher.login_command is provider_auth_status.login_command
          and team_launcher.vm_sign_in_note is provider_auth_status.vm_sign_in_note, "the launcher's names are its")


def manifest(clis: list[str]) -> list[tuple[str, tuple[str, ...]]]:
    roles = {cli: [SimpleNamespace(role=f"{cli}-role")] for cli in clis}
    config = SimpleNamespace(roles=[], project="vmp")
    with Patched(first_run_setup, _roles_by_first_cli=lambda cfg: roles), \
            Patched(team_launcher, _cli_auth_status=lambda cli, **k: "unauthenticated",
                    _provider_account_setup_complete=lambda cli, **k: True,
                    stale_codex_hook_trust_for_roles=lambda roles, **k: []), \
            Patched(first_run_setup, _owner_shell_issue=lambda owner: None):
        built = team_launcher.build_first_run_setup_manifest(config, owner_user="vmp-agent", owner_home=Path("/h"),
                                                             runner=lambda *a, **k: None)
    return [(step.cli, step.command) for step in built.login_steps]


def test_switchyard_new_in_a_vm_runs_those_logins() -> None:
    clis = ["claude", "codex", "copilot", "hermes", "agy"]
    with Machine(declared=True):
        steps = dict(manifest(clis))
    check(steps == {"claude": tuple(TABLE["claude"]), "codex": ("codex", "login", "--device-auth"),
                    "copilot": ("copilot", "login", "--device-code"),
                    "hermes": ("env", "HERMES_HEADLESS=1", "hermes", "model", "--manual-paste"),
                    "agy": tuple(TABLE["agy"])}, f"each sign-in step's command in the VM: {steps}")
    with Machine(declared=False):
        steps = dict(manifest(clis))
    check(steps == {cli: tuple(TABLE[cli]) for cli in clis}, f"on a host, as ever: {steps}")


def test_the_user_is_told_what_to_do_in_a_vm() -> None:
    with Machine(declared=True):
        codex = first_run_auth._provider_sign_in_instruction("codex", "vmp-agent")
        hermes = first_run_auth._provider_sign_in_instruction("hermes", "vmp-agent")
        claude = first_run_auth._provider_sign_in_instruction("claude", "vmp-agent")
    with Machine(declared=False):
        host = first_run_auth._provider_sign_in_instruction("codex", "vmp-agent")
    check("one-time code codex shows in this terminal" in codex and "browser here on the host" in codex,
          f"codex: enter the code on the host's page: {codex}")
    check("paste that page's whole address, or the code the page shows" in hermes, f"hermes: {hermes}")
    check("project's VM" not in claude and "project's VM" not in host, "claude, and any CLI on a host: as ever")
    check(host.endswith("the account is set up."), f"the host's instruction is unchanged: {host}")


def test_a_role_that_is_not_signed_in_names_the_vms_login() -> None:
    texts = []
    for declared in (True, False):
        with Machine(declared=declared):
            texts.append(team_launcher.auth_blocker_text("codex", "unauthenticated", "vmp-agent",
                                                         " ".join(team_launcher.login_command("codex"))))
    check(texts[0].endswith("run: codex login --device-auth") and texts[1].endswith("run: codex login"),
          f"the blocker names the login that can finish where it runs: {texts}")
    source = (ROOT / "scripts" / "role_runtime.py").read_text()
    check('login = " ".join(team_launcher.login_command(runtime))' in source
          and "FIRST_RUN_AUTH_LOGIN_COMMANDS.get(runtime" not in source,
          "role_runtime's blocker asks login_command, not the table")


def main() -> int:
    out = io.StringIO()
    with redirect_stdout(out):
        for name, case in sorted(globals().items()):
            if name.startswith("test_") and callable(case):
                case()
    print(f"project_vm_sign_in_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
