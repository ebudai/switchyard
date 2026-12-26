"""The command line a role's agent CLI is started with.

Each supported runtime (Claude, Codex, Hermes, agy, Copilot) spells the same intents
differently. This module holds those per-CLI adapter tables:
- unattended/approval flags (`YOLO_ARGS_BY_CLI`);
- startup arguments;
- how a reasoning effort is passed (`EFFORT_STYLE_BY_CLI`). For Codex that is
  the TOML override `-c model_reasoning_effort="<level>"`, which the pane
  turns into the form its installed Codex takes (`ticket_board/codex_effort.py`,
  SYRD-1147); Hermes takes none
  on its command line, only in its home's config.yaml (SYRD-546);
- the model flag and resume conventions `_role_from_json` defaults a role to.

It also builds a role's arguments from those tables, and the whole pane
command (`cli_command_for_role`): environment, PATH, resume and the CLI's own
arguments.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-290). `team_launcher`
imports this module at its top and still exports every name callers read there.
This module never imports `team_launcher` at its top. Launcher facilities
(`_command_name`, `role_runtime_binding`, `session_id_for_role`,
`hermes_home_for_role`, the env/PATH helpers) are read from
`scripts.team_launcher` when a function runs, so patches there still reach them.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from scripts.team_launcher import RoleConfig


YOLO_ARGS_BY_CLI = {
    "agy": ["--dangerously-skip-permissions"],
    "claude": ["--dangerously-skip-permissions"],
    "claude-sdk": ["--dangerously-skip-permissions"],
    "claude-glm": ["--dangerously-skip-permissions"],
    "codex": ["--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust"],
    "hermes": ["--yolo"],
    # Copilot 1.0.101: "--allow-all  Enable all permissions (equivalent to
    # --allow-all-tools --allow-all-paths --allow-all-urls)".
    "copilot": ["--allow-all"],
}


STARTUP_ARGS_BY_CLI = {
    "hermes": ["--accept-hooks", "--pass-session-id"],
}


EFFORT_STYLE_BY_CLI = {
    "agy": None,
    "claude": "flag",
    "claude-sdk": "flag",
    "claude-glm": "flag",
    "codex": "config",
    # Hermes has no effort flag; its effort is `agent.reasoning_effort` in the
    # role's own HERMES_HOME (`scripts/hermes_role_config.py`, SYRD-546).
    "hermes": "home",
    # Copilot takes --reasoning-effort, with levels that vary by version: the
    # installed binary's own --help decides (scripts/copilot_runtime.py).
    "copilot": "installed",
}


DEFAULT_MODEL_ARG_BY_CLI = {
    "hermes": "-m",
}


DEFAULT_RESUME_MODE_BY_CLI = {
    "agy": "flag",
    "claude": "flag",
    "claude-sdk": "flag",
    "claude-glm": "flag",
    "codex": "subcommand",
    "hermes": "flag",
    "copilot": "flag",
}


DEFAULT_RESUME_FLAG_BY_CLI = {
    "agy": "--conversation",
    "claude": "--resume",
    "claude-sdk": "--resume",
    "claude-glm": "--resume",
    "hermes": "--resume",
    # `copilot --resume <id>` reopens that session and exits with "Error: No
    # session, task, or name matched" when it has none (measured, 1.0.101).
    "copilot": "--resume",
}


DEFAULT_RESUME_SUBCOMMAND_BY_CLI = {
    "codex": "resume",
}


def yolo_args_for_role(role: RoleConfig) -> list[str]:
    from scripts import team_launcher as launcher

    if not role.yolo:
        return []
    cli_name = launcher._command_name(role.cli[0])
    flags = YOLO_ARGS_BY_CLI.get(cli_name)
    if flags is None:
        raise SystemExit(f"role {role.role} uses unsupported yolo cli {cli_name!r}")
    return [flag for flag in flags if flag not in role.extra_args]


def startup_args_for_role(role: RoleConfig) -> list[str]:
    from scripts import team_launcher as launcher

    cli_name = launcher._command_name(role.cli[0])
    flags = STARTUP_ARGS_BY_CLI.get(cli_name, [])
    return [flag for flag in flags if flag not in role.extra_args]


def effort_args_for_role(role: RoleConfig, *, path: str | None = None, owner: str = "") -> list[str]:
    from scripts import team_launcher as launcher

    if not role.effort:
        return []
    cli_name = launcher._command_name(role.cli[0])
    style = EFFORT_STYLE_BY_CLI.get(cli_name)
    if style == "installed":
        from scripts import copilot_runtime

        args, why = copilot_runtime.effort_args(
            role.effort, copilot_runtime.installed_capabilities(
                role.cli[0], env={"PATH": path or os.environ.get("PATH", "")}, owner=owner))
        if why:
            print(f"team-launcher: {role.role}: {why}", file=sys.stderr)
        return args
    if style == "flag":
        return ["--effort", role.effort]
    if style == "config":
        # Codex's setting is `model_reasoning_effort`; its `-c` value is TOML,
        # so the level is a quoted string. The bare `reasoning_effort` this
        # used to emit is not a setting: Codex 0.156.1 answers
        # "session-flags: `reasoning_effort` is ignored." and runs at its
        # default, measured from its own session header (SYRD-277). A role's
        # extra_args come after this and Codex applies the last `-c` of a key,
        # so an explicit override there still wins.
        return ["-c", f'model_reasoning_effort="{role.effort}"']
    if style == "home":
        # `--reasoning <effort>` made Hermes 0.15.2 exit 2 at launch: it read
        # the level as a subcommand (SYRD-546). The effort is set where the
        # role's home is prepared, and nothing is passed here.
        return []
    if style is None and cli_name in EFFORT_STYLE_BY_CLI:
        return []
    raise SystemExit(f"role {role.role} uses unsupported effort cli {cli_name!r}")


def codex_exec_effort_args(role: RoleConfig, exec_help: str) -> list[str]:
    """The effort arguments for `codex exec`, from that Codex's own `codex exec --help`.

    codex-cli 0.180.0 calls `-c model_reasoning_effort=...` deprecated and gives
    `exec` an `--effort` flag. The interactive `codex` a pane runs has no such
    flag and refuses it; a pane decides for itself, from that program's own
    help (`ticket_board/codex_effort.py`, SYRD-1147). Empty or
    unrecognised help keeps the `-c` form, which every Codex reads.
    """
    if role.effort and re.search(r"^\s+--effort <", exec_help, re.MULTILINE):
        return ["--effort", role.effort]
    return effort_args_for_role(role)


def model_args_for_role(role: RoleConfig, *, path: str | None = None, owner: str = "") -> list[str]:
    """The role's model flag; for Copilot, only when its installed --help is read and lists --model."""
    from scripts import team_launcher as launcher

    if not role.model:
        return []
    if EFFORT_STYLE_BY_CLI.get(launcher._command_name(role.cli[0])) == "installed":
        from scripts import copilot_runtime

        args, why = copilot_runtime.model_args(role.model, role.model_arg, copilot_runtime.installed_capabilities(
            role.cli[0], env={"PATH": path or os.environ.get("PATH", "")}, owner=owner))
        if why:
            print(f"team-launcher: {role.role}: {why}", file=sys.stderr)
        return args
    return [role.model_arg, role.model]


