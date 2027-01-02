#!/usr/bin/env python3
"""SYRD-1319: Ctrl-C before a new Claude Code is connected stops the first prompt and keeps it, with the real SDK.

The pane of `claude_sdk_real_package_test`, started anew for each case:

* Ctrl-C at 0, 0.02, 0.1 and 0.3 s after the first Enter, of a new pane and of one that resumes a conversation: the turn
  is stopped, and the next request's conversation holds the prompt, once; also with a connection made to take 1 s;
* the same at each delay after `/clear`, which connects again;
* with a slow connection, a line sent during the stop runs once, and a second Ctrl-C drops a line that waited while the
  first prompt is still held;
* a connection that never comes does not hold the pane: it is idle after the limit, says the line was not sent, and
  takes the next prompt; a Claude Code that exits while it starts, or does not take the prompt, is said the same way,
  and without a Ctrl-C it is the turn's error as before (SYRD-1333);
* that stop ends with its turn: it does not interrupt the next prompt, still running when the stop's wait for the line
  to be written would have run out, and a Ctrl-C right after it stops that next prompt;
* after Claude Code died, Ctrl-C while the pane connects again keeps the line too.

Needs the package where a host has it (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import claude_sdk_real_package_test as real  # noqa: E402
import fixture_processes  # noqa: E402
from claude_sdk_real_package_test import check, until  # noqa: E402

BANNER = "Interrupted · ready for next prompt"
NOT_SENT = "the line was not sent"
DELAYS = (0.0, 0.02, 0.1, 0.3)
LIMIT = 3.0  # the connect limit of the never-connects case

REQUESTS: list[list[dict[str, Any]]] = []
_orig_reply = real.Api.reply


def _recording_reply(self: Any, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    REQUESTS.append(messages)
    return _orig_reply(self, messages)


def pane_process(tasks: Path, heard: Path) -> int:
    """The pane; files there say what it resumes, how slowly it connects, and its limit for that."""
    import claude_agent_sdk
    import claude_sdk_pane
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    files = tasks.parent / "files"

    def told(name: str) -> str:
        return (files / name).read_text(encoding="utf-8") if (files / name).exists() else ""

    connect = claude_agent_sdk.ClaudeSDKClient.connect
    own_cli = SubprocessCLITransport._find_cli
    silent = files / "silent-claude"  # it starts and answers nothing, not the SDK's `initialize` either
    silent.write_text("#!/bin/sh\nexec sleep 600\n", encoding="utf-8")
    silent.chmod(0o755)
    dying = files / "dying-claude"  # it exits while it starts
    dying.write_text("#!/bin/sh\nsleep 1\necho 'cannot start here' >&2\nexit 1\n", encoding="utf-8")
    dying.chmod(0o755)
    SubprocessCLITransport._find_cli = lambda transport: (  # type: ignore[method-assign]
        str(silent) if told("never") else str(dying) if told("dies") else own_cli(transport))

    async def slow(client: Any, *args: Any) -> None:
        await asyncio.sleep(float(told("slow") or 0))
        await connect(client, *args)

    claude_agent_sdk.ClaudeSDKClient.connect = slow  # type: ignore[method-assign]
    query = claude_agent_sdk.ClaudeSDKClient.query

    async def refusing(client: Any, *args: Any, **given: Any) -> None:
        if told("deaf"):  # it connected, and fails before it has the prompt; not a lost connection, so it stays
            await asyncio.sleep(1.0)
            raise RuntimeError("cannot write to it")
        await query(client, *args, **given)

    claude_agent_sdk.ClaudeSDKClient.query = refusing  # type: ignore[method-assign]
    made = claude_sdk_pane.ClaudeSdkPane.__init__

    def init(pane: Any, **given: Any) -> None:
        made(pane, **{**given, "resume": told("resume")})
        if told("limit"):
            pane._stop.connect_limit = float(told("limit"))

    claude_sdk_pane.ClaudeSdkPane.__init__ = init  # type: ignore[method-assign]
    return real.pane_process(tasks, heard)


def said(request: list[dict[str, Any]]) -> list[str]:
    """Each text the user's side holds in a request's conversation."""
    blocks: list[str] = []
    for message in request:
        if message.get("role") == "user":
            content = message.get("content")
            blocks += [content] if isinstance(content, str) else [
                str(block.get("text", "")) for block in content or [] if block.get("type") == "text"]
    return blocks


def held(tag: str, asked: str) -> int:
    """How often `tag` stands in the conversation of the request that asked `asked`. By that line, not by order: Claude
    Code sends requests of its own as well, such as the one for a session's title."""
    found = [texts for texts in map(said, REQUESTS) if asked in texts]
    check(found, f"a request asked {asked!r}: {[said(request)[-2:] for request in REQUESTS[-4:]]}")
    return sum(text.count(tag) for text in found[-1])


