"""Whether a provider CLI is installed and signed in, asked as the project owner.

A role's provider (Claude, Codex, Hermes, agy, Copilot) has to be installed, and
authenticated, for the account that owns the project. It is the owner's
signed-in state that counts, not the operator's. This module covers:
- **Probing as the owner.** Each provider's status command runs in the owner's
  context (`_run_owner_cli_probe`: owner home, scrubbed pane identity,
  timeout). The commands live in the table `FIRST_RUN_AUTH_STATUS_COMMANDS`.
- **Classifying the answer:** authenticated, unauthenticated, not installed or
  timed out (`_cli_auth_status`), without printing anything the probe
  returned.
- **Provider first run.** Whether a provider's account-wide first run is
  complete (`_provider_account_setup_complete`).

Running logins and the interactive first run is the auth phase,
`scripts/first_run_auth.py` (SYRD-300). Which login it runs is `login_command`: in a project's own VM, the browser is
the User's, on the host, so each CLI's login that waits on the VM's own loopback for the browser to come back is
replaced by that CLI's flow that needs none (SYRD-911).

Moved out of `scripts/team_launcher.py` unchanged (SYRD-297). `team_launcher`
imports this module at its top and still exports every name. Its facilities
are **patched on the launcher** by the suites: `FIRST_RUN_AUTH_STATUS_COMMANDS`
(by rebinding it), `_owner_home_for_auth`, `_cli_auth_status` and
`_provider_account_setup_complete`. So everything here reads them as
`launcher.<name>` when it runs, including this module's own functions, and so
do the other extracted modules. This module never imports `team_launcher` at
its top.
"""

from __future__ import annotations

import json
import pwd
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable, Sequence



FIRST_RUN_AUTH_STATUS_COMMANDS: dict[str, list[str]] = {
    "agy": ["agy", "models"],
    "claude": ["claude", "auth", "status", "--json"],
    "claude-sdk": ["claude-sdk", "--check-auth"],
    "claude-glm": ["claude-glm", "--check-auth"],
    "codex": ["codex", "login", "status"],
    "hermes": ["hermes", "config", "check"],
    # Copilot has no sign-in check that asks nothing of a model: its screen is
    # read instead (`copilot_runtime.py screen-status`, SYRD-634).
    "copilot": ["copilot", "--no-auto-update"],
}


#: Pane runtimes that are Switchyard's own programs, shipped beside this module. A role's PATH has their directory and
#: the owner's PATH these probes run with does not, so a probe names them by path (SYRD-1081).
SWITCHYARD_PROGRAMS = frozenset({"claude-sdk", "claude-glm"})


def program_path(name: str) -> str:
    """`name`, or where this release keeps it when it is one of Switchyard's own programs."""
    own = Path(__file__).resolve().parent / name
    return str(own) if name in SWITCHYARD_PROGRAMS and own.is_file() else name


#: In a project's own VM (SYRD-911): each CLI's login that never waits on the VM's loopback. The User's browser is on
#: the host, so a provider that sends it back to 127.0.0.1 sends it to the host, where nothing listens.
#: - codex: `codex login` listens on 127.0.0.1:1455 (SYRD-901 section 2); `--device-auth` prints a page and a
#:   one-time code (codex-cli 0.172.0).
#: - copilot: `copilot login` takes "a web-based browser flow ... on a local loopback callback" on a desktop and the
#:   device code only where it sees a remote or headless session, which the owner's sudo-cleaned environment may not
#:   look like; `--device-code` says so (copilot login --help, 1.0.x).
#: - hermes: `hermes model`'s xAI OAuth and Google Gemini OAuth bind 127.0.0.1 (Hermes 0.15.2 source); `--manual-paste`
#:   (xAI) and HERMES_HEADLESS (Gemini) take a pasted callback URL or code instead. Its other providers take an API
#:   key or a device code.
#: Claude (a code to paste) and agy (its hosted callback page shows one) need nothing.
VM_LOGIN_COMMANDS: dict[str, list[str]] = {
    "codex": ["codex", "login", "--device-auth"],
    "copilot": ["copilot", "login", "--device-code"],
    "hermes": ["env", "HERMES_HEADLESS=1", "hermes", "model", "--manual-paste"],
}
#: What the User is told in a VM, for a login above.
VM_SIGN_IN_NOTES: dict[str, str] = {
    "codex": "This is the project's VM: open the link in your browser here on the host and enter the one-time code "
             "codex shows in this terminal.",
    "copilot": "This is the project's VM: open the link in your browser here on the host and enter the one-time code "
               "copilot shows in this terminal.",
    "hermes": "This is the project's VM: for a provider that sends your browser back to this machine, the page it "
              "lands on will not load; paste that page's whole address, or the code the page shows, back here.",
}


#: Why a provider answered "access_denied", per CLI, from its own probe: the
#: line Copilot printed for a model catalog its account is refused (SYRD-634).
ACCESS_DENIALS: dict[str, str] = {}