def started_model(role: RoleConfig) -> str:
    """The model the role's pane command asks for: its own, unless an argument of its own names another."""
    model, words = str(role.model or ""), [*role.cli[1:], *role.extra_args]
    for index, word in enumerate(words):
        following = words[index + 1] if index + 1 < len(words) else ""
        if word in {"--model", "-m"}:
            model = following
        elif word.startswith("--model="):
            model = word[len("--model="):]
        elif word in {"-c", "--config"} and following.startswith("model="):
            model = following[len("model="):].strip("\"'")
    return model


def _resume_args_for_role(role: RoleConfig, session_id: str) -> list[str]:
    if not session_id:
        return []
    if role.resume_mode == "flag":
        return [role.resume_flag, session_id]
    if role.resume_mode == "subcommand":
        return [role.resume_subcommand, session_id]
    raise SystemExit(f"role {role.role} uses unsupported resume_mode {role.resume_mode!r}")


def hermes_env_for_role(role: RoleConfig, *, session_dir: Path) -> dict[str, str]:
    from scripts import team_launcher as launcher

    if not launcher._uses_hermes(role):
        return {}
    return {"HERMES_HOME": str(launcher.hermes_home_for_role(role, session_dir=session_dir))}


#: What a Copilot pane with its own COPILOT_HOME runs before Copilot itself, as
#: the account the pane runs as. Copilot reads hooks and personal skills only
#: from that root (measured on 1.0.101), and a role can be given one after its
#: account was provisioned, so the pane puts Switchyard's Copilot hook file and
#: the board skills there itself, from the tenant's staged tooling, writing
#: nothing else. A failure is said and the pane still starts (SYRD-634).
COPILOT_ROOT_PRESTART = (
    '"$1" install-copilot --home "$HOME" --bin-path "$HOME/.local/bin/ticket-board-pane-idle-hook" '
    '--copilot-home "$3" >/dev/null || echo "switchyard: could not put Copilot hooks in $3" >&2; '
    '"$2" install --home "$HOME" --copilot-home "$3" --copilot-only >/dev/null '
    '|| echo "switchyard: could not put the board skills in $3" >&2; shift 3; exec "$@"'
)