def history(rig: SimpleNamespace) -> str:
    return rig.pane.tmux("capture-pane", "-p", "-S", "-200", "-t", rig.pane.pane).stdout


def silent_children(rig: SimpleNamespace) -> list[str]:
    """Processes of the pane that are the Claude Code which answers nothing."""
    pid = rig.pane.tmux("display-message", "-p", "-t", rig.pane.pane, "#{pane_pid}").stdout.strip()
    found = []
    for child in Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="utf-8").split():
        try:
            if Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")[:2] == [b"sleep", b"600"]:
                found.append(child)
        except OSError:
            pass
    return found


def claude_code(rig: SimpleNamespace) -> list[int]:
    """The pane's Claude Code processes."""
    pid = rig.pane.tmux("display-message", "-p", "-t", rig.pane.pane, "#{pane_pid}").stdout.strip()
    found = []
    for child in Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="utf-8").split():
        try:
            if b"--input-format" in Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0"):
                found.append(int(child))
        except OSError:
            pass
    return found


def restart(rig: SimpleNamespace, **told: Any) -> None:
    """A new pane process at its first prompt."""
    for name in ("resume", "slow", "never", "dies", "deaf", "limit"):
        (rig.files / name).unlink(missing_ok=True)
    for name, value in told.items():
        (rig.files / name).write_text(str(value), encoding="utf-8")
    rig.pane.tmux("respawn-pane", "-k", "-t", rig.pane.pane)
    rig.pane.tmux("clear-history", "-t", rig.pane.pane)
    rig.settled("claude-sdk ")


def keys(rig: SimpleNamespace, *given: str) -> None:
    rig.pane.tmux("send-keys", "-t", rig.pane.pane, *given)


def stopped(rig: SimpleNamespace, case: str) -> None:
    until(lambda: BANNER in rig.pane.screen() and rig.record().get("state") == "idle",
          lambda: f"{case}: stopped and idle: {rig.record()} {history(rig)!r}", wait=30)


def held_once(rig: SimpleNamespace, case: str, tag: str, after: str) -> None:
    rig.ask(after, f"REPLY-TO-{after}")
    count = held(tag, after)
    check(count == 1, f"{case}: the next request holds {tag!r} once, not {count}: {history(rig)!r}")
    screen = history(rig)
    check(screen.count(BANNER) == 1 and "LATE" not in screen, f"{case}: one banner, turn not run out: {screen!r}")


def clear(rig: SimpleNamespace) -> None:
    """`/clear`: the next line goes to a new Claude Code too."""
    keys(rig, "-R")
    keys(rig, "/clear", "Enter")
    until(lambda: "Session cleared" in rig.pane.screen(), lambda: f"cleared: {history(rig)!r}")
    keys(rig, "-R")
    rig.pane.tmux("clear-history", "-t", rig.pane.pane)


