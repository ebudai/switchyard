#!/usr/bin/env python3
"""SYRD-1111: a `claude-sdk` pane on a real terminal at 80 and 106 columns, resized while a turn runs.

The pinned claude-agent-sdk and its bundled Claude Code, in a private tmux pane, against a loopback stand-in for the
Messages API: no network and no account. The real `directorctl` types the board's notices, and the board's own
composer reader reads the screen.

* a long notice is typed, read back and submitted, and shown by its ticket line, not its temporary file;
* while the turn runs one line says so, its time counting and its tool named, background work named above the prompt;
* the board reads the prompt empty then, and somebody's typing as typing, which the line leaves alone;
* a notice sent during the turn is queued, shown, and run after it;
* after a resize the line is still one line, and the reply is broken at spaces to the new width;
* idle with background work the screen holds still, and the usage line says requests, tokens and dollars;
* a resize while idle lays a long draft out again, and a prompt on the pane's top row is redrawn without copies.

Needs the package where a host has it (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
`--pictures DIR` keeps what the screen showed at each step.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from claude_sdk_real_package_test import Api, PYTHON, TARGET  # noqa: E402
import fixture_processes  # noqa: E402

CHECKS = 0
ROWS = 45
TOOL = "Run the pane's terminal tests, all of them, which takes a long while"
PARAGRAPH = ("The pane now says that it is working, how long it has taken and which tool is running, and breaks its "
             "text at spaces instead of in the middle of a word.")
REPLY = f"""## What I changed
{PARAGRAPH.replace("it is working", "**it is working**")}

| Suite | Result |
|---|---|
| turn boundary | **pass** |

- Bold, headings, lists and `inline code` are readable.