def copilot_root_prestart(role: RoleConfig, command: list[str], project: str) -> list[str]:
    """`command`, preceded by preparing the role's own COPILOT_HOME when it sets one; otherwise `command` unchanged."""
    from scripts import team_launcher as launcher

    if not project or launcher._command_name(role.cli[0]) != "copilot" or not str(role.env.get("COPILOT_HOME") or "").strip():
        return command
    from scripts import copilot_runtime

    staged = Path(launcher.role_tooling_staging_dir(project))
    root = copilot_runtime.copilot_home(Path(role.workdir), role.env, role.workdir)
    return ["sh", "-c", COPILOT_ROOT_PRESTART, "switchyard-copilot-root", str(staged / "ticket-board-install-pane-hooks"),
            str(staged / "switchyard-board-skill"), str(root), *command]


def role_registers_runtime(role: RoleConfig) -> bool:
    """Whether this role's pane registers its runtime with the board before its CLI starts.

    Only a process-authority board takes registrations: the pane runs
    `ticket-board-register-runtime`, which refuses -- and the pane exits --
    while another live process holds the role. Anything that replaces such a
    pane has to respect that rule (SYRD-559), so it asks the same question the
    pane's command line is built from.
    """
    socket_path = str(role.env.get("TICKET_BOARD_SOCKET") or "").strip()
    return bool(socket_path) and str(role.env.get("TICKET_BOARD_PROCESS_AUTHORITY") or "") == "1"


def pane_path(role: RoleConfig, bin_user: str, base: str, *, user_bin_dirs: list[str] | None = None) -> str:
    """The PATH a role's pane searches for its CLI, which it names bare and looks up there (SYRD-998): the staged
    board clients and `bin_user`'s own bin directories ahead of the role's own PATH, else `base`. The project VM
    move asks with it whether the side it goes to has that CLI, so its probe and the start agree."""
    from scripts import team_launcher as launcher

    dirs = list(launcher.default_user_bin_dirs(bin_user) if user_bin_dirs is None else user_bin_dirs)
    # A role that runs as its own account cannot traverse the owner's home, so
    # the board clients it needs are the staged, root-owned copies (SYRD-45).
    staged_project = str(role.env.get("TICKET_BOARD_PROJECT") or "").strip()
    if staged_project and bin_user:
        dirs.insert(0, f"/usr/local/lib/switchyard/{staged_project}")
    configured_directorctl = str(role.env.get("TICKET_BOARD_DIRECTORCTL") or "").strip()
    if configured_directorctl:
        directorctl_path = Path(configured_directorctl).expanduser()
        if not directorctl_path.is_absolute():
            raise SystemExit(
                f"team-launcher: TICKET_BOARD_DIRECTORCTL must be absolute for {role.role}: "
                f"{configured_directorctl}"
            )
        dirs.insert(0, str(directorctl_path.parent))
    return launcher._prepend_paths(str(role.env.get("PATH") or "") or base, dirs)


#: Claude Code's own switch for its refusal fallback (in its binary, 2.1.318; SYRD-672).
CLAUDE_REFUSAL_FALLBACK_ENV = "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK"
#: Claude Code's own switch for agent view (`claude agents`, `--bg`, `/background`, `←`, on-demand daemon; 2.1.346; SYRD-1024).
CLAUDE_AGENT_VIEW_DISABLE_ENV = "CLAUDE_CODE_DISABLE_AGENT_VIEW"


def claude_settings_files(home: Path, workdir: Path) -> tuple[Path, ...]:
    """Every settings file whose `env` a Claude Code started in `workdir` may apply over its own environment (measured,
    2.1.354): the account's, the project's, and the `settings.local.json` of the checkout a git worktree belongs to."""
    local = [workdir]
    for root in (workdir, *workdir.parents):
        marker = root / ".git"
        if not marker.exists():
            continue
        local.append(root)
        try:
            git_dir = root / marker.read_text(encoding="utf-8").removeprefix("gitdir:").strip()
            common = (git_dir / (git_dir / "commondir").read_text(encoding="utf-8").strip()).resolve()
            local.append(common.parent if common.name == ".git" else common)
        except (OSError, ValueError):
            pass  # not a worktree
        break
    return tuple(dict.fromkeys((
        home / ".claude/settings.json", workdir / ".claude/settings.json",
        *(folder / ".claude/settings.local.json" for folder in local))))