def at_delays(rig: SimpleNamespace, case: str, cleared: bool = False, **told: Any) -> None:
    """Ctrl-C at each delay after the first line: of a new pane process, or with `cleared` of one cleared each time."""
    if cleared:
        restart(rig, **told)
        rig.ask("HELLO", "REPLY")
    for number, delay in enumerate(DELAYS):
        if cleared:
            clear(rig)
        else:
            restart(rig, **told)
        tag, after = f"PAID-THEN-HANG {case} {number}", f"AFTER-{case}{'ABCD'[number]}"
        where = f"{case}, Ctrl-C after {delay} s"
        if delay:
            keys(rig, tag, "Enter")
            time.sleep(delay)
            keys(rig, "C-c")
        else:
            keys(rig, tag, "Enter", "C-c")
        stopped(rig, where)
        held_once(rig, where, tag, after)
        if cleared:
            check(held("HELLO", after) == 0, f"{where}: a new conversation: {history(rig)!r}")


def main() -> int:
    if not real.installed():
        return 1
    real.Api.reply = _recording_reply  # type: ignore[method-assign]
    with real.real_pane(__file__) as rig:
        rig.api.release.clear()  # the second call of a PAID-THEN-HANG turn is held until the interrupt

        at_delays(rig, "NEW")

        restart(rig)
        rig.ask("HELLO", "REPLY")
        old = str(rig.record()["last_session_start"]["session_id"])
        check(old, f"the session to resume: {rig.record()}")
        at_delays(rig, "OLD", resume=old)
        # How long a connection takes is the host's affair. Made to take a second, every delay comes before it.
        at_delays(rig, "NEWSLOW", slow=1.0)
        at_delays(rig, "OLDSLOW", resume=old, slow=1.0)
        check(held("HELLO", "AFTER-OLDD") == 1, f"it was the old conversation that was resumed: {history(rig)!r}")

        # A slow connection: what is typed during the stop runs once, and the prompt is held.
        restart(rig, slow=2.0)
        keys(rig, "PAID-THEN-HANG SLOW", "Enter")
        time.sleep(0.5)
        keys(rig, "C-c", "AFTER-BEHIND", "Enter")
        until(lambda: "REPLY-TO-AFTER-BEHIND" in rig.pane.screen() and rig.record().get("state") == "idle",
              lambda: f"slow: the line behind is answered: {rig.record()} {history(rig)!r}", wait=30)
        check(held("PAID-THEN-HANG SLOW", "AFTER-BEHIND") == 1 and BANNER in history(rig) and NOT_SENT not in history(rig),
              f"slow: the first prompt is stopped and held once: {history(rig)!r}")
        check(sum('"AFTER-BEHIND"' in said for said in rig.api.asked) == 1,
              f"slow: the line behind is asked once: {rig.api.asked}")

        restart(rig, slow=2.0)
        keys(rig, "PAID-THEN-HANG TWICE", "Enter", "C-c", "AFTER-DROPPED", "Enter")
        time.sleep(0.5)
        keys(rig, "C-c")
        stopped(rig, "twice")
        held_once(rig, "twice", "PAID-THEN-HANG TWICE", "AFTER-TWICE")
        check(held("AFTER-DROPPED", "AFTER-TWICE") == 0, f"twice: the second Ctrl-C drops the line behind: {history(rig)!r}")

        at_delays(rig, "CLEAR", cleared=True)
        at_delays(rig, "CLEARSLOW", cleared=True, slow=1.0)

        # A connection that never comes: the pane is not held.
        restart(rig, never=1, limit=LIMIT)
        keys(rig, "PAID-THEN-HANG NEVER", "Enter", "C-c")
        began = time.monotonic()
        until(lambda: silent_children(rig), lambda: f"never: the silent Claude Code runs: {history(rig)!r}")
        stopped(rig, "never")
        took = time.monotonic() - began
        check(took >= LIMIT - 0.5, f"never: the limit is waited out, not {took:.1f} s")
        check(NOT_SENT in history(rig), f"never: the pane says the line was not sent: {history(rig)!r}")
        until(lambda: not silent_children(rig), lambda: f"never: it is ended with the turn: {silent_children(rig)}")
        (rig.files / "never").unlink()
        rig.ask("AFTER-NEVER", "REPLY-TO-AFTER-NEVER")
        check(held("PAID-THEN-HANG NEVER", "AFTER-NEVER") == 0, f"never: the line went nowhere: {history(rig)!r}")
        # A Claude Code that exits while it starts: why, and that the line was not sent.
        # Before the pane takes up the line, while it connects, and while it hands the line to one that connected.
        for number, (how, delay, why) in enumerate((("dies", 0.0, "exit code 1"), ("dies", 0.3, "exit code 1"),
                                                    ("deaf", 0.3, "cannot write to it"))):
            case, tag, after = f"{how}, Ctrl-C after {delay} s", f"PAID-THEN-HANG DIES {number}", f"AFTER-DIES{'ABC'[number]}"
            restart(rig, **{how: 1})
            if delay:
                keys(rig, tag, "Enter")
                time.sleep(delay)
                keys(rig, "C-c")
            else:
                keys(rig, tag, "Enter", "C-c")
            stopped(rig, case)
            screen = history(rig)
            check(screen.count(NOT_SENT) == 1 and screen.count(BANNER) == 1
                  and why in screen.split(NOT_SENT)[1].split(BANNER)[0],
                  f"{case}: the pane says that the line was not sent, and why: {screen!r}")
            (rig.files / how).unlink()
            # Of the line a query refused, the stop waited 5 s to see it written, and then interrupted what ran.
            rig.api.pause = 6.0 if how == "deaf" else 0.0
            rig.ask(after, f"REPLY-TO-{after}")
            rig.api.pause = 0.0
            check(history(rig).count(BANNER) == 1, f"{case}: nothing stops the next prompt: {history(rig)!r}")
            check(held(tag, after) == 0, f"{case}: the line went nowhere: {history(rig)!r}")

        restart(rig, deaf=1)
        keys(rig, "PAID-THEN-HANG UNTAKEN", "Enter")
        time.sleep(0.3)
        keys(rig, "C-c")
        stopped(rig, "untaken")
        (rig.files / "deaf").unlink()
        keys(rig, "-R")
        rig.pane.tmux("clear-history", "-t", rig.pane.pane)
        keys(rig, "PAID-THEN-HANG NEXT", "Enter")  # at once: a stop still under way would swallow the Ctrl-C
        time.sleep(0.5)
        keys(rig, "C-c")
        stopped(rig, "right after an untaken line")

        restart(rig, dies=1)
        keys(rig, "PAID-THEN-HANG NOSTOP", "Enter")
        until(lambda: "claude-sdk error" in rig.pane.screen(), lambda: f"no Ctrl-C: the error: {history(rig)!r}", wait=30)
        check(NOT_SENT not in history(rig) and BANNER not in history(rig),
              f"no Ctrl-C: the turn failed, and nothing was stopped: {history(rig)!r}")

        # Claude Code died: the next line waits for a new one, and a Ctrl-C meanwhile keeps it like the first.
        restart(rig, slow=1.0)
        rig.ask("HELLO", "REPLY")
        running = claude_code(rig)
        check(len(running) == 1, f"again: the pane's Claude Code: {running}")
        os.kill(running[0], signal.SIGKILL)
        time.sleep(1.0)  # the pane reads the end of its stream
        keys(rig, "-R")
        rig.pane.tmux("clear-history", "-t", rig.pane.pane)
        keys(rig, "PAID-THEN-HANG AGAIN", "Enter", "C-c")
        stopped(rig, "again")
        held_once(rig, "again", "PAID-THEN-HANG AGAIN", "AFTER-AGAIN")
        check(NOT_SENT not in history(rig), f"again: the line was sent: {history(rig)!r}")
        rig.api.release.set()
    print(f"OK: {real.CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(pane_process(Path(sys.argv[2]), Path(sys.argv[3])) if sys.argv[1:2] == ["--pane"] else fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
