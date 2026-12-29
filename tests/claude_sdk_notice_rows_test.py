#!/usr/bin/env python3
"""SYRD-1124: a board notice in a `claude-sdk` pane is submitted however many rows it takes.

On 2026-12-23 `main`'s idle pane, 76 columns wide, held three notices that wrapped over three rows: typed, never
submitted, and reported as "edited". The release then running let the terminal wrap them, without indenting, and the
board read only the last row. SYRD-1111's composer indents them; a last row holding a `>` (`a -> b`) was still read
alone there, so Enter was never pressed.

The first half is the board's reader on the rows the pane itself lays out, and runs anywhere. The second is the pinned
claude-agent-sdk and its bundled Claude Code in a private tmux pane, against a loopback stand-in for the Messages API
(no network, no account), at 60, 76, 80 and 106 columns, with the real `directorctl` typing as the listener has it do:

* while `/clear` is still resetting the session (slowed here) the composer reads empty, where the release then running
  read the terminal's echo of `/clear` as a draft and said so;
* straight after `/clear`, and while it still runs, a notice of one to four rows is submitted without help;
* so is one whose last row fills the pane exactly, and a long one typed as a pointer to its staged file;
* a draft a person typed, of one to four rows, is never typed into or submitted.

The second half needs the package (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from claude_sdk_real_package_test import Api, PYTHON, TARGET, pane_process  # noqa: E402
from scripts.ticket_board import claude_sdk_input, pane_composer  # noqa: E402
import fixture_processes  # noqa: E402

CHECKS = 0
WIDTHS = (60, 76, 80, 106)
ROW_COUNTS = (1, 2, 3, 4)
TYPED_LIMIT = 200  # directorctl stages anything longer and types a pointer to it
PROMPT = "> "
RESET_SECONDS = 1.5  # how long `/clear` takes here, so the screen is read while it runs


def slow_clearing_pane(tasks: Path, heard: Path) -> int:
    """The real pane, whose `/clear` takes `RESET_SECONDS`."""
    import claude_sdk_pane

    reset = claude_sdk_pane.ClaudeAgentSdkBackend.reset

    async def slow(backend: Any, *, session_id: str = "") -> None:
        await asyncio.sleep(RESET_SECONDS)
        await reset(backend, session_id=session_id)
    claude_sdk_pane.ClaudeAgentSdkBackend.reset = slow  # type: ignore[method-assign]
    return pane_process(tasks, heard)


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def laid_out(text: str, width: int) -> list[str]:
    """The rows the pane draws `text` in."""
    return claude_sdk_input._draft_rows(PROMPT, text, width)


def message(tag: str, rows: int, width: int, *, last: str = "a -> b") -> str:
    """One line directorctl types as it is, which the pane lays out in `rows` rows, its end on the last of them."""
    for word in ("word", "字字字字字字字字字"):  # wide characters, for four rows of a wide pane within 200 letters
        for count in range(0, 60):
            text = " ".join([tag, *[word] * count, last])
            drawn = laid_out(text, width)
            if len(text) <= TYPED_LIMIT and len(drawn) == rows and last in drawn[-1]:
                return text
    raise AssertionError(f"no message of {rows} rows at {width} columns ending {last!r}")


def filling(tag: str, rows: int, width: int) -> str:
    """A notice whose last row fills the pane to its last column, where tmux leaves the cursor waiting to wrap."""
    text = message(tag, rows, width)
    for extra in range(1, width):
        longer = text + "x" * extra
        drawn = laid_out(longer, width)
        if len(longer) <= TYPED_LIMIT and len(drawn) == rows and claude_sdk_input.columns(drawn[-1]) == width:
            return longer
    raise AssertionError(f"no notice of {rows} rows fills {width} columns")


def screen_of(rows: list[str]) -> tuple[list[str], int, int]:
    """The pane's foot under some output, and where the cursor ends up."""
    lines = ["claude-sdk 1.0.0 | model=x", "", *rows]
    return lines, claude_sdk_input.columns(lines[-1]), len(lines) - 1