def refuse_zai_settings(role: RoleConfig, session_dir: Path) -> None:
    """A `claude` or `claude-sdk` role never starts on settings that send it to z.ai, which z.ai's own setup script writes
    into the account's `~/.claude/settings.json` (SYRD-1081): it would spend the other plan under this role's name."""
    from scripts import provider_resume, team_launcher as launcher
    from scripts.ticket_board import zai_plan

    home = provider_resume._home_from_session_dir(session_dir)
    for path in claude_settings_files(home, Path(role.workdir).expanduser()):
        env = launcher._read_json_object(path).get("env")
        if isinstance(env, dict) and zai_plan.points_at_zai(env.get("ANTHROPIC_BASE_URL")):
            raise ValueError(
                f"role {role.role}: {path} sends Claude Code to z.ai (env.ANTHROPIC_BASE_URL); remove z.ai's settings "
                "from it. A role on GLM uses the runtime claude-glm, which keeps its own settings"
            )


def cli_command_for_role(
    role: RoleConfig,
    *,
    session_dir: Path,
    pane_state_dir: Path | None = None,
    resume: bool = False,
    bin_user: str = "",
) -> list[str]:
    from scripts import team_launcher as launcher

    session_id = launcher.session_id_for_role(role, session_dir) if resume else ""
    if session_id and launcher._uses_fresh_session_per_ticket(role):
        session_id = ""
    env = {
        **role.env,
        "TICKET_BOARD_PANE_TARGET": role.target,
        "TICKET_BOARD_PANE_SESSION_DIR": str(session_dir.expanduser()),
    }
    env.update(hermes_env_for_role(role, session_dir=session_dir))
    cli_name = launcher._command_name(role.cli[0])
    if cli_name == "agy":
        # SYRD-1067: set on the command itself, so it wins over a value the tmux server or a shell file carries.
        from scripts import agy_compaction

        env[agy_compaction.ENV] = agy_compaction.launch_value(role)
    from scripts.ticket_board import api_credits, model_policy

    # SYRD-1092: a start is refused only on a project root records as commercial; one that records nothing keeps
    # running what it was configured with, and `switchyard status` names it.
    policy = model_policy.read_policy(str(env.get("TICKET_BOARD_PROJECT") or ""))
    hermes_only: tuple[str, ...] = ()
    if policy.declared:
        from scripts import training_accounts

        own_path = pane_path(role, bin_user, launcher.default_pane_base_path(bin_user))
        role_accounts = training_accounts.of_role(None, role, session_dir=session_dir, path=own_path, owner=bin_user)
        refused = model_policy.refusal(
            policy, cli_name, started_model(role), local=getattr(role, "hermes_local", None) is not None,
            accounts=role_accounts, held=True, endpoint=str(env.get("SWITCHYARD_GLM_ENDPOINT") or ""))
        if refused:
            raise SystemExit(f"switchyard: {role.role} is not started: {refused}")
        if cli_name == "hermes" and policy.commercial and getattr(role, "hermes_local", None) is None:
            for account in role_accounts():
                if account.only_hosts:
                    hermes_only = account.only_hosts
                    break
    role_billing = str(role.env.get(api_credits.ROLE_BILLING_ENV) or "").strip().lower()
    if cli_name in ("claude", "claude-sdk"):
        refuse_zai_settings(role, session_dir)
    if cli_name == "claude":
        if role_billing == api_credits.API_CREDITS_BILLING:
            raise ValueError(
                f"role {role.role}: claude CLI cannot use api_credits billing "
                "(monthly API credits do not cover Claude Code)"
            )
        for forbidden in api_credits.CLAUDE_FORBIDDEN_API_ENV_KEYS:
            if forbidden in role.env and str(role.env.get(forbidden) or "").strip():
                raise ValueError(
                    f"role {role.role}: refusing to pass {forbidden} to a claude CLI pane "
                    "(Claude Code must bill the User's plan, never the API organization)"
                )
            env.pop(forbidden, None)
        env.pop(api_credits.ROLE_BILLING_ENV, None)
        # SYRD-672: Claude Code re-sends a refused request to another model on the same account unless told not to;
        # a safety refusal is a circuit breaker, so nothing is ever sent again from the refusing pane by itself.
        env[CLAUDE_REFUSAL_FALLBACK_ENV] = "1"
        # SYRD-1024: pressing Left on an empty prompt moves a Claude Code session to the background under
        # `claude daemon run --origin transient` and leaves the pane in Agent View while its hook reads idle.
        env[CLAUDE_AGENT_VIEW_DISABLE_ENV] = "1"
    if pane_state_dir is not None:
        env["TICKET_BOARD_PANE_STATE_DIR"] = str(pane_state_dir.expanduser())
    if session_id:
        env["TICKET_BOARD_PANE_SESSION_ID"] = session_id
    if session_id:
        from scripts.fresh_start_note import resuming

        resuming(role, session_dir)  # SYRD-950: an earlier start's fresh-start note is not about this one
    if role.target.startswith("pgu-"):
        env.setdefault("PGU_PANE_TARGET", role.target)
        env.setdefault("PGU_TICKET_BOARD_PANE_SESSION_DIR", str(session_dir.expanduser()))
        if pane_state_dir is not None:
            env.setdefault("PGU_TICKET_BOARD_PANE_STATE_DIR", str(pane_state_dir.expanduser()))
        if session_id:
            env.setdefault("PGU_PANE_SESSION_ID", session_id)
    env["PATH"] = pane_path(role, bin_user, launcher.default_pane_base_path(bin_user))
    configured_directorctl = str(role.env.get("TICKET_BOARD_DIRECTORCTL") or "").strip()
    runtime_registrar = "ticket-board-register-runtime"
    if configured_directorctl:
        runtime_registrar = str(Path(configured_directorctl).expanduser().parent / "ticket-board-register-runtime")
    command = [*role.cli, *_resume_args_for_role(role, session_id)]
    command.extend(model_args_for_role(role, path=env["PATH"], owner=bin_user))
    installed = EFFORT_STYLE_BY_CLI.get(launcher._command_name(role.cli[0])) == "installed"
    command.extend(effort_args_for_role(role, path=env["PATH"], owner=bin_user) if installed else effort_args_for_role(role))
    command.extend(yolo_args_for_role(role))
    command.extend(startup_args_for_role(role))
    command.extend(role.extra_args)
    command = copilot_root_prestart(role, command, str(env.get("TICKET_BOARD_PROJECT") or "").strip())
    local = getattr(role, "hermes_local", None)
    from scripts import hermes_openrouter, provider_resume

    free = hermes_openrouter.is_free_role(role, provider_resume.hermes_shared_home_for_session_dir(session_dir))
    if local is not None or free:
        from scripts import hermes_local_profile
    if local is not None:
        # SYRD-692: Hermes starts only once its local endpoint serves exactly the declared model, with no hosted key.
        command = hermes_local_profile.pane_command(role.role, local, command)
    elif free:
        # SYRD-1091: Hermes starts beside the proxy that holds the key and forwards only this free model.
        command = hermes_openrouter.pane_command(role.role, started_model(role).strip(), command)
    elif cli_name == "hermes" and policy.declared and policy.commercial:
        # SYRD-1097, SYRD-1180: every OpenRouter request of a commercial project excludes providers that collect data
        # and limits onward routing to allowed hosts.
        from scripts import hermes_data_policy

        command = hermes_data_policy.pane_command(role.role, command, only=hermes_only)
    elif api_credits.is_api_credits_role(cli_name, role_billing):
        # SYRD-1032: Load ANTHROPIC_API_KEY from the tenant-uid-only key file at process start so it
        # reaches only this API-billed role's process and never appears in argv, tmux commands, or logs.
        command = api_credits.api_credits_exec_command(command)
    elif cli_name == "codex":
        # SYRD-1147: the pane, as its own account, gives Codex the effort in the form that Codex takes.
        from scripts.ticket_board import codex_effort

        command = codex_effort.pane_command(role.target, command)
    claude_unset = api_credits.CLAUDE_FORBIDDEN_API_ENV_KEYS if cli_name == "claude" else ()
    env_prefix = [
        "env",
        *launcher._env_unset_prefix(
            (*launcher.PANE_TARGET_ENV_KEYS, *launcher.PRESENTATION_HANDOFF_ENV_KEYS, *role.unset_env,
             *claude_unset,
             *(hermes_local_profile.unset_keys() if local is not None or free else ()))
        ),
        *launcher._env_prefix(env),
    ]
    socket_path = str(role.env.get("TICKET_BOARD_SOCKET") or "").strip()
    if role_registers_runtime(role):
        runtime, target = launcher.role_runtime_binding(role)
        return [
            *env_prefix,
            runtime_registrar,
            "--socket", socket_path,
            "--role", role.role,
            "--runtime", runtime,
            "--target", target,
            "--worktree", role.workdir,
            "--session-dir", str(session_dir.expanduser()),
            "--",
            *command,
        ]
    return [*env_prefix, *command]
