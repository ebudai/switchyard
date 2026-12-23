"""Start the installed Claude Code on the role's GLM endpoint, apart from the account's own Claude login (SYRD-1081).

`claude-glm [claude arguments]` checks the declared endpoint and its key, starts `ticket_board/zai_proxy.py` in a child
process, and then becomes `claude` by exec. The order matters: a pane's hooks, its registration and the board's child-work reading all
take the pane's root process for the provider, so the CLI has to be that process and the proxy its helper.

What keeps the two plans apart:

* the key is read in the proxy process alone; `claude` gets a token that only its own connections can use;
* `CLAUDE_CONFIG_DIR` is `~/.claude-glm`, which holds no login. Skills, memory and transcripts are links into
  `~/.claude`, so resume, `/clear` and token usage read the files they always did. The settings are copied at every
  start without anything that chooses a model, an endpoint or a credential;
* every `ANTHROPIC_*` and provider switch inherited from outside is dropped before the pane's own are set.

With anything missing it says so and exits: it never falls back to the account's login.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

sys.dont_write_bytecode = True

try:
    from scripts.ticket_board import api_credits, zai_plan, zai_proxy
except ImportError:
    from ticket_board import api_credits, zai_plan, zai_proxy

CONFIG_DIR_NAME = ".claude-glm"
#: GLM-5.4's context (docs.z.ai): Claude Code takes it for a model it does not know from the `[1m]` name and these.
CONTEXT_TOKENS = 1_000_000
CONTEXT_SUFFIX = "[1m]"

#: Shared with the account's own Claude Code: `projects` holds transcripts and memory.
LINKED = ("projects", "skills", "CLAUDE.md", "agents", "commands", "keybindings.json")
REQUIRED_LINKS = ("projects", "skills")

#: Settings that choose an endpoint, a credential or a model, or fetch plugins: never carried into a GLM pane.
DROPPED_SETTINGS = frozenset({
    "env", "model", "modelSettings", "modelOverrides", "availableModels", "advisorModel", "fallbackModel",
    "effortLevel", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh", "otelHeadersHelper",
    "forceLoginMethod", "forceLoginOrgUUID", "enabledPlugins", "extraKnownMarketplaces",
})
#: What the account's own first run and folder trust recorded in ~/.claude.json, and nothing about its login.
CARRIED_STATE = ("hasCompletedOnboarding", "lastOnboardingVersion", "theme", "bypassPermissionsModeAccepted")
CARRIED_PROJECT_STATE = ("hasTrustDialogAccepted", "hasCompletedProjectOnboarding")

#: Each sends Claude Code to another service than ANTHROPIC_BASE_URL's when it is set.
OTHER_SERVICES = (
    *(f"CLAUDE_CODE_USE_{name}" for name in (
        "BEDROCK", "VERTEX", "FOUNDRY", "MANTLE", "GATEWAY", "ANTHROPIC_AWS", "ANTHROPIC_GOOGLE_CLOUD")),
    "ANTHROPIC_UNIX_SOCKET",
)
DROPPED_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_OAUTH_", "AWS_BEARER_TOKEN")
DROPPED_ENV = frozenset({"CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH"})

PR_SET_PDEATHSIG = 1
PR_SET_DUMPABLE = 4


class LaunchError(RuntimeError):
    """Why this pane may not start. Never holds key material."""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise


def config_dir(home: Path) -> Path:
    return home / CONFIG_DIR_NAME


def pane_settings(settings: Mapping[str, Any], key_file: Path) -> dict[str, Any]:
    """The account's settings as a GLM pane has them: its hooks and preferences, and the key file closed to its tools."""
    kept = {key: value for key, value in settings.items() if key not in DROPPED_SETTINGS}
    permissions = dict(kept["permissions"]) if isinstance(kept.get("permissions"), dict) else {}
    denied = list(permissions["deny"]) if isinstance(permissions.get("deny"), list) else []
    # A leading `//` is an absolute path in a permission rule. A deny rule holds in bypass mode too.
    keys = f"/{key_file.parent}/*.key"
    rules = (f"Read({keys})", f"Edit({keys})", f"Bash(*{key_file.name}*)")
    denied += [rule for rule in rules if rule not in denied]
    kept["permissions"] = {**permissions, "deny": denied}
    return kept


def pane_state(existing: Mapping[str, Any], account: Mapping[str, Any]) -> dict[str, Any]:
    """`.claude.json` for the pane's own directory: what it holds, plus the account's first run and folder trust."""
    merged = {key: value for key, value in existing.items() if key != "oauthAccount"}
    merged.update({key: account[key] for key in CARRIED_STATE if key in account})
    projects = dict(merged["projects"]) if isinstance(merged.get("projects"), dict) else {}
    for path, entry in (account.get("projects") or {}).items() if isinstance(account.get("projects"), dict) else ():
        carried = {key: entry[key] for key in CARRIED_PROJECT_STATE if entry.get(key) is True} if isinstance(entry, dict) else {}
        if carried:
            own = projects.get(path)
            projects[path] = {**(own if isinstance(own, dict) else {}), **carried}
    merged["projects"] = projects
    return merged


