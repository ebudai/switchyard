"""A Hermes role on a free OpenRouter model: nothing it runs can reach a model that costs money (SYRD-1091).

A role is one when its runtime is Hermes, its declared model's id ends in `:free`, and Hermes's shared `config.yaml`
does not choose another provider than OpenRouter (`is_free_role`). Hermes left to itself is not enough: a helper task
set to `auto` (titles, compression, vision, ...) picks a paid OpenRouter model of its own (`agent/auxiliary_client.py`,
0.15.2), and so may a tool, a fallback or `/model`. So

* **the role's home** gets a private `config.yaml`, as a local role's does (`hermes_local_profile`): the main agent,
  subagents and every helper task on one address and the declared model, no fallback, and no credential. The shared
  `.env` and `auth.json` are not linked in;
* **the address** is a loopback proxy started beside Hermes (`ticket_board/openrouter_proxy.py`). It alone reads the
  key, and forwards only the declared model. It also waits out short limits and records the others for the board.

The pane runs this file (`pane`), which checks all of that and then becomes Hermes by exec. With no key, a hosted key
in the home, or a config that is not this one's, it says so and exits: nothing falls back to the hosted setup.

`validate-models` asks the model its question through the same proxy (`probe`), in a home made for the question.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

if __name__ == "__main__":  # the pane runs it as `python3 -I`, which leaves this directory out
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from scripts import hermes_local_profile
    from scripts.ticket_board import openrouter_free, openrouter_proxy, pane_proxy, training_policy
except ImportError:
    import hermes_local_profile
    from ticket_board import openrouter_free, openrouter_proxy, pane_proxy, training_policy

if TYPE_CHECKING:
    from scripts.team_launcher import RoleConfig

CONFIG_MARK = (
    "# Written by Switchyard for this role (SYRD-1091): Hermes on one free OpenRouter model only. It is rewritten at "
    "every start from the shared config.yaml; change the role's model with `switchyard set-role-runtime`."
)
#: The second line: what the pane's proxy is started with, and what the start check compares.
SETTINGS_LINE = "# switchyard-openrouter-free: "
KEY_NAME = "OPENROUTER_API_KEY"
#: A role with an account of its own gets its key in this file of its Hermes home, which Hermes does not read.
KEY_FILE = "openrouter.env"
#: What Hermes's config names; the pane sets them, since the proxy's port and token are new at every start.
ADDRESS_ENV, TOKEN_ENV = "SWITCHYARD_OPENROUTER_ADDRESS", "SWITCHYARD_OPENROUTER_TOKEN"
#: A stand-in for OpenRouter on this host, for an offline test, and how long the proxy may then wait.
ENDPOINT_ENV, WAIT_ENV = "SWITCHYARD_OPENROUTER_ENDPOINT", "SWITCHYARD_OPENROUTER_WAIT_SECONDS"
#: The probe answers a person at a terminal: a busy provider is said, not waited out.
PROBE_WAIT_SECONDS = 20.0
WHO = "a role on a free model"


class LaunchError(RuntimeError):
    """Why this pane may not start. Never holds key material."""


# -- which roles, and their homes --------------------------------------------------------------------------------


def _shared_config(shared_home: Path) -> dict[str, Any]:
    """The owner's config.yaml. Root asks too (`switchyard status`), so it is never waited for: only a regular file is
    read (SYRD-1142)."""
    try:
        import yaml

        document = yaml.safe_load(training_policy._text(shared_home / hermes_local_profile.CONFIG_NAME))
    except Exception:  # noqa: BLE001 - absent or unreadable: nothing in it chooses another provider
        return {}
    return document if isinstance(document, dict) else {}


def is_free_role(role: RoleConfig, shared_home: Path) -> bool:
    """Whether every request of this role must stay on its free OpenRouter model."""
    from scripts import role_command
    from scripts.provider_resume import _uses_hermes

    if not getattr(role, "cli", None) or not _uses_hermes(role) or getattr(role, "hermes_local", None) is not None \
            or not openrouter_free.is_free_model(role_command.started_model(role)):
        return False
    from scripts import hermes_provider

    document = _shared_config(shared_home)
    if hermes_provider.destination(document) == hermes_provider.OPENROUTER:
        return True
    chosen = document.get("model")
    chosen = chosen if isinstance(chosen, dict) else {}
    provider, address = (str(chosen.get(key) or "").strip().lower() for key in ("provider", "base_url"))
    # Another provider's own `:free` model is that provider's business, and its role starts as it always did.
    return provider in ("", "auto", "openrouter", "or") or "openrouter.ai" in address


def _provider_preferences(document: Mapping[str, Any]) -> dict[str, Any]:
    """`provider_routing` as Hermes sends it to openrouter.ai, and to no other address (`chat_completion_helpers.py`,
    0.15.2): among them which providers may keep the data."""
    routing = document.get("provider_routing")
    routing = routing if isinstance(routing, dict) else {}
    kept = {key: routing[key] for key in ("only", "ignore", "order", "sort", "data_collection") if routing.get(key)}
    return {**kept, **({"require_parameters": True} if routing.get("require_parameters") else {})}


def settings_line(settings: Mapping[str, Any]) -> str:
    return SETTINGS_LINE + json.dumps(settings, sort_keys=True, separators=(",", ":"))


def render(document: Mapping[str, Any], *, model: str, effort: str, fresh_per_ticket: bool) -> tuple[str, str, dict[str, Any]]:
    """The config's two marked lines and its document."""
    pinned = hermes_local_profile.pinned_config(
        document, model=model, base_url=f"${{{ADDRESS_ENV}}}", api_key=f"${{{TOKEN_ENV}}}", context=None,
        effort=effort, fresh_per_ticket=fresh_per_ticket)
    agent = pinned.get("agent") if isinstance(pinned.get("agent"), dict) else {}
    settings = {"model": model, "effort": str(agent.get("reasoning_effort") or ""),
                "provider": _provider_preferences(document)}
    return CONFIG_MARK, settings_line(settings), pinned


