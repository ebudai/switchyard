#!/usr/bin/env python3
"""SYRD-1194: what the SDK logs itself when Claude Code dies, on a real terminal.

The pane of `claude_sdk_real_package_test`, with a stand-in for the Claude program:
* first, it dies at the start (exit 42), so the SDK logs `Fatal error in message reader: Command failed with exit code 42`;
* next, it starts the real bundled Claude Code and is killed in the middle of a turn while `working ...` is on screen.

In both cases: the reason is readable, wrapped to the pane width, there is one prompt, and no stray `working` or `>` rows.

Needs the package where a host has it (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
"""

from __future__ import annotations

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


def pane_process(tasks: Path, heard: Path) -> int:
    """The pane, whose SDK starts the stand-in the test writes in place of its own Claude Code."""
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    stand_in = str(tasks.parent / "files" / STAND_IN)
    SubprocessCLITransport._find_cli = lambda _self: stand_in  # type: ignore[method-assign]
    return real.pane_process(tasks, heard)


def write_stand_in(files: Path) -> None:
    import subprocess

    own = subprocess.run(
        [
            real.PYTHON,
            "-I",
            "-c",
            "import claude_agent_sdk, pathlib; "
            "print(pathlib.Path(claude_agent_sdk.__file__).parent / '_bundled' / 'claude')",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    script = files / STAND_IN
    script.write_text(
        f"""#!/bin/sh
export HTTPS_PROXY=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost
if [ -e {shlex.quote(str(files / "die-start"))} ]; then
  read -r _
  exit 42
fi
pid=$$
( until [ -e {shlex.quote(str(files / "kill-now"))} ]; do sleep 0.05; done
  kill -9 "$pid" 2>/dev/null || true ) </dev/null >/dev/null &
exec {shlex.quote(own)} "$@"
""",
        encoding="utf-8",
    )
    script.chmod(0o755)


def test_sdk_logging_and_cannot_show_redaction() -> None:
    """SDK logs and `cannot show ...` messages go through on_stderr, redacted."""
    import asyncio
    import contextlib
    import io
    import logging
    import types

    import claude_sdk_pane

    api_key = "sk-ant-api03-TEST-LOG-KEY-1194"
    proxy_tok = "syrd-proxy-TEST-TOKEN-1194"
    seen: list[str] = []

    def _boom_msg(_msg: object) -> None:
        raise RuntimeError(f"display broke key={api_key} tok={proxy_tok}")

    def _boom_text(_text: str, _bg: bool, _follows: bool) -> None:
        raise RuntimeError(f"text broke key={api_key} tok={proxy_tok}")

    sdk_logger = logging.getLogger("claude_agent_sdk")
    orig_propagate = sdk_logger.propagate
    backend = claude_sdk_pane.ClaudeAgentSdkBackend(
        model="claude-opus-5-5",
        effort="high",
        cwd=str(ROOT),
        yolo=True,
        resume="",
        environ={"ANTHROPIC_API_KEY": api_key},
        hooks=claude_sdk_pane.PaneHookEmitter({}),
        api_key=api_key,
        on_message=_boom_msg,
        on_text=_boom_text,
        on_stderr=seen.append,
    )
    backend._proxy = types.SimpleNamespace(proxy_token=proxy_tok, close=lambda: None)
    raw_err = io.StringIO()
    try:
        with contextlib.redirect_stderr(raw_err):
            qlog = logging.getLogger("claude_agent_sdk._internal.query")
            qlog.error("Fatal error in message reader: key=%s tok=%s", api_key, proxy_tok)
            qlog.warning("SDK warning: tok=%s", proxy_tok)
            qlog.debug("SDK debug should not be shown")
            backend._heard({"type": "assistant"})
            shown = backend._show("hello", False, False)
        check(shown is False, "failed _show must return False")
        check(raw_err.getvalue() == "", f"nothing may bypass on_stderr to raw stderr: {raw_err.getvalue()!r}")
        check(len(seen) == 4, f"expected 4 lines on on_stderr, got {seen!r}")
        check("Fatal error in message reader:" in seen[0] and "[REDACTED]" in seen[0], f"bad error line: {seen[0]!r}")
        check("SDK warning:" in seen[1] and "[REDACTED]" in seen[1], f"bad warning line: {seen[1]!r}")
        check("claude-sdk: cannot show what runs" in seen[2], f"bad _heard line: {seen[2]!r}")
        check("claude-sdk: cannot show what was written" in seen[3], f"bad _show line: {seen[3]!r}")
        for line in seen:
            check(api_key not in line and proxy_tok not in line, f"secret leaked in {line!r}")
    finally:
        asyncio.run(backend.close())
    check(
        not any(isinstance(h, claude_sdk_pane._SdkLogHandler) for h in sdk_logger.handlers),
        "close() must remove _SdkLogHandler",
    )
    check(sdk_logger.propagate == orig_propagate, "close() must restore sdk logger propagate")

    # When on_stderr itself fails, _heard and _show must not raise into the reader, and must fall back to redacted stderr.
    def _boom_stderr(_line: str) -> None:
        raise RuntimeError("display stderr broke")

    backend2 = claude_sdk_pane.ClaudeAgentSdkBackend(
        model="claude-opus-5-5",
        effort="high",
        cwd=str(ROOT),
        yolo=True,
        resume="",
        environ={"ANTHROPIC_API_KEY": api_key},
        hooks=claude_sdk_pane.PaneHookEmitter({}),
        api_key=api_key,
        on_message=_boom_msg,
        on_text=_boom_text,
        on_stderr=_boom_stderr,
    )
    backend2._proxy = types.SimpleNamespace(proxy_token=proxy_tok, close=lambda: None)
    fallback_err = io.StringIO()
    try:
        with contextlib.redirect_stderr(fallback_err):
            backend2._heard({"type": "assistant"})
            shown2 = backend2._show("hello", False, False)
        check(shown2 is False, "failed _show with failing on_stderr must return False")
        err_out = fallback_err.getvalue()
        check("claude-sdk: cannot show what runs" in err_out, f"missing fallback _heard line: {err_out!r}")
        check("claude-sdk: cannot show what was written" in err_out, f"missing fallback _show line: {err_out!r}")
        check(api_key not in err_out and proxy_tok not in err_out, f"secret leaked in fallback stderr: {err_out!r}")
    finally:
        asyncio.run(backend2.close())


def main() -> int:
    test_sdk_logging_and_cannot_show_redaction()
    if not real.installed():
        return 1
    with real.real_pane(__file__) as rig:
        pane, files = rig.pane, rig.files
        write_stand_in(files)
        pane.tmux("resize-window", "-t", pane.pane, "-x", str(COLUMNS), "-y", "45")

        def history() -> list[str]:
            return pane.tmux("capture-pane", "-p", "-S", "-", "-t", pane.pane).stdout.rstrip("\n").split("\n")

        def text() -> str:
            return " ".join(row.strip() for row in history())

        # 1. Program dies at the start of a turn.
        (files / "die-start").touch()
        rig.send("DIE-AT-START")
        until(
            lambda: "Fatal error in message reader" in text()
            and "exit code 42" in text()
            and history()[-1].rstrip() == ">",
            lambda: f"start-death SDK error and prompt: {history()}",
        )
        time.sleep(0.5)
        rows = history()
        prompts = [row.rstrip() for row in rows if row.startswith(">")]
        check(not any(row.startswith("working ") for row in rows), f"start death: no stray working row: {rows}")
        check(prompts == ["> DIE-AT-START", ">"], f"start death: one prompt, no stray > rows: {rows}")
        check(max(map(len, rows)) <= COLUMNS, f"start death: no row wider than {COLUMNS}: {rows}")

        # 2. Program dies in the middle of a turn while `working ...` is on screen.
        (files / "die-start").unlink()
        rig.send("TELL-AS-YOU-GO")
        until(
            lambda: "FIRST-WORDS" in text()
            and "Bash: Wait for the test" in text()
            and any(row.startswith("working ") for row in history()),
            lambda: f"mid-turn running before kill: {history()}",
        )
        before_count = text().count("Fatal error in message reader")
        (files / "kill-now").touch()
        until(
            lambda: text().count("Fatal error in message reader") > before_count
            and history()[-1].rstrip() == ">",
            lambda: f"mid-turn death SDK error and prompt: {history()}",
        )
        time.sleep(0.5)
        rows = history()
        prompts = [row.rstrip() for row in rows if row.startswith(">")]
        check(not any(row.startswith("working ") for row in rows), f"mid-turn death: no stray working row: {rows}")
        check(
            prompts == ["> DIE-AT-START", "> TELL-AS-YOU-GO", ">"],
            f"mid-turn death: one prompt, no stray > rows: {rows}",
        )
        check(max(map(len, rows)) <= COLUMNS, f"mid-turn death: no row wider than {COLUMNS}: {rows}")
    print(f"OK: {real.CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(pane_process(Path(sys.argv[2]), Path(sys.argv[3])) if sys.argv[1:2] == ["--pane"] else fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
