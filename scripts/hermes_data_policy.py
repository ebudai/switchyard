"""Hermes for a commercial project: every OpenRouter request refuses providers that collect data (SYRD-1097).

OpenRouter takes `provider.data_collection: "deny"` in a request: "use only providers which do not collect user data"
(https://openrouter.ai/docs/guides/routing/provider-selection, read 2026-12-24). Hermes 0.15.2 has a setting for it,
`provider_routing.data_collection`, but puts it only in its main conversation's requests: a subagent, the summary at
the iteration limit, and every helper task (compression, titles, web extraction, mixture of agents) are sent without
it. So a commercial project's pane runs Hermes through this file, which adds it where all of them pass: the HTTP
client, inside Hermes's own process. An account whose own policy is looser changes nothing.

`check` runs with the system's Python: it finds the Python Hermes runs on and becomes it. `run` runs there, wraps the
client, and becomes Hermes. Anything it cannot do is a refusal to start or to send, never a request without the option.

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
from typing import Any, Callable

OPENROUTER = "openrouter.ai"
OPTION = {"data_collection": "deny"}


class Refusal(Exception):
    pass


def pane_command(role_name: str, command: list[str], *, python: str = "python3") -> list[str]:
    return [python, "-I", str(Path(__file__).resolve()), "check", "--role", role_name, "--", *command]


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


def carried(request: Any, build: Callable[..., Any]) -> Any:
    """`request` with the option, when it asks OpenRouter to run a model; any other request as it is."""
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
    provider = body.get("provider")
    body["provider"] = {**(provider if isinstance(provider, dict) else {}), **OPTION}
    headers = [(name, value) for name, value in request.headers.multi_items()
               if name.lower() not in {"content-length", "transfer-encoding"}]
    return build(request.method, request.url, headers=headers, content=json.dumps(body).encode(),
                 extensions=request.extensions)


def wrap(httpx: Any) -> None:
    """Every request of every client in this process goes through `carried` before it is sent."""
    send, async_send = httpx.Client.send, httpx.AsyncClient.send

    def sending(self: Any, request: Any, **kwargs: Any) -> Any:
        return send(self, carried(request, httpx.Request), **kwargs)

    async def sending_async(self: Any, request: Any, **kwargs: Any) -> Any:
        return await async_send(self, carried(request, httpx.Request), **kwargs)

    httpx.Client.send, httpx.AsyncClient.send = sending, sending_async


def stay_wrapped(script: str) -> None:
    """Hermes replaces itself with a new Hermes after `/update` and when it picks a session: that one comes here too."""
    replace = os.execvp

    def execvp(file: str, args: Any) -> Any:
        args = list(args)
        if os.path.realpath(str(file)) == os.path.realpath(script):
            file, args = sys.executable, [sys.executable, str(Path(__file__).resolve()), "run", script, *args[1:]]
        return replace(file, args)

    os.execvp = execvp


def prepare(script: str, args: list[str]) -> None:
    """Make this process what `script` expects, with the option in place."""
    sys.path[0] = str(Path(script).parent)  # as when Python runs the script itself; never this file's directory
    try:
        import httpx
    except ImportError as exc:
        raise Refusal(f"Hermes's Python has no HTTP client this can add the option to ({exc})") from exc
    wrap(httpx)
    stay_wrapped(script)
    sys.argv = [script, *args]
    try:  # the name Switchyard and tmux look for, as when the script is run by itself
        Path("/proc/self/comm").write_text("hermes")
    except OSError:
        pass


def main(argv: list[str]) -> int:
    role = "this role"
    try:
        if argv[:2] == ["check", "--role"] and argv[3:4] == ["--"] and len(argv) > 4:
            role, command = argv[2], argv[4:]
            if "--tui" in command or os.environ.get("HERMES_TUI") == "1":
                raise Refusal("Hermes's TUI sends its requests from a process of its own, which this cannot reach; "
                              "start it without --tui and HERMES_TUI")
            python, script = hermes_program(command[0], os.environ.get("PATH", ""))
            os.execv(python, [python, str(Path(__file__).resolve()), "run", script, *command[1:]])
        if argv[:1] == ["run"] and len(argv) > 1:
            prepare(argv[1], argv[2:])
    except (Refusal, OSError) as exc:
        print(f"switchyard: {role} will not start Hermes for a commercial project: {exc}. Every OpenRouter request of "
              "such a project has to exclude providers that collect data.", file=sys.stderr)
        return 1
    if argv[:1] == ["run"] and len(argv) > 1:
        runpy.run_path(argv[1], run_name="__main__")
        return 0
    print("usage: hermes_data_policy.py check --role ROLE -- COMMAND...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