def write_role_home(role: RoleConfig, hermes_home: Path, *, shared_home: Path, fresh_per_ticket: bool) -> str:
    """Give the role's home its config and drop its credential links; any notice, or "" when done."""
    from scripts import role_command

    model = role_command.started_model(role).strip()
    return hermes_local_profile.write_pinned_home(
        hermes_home, shared_home=shared_home, what="the free model's setup", fresh_per_ticket=fresh_per_ticket,
        render=lambda document: render(document, model=model, effort=role.effort, fresh_per_ticket=fresh_per_ticket))


# -- the start, in the pane ----------------------------------------------------------------------------------------


def pane_command(role_name: str, model: str, command: list[str], *, python: str = "python3") -> list[str]:
    """`command`, run with its proxy once the start check passes, in the pane, with the role's own environment."""
    return [python, "-I", str(Path(__file__).resolve()), "pane", "--role", role_name, "--model", model, "--", *command]


def read_settings(home: Path, model: str) -> tuple[dict[str, Any], tuple[str, str]]:
    """What the home's config was written with, and the two lines the start check then wants to find there."""
    try:
        with open(home / hermes_local_profile.CONFIG_NAME, encoding="utf-8", errors="replace") as stream:
            stream.readline()
            settings = json.loads(stream.readline().removeprefix(SETTINGS_LINE))
    except (OSError, ValueError):
        settings = {}
    settings = {**(settings if isinstance(settings, dict) else {}), "model": model}
    return settings, (CONFIG_MARK, settings_line(settings))


def read_key(homes: Iterable[Path]) -> str:
    """OpenRouter's key, from the first of these files that has one."""
    looked = []
    for path in homes:
        looked.append(str(path))
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        found = ""
        for line in lines:
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name.strip() == KEY_NAME:
                found = value.strip().strip("'\"")  # the last one counts, as Hermes reads the file
        if found and not any(ch.isspace() for ch in found):
            return found
    raise LaunchError(f"no {KEY_NAME} in {' or '.join(looked)}; run `hermes model` as this account and choose OpenRouter")