```bash
python3 tests/claude_sdk_pane_screen_test.py
```
"""


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def notice(mark: str) -> str:
    return (f"SYRD-1 -- {mark} claude-sdk pane: show that the role is working and make its text readable entered "
            "Implementation: it was waiting in your queue\nThe rest of the notice.")


class Turns(Api):
    """`NOTICE-ONE` starts a command in the background, then one that waits for `go`, then replies."""

    def reply(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.calls += 1
        said_at = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
        last = str([m.get("content") for m in messages[said_at + 1:]])  # everything since the model last spoke

        def bash(description: str, until_file: str, **given: Any) -> list[dict[str, Any]]:
            command = f"until [ -e {self.files / until_file} ]; do sleep 0.05; done"
            return [{"type": "tool_use", "id": f"toolu_{self.calls}", "name": "Bash",
                     "input": {"command": command, "description": description, **given}}]

        if "tool_result" in last:
            if "with ID: " in last:
                return bash(TOOL, "go")
            return [{"type": "text", "text": REPLY}]
        if "NOTICE-ONE" in last:
            return bash("Sweep the suites", "swept", run_in_background=True)
        if "NOTICE-TWO" in last:
            return [{"type": "text", "text": "REPLY-TWO"}]
        if "<task-notification>" in last:
            return [{"type": "text", "text": "The sweep finished."}]
        return [{"type": "text", "text": "REPLY"}]


def run(width: int, other: int, pictures: Path | None) -> None:
    from draft_splice_test import Pane
    from scripts.ticket_board import claude_sdk_input, pane_composer

    with tempfile.TemporaryDirectory(prefix="s1111.", dir="/tmp") as raw:
        scratch = Path(raw)
        for name in ("home", "work", "state", "sessions", "files"):
            (scratch / name).mkdir()
        (scratch / "heard").touch()
        files = scratch / "files"
        api = Turns(scratch / "task", files)
        env = {"PATH": f"{ROOT / 'scripts'}:/usr/bin:/bin", "HOME": str(scratch / "home"), "LANG": "C.UTF-8",
               "TERM": "screen-256color", "SHELL": "/bin/bash", "ANTHROPIC_API_KEY": "sk-ant-api03-FAKE",
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api.server_address[1]}", "TICKET_BOARD_PANE_TARGET": TARGET,
               "TICKET_BOARD_PANE_STATE_DIR": str(scratch / "state"),
               "TICKET_BOARD_PANE_SESSION_DIR": str(scratch / "sessions")}
        command = "exec " + shlex.join([
            "env", "-i", "-C", str(scratch / "work"), *(f"{k}={v}" for k, v in env.items()), PYTHON, "-B",
            str(ROOT / "tests" / "claude_sdk_real_package_test.py"), "--pane", str(scratch / "task"),
            str(scratch / "heard")])

        def state() -> str:
            found = [p for p in (scratch / "state").glob("*.json") if "activity" not in p.name]
            match = re.search(r'"state": *"(\w+)"', found[0].read_text(encoding="utf-8")) if found else None
            return match[1] if match else ""

        with Pane(scratch, command=command, session="pgu-main", width=width) as pane:
            pane.tmux("resize-window", "-t", pane.pane, "-x", str(width), "-y", str(ROWS))

            def rows() -> list[str]:
                return pane.screen().rstrip("\n").split("\n")

            def history() -> str:
                return pane.tmux("capture-pane", "-p", "-S", "-", "-t", pane.pane).stdout

            def composer() -> tuple[str, str | None]:
                cursor = pane.tmux("display-message", "-p", "-t", pane.pane, "#{cursor_x} #{cursor_y}").stdout.split()
                screen, x, y = pane.screen(), int(cursor[0]), int(cursor[1])
                return (pane_composer.verdict(screen, x, y),
                        pane_composer.composer_text(screen.splitlines(), x, y))

            def until(condition: Callable[[], object], what: str, wait: float = 60.0) -> None:
                deadline = time.monotonic() + wait
                while not (met := condition()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                check(met, f"{width} columns: {what}: {state()} {history()!r}")

            def picture(name: str) -> None:
                if pictures:
                    pictures.mkdir(parents=True, exist_ok=True)
                    (pictures / f"{width}-{name}.txt").write_text(history().rstrip() + "\n", encoding="utf-8")

            def working() -> str:
                return next((row for row in rows() if row.startswith("working ")), "")

            def keys(*args: str) -> None:
                pane.tmux("send-keys", "-t", pane.pane, *args)

            def send(mark: str) -> None:
                sent = pane.send(target=TARGET, notice=notice(mark))
                check(sent.returncode == 0, f"{width} columns: the board's notice is submitted: "
                                            f"{sent.returncode} {sent.stderr[-400:]} {history()!r}")

            until(lambda: rows()[-1].rstrip() == ">" and state() == "idle", "a prompt at the start")
            # A new or reset pane has the prompt on its top row, where tmux keeps what a clear to the end wipes.
            keys("-R")
            pane.tmux("clear-history", "-t", pane.pane)
            for letter in "top":
                keys("-l", letter)
                time.sleep(0.2)
            until(lambda: composer() == ("draft", "top"), "typed on the top row")
            check(history().count("> ") == 1, f"{width}: redrawn without leaving copies behind: {history()!r}")
            keys("C-u")
            send("NOTICE-ONE")
            until(lambda: "Bash: Run the pane" in working(), "the running tool is named")
            until(lambda: len(rows()) > 2 and rows()[-2] == "still running in the background: Sweep the suites",
                  "background work is named on the line above the prompt")
            picture("1-during")
            check(state() == "busy" and rows()[-1].rstrip() == ">" and rows()[-3] == working(),
                  f"{width}: the turn's line, the background line, the prompt: {rows()[-4:]}")
            shown = history()
            joined = " ".join(shown.split())
            check("> SYRD-1 -- NOTICE-ONE" in shown and "it was waiting in your queue" in joined,
                  f"{width}: the notice by its ticket line: {shown!r}")
            check("directorctl_payload" not in shown, f"{width}: not by its temporary file: {shown!r}")
            first = working()
            until(lambda: working() and working() != first, f"its time counts on from {first!r}", 5)
            check(composer() == ("empty", ""), f"{width}: the board reads the prompt empty: {composer()}")

            keys("-l", "half a message")
            until(lambda: rows()[-1] == "> half a message", "typing during the turn is on the prompt's row")
            first = working()
            until(lambda: working() != first, "the line goes on counting", 5)
            check(rows()[-1] == "> half a message" and composer() == ("draft", "half a message"),
                  f"{width}: and leaves the typing alone: {rows()[-4:]} {composer()}")
            refused = pane.send(target=TARGET, notice="NOTICE-X is waiting")
            check(refused.returncode == 75, f"{width}: the board types nothing into it: {refused.returncode}")
            long = " and this goes on well past the end of one row of the pane" * 3
            keys("-l", long)
            whole = "half a message" + long
            until(lambda: pane_composer.holds_only(composer()[1] or "", whole), "a long draft is read back whole")

            pane.tmux("resize-window", "-t", pane.pane, "-x", str(other))
            until(lambda: pane_composer.holds_only(composer()[1] or "", whole) and working()
                  and history().count("\nworking ") == 1 and max(map(len, rows())) <= other,
                  f"after the resize to {other}, one turn line and the draft whole")
            picture(f"2-typing-resized-to-{other}")
            keys("C-u")
            until(lambda: composer()[0] == "empty" and history().count("\nworking ") == 1, "Ctrl-U clears it")

            send("NOTICE-TWO")
            until(lambda: "queued: SYRD-1 -- NOTICE-TWO" in history(), "a notice during a turn is queued and shown")
            check(history().count("\nworking ") == 1 and composer()[0] == "empty" and "directorctl_payload" not in history(),
                  f"{width}: the pane is as before: {history()!r}")
            picture("3-queued")

            (files / "go").touch()
            until(lambda: "REPLY-TWO" in history() and state() == "idle" and not working()
                  and rows()[-1].rstrip() == ">", "both turns end")
            done = history()
            check("\nworking " not in done, f"{width}: the turn's line is gone: {done!r}")
            check(done.index("What I changed") < done.index("> SYRD-1 -- NOTICE-TWO") < done.index("REPLY-TWO"),
                  f"{width}: the queued notice runs after: {done!r}")
            said = done.split("What I changed\n")[1].split("\n\n")[0].split("\n")
            check(" ".join(said) == PARAGRAPH and max(map(len, said)) <= other,
                  f"{width}: broken at spaces to {other} columns: {said}")
            check("Suite         | Result\n--------------+-------\nturn boundary | pass\n" in done, f"{width}: {done!r}")
            check("• Bold, headings, lists and `inline code` are readable." in done
                  and "    python3 tests/claude_sdk_pane_screen_test.py" in done, f"{width}: list and code: {done!r}")
            check("**" not in done and "```" not in done and "##" not in done, f"{width}: no raw marks: {done!r}")
            check("\x1b[1m" in pane.tmux("capture-pane", "-p", "-e", "-S", "-", "-t", pane.pane).stdout,
                  f"{width}: bold is shown bold")
            usage = re.search(r"usage: this turn \d+ requests?, [\d,]+ tokens, \$\d+\.\d{4}(?: \| |\n +)"
                              r"session \d+ requests, [\d,]+ tokens, \$\d+\.\d{4}", done)
            check(usage, f"{width}: usage in words: {done!r}")
            picture("4-ended")

            until(lambda: rows()[-2] == "still running in the background: Sweep the suites",
                  "background work is still named when idle")
            still = pane.screen()
            time.sleep(1.5)
            check(pane.screen() == still and state() == "idle" and composer()[0] == "empty",
                  f"{width}: idle, the screen holds still: {still!r} {pane.screen()!r}")

            # Resized while idle, when no timer draws again: a draft longer than a row is laid out for the new width.
            typed = "typed while idle" + " and longer than a row of the pane" * 4
            keys("-l", typed)
            until(lambda: pane_composer.holds_only(composer()[1] or "", typed), "a long draft at the idle prompt")
            for to in (other, width, other):
                pane.tmux("resize-window", "-t", pane.pane, "-x", str(to))
                laid = [row.rstrip() for row in claude_sdk_input._draft_rows("> ", typed, to)]
                until(lambda: [row.rstrip() for row in rows()[-len(laid):]] == laid and composer() != ("empty", "")
                      and pane_composer.holds_only(composer()[1] or "", typed),
                      f"idle, resized to {to}, the draft is drawn again and read back whole")
            keys("C-u")
            until(lambda: composer()[0] == "empty", "and cleared")
            (files / "swept").touch()
            until(lambda: "[background] The sweep finished." in history() and state() == "idle"
                  and "still running" not in pane.screen().split("[background]")[-1],
                  "the finished command is reported and no longer named")
            until(lambda: rows()[-1].rstrip() == ">" and composer()[0] == "empty", "and the prompt is back")
            picture("5-background-finished")
            counted = int(re.findall(r"session (\d+) requests,", history())[-1])
            # The model's five replies, and whatever Claude Code asks on the side, which may still be on its way.
            check(5 <= counted <= api.calls, f"{width}: requests counted as sent: {counted} of {api.calls}")
            keys("-l", "/quit")
            keys("Enter")
            time.sleep(1)


def main() -> int:
    if not os.access(PYTHON, os.X_OK):
        print(f"cannot run: the claude-sdk package is not installed ({PYTHON})", file=sys.stderr)
        return 1
    pictures = Path(sys.argv[2]) if sys.argv[1:2] == ["--pictures"] else None
    for width, other in ((80, 106), (106, 80)):
        run(width, other, pictures)
        print(f"ok {width} columns, resized to {other}")
    print(f"OK: {CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
