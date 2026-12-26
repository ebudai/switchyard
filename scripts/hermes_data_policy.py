"""Hermes for a commercial project: every OpenRouter request excludes providers that collect data and limits routing to allowed hosts (SYRD-1097, SYRD-1180).

OpenRouter takes `provider.data_collection: "deny"` and `provider.only: [...]` in a request
(https://openrouter.ai/docs/guides/routing/provider-selection). Hermes 0.15.2 puts `provider_routing` only in its main
conversation's requests: a subagent, the summary at the iteration limit, and every helper task (compression, titles,
web extraction, mixture of agents) are sent without it. So a commercial project's pane runs Hermes through this file,
which enforces both options where all of them pass: the HTTP client, inside Hermes's own process. An account whose own
policy is looser changes nothing, and any OpenRouter request without allowed `only` hosts is refused rather than sent.

`check` runs with the system's Python: it finds the Python Hermes runs on and becomes it. `run` runs there, wraps the
client, and becomes Hermes. Anything it cannot do is a refusal to start or to send, never a request without the options.

It runs standalone in the pane, so it imports only the standard library.
"""

from __future__ import annotations

import json
import os
import re
import runpy
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

OPENROUTER = "openrouter.ai"
OPTION = {"data_collection": "deny"}
_VALID_ONLY_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)?$", re.I)


class Refusal(Exception):
    pass