def reader() -> None:
    for width in WIDTHS:
        for rows in ROW_COUNTS:
            for last in ("a -> b", "set <role> now", "x > y", "plain end"):
                text = message("SYRD-1 --", rows, width, last=last)
                lines, x, y = screen_of(laid_out(text, width))
                shown = pane_composer.composer_text(lines, x, y)
                check(shown is not None and "".join(shown.split()) == "".join(text.split()),
                      f"{width} columns, {rows} rows ending {last!r}: the whole notice is read, got {shown!r}")
                check(pane_composer.verdict("\n".join(lines), x, y, text) == "typed",
                      f"{width} columns, {rows} rows ending {last!r}: directorctl may press Enter")
                check(pane_composer.composing(lines, x, y) is True, "and somebody's draft it is")
    # An indented continuation row under another CLI's prompt is read the same way; output with no prompted row over
    # it is still no draft, and a prompted row still ends one.
    codex = ["› please fix", "  the mapping a -> b"]
    check(pane_composer.composer_text(codex, len(codex[1]), 1) == "please fix\nthe mapping a -> b", "Codex's rows too")
    check(pane_composer.composing(["some output", "  an indented > line", ""], 0, 2) is False,
          "an indented output row is no draft")
    check(pane_composer.composer_text(["  said before", "> a -> b"], 8, 1) == "a -> b",
          "a prompted row is read alone, whatever is indented above it")
    check(pane_composer.composer_text(["> said before", "  and answered", "  > a new prompt"], 16, 2) == "a new prompt",
          "an indented row that begins with a prompt glyph is a prompt's, not a continuation")
    print("ok the board's reader, on the rows the pane lays out")