def _in_project_vm() -> bool:
    from scripts import vm_placement

    return bool(vm_placement.declared_project())


def login_command(cli: str) -> list[str]:
    """The login `cli` runs for the owner: in a project's own VM, its flow that needs nothing of the VM's loopback
    (`VM_LOGIN_COMMANDS`); anywhere else, and for a CLI that needs nothing, the launcher's table. [] for none."""
    from scripts import team_launcher as launcher

    if cli in VM_LOGIN_COMMANDS and _in_project_vm():
        return list(VM_LOGIN_COMMANDS[cli])
    # Switchyard's own programs are named by path, as the probe names them: this command is run, and printed for a
    # person to run, on the owner's PATH (SYRD-1098).
    command = list(launcher.FIRST_RUN_AUTH_LOGIN_COMMANDS.get(cli, ()))
    return [program_path(command[0]), *command[1:]] if command else []


def vm_sign_in_note(cli: str) -> str:
    """One more sentence for the sign-in instruction in a project's own VM; '' anywhere else."""
    return VM_SIGN_IN_NOTES.get(cli, "") if cli in VM_SIGN_IN_NOTES and _in_project_vm() else ""


def auth_blocker_text(cli: str, status: str, owner_user: str, login: str = "") -> str:
    """What a not-ready provider tells the person, in its own terms."""
    if status == "access_denied":
        detail = ACCESS_DENIALS.get(cli) or "its model catalog was refused"
        return (f"{cli} is signed in for {owner_user}, but Copilot did not give that account its models ({detail}); "
                "if a Copilot policy refused them, sign in as an account whose policy allows the CLI"
                + (f" ({login})" if login else "") + " or have its organization allow it, and otherwise check the "
                "network and try again")
    if status == "access_unconfirmed":
        return (f"{cli} could not confirm that {owner_user} may use Copilot's models: its model picker did not open "
                "before the probe gave up, so the account is not taken as ready; check that account's Copilot access "
                "and the network, then try again")
    if cli == "claude-sdk":
        return (
            f"{cli} is not ready for {owner_user}; store an Anthropic API key in "
            f"~/.config/switchyard/anthropic-api-credits.key (chmod 600) and ensure "
            f"claude-agent-sdk==0.2.204 is installed in /opt/switchyard/claude-sdk-venv "
            f"(then verify with: {login or 'claude-sdk --check-auth'})"
        )
    if cli == "claude-glm":
        return (
            f"{cli} is not ready for {owner_user}; it needs Claude Code, set up once by that account, and the "
            "endpoint's key in ~/.config/switchyard/glm-<the endpoint's host>.key (chmod 600) "
            f"(see docs/glm-coding-plan.md; this names what is missing: {login or 'claude-glm --check-auth'})"
        )
    return f"{cli} is not logged in for {owner_user}" + (f"; run: {login}" if login else "")


def _owner_home_for_auth(owner_user: str, fallback: Path | None = None) -> Path:
    try:
        return Path(pwd.getpwnam(owner_user).pw_dir)
    except KeyError:
        return fallback or (Path("/home") / owner_user)


#: How long a non-interactive probe of a provider may take before it is treated
#: as a failure rather than waited on.
#:
#: These probes are the one part of the first-run phase nobody can see: stdin is
#: /dev/null, stdout and stderr are captured, and nothing is drawn. Unbounded,
#: that is a launcher that stops dead with no process to look at, no output, and
#: a window whose title has already been handed back -- which is what a fresh
#: test15 and then test16 both showed after the trust steps completed
#: (SYRD-245). A single `-p` prompt that has not answered in three minutes is
#: not going to; an interactive step that legitimately waits on a person is
#: bounded separately and much longer.
OWNER_CLI_PROBE_TIMEOUT_SECONDS = 180.0


#: The exit status recorded for a probe that had to be given up on. 124 is what
#: `timeout(1)` uses, so a reader who has seen one recognises the other.
PROBE_TIMED_OUT_STATUS = 124