def prepare_config_dir(home: Path, key_file: Path) -> Path:
    """`~/.claude-glm`, ready to start from; LaunchError when it cannot be kept apart."""
    shared, own = home / ".claude", config_dir(home)
    account = _read_json(home / ".claude.json")
    own.mkdir(mode=0o700, exist_ok=True)
    if own.is_symlink() or own.stat().st_uid != os.geteuid():
        raise LaunchError(f"{own} must be a real directory of this account")
    own.chmod(0o700)
    if (own / ".credentials.json").exists():
        raise LaunchError(f"{own / '.credentials.json'} is a Claude login; a GLM role must not have one: remove it")
    for name in LINKED:
        source, link = shared / name, own / name
        if name in REQUIRED_LINKS:
            source.mkdir(parents=True, exist_ok=True)
        if link.is_symlink():
            if os.readlink(link) == str(source):
                continue
            link.unlink()
        elif link.exists():
            if name in REQUIRED_LINKS:
                raise LaunchError(f"{link} is not the link to {source} this runtime makes; move it away")
            continue
        if source.exists():
            link.symlink_to(source)
    _write_json(own / "settings.json", pane_settings(_read_json(shared / "settings.json"), key_file))
    _write_json(own / ".claude.json", pane_state(_read_json(own / ".claude.json"), account))
    return own


def claude_arguments(arguments: Sequence[str]) -> tuple[list[str], str]:
    """`(arguments, model)`: the role's declared model, spelled as Claude Code needs it for the full context; LaunchError
    without one, or for another vendor's, or for settings of the role's own (see `pinned_settings`)."""
    out, index, named = [], 0, ""
    words = list(arguments)
    if any(word.split("=", 1)[0] == "--settings" for word in words):
        raise LaunchError("--settings is this runtime's own, which keeps the pane on its endpoint; remove it from the role")
    while index < len(words):
        word = words[index]
        if word == "--model" and index + 1 < len(words):
            named = _context_model(words[index + 1])
            out += ["--model", named]
            index += 2
            continue
        if word.startswith("--model="):
            named = _context_model(word.split("=", 1)[1])
            word = f"--model={named}"
        out.append(word)
        index += 1
    if not named:
        raise LaunchError("the role declares no model")
    return out, named


def _context_model(model: str) -> str:
    if not zai_plan.is_glm_model(model):
        raise LaunchError(f"claude-glm runs only GLM models, not {model!r}")
    return model.removesuffix(CONTEXT_SUFFIX) + CONTEXT_SUFFIX


def pinned_environment(environ: Mapping[str, str], *, own_config: Path, port: int, model: str) -> dict[str, str]:
    """What keeps a pane on its endpoint and model. Nothing in it is secret."""
    kept = (environ.get("NO_PROXY") or environ.get("no_proxy") or "").split(",")
    no_proxy = ",".join(dict.fromkeys(filter(None, [*kept, "127.0.0.1"])))
    return {
        zai_plan.PANE_ENV: "1",
        "CLAUDE_CONFIG_DIR": str(own_config),
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
        # Every name Claude Code has for a model, its background requests' included.
        **{f"ANTHROPIC_DEFAULT_{tier}_MODEL": model for tier in ("HAIKU", "SONNET", "OPUS", "FABLE")},
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(CONTEXT_TOKENS),
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(CONTEXT_TOKENS),
        "CLAUDE_CODE_SIMPLE_SYSTEM_PROMPT": "0",
        "API_TIMEOUT_MS": "3000000",
        # Claude Code sends nothing of its own but the model's requests.
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_LOGIN_COMMAND": "1",
        "DISABLE_LOGOUT_COMMAND": "1",
        # As for a `claude` role: `role_command.cli_command_for_role`.
        "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",
        "CLAUDE_CODE_DISABLE_AGENT_VIEW": "1",
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }


def pane_environment(environ: Mapping[str, str], *, pinned: Mapping[str, str], token: str) -> dict[str, str]:
    env = {key: value for key, value in environ.items()
           if not key.startswith(DROPPED_ENV_PREFIXES) and key not in DROPPED_ENV}
    return {**env, **pinned, "ANTHROPIC_AUTH_TOKEN": token}


def pinned_settings(pinned: Mapping[str, str]) -> str:
    """The value of `--settings`. Claude Code applies the `env` of the project's settings files over the environment it was
    started with: the worktree's own, and the main checkout's `settings.local.json` too (measured, 2.1.354). Only
    `--settings` outranks them. The token is left out: a file that replaces it gets nothing from the proxy."""
    return json.dumps({
        "env": {**dict.fromkeys(OTHER_SERVICES, ""), **pinned},
        "skipWebFetchPreflight": True,  # WebFetch asks api.anthropic.com about each host first
    }, sort_keys=True)


