#!/usr/bin/env python3
"""SYRD-1098: `claude-sdk` and `claude-glm` are found where a role's pane finds them, not on the owner's PATH.

Each check runs the real program through the real owner command, with a home of its own and no link in it:
- `set-role-runtime`'s readiness check passes with the SDK and the key, and is refused without either;
- the sign-in command it prints, which first-run sign-in also runs, starts and says what is missing;
- `switchyard new` does not ask for a host-wide install, then or once the owner exists, nor suggest one of them in
  another CLI's place;
- the other CLIs are looked up as before.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "scripts"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from scripts import agent_cli_promotion, provider_auth_status, role_runtime, team_launcher  # noqa: E402

OWN = ("claude-sdk", "claude-glm")
CHECKS = 0


def check(condition: object, label: object) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {label}")


@contextmanager
def owner(sdk: bool):
    """A home with nothing on its PATH, and a Python for `claude-sdk` that has the SDK or has no packages at all."""
    with tempfile.TemporaryDirectory(prefix="s1098.") as raw:
        home = Path(raw)
        packages = home / "packages"
        if sdk:
            (packages / "claude_agent_sdk").mkdir(parents=True)
            (packages / "claude_agent_sdk" / "__init__.py").write_text("")
        python = home / "sdk-python"
        python.write_text(f"#!/bin/sh\nPYTHONPATH={shlex.quote(str(packages))} exec {shlex.quote(sys.executable)} -S \"$@\"\n")
        python.chmod(0o755)
        clean = {name: value for name, value in os.environ.items()
                 if not name.startswith(("ANTHROPIC_", "SWITCHYARD_"))}
        with mock.patch.dict(os.environ, {**clean, "SWITCHYARD_CLAUDE_SDK_PYTHON": str(python)}, clear=True), \
                mock.patch.object(team_launcher, "_owner_home_for_auth", lambda user, fallback=None: home):
            yield home


def store_key(home: Path) -> None:
    keys = home / ".config" / "switchyard"
    keys.mkdir(parents=True, mode=0o700)
    (keys / "anthropic-api-credits.key").write_text("sk-ant-FAKE-1098\n")
    (keys / "anthropic-api-credits.key").chmod(0o600)


def blockers(runtime: str) -> tuple[str, ...]:
    """What `switchyard set-role-runtime ... --dry-run` refuses with."""
    config = SimpleNamespace(run_as_user=team_launcher.current_user_name())
    role = SimpleNamespace(role="main", workdir="/nowhere", hermes_local=None)
    return role_runtime._readiness_blockers(config, role, runtime, runner=subprocess.run)


def run_login_command(cli: str, home: Path) -> subprocess.CompletedProcess[str]:
    args = team_launcher._owner_command_env_args(team_launcher.current_user_name(), home,
                                                 team_launcher.login_command(cli))
    return subprocess.run(args, cwd=home, capture_output=True, text=True,
                          env=team_launcher._pane_identity_scrubbed_env(), timeout=60)


def test_the_dry_run_passes_with_the_staged_program_alone() -> None:
    with owner(sdk=True) as home:
        store_key(home)
        check(blockers("claude-sdk") == (), blockers("claude-sdk"))


def test_it_is_still_refused_without_the_key_or_the_sdk() -> None:
    for sdk, key, missing in ((True, False, "key file unavailable"), (False, True, "claude-agent-sdk is not installed")):
        with owner(sdk=sdk) as home:
            if key:
                store_key(home)
            refused = blockers("claude-sdk")
            check(len(refused) == 1 and "claude-sdk is not ready for" in refused[0], (missing, refused))
            # The command the refusal prints, run as printed, names the reason.
            printed = refused[0].split("(then verify with: ", 1)[1].rstrip(")")
            check(printed == shlex.join(team_launcher.login_command("claude-sdk")), printed)
            said = run_login_command("claude-sdk", home)
            check(said.returncode == 2 and missing in said.stderr, (said.returncode, said.stderr))


def test_the_sign_in_command_starts_on_the_owners_path() -> None:
    for cli in OWN:
        with owner(sdk=True) as home:
            command = team_launcher.login_command(cli)
            check(command == [str(ROOT / "scripts" / cli), "--check-auth"], command)
            said = run_login_command(cli, home)
            check(said.returncode in (1, 2) and said.stderr.startswith(f"{cli}:"), (cli, said.returncode, said.stderr))


def nothing_installed(name: str, path: str | None = None) -> None:
    return None


def test_a_new_project_needs_no_host_wide_install_of_them() -> None:
    for cli in OWN:
        verdict = team_launcher.classify_agent_cli(cli, which=nothing_installed)
        check(verdict.serves_a_new_owner and verdict.host_wide_path == str(ROOT / "scripts" / cli), verdict)
    said: list[str] = []
    selection = (("main", "claude-sdk"),)
    try:
        chosen = agent_cli_promotion.require_agent_clis_for_new_tenant(
            selection, owner_user="s1098", interactive=False, which=nothing_installed, print_func=said.append)
    except agent_cli_promotion.AgentCliUnavailable as exc:
        check(False, f"a new project on claude-sdk was refused: {exc}")
    check(chosen == selection, (chosen, said))


def test_the_new_owner_is_found_to_run_them() -> None:
    """The precheck and then the check made once the owner exists, as `switchyard new` runs them."""
    me = team_launcher.current_user_name()
    for cli in OWN:
        with owner(sdk=True) as home:
            said: list[str] = []
            chosen = agent_cli_promotion.require_agent_clis_for_new_tenant(
                (("main", cli),), owner_user=me, interactive=False, which=nothing_installed, print_func=said.append)
            [found] = agent_cli_promotion.verify_agent_clis_for_owner(
                chosen, owner_user=me, owner_home=home, print_func=said.append)
            check(found.path == str(ROOT / "scripts" / cli), (found, said))
            check(not any("cannot resolve" in line or "/usr/local/bin" in line for line in said), said)
            # `claude-glm` answers no `--version`, and `switchyard new` offers no role it.
            if cli == "claude-sdk":
                check(found.version.startswith("claude-sdk "), found)


def test_an_owners_own_copy_of_another_cli_is_still_reported() -> None:
    me = team_launcher.current_user_name()
    with owner(sdk=True) as home:
        own = home / ".local" / "bin" / "codex"
        own.parent.mkdir(parents=True)
        own.write_text("#!/bin/sh\necho codex-s1098\n")
        own.chmod(0o755)
        [found] = agent_cli_promotion.verify_agent_clis_for_owner(
            (("main", "codex"),), owner_user=me, owner_home=home, print_func=lambda line: None)
        check((found.path, found.version) == (str(own), "codex-s1098"), found)


def test_a_stray_host_wide_copy_is_not_taken_for_this_releases() -> None:
    for cli in OWN:
        verdict = team_launcher.classify_agent_cli(cli, which=lambda name, path=None: f"/usr/local/bin/{name}")
        check(verdict.host_wide_path == str(ROOT / "scripts" / cli), verdict)


def test_neither_is_suggested_in_another_clis_place() -> None:
    said: list[str] = []

    def only_claude(name: str, path: str | None = None) -> str | None:
        return "/usr/bin/claude" if name == "claude" else None

    try:
        agent_cli_promotion.require_agent_clis_for_new_tenant(
            (("main", "codex"),), owner_user="s1098", which=only_claude, print_func=said.append,
            input_func=lambda prompt: "a")
    except agent_cli_promotion.AgentCliUnavailable:
        pass
    switch = [line for line in said if "switch the affected roles" in line]
    check(len(switch) == 1 and switch[0].endswith("(claude)"), said)


def test_the_other_clis_are_looked_up_as_before() -> None:
    for cli, command in team_launcher.FIRST_RUN_AUTH_LOGIN_COMMANDS.items():
        if cli not in OWN:
            check(team_launcher.login_command(cli) == command, (cli, team_launcher.login_command(cli)))
            check(not team_launcher.classify_agent_cli(cli, which=nothing_installed).serves_a_new_owner, cli)
    check(team_launcher.login_command("nothing") == [], "a CLI with no login has none")


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
    print(f"{Path(__file__).stem}: {CHECKS} checks ok")
