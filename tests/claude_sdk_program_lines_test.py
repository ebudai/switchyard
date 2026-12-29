#!/usr/bin/env python3
"""SYRD-1134: what Claude Code writes by itself in a `claude-sdk` pane, on a real terminal.

The pane of `claude_sdk_real_package_test`, with a stand-in for the Claude program: it writes warnings to its standard
error, at the start and in the middle of a turn, and then runs the SDK's own Claude Code. A claude.ai login sits beside
the API key, as in a role's account, which is when Claude Code warns that connectors are disabled.

* each warning is whole and above the turn's line, wrapped at spaces, with one turn line, one prompt and no stray rows;
* the connectors warning is not there at all;
* a key in such a line is redacted: the API key, and the token the pane's proxy gave the program.

Needs the package where a host has it (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
"""

from __future__ import annotations

import json
import shlex
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import claude_sdk_real_package_test as real  # noqa: E402
from claude_sdk_real_package_test import check, until  # noqa: E402
import fixture_processes  # noqa: E402

COLUMNS = 80
STAND_IN = "stand-in-claude"
AT_START = ("Warning at the start: the stand-in program says something nobody has heard of, long enough that the pane "
            "has to break it over more than one row, API key")
IN_TURN = ("Error in the middle of the turn: the stand-in program says something else that is just as long as the "
           "first one, and it carries the token")


def pane_process(tasks: Path, heard: Path) -> int:
    """The pane, whose SDK starts the stand-in the test writes in place of its own Claude Code."""
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    stand_in = str(tasks.parent / "files" / STAND_IN)
    SubprocessCLITransport._find_cli = lambda _self: stand_in  # type: ignore[method-assign]
    return real.pane_process(tasks, heard)


def write_stand_in(files: Path) -> None:
    import subprocess

    own = subprocess.run([real.PYTHON, "-I", "-c", "import claude_agent_sdk, pathlib; "
                          "print(pathlib.Path(claude_agent_sdk.__file__).parent / '_bundled' / 'claude')"],
                         capture_output=True, text=True, check=True).stdout.strip()
    script = files / STAND_IN
    # HTTPS_PROXY: with a login file there, nothing may leave this host.
    script.write_text(f"""#!/bin/sh
export HTTPS_PROXY=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost
echo {shlex.quote("⚠ " + AT_START)} sk-ant-api03-FAKE >&2
( until [ -e {shlex.quote(str(files / "warn"))} ]; do sleep 0.05; done
  echo {shlex.quote(IN_TURN)} "$ANTHROPIC_API_KEY" >&2 ) </dev/null >/dev/null &
exec {shlex.quote(own)} "$@"
""", encoding="utf-8")
    script.chmod(0o755)


def claude_ai_login(home: Path) -> None:
    """A login as `claude /login` leaves it, with nothing real in it."""
    (home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "sk-ant-oat01-FAKE", "refreshToken": "sk-ant-ort01-FAKE", "subscriptionType": "max",
        "expiresAt": int(time.time() * 1000) + 86_400_000,
        "scopes": ["user:inference", "user:profile", "user:mcp_servers"]}}), encoding="utf-8")


def main() -> int:
    if not real.installed():
        return 1
    with real.real_pane(__file__) as rig:
        pane, files = rig.pane, rig.files
        write_stand_in(files)
        claude_ai_login(rig.scratch / "home")
        pane.tmux("resize-window", "-t", pane.pane, "-x", str(COLUMNS), "-y", "45")

        def history() -> list[str]:
            return pane.tmux("capture-pane", "-p", "-S", "-", "-t", pane.pane).stdout.rstrip("\n").split("\n")

        def text() -> str:
            return " ".join(row.strip() for row in history())

        def clean_screen(when: str) -> None:
            """While the turn runs: its one line directly above the one prompt, and no rows left behind."""
            rows = history()
            working = [n for n, row in enumerate(rows) if row.startswith("working ")]
            prompts = [row for row in rows if row.startswith(">")]
            check(working == [len(rows) - 2] and rows[-1].rstrip() == ">", f"{when}: one turn line, above the prompt: {rows}")
            check([row.rstrip() for row in prompts] == ["> TELL-AS-YOU-GO", ">"], f"{when}: one prompt: {rows}")

        rig.send("TELL-AS-YOU-GO")
        until(lambda: "FIRST-WORDS" in text() and AT_START in text() and "Bash: Wait for the test" in text(),
              lambda: f"the start's warning, readable, and the tool running: {history()}")
        clean_screen("after the start's warning")
        check(f"⚠ {AT_START} [REDACTED]" in text(), f"the key in it is redacted: {history()}")

        (files / "warn").touch()
        until(lambda: IN_TURN in text(), lambda: f"the warning in the middle of the turn: {history()}")
        time.sleep(1.0)
        clean_screen("after the warning in the turn")
        check(f"{IN_TURN} [REDACTED]" in text() and "syrd-proxy-" not in text(),
              f"the proxy's token in it is redacted: {history()}")

        (files / "told").touch()
        rig.settled("LAST-WORDS")
        rows = history()
        check(text().count(AT_START) == 1 and text().count(IN_TURN) == 1, f"each warning once: {rows}")
        check(not any(row.startswith("working ") for row in rows), f"no turn line is left: {rows}")
        check("connectors" not in text() and "sk-ant-api03" not in text(),
              f"no connectors warning, and no key: {rows}")
        check(max(map(len, rows)) <= COLUMNS, f"no row is wider than the pane: {rows}")
    print(f"OK: {real.CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(pane_process(Path(sys.argv[2]), Path(sys.argv[3])) if sys.argv[1:2] == ["--pane"] else fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