def endpoint(environ: Mapping[str, str]) -> tuple[str, float]:
    """`(address, how long the proxy may wait)`: OpenRouter, or a stand-in on this host's loopback."""
    stand_in = str(environ.get(ENDPOINT_ENV) or "").strip()
    if not stand_in:
        return openrouter_proxy.UPSTREAM, openrouter_proxy.WAIT_LIMIT_SECONDS
    # The key goes where this says. The whole address has to match: `http://127.0.0.1:1@host/` is another host.
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}(/[A-Za-z0-9_/.-]*)?", stand_in):
        raise LaunchError(f"{ENDPOINT_ENV} is for an offline test on http://127.0.0.1:<port> only, not {stand_in!r}")
    return stand_in, float(environ.get(WAIT_ENV) or openrouter_proxy.WAIT_LIMIT_SECONDS)


def _start_time(pid: int) -> int:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return int(raw[raw.rindex(")") + 2:].split()[19])


def _dead_turn() -> None:
    """Say the pane is idle: Hermes runs no hook for a turn its provider ended, so the pane would stand as busy."""
    hook = Path(__file__).resolve().with_name("ticket-board-pane-idle-hook")
    try:
        subprocess.run([sys.executable, "-B", str(hook), "idle", "--source", openrouter_free.DEAD_TURN_SOURCE],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def start_proxy(settings: Mapping[str, Any], key_files: Sequence[Path], *, upstream: str, wait: float,
                record: Path | None, in_pane: bool) -> tuple[int, str]:
    """`(port, token)` of the proxy that serves this process and ends with it."""
    def build(owner_pid: int) -> openrouter_proxy.OpenRouterProxy:
        return openrouter_proxy.OpenRouterProxy(
            key=read_key(key_files), owner_pid=owner_pid, owner_start=_start_time(owner_pid), model=settings["model"],
            provider=settings.get("provider"), effort=str(settings.get("effort") or ""), record_path=record,
            upstream=upstream, wait_limit=wait, turn_over=_dead_turn if in_pane else None)

    try:
        return pane_proxy.serve_beside(build)
    except pane_proxy.ProxyError as exc:
        raise LaunchError(str(exc)) from None


def _become(command: Sequence[str], environ: Mapping[str, str], *, port: int, token: str, home: Path) -> None:
    kept = (environ.get("NO_PROXY") or environ.get("no_proxy") or "").split(",")
    no_proxy = ",".join(dict.fromkeys(filter(None, [*kept, "127.0.0.1"])))
    os.execvpe(command[0], list(command), {
        **{key: value for key, value in environ.items() if key not in hermes_local_profile.CLOUD_ENV_KEYS},
        "HERMES_HOME": str(home), ADDRESS_ENV: f"http://127.0.0.1:{port}/v1", TOKEN_ENV: token,
        "NO_PROXY": no_proxy, "no_proxy": no_proxy})


def run_pane(role: str, model: str, command: Sequence[str], environ: Mapping[str, str]) -> None:
    """Check the role's home, start its proxy, become Hermes; LaunchError says what is in the way."""
    if not openrouter_free.is_free_model(model):
        raise LaunchError(f"{model!r} is not a free OpenRouter model")
    home = Path(environ.get("HERMES_HOME") or "")
    settings, lines = read_settings(home, model)
    problems = hermes_local_profile.home_problems(environ, lines, who=WHO)
    if problems:
        raise LaunchError("; ".join(problems))
    upstream, wait = endpoint(environ)
    state_dir, target = environ.get("TICKET_BOARD_PANE_STATE_DIR"), environ.get("TICKET_BOARD_PANE_TARGET")
    port, token = start_proxy(
        settings, (home / KEY_FILE, Path.home() / ".hermes" / ".env"), upstream=upstream, wait=wait, in_pane=True,
        record=openrouter_free.record_path(state_dir, target) if state_dir and target else None)
    _become(command, environ, port=port, token=token, home=home)


def run_probe(model: str, command: Sequence[str], environ: Mapping[str, str]) -> int:
    """Run one Hermes command on the free model alone, from the account's own setup, in a home that is then removed."""
    shared = Path(environ.get("HERMES_HOME") or Path.home() / ".hermes")
    with tempfile.TemporaryDirectory(prefix="switchyard-hermes-probe.") as folder:
        home = Path(folder)
        import yaml

        mark, line, document = render(_shared_config(shared), model=model, effort="", fresh_per_ticket=False)
        (home / hermes_local_profile.CONFIG_NAME).write_text(
            "\n".join((mark, line, yaml.safe_dump(document, sort_keys=False))), encoding="utf-8")
        record = home / "openrouter.json"
        pid = os.fork()
        if pid == 0:
            try:
                upstream, wait = endpoint(environ)
                port, token = start_proxy(read_settings(home, model)[0], (shared / ".env",), upstream=upstream,
                                          wait=min(wait, PROBE_WAIT_SECONDS), record=record, in_pane=False)
                _become(command, environ, port=port, token=token, home=home)
            except (LaunchError, OSError) as exc:
                print(f"switchyard: {exc}", file=sys.stderr, flush=True)
            os._exit(1)
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        try:
            kept = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            kept = {}
        if not kept.get("answered"):
            why = kept.get("last_refusal") or "OpenRouter was not asked"
            print(f"switchyard: {model} did not answer: {why}", file=sys.stderr)
            return code or 1
        return code


def probe_command(model: str, command: list[str], *, python: str = "python3") -> list[str]:
    return [python, "-I", str(Path(__file__).resolve()), "probe", "--model", model, "--", *command]


# -- status --------------------------------------------------------------------------------------------------------


def status_lines(configs: Iterable[Any]) -> list[str]:
    """`switchyard status`'s section: every role on a free OpenRouter model, and the requests it has left today."""
    from scripts import role_command, team_launcher as launcher
    from scripts.provider_resume import hermes_shared_home_for_session_dir

    rows = []
    for config in configs:
        for role in config.roles:
            if not openrouter_free.is_free_model(role_command.started_model(role)) or not is_free_role(
                    role, hermes_shared_home_for_session_dir(launcher.role_session_dir(config, role))):
                continue
            state_dir = launcher.default_pane_state_dir_for_user(
                config.run_as_user or launcher.current_user_name(), project=config.project)
            record = openrouter_free.read_record(state_dir, role.target)
            rows.append((f"  {config.project} {role.role}: {role_command.started_model(role)}",
                         f"    {openrouter_free.status_words(record)}"))
    return ["FREE OPENROUTER ROLES (one free model each; the day's requests are the account's, shared)",
            *(line for row in rows for line in row)] if rows else []


def main(argv: Sequence[str] | None = None) -> int:
    """`pane --role R --model M -- command...`, or `probe --model M -- command...`."""
    words = list(sys.argv[1:] if argv is None else argv)
    if "--" not in words or words[:1] not in (["pane"], ["probe"]):
        print("usage: hermes_openrouter.py {pane --role ROLE|probe} --model MODEL -- COMMAND...", file=sys.stderr)
        return 2
    at = words.index("--")
    options, command = dict(zip(words[1:at:2], words[2:at:2])), words[at + 1:]
    model, role = options.get("--model", ""), options.get("--role", "")
    if not command:
        print("hermes_openrouter.py: no command to run", file=sys.stderr)
        return 2
    try:
        if words[0] == "probe":
            return run_probe(model, command, os.environ)
        run_pane(role, model, command, os.environ)
    except (LaunchError, OSError) as exc:
        print(f"switchyard: {role or 'the probe'} will not start Hermes on {model}: {exc}", file=sys.stderr)
        print("switchyard: nothing falls back to a paid model; fix the above and start the role again.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
