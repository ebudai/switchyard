#!/usr/bin/env python3
"""SYRD-1315: Ctrl-C read right after Enter stops the turn as if it had begun, with the real SDK.

* A one-burst `PAID-THEN-HANG <tag> Enter C-c AFTER-<X> Enter` stops `PAID-THEN-HANG <tag>` (shown on screen as
  interrupted and kept in the next request's conversation) and runs `AFTER-<X>` once without a second Ctrl-C.
* A line waiting behind a turn about to begin (`PAID-THEN-HANG <tag> Enter AFTER-QUEUED Enter C-c`, and a second line
  sent while a first line waits in `_stop.over()` during a background stop) gets its `queued:` row and runs once; an
  ordinary prompt at an idle pane gets no `queued:` row.
* A prompt waiting behind a turn that finishes by itself when Ctrl-C arrives in the gap is never lost from the
  conversation.
* Ctrl-C at an empty prompt with nothing sent prints `^C` (not `Interrupted`) and leaves the next prompt working.
* `PromptInput.kept` is False for lines typed after Ctrl-C and True for lines waiting before Ctrl-C.

Needs the package where a host has it (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import claude_sdk_real_package_test as real  # noqa: E402
import draft_splice_test  # noqa: E402,F401
import fixture_processes  # noqa: E402
from claude_sdk_real_package_test import check, until  # noqa: E402
from scripts.ticket_board.claude_sdk_input import PromptInput  # noqa: E402

BANNER = "Interrupted · ready for next prompt"

WHOLE_CONVERSATIONS: list[str] = []
_orig_reply = real.Api.reply


def _recording_reply(self: Any, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    WHOLE_CONVERSATIONS.append(json.dumps(messages))
    return _orig_reply(self, messages)


real.Api.reply = _recording_reply  # type: ignore[method-assign]


def test_prompt_input_kept_and_interrupt_pending() -> None:
    async def run() -> None:
        # 1. Burst: Enter, Ctrl-C, next line -> first is interrupted, next is NOT kept (typed after Ctrl-C).
        inp = PromptInput(io.StringIO(""), io.StringIO())
        inp.on_interrupt = lambda: (inp.discard(waiting=False), inp.interrupt_pending())
        inp._take(b"FIRST\r\x03SECOND\r")
        line1 = await inp.readline()
        check(line1 == "FIRST\n" and inp.interrupted and inp.kept, f"first line: {line1!r} {inp.interrupted} {inp.kept}")
        line2 = await inp.readline()
        check(line2 == "SECOND\n" and not inp.interrupted and not inp.kept,
              f"second line typed after Ctrl-C must not be kept: {line2!r} {inp.interrupted} {inp.kept}")

        # 2. Queued before Ctrl-C -> first is interrupted, second IS kept.
        inp2 = PromptInput(io.StringIO(""), io.StringIO())
        inp2.on_interrupt = lambda: (inp2.discard(waiting=False), inp2.interrupt_pending())
        inp2._take(b"FIRST\rWAITING\r\x03")
        line1 = await inp2.readline()
        check(line1 == "FIRST\n" and inp2.interrupted, f"queued first: {line1!r} {inp2.interrupted}")
        line2 = await inp2.readline()
        check(line2 == "WAITING\n" and not inp2.interrupted and inp2.kept,
              f"waiting line before Ctrl-C must be kept: {line2!r} {inp2.interrupted} {inp2.kept}")

        # 3. Second Ctrl-C while first is already marked drops lines behind it; line typed afterwards runs.
        inp3 = PromptInput(io.StringIO(""), io.StringIO())
        inp3.on_interrupt = lambda: (inp3.discard(waiting=False), inp3.interrupt_pending())
        inp3._take(b"FIRST\rDROPPED\r\x03\x03AFTER\r")
        line1 = await inp3.readline()
        check(line1 == "FIRST\n" and inp3.interrupted, f"double ctrl-c first: {line1!r} {inp3.interrupted}")
        line2 = await inp3.readline()
        check(line2 == "AFTER\n" and not inp3.interrupted and not inp3.kept,
              f"line after double ctrl-c: {line2!r} {inp3.interrupted} {inp3.kept}")

    asyncio.run(run())


def ctrl_c_at_once() -> None:
    with real.real_pane() as rig:
        api = rig.api
        keys = lambda *given: rig.pane.tmux("send-keys", "-t", rig.pane.pane, *given)
        rig.ask("HELLO", "REPLY")
        check("queued: HELLO" not in rig.pane.screen(),
              f"ordinary idle prompt must not get a queued row: {rig.pane.screen()!r}")

        def reset_screen() -> None:
            keys("-R")
            rig.pane.tmux("clear-history", "-t", rig.pane.pane)

        def history() -> str:
            return rig.pane.tmux("capture-pane", "-p", "-S", "-200", "-t", rig.pane.pane).stdout

        # 1. One-burst: Enter, Ctrl-C, next prompt Enter all at once.
        for letter in "ABCDEF":
            tag = f"PAID-THEN-HANG {letter * 3}"
            reset_screen()
            api.hanging.clear()
            api.release.clear()
            api.asked.clear()
            keys(tag, "Enter", "C-c", f"AFTER-{letter}", "Enter")
            until(
                lambda: f"REPLY-TO-AFTER-{letter}" in rig.pane.screen() and rig.record().get("state") == "idle",
                lambda: f"AFTER-{letter} answered without a second Ctrl-C: {rig.record()} {rig.pane.screen()!r}",
                wait=20,
            )
            screen = history()
            check(f"> {tag}" in screen and BANNER in screen,
                  f"interrupted line stays on screen as interrupted: {screen!r}")
            check("LATE" not in screen, f"interrupted turn did not run to completion: {screen!r}")
            seen = [said for said in api.asked if f'"AFTER-{letter}"' in said]
            check(len(seen) == 1, f"AFTER-{letter} answered exactly once: {api.asked}")
            check(tag in WHOLE_CONVERSATIONS[-1],
                  f"interrupted line {tag!r} stays in next request's conversation: {WHOLE_CONVERSATIONS[-1][-400:]}")

        # 2. A line waiting behind a turn about to begin has its `queued:` row and runs once after Ctrl-C.
        reset_screen()
        api.hanging.clear()
        api.release.clear()
        api.asked.clear()
        keys("PAID-THEN-HANG QQQ", "Enter", "AFTER-QUEUED", "Enter", "C-c")
        until(
            lambda: "REPLY-TO-AFTER-QUEUED" in rig.pane.screen() and rig.record().get("state") == "idle",
            lambda: f"AFTER-QUEUED answered after Ctrl-C: {rig.record()} {rig.pane.screen()!r}",
            wait=20,
        )
        screen = history()
        check("queued: AFTER-QUEUED" in screen, f"waiting line behind turn about to begin has queued row: {screen!r}")
        check("> PAID-THEN-HANG QQQ" in screen and BANNER in screen,
              f"first line stays on screen as interrupted: {screen!r}")
        seen = [said for said in api.asked if '"AFTER-QUEUED"' in said]
        check(len(seen) == 1, f"AFTER-QUEUED answered exactly once: {api.asked}")
        check("PAID-THEN-HANG QQQ" in WHOLE_CONVERSATIONS[-1],
              f"interrupted first line stays in conversation: {WHOLE_CONVERSATIONS[-1][-400:]}")

        # 3. Gap case: waiting prompt behind a turn ending by itself with Ctrl-C in 0..0.04s is never lost.
        for i, letter in enumerate("ABCDEFGH"):
            keys("-R")
            api.hanging.clear()
            api.release.clear()
            api.asked.clear()
            rig.send("PAID-THEN-HANG")
            until(api.hanging.is_set, lambda: f"turn runs: {rig.pane.screen()!r}")
            rig.send(f"AFTER-WAIT{letter}")
            until(lambda: f"queued: AFTER-WAIT{letter}" in rig.pane.screen(),
                  lambda: f"waiting prompt queued: {rig.pane.screen()!r}")
            api.release.set()
            time.sleep(0.006 * i)
            keys("C-c")
            until(lambda: rig.record().get("state") == "idle",
                  lambda: f"gap {i} settles idle: {rig.record()} {rig.pane.screen()!r}", wait=20)
            rig.ask(f"AFTER-NEXT{letter}", f"REPLY-TO-AFTER-NEXT{letter}")
            check(f"AFTER-WAIT{letter}" in WHOLE_CONVERSATIONS[-1],
                  f"gap {i}: waiting prompt AFTER-WAIT{letter} lost from conversation: {WHOLE_CONVERSATIONS[-1][-400:]}")

        # 4. Line behind a turn waiting in `_stop.over()` during a background stop has its `queued:` row.
        keys("-R")
        rig.ask("RUN-TILL-one", "STARTED")
        api.hold.clear()
        woken_before = api.woken
        (rig.files / "one").touch()
        until(lambda: api.woken > woken_before and rig.record().get("state") == "busy",
              lambda: f"background turn woken: {api.woken} {rig.record()}")
        keys("-R")
        keys("C-c")
        time.sleep(0.15)
        rig.send("AFTER-ROWA")
        time.sleep(0.15)
        rig.send("AFTER-ROWB")
        until(lambda: "queued: AFTER-ROWB" in rig.pane.screen(),
              lambda: f"AFTER-ROWB behind turn waiting in _stop.over() has queued row: {rig.pane.screen()!r}",
              wait=10)
        check("queued: AFTER-ROWA" not in rig.pane.screen(),
              f"first line waiting in _stop.over() has no queued row: {rig.pane.screen()!r}")
        api.hold.set()
        until(lambda: "REPLY-TO-AFTER-ROWB" in rig.pane.screen() and rig.record().get("state") == "idle",
              lambda: f"AFTER-ROWB answered after background stop: {rig.record()} {rig.pane.screen()!r}", wait=20)

        # 5. Ctrl-C at an empty prompt with nothing sent stays as `^C`.
        keys("-R")
        api.asked.clear()
        keys("C-c")
        until(
            lambda: "^C" in rig.pane.screen() and rig.record().get("state") == "idle",
            lambda: f"empty prompt Ctrl-C prints ^C: {rig.record()} {rig.pane.screen()!r}",
            wait=10,
        )
        screen = rig.pane.screen()
        check(BANNER not in screen, f"empty prompt Ctrl-C does not print interrupted banner: {screen!r}")
        rig.ask("AFTER-EMPTY", "REPLY-TO-AFTER-EMPTY")
        check("queued: AFTER-EMPTY" not in rig.pane.screen(),
              f"ordinary prompt after empty Ctrl-C has no queued row: {rig.pane.screen()!r}")
        seen = [said for said in api.asked if '"AFTER-EMPTY"' in said]
        check(len(seen) == 1, f"AFTER-EMPTY answered once: {api.asked}")
        api.release.set()
        api.hold.set()


def main() -> int:
    if not real.installed():
        return 1
    ctrl_c_at_once()
    test_prompt_input_kept_and_interrupt_pending()
    print(f"OK: {real.CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))