def _prctl(option: int, value: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(option, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), f"prctl {option}")


def _serve(owner_pid: int, key_file: Path, upstream: str, model: str, report: int) -> None:
    """The proxy process: reads the key, says its port and token once, and lives exactly as long as the pane's CLI."""
    try:
        for signum in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)  # the terminal's keys are the CLI's
        _prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
        _prctl(PR_SET_DUMPABLE, 0)  # no other process of this account reads its memory
        if os.getppid() != owner_pid:
            return
        proxy = zai_proxy.ZaiProxy(key=zai_plan.read_key(key_file), upstream=upstream, owner_pid=owner_pid, model=model)
        proxy.start()
        answer = {"port": proxy.port, "token": proxy.proxy_token}
    except (api_credits.CredentialError, OSError, ValueError) as exc:
        answer = {"error": str(exc)}
    null = os.open(os.devnull, os.O_RDWR)
    for stream in (0, 1, 2):
        os.dup2(null, stream)
    os.write(report, json.dumps(answer).encode("utf-8"))
    os.close(report)
    while "port" in answer:
        signal.pause()


def start_proxy(key_file: Path, upstream: str, model: str) -> tuple[int, str]:
    """`(port, token)` of a proxy that serves this process and ends with it."""
    owner = os.getpid()
    read_end, write_end = os.pipe()
    if os.fork() == 0:
        try:
            os.close(read_end)
            _serve(owner, key_file, upstream, model, write_end)
        finally:
            os._exit(1)
    os.close(write_end)
    with os.fdopen(read_end, "rb") as pipe:
        raw = pipe.read()
    answer = json.loads(raw) if raw else {"error": "the proxy did not start"}
    if "error" in answer:
        raise LaunchError(answer["error"])
    return int(answer["port"]), str(answer["token"])


def check_account(environ: Mapping[str, str]) -> str:
    """The installed `claude`, for an account that has been through its first run."""
    claude = shutil.which("claude", path=environ.get("PATH"))
    if claude is None:
        raise LaunchError("Claude Code (`claude`) is not on this role's PATH")
    if _read_json(Path.home() / ".claude.json").get("hasCompletedOnboarding") is not True:
        raise LaunchError("this account has not finished Claude Code's own first run; run `claude` once as this account")
    return claude


def check(environ: Mapping[str, str]) -> tuple[str, Path, str]:
    """`(claude, key file, endpoint)` a start needs; LaunchError for the first that is missing or unsafe."""
    try:
        upstream = zai_plan.endpoint(environ)
        key_file = zai_plan.key_path(upstream)
        zai_plan.read_key(key_file)
    except (api_credits.CredentialError, ValueError) as exc:
        raise LaunchError(str(exc)) from None
    return check_account(environ), key_file, upstream


def check_auth(environ: Mapping[str, str], url: str) -> str:
    """What `--check-auth [ENDPOINT]` says when all is well. The launcher asks for an account before any role is on GLM,
    with no endpoint to name: then every key the account has must be usable, and there must be one."""
    if url or environ.get(zai_plan.ENDPOINT_ENV):
        _claude, key_file, upstream = check({**environ, **({zai_plan.ENDPOINT_ENV: url} if url else {})})
        return f"claude-glm: ready for {upstream} ({key_file}; the key itself is not tried)"
    check_account(environ)
    folder = Path.home() / zai_plan.KEY_DIR
    keys = sorted(folder.glob("glm-*.key"))
    if not keys:
        raise LaunchError(f"no GLM key in {folder}: it belongs in glm-<the endpoint's host>.key")
    try:
        for key_file in keys:
            zai_plan.read_key(key_file)
    except api_credits.CredentialError as exc:
        raise LaunchError(str(exc)) from None
    return f"claude-glm: ready ({', '.join(k.name for k in keys)}; the keys themselves are not tried)"


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        if arguments[:1] == ["--check-auth"]:
            print(check_auth(os.environ, "".join(arguments[1:2])))
            return 0
        claude, key_file, upstream = check(os.environ)
        words, model = claude_arguments(arguments)
        own_config = prepare_config_dir(Path.home(), key_file)
        port, token = start_proxy(key_file, upstream, model.removesuffix(CONTEXT_SUFFIX))
    except (LaunchError, OSError) as exc:
        print(f"claude-glm: not started: {exc}", file=sys.stderr)
        return 1
    pinned = pinned_environment(os.environ, own_config=own_config, port=port, model=model)
    os.execve(claude, [claude, *words, "--settings", pinned_settings(pinned)], pane_environment(os.environ, pinned=pinned, token=token))
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