def run(width: int) -> None:
    from draft_splice_test import Pane

    with tempfile.TemporaryDirectory(prefix="s1124.", dir="/tmp") as raw:
        scratch = Path(raw)
        for name in ("home", "work", "state", "sessions", "files"):
            (scratch / name).mkdir()
        (scratch / "heard").touch()

        class Heard(Api):
            """Keeps what each request's user messages said; replies as slowly as a real one starts."""

            said: list[str] = []

            def reply(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
                self.calls += 1
                said = [m.get("content") for m in messages if m.get("role") != "assistant"]
                self.said.append("\n".join(c if isinstance(c, str) else "\n".join(
                    str(block.get("text") or "") for block in c if isinstance(block, dict)) for c in said))
                time.sleep(0.6)  # past directorctl's look at the screen, which then presses Enter again
                return [{"type": "text", "text": f"REPLY-{self.calls}"}]

        api = Heard(scratch / "task", scratch / "files")
        env = {"PATH": f"{ROOT / 'scripts'}:/usr/bin:/bin", "HOME": str(scratch / "home"), "LANG": "C.UTF-8",
               "TERM": "screen-256color", "SHELL": "/bin/bash", "ANTHROPIC_API_KEY": "sk-ant-api03-FAKE",
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api.server_address[1]}", "TICKET_BOARD_PANE_TARGET": TARGET,
               "TICKET_BOARD_PANE_STATE_DIR": str(scratch / "state"),
               "TICKET_BOARD_PANE_SESSION_DIR": str(scratch / "sessions")}
        command = "exec " + shlex.join([
            "env", "-i", "-C", str(scratch / "work"), *(f"{k}={v}" for k, v in env.items()), PYTHON, "-B",
            str(Path(__file__).resolve()), "--pane", str(scratch / "task"),
            str(scratch / "heard")])

        def record() -> dict[str, Any]:
            found = [p for p in (scratch / "state").glob("*.json") if "activity" not in p.name]
            return json.loads(found[0].read_text(encoding="utf-8")) if found else {}

        with Pane(scratch, command=command, session="pgu-main", width=width) as pane:
            pane.tmux("resize-window", "-t", pane.pane, "-x", str(width), "-y", "30")

            def look() -> tuple[str, int, int]:
                # One tmux command sequence, as `directorctl` reads it: apart, the pane can draw between the two.
                out = pane.tmux("display-message", "-p", "-t", pane.pane, "#{cursor_x} #{cursor_y}", ";",
                                "capture-pane", "-p", "-t", pane.pane).stdout
                cursor, _, screen = out.partition("\n")
                x, y = (int(part) for part in cursor.split())
                return screen, x, y

            def composer() -> str | None:
                screen, x, y = look()
                return pane_composer.composer_text(screen.splitlines(), x, y)

            def until(condition: Any, what: str, wait: float = 60.0) -> None:
                deadline = time.monotonic() + wait
                while not (met := condition()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                check(met, f"{width} columns: {what}: {record()} {pane.screen()!r}")

            def idle() -> bool:
                return record().get("state") == "idle" and "\nworking " not in pane.screen() \
                    and (pane.screen().rstrip("\n").splitlines() or [""])[-1].rstrip() == ">"

            def send(text: str) -> Any:
                return pane.send(target=TARGET, notice=text)

            def session() -> str | None:
                return (record().get("last_session_start") or {}).get("session_id")

            def clear(*, wait: bool = True) -> None:
                before = session()
                sent = send("/clear")
                check(sent.returncode == 0, f"{width} columns: /clear is typed: {sent.returncode} {sent.stderr[-300:]}")
                shown, unfinished = composer(), session() == before
                check(unfinished, f"{width} columns: the screen is read while /clear still runs")
                check(shown == "", f"{width} columns: the composer reads empty then: {shown!r} {pane.screen()!r}")
                if wait:
                    until(lambda: session() != before, "the pane cleared its session")
                    check(composer() == "", f"{width} columns: and empty after it: {composer()!r} {pane.screen()!r}")

            def delivered(text: str, what: str, expect: str = "", wait: bool = True) -> None:
                clear(wait=wait)
                before = len(api.said)
                sent = send(text)
                check(sent.returncode == 0,
                      f"{width} columns: {what} is submitted without help: {sent.returncode} {sent.stderr[-400:]} "
                      f"{pane.screen()!r}")
                until(lambda: len(api.said) > before, f"{what} reaches the model", wait=20.0)
                heard = api.said[before]
                check((expect or text) in heard, f"{width} columns: {what} reaches the model whole: {heard[-400:]!r}")
                until(idle, f"idle again after {what}")
                check(composer() == "", f"{width} columns: {what} left nothing in the composer: {composer()!r}")

            until(idle, "the pane starts")
            for rows in ROW_COUNTS:
                delivered(message(f"SYRD-{rows} --", rows, width), f"a notice of {rows} rows")
            delivered(message("SYRD-8 --", 3, width), "a notice sent while /clear still runs", wait=False)
            full = 2 if 2 * width <= TYPED_LIMIT else 1  # two full rows of a wide pane are more than is typed
            delivered(filling("SYRD-9 --", full, width), "a notice whose last row fills the pane")
            # The ticket's own shape: long, so directorctl stages it and types a pointer with the start of its title.
            title = ("SYRD-1084 -- ticket-board-workflow apply: an unchanged document -> no journal that blocks the next "
                     "change entered Implementation: it was waiting in your queue and is now your active ticket")
            delivered(f"{title}\nRead the ticket.", "a long notice", expect="please read ")
            check(re.search(r"please read \S+/directorctl_payload\.\w+\.txt \(SYRD-1084 -- ", api.said[-1]),
                  f"{width} columns: typed as a pointer: {api.said[-1][-300:]!r}")

            for rows in ROW_COUNTS:
                clear()
                draft = message("please keep", rows, width)
                pane.tmux("send-keys", "-t", pane.pane, "-l", draft)
                until(lambda: "".join((composer() or "").split()) == "".join(draft.split()),
                      f"the {rows}-row draft is on the screen", wait=20.0)
                before, calls = look(), len(api.said)
                sent = send(message("SYRD-2 --", 3, width))
                check(sent.returncode == 75,
                      f"{width} columns: a {rows}-row draft holds the notice: {sent.returncode} {sent.stderr[-300:]}")
                time.sleep(1.0)
                check(look() == before and len(api.said) == calls,
                      f"{width} columns: the {rows}-row draft is untouched and unsubmitted: {pane.screen()!r}")
                pane.tmux("send-keys", "-t", pane.pane, "C-u")
                until(lambda: composer() == "", "the draft is erased", wait=20.0)


def main() -> int:
    os.environ["LC_ALL"] = "C.UTF-8"  # the private tmux server must count and keep wide characters
    reader()
    if not os.access(PYTHON, os.X_OK):
        print(f"cannot run: the claude-sdk package is not installed ({PYTHON})", file=sys.stderr)
        return 1
    for width in WIDTHS:
        run(width)
        print(f"ok {width} columns")
    print(f"OK: {CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(slow_clearing_pane(Path(sys.argv[2]), Path(sys.argv[3])) if sys.argv[1:2] == ["--pane"] else fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