def _validated_only(only: Sequence[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for item in only:
        text = str(item).strip()
        if not text:
            continue
        if not _VALID_ONLY_SLUG.fullmatch(text):
            raise Refusal(f"provider.only entry {text!r} is not a valid provider slug")
        cleaned.append(text)
    return tuple(cleaned)


def _only_args(only: Sequence[str]) -> list[str]:
    args: list[str] = []
    for entry in _validated_only(only):
        args.extend(["--only", entry])
    return args


def pane_command(role_name: str, command: list[str], *, only: Sequence[str] = (), python: str = "python3") -> list[str]:
    return [python, "-I", str(Path(__file__).resolve()), "check", "--role", role_name, *_only_args(only), "--", *command]


def hermes_program(name: str, path: str) -> tuple[str, str]:
    """(the Python Hermes runs on, its script): from the script itself, or through the shell wrapper it installs."""
    found = shutil.which(name, path=path)
    for _step in range(4):
        if not found:
            break
        try:
            with open(found, "rb") as handle:
                text = handle.read(1 << 16).decode("utf-8", errors="replace")
        except OSError:
            break
        first = text.split("\n", 1)[0]
        interpreter = shlex.split(first[2:]) if first.startswith("#!") else []
        if interpreter and Path(interpreter[0]).name == "env":
            interpreter = [shutil.which(interpreter[-1], path=path) or ""]
        if interpreter and Path(interpreter[0]).name.startswith("python"):
            return interpreter[0], found
        wrapped = re.findall(r"^\s*exec\s+(.+?)\s+\"\$@\"\s*$", text, flags=re.MULTILINE)
        words = shlex.split(wrapped[0]) if len(wrapped) == 1 else []
        if not words or not os.path.isabs(words[0]):
            break
        if Path(words[0]).name.startswith("python"):
            if len(words) == 2 and os.path.isabs(words[1]):
                return words[0], words[1]
            break
        found = words[0] if len(words) == 1 else ""
    raise Refusal(f"it cannot tell which Python runs {name}, so it cannot add the option to its requests")


def carried(request: Any, build: Callable[..., Any], *, only: Sequence[str] = ()) -> Any:
    """`request` with data_collection=deny and provider.only, when it asks OpenRouter to run a model; any other request as it is."""
    host = (request.url.host or "").lower()
    if request.method != "POST" or not (host == OPENROUTER or host.endswith("." + OPENROUTER)):
        return request
    try:
        body = json.loads(request.content)
    except Exception as exc:  # noqa: BLE001 - a stream, a form: what it asks for cannot be read
        raise Refusal("a request to OpenRouter whose body cannot be read was not sent: it could not be given "
                      f"provider.data_collection=deny ({type(exc).__name__})") from exc
    if not isinstance(body, dict) or not ({"model", "models"} & set(body)):
        return request
    allowed_only = list(_validated_only(only))
    if not allowed_only:
        raise Refusal("a request to OpenRouter was not sent: provider.only is not limited to allowed hosts")
    provider = body.get("provider")
    body["provider"] = {**(provider if isinstance(provider, dict) else {}), **OPTION, "only": allowed_only}
    headers = [(name, value) for name, value in request.headers.multi_items()
               if name.lower() not in {"content-length", "transfer-encoding"}]
    return build(request.method, request.url, headers=headers, content=json.dumps(body).encode(),
                 extensions=request.extensions)


def wrap(httpx: Any, *, only: Sequence[str] = ()) -> None:
    """Every request of every client in this process goes through `carried` before it is sent."""
    send, async_send = httpx.Client.send, httpx.AsyncClient.send

    def sending(self: Any, request: Any, **kwargs: Any) -> Any:
        return send(self, carried(request, httpx.Request, only=only), **kwargs)

    async def sending_async(self: Any, request: Any, **kwargs: Any) -> Any:
        return await async_send(self, carried(request, httpx.Request, only=only), **kwargs)

    httpx.Client.send, httpx.AsyncClient.send = sending, sending_async


def stay_wrapped(script: str, *, only: Sequence[str] = ()) -> None:
    """Hermes replaces itself with a new Hermes after `/update` and when it picks a session: that one comes here too."""
    replace = os.execvp
    extra = _only_args(only)

    def execvp(file: str, args: Any) -> Any:
        args = list(args)
        if os.path.realpath(str(file)) == os.path.realpath(script):
            file, args = sys.executable, [sys.executable, str(Path(__file__).resolve()), "run", *extra, script, *args[1:]]
        return replace(file, args)

    os.execvp = execvp


def prepare(script: str, args: list[str], *, only: Sequence[str] = ()) -> None:
    """Make this process what `script` expects, with the options in place."""
    sys.path[0] = str(Path(script).parent)  # as when Python runs the script itself; never this file's directory
    try:
        import httpx
    except ImportError as exc:
        raise Refusal(f"Hermes's Python has no HTTP client this can add the option to ({exc})") from exc
    wrap(httpx, only=only)
    stay_wrapped(script, only=only)
    sys.argv = [script, *args]
    try:  # the name Switchyard and tmux look for, as when the script is run by itself
        Path("/proc/self/comm").write_text("hermes")
    except OSError:
        pass


def _consume_only_flags(opts: list[str]) -> tuple[str, ...]:
    collected: list[str] = []
    index = 0
    while index < len(opts):
        if opts[index] != "--only" or index + 1 >= len(opts):
            raise Refusal(f"unexpected options: {opts}")
        collected.append(opts[index + 1])
        index += 2
    return _validated_only(collected)


def main(argv: list[str]) -> int:
    role = "this role"
    try:
        if argv[:2] == ["check", "--role"] and "--" in argv[3:]:
            sep = argv.index("--", 3)
            role = argv[2]
            only = _consume_only_flags(argv[3:sep])
            command = argv[sep + 1:]
            if not command:
                raise Refusal("no command to run")
            if "--tui" in command or os.environ.get("HERMES_TUI") == "1":
                raise Refusal("Hermes's TUI sends its requests from a process of its own, which this cannot reach; "
                              "start it without --tui and HERMES_TUI")
            python, script = hermes_program(command[0], os.environ.get("PATH", ""))
            os.execv(python, [python, str(Path(__file__).resolve()), "run", *_only_args(only), script, *command[1:]])
        if argv[:1] == ["run"] and len(argv) > 1:
            rest = argv[1:]
            raw_only: list[str] = []
            while rest[:1] == ["--only"]:
                if len(rest) < 3:
                    raise Refusal("missing value for --only")
                raw_only.append(rest[1])
                rest = rest[2:]
            if not rest or rest[0].startswith("--"):
                raise Refusal(f"unexpected options: {rest}")
            only = _validated_only(raw_only)
            prepare(rest[0], rest[1:], only=only)
            runpy.run_path(rest[0], run_name="__main__")
            return 0
    except (Refusal, OSError) as exc:
        print(f"switchyard: {role} will not start Hermes for a commercial project: {exc}. Every OpenRouter request of "
              "such a project has to exclude providers that collect data and limit routing to allowed hosts.",
              file=sys.stderr)
        return 1
    print("usage: hermes_data_policy.py check --role ROLE [--only HOST]... -- COMMAND...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