def _run_owner_cli_probe(
    *,
    owner_user: str,
    owner_home: Path,
    command: Sequence[str],
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    cwd: Path | None = None,
    timeout_seconds: float = OWNER_CLI_PROBE_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[Any]:
    from scripts import team_launcher as launcher

    args = launcher._owner_command_env_args(owner_user, owner_home, command)
    try:
        return runner(
            args,
            cwd=str(cwd if cwd is not None else owner_home),
            env=launcher._pane_identity_scrubbed_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        # Reported as a failed probe rather than raised: the phase below turns
        # every other probe failure into a named, resumable line, and a
        # traceback here would lose which role and which model it was.
        return subprocess.CompletedProcess(
            args,
            PROBE_TIMED_OUT_STATUS,
            stdout="",
            stderr=(
                f"no answer after {timeout_seconds:g}s; gave up. Run this yourself to see "
                f"what it is waiting for: {shlex.join(str(part) for part in args)}"
            ),
        )
    except TypeError:
        # A caller's runner that predates the bound. Kept working rather than
        # made to accept a keyword it never had, because these probes are
        # driven by several suites' fakes.
        return runner(
            args,
            cwd=str(cwd if cwd is not None else owner_home),
            env=launcher._pane_identity_scrubbed_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        return subprocess.CompletedProcess(args, 127, stdout="", stderr=str(exc))


def _cli_auth_probe_passed(cli: str, proc: subprocess.CompletedProcess[Any]) -> bool:
    if proc.returncode != 0:
        return False
    stdout = str(getattr(proc, "stdout", "") or "")
    stderr = str(getattr(proc, "stderr", "") or "")
    combined = f"{stdout}\n{stderr}".casefold()
    if cli == "claude":
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            return False
        return parsed.get("loggedIn") is True
    if cli == "hermes":
        # PGU-773 measured `hermes auth list` as a false positive: a pooled
        # manual OpenRouter credential appears there while Hermes still reports
        # no resolved API keys and opens `hermes setup`. `config check` reports
        # only environment/config-resolved keys, which is the runnable shape.
        return any(line.strip().startswith("\N{CHECK MARK} ") and "_API_KEY" in line for line in stdout.splitlines())
    if cli in {"agy", "codex"}:
        return "not logged" not in combined and "not authenticated" not in combined
    if cli == "copilot":
        try:
            return json.loads(stdout.strip().splitlines()[-1]).get("state") == "ready"
        except (IndexError, json.JSONDecodeError, AttributeError):
            return False
    return True


def _owner_cli_is_installed(
    cli: str,
    *,
    owner_user: str,
    owner_home: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> bool:
    from scripts import team_launcher as launcher

    command = launcher.FIRST_RUN_AUTH_STATUS_COMMANDS.get(cli)
    if command is None or not command:
        return True
    binary = program_path(command[0])
    proc = _run_owner_cli_probe(
        owner_user=owner_user,
        owner_home=owner_home,
        command=["sh", "-c", f"command -v {shlex.quote(binary)}"],
        runner=runner,
    )
    return proc.returncode == 0


def _cli_auth_status(
    cli: str,
    *,
    owner_user: str,
    owner_home: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> str:
    from scripts import team_launcher as launcher

    command = launcher.FIRST_RUN_AUTH_STATUS_COMMANDS.get(cli)
    if command is None:
        return "authenticated"
    if cli == "copilot":
        from scripts import copilot_runtime

        command = copilot_runtime.screen_status_command(command)
    proc = _run_owner_cli_probe(owner_user=owner_user, owner_home=owner_home,
                                command=[program_path(command[0]), *command[1:]], runner=runner)
    if _cli_auth_probe_passed(cli, proc):
        return "authenticated"
    if cli == "copilot":
        # Signed in and refused its models: the screen also shows the ready
        # input, and this is still not a usable account (SYRD-634 DAT).
        try:
            answer = json.loads(str(getattr(proc, "stdout", "") or "").strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            answer = {}
        if isinstance(answer, dict) and answer.get("state") == "model_access":
            ACCESS_DENIALS[cli] = str(answer.get("detail") or "")
            return "access_denied"
        if isinstance(answer, dict) and answer.get("state") == "model_unconfirmed":
            return "access_unconfirmed"
    if not _owner_cli_is_installed(
        cli,
        owner_user=owner_user,
        owner_home=owner_home,
        runner=runner,
    ):
        return "not_installed"
    return "unauthenticated"


def _claude_account_setup_complete(owner_home: Path) -> bool:
    """Whether Claude's own first run has been completed for this account.

    Credentials and setup are separate: the live testing tenant held a valid
    `.claude/.credentials.json` beside a `.claude.json` carrying an
    `oauthAccount` and neither `hasCompletedOnboarding` nor a `theme`, and every
    pane opened the theme flow instead of a prompt (SYRD-191).

    Completion is now `hasCompletedOnboarding` alone; a `theme` is
    deliberately no longer accepted as a second signal. Measured on Claude Code v2.1.270: answering
    the theme prompt writes neither key, during the session or after it, and a
    genuinely onboarded account carries no top-level `theme` at all. So the
    fallback could never be the thing that reported success -- and had some
    path written a theme mid-flow it would have reported success early, which
    is the same class of defect as reading an unanswered menu as a finished
    prompt. It cost nothing to keep and could only ever be wrong (SYRD-221).
    """
    from scripts import team_launcher as launcher

    config = launcher._read_json_object(owner_home / ".claude.json")
    if not config:
        return False
    return config.get("hasCompletedOnboarding") is True


def _provider_account_setup_complete(cli: str, *, owner_home: Path) -> bool:
    if cli == "claude":
        return _claude_account_setup_complete(owner_home)
    return True
