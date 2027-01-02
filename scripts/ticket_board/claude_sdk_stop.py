"""Ctrl-C in a `claude-sdk` pane, until nothing runs (SYRD-1116).

Claude Code starts a turn by itself for each background command that finished, one at a time. The next one begins as soon
as the turn before it ends, also when that one was interrupted: measured on claude-agent-sdk 0.2.204, 0.06 s after the
interrupted turn's result. So one interrupt does not stop the role while such news waits.

`TurnStop` interrupts the running turn and each one that follows it at once, and only then is the pane idle. The news of
an interrupted turn stays in the conversation: the next prompt's request carries it. A command that finishes later wakes
the role as before.

A prompt typed meanwhile waits for the stop to end (`over`): one sent to a client that is being closed is lost.

A prompt that still waits for a new Claude Code to connect is not ended: it is interrupted once Claude Code has it, or
given up after `connect_limit` (SYRD-1319).

An answered turn is over when Claude Code gives its result (`end_prompt`), however long after the interrupt: until then
the pane is not idle (SYRD-1139). The interrupt ends the turn that runs. A prompt that waits behind that turn is still
answered, once: Claude Code itself goes on to one it already has, and the pane runs the lines it holds. Ctrl-C again
drops them.

A stop ends with its own turn. A prompt that failed before Claude Code had it is never written, and a stop that went on
waiting for that would interrupt the next one (SYRD-1333).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

try:
    from .claude_sdk_turns import KEPT_SOURCE
except ImportError:  # imported without its package
    from claude_sdk_turns import KEPT_SOURCE  # type: ignore[no-redef]

INTERRUPTED_BANNER = "Interrupted · ready for next prompt"  # work_pause reads it on the screen


class TurnStop:
    """One pane's stop. The pane tells it of each background turn's start and end (`changed`)."""

    def __init__(self, pane: Any) -> None:
        self.pane = pane
        self.grace = 5.0  # for an interrupted turn to end, before its client is closed
        self.once_more = 1.0  # after which an answered turn that has not ended is interrupted a second time
        self.quiet = 1.0  # with no new turn, before the pane is idle
        self.limit = 10.0  # after which no further turn is interrupted: news without end must not hold the prompt
        self.connect_limit = 30.0  # for a new Claude Code to take the prompt that is to be stopped (SYRD-1319)
        self._draining = False
        self._task: asyncio.Task[Any] | None = None
        self._ending: asyncio.Task[Any] | None = None  # an answered turn's interrupt, until that turn is over
        self._line_dropped = False
        self._changed = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._draining or any(task is not None and not task.done() for task in (self._task, self._ending))

    def changed(self) -> None:
        self._changed.set()

    def begin(self) -> None:
        """Stop the background turn that runs."""
        self._task = asyncio.create_task(self._stop())

    def end_prompt(self, turn: asyncio.Task[Any]) -> None:
        """Stop what runs while `turn`, the pane's `handle_prompt`, waits for its answer."""
        self._line_dropped = False
        self._ending = asyncio.create_task(self._end_prompt(turn))

    def again(self) -> None:
        """Ctrl-C during a stop: it goes on, and what waits for it is not sent."""
        self._line_dropped = True

    def cancel(self) -> None:
        for task in (self._task, self._ending):
            if task is not None:
                task.cancel()
        self._task = self._ending = None

    async def over(self) -> bool:
        """Wait for a stop under way; False when the line that waited is to be dropped."""
        self._line_dropped = False
        if self._task is not None and not self._task.done():
            await asyncio.wait({self._task})
        return not self._line_dropped

    async def drain(self) -> None:
        """End what runs, and what Claude Code starts by itself next."""
        self._draining, deadline = True, time.monotonic() + self.limit
        try:
            while time.monotonic() < deadline:
                if self.pane._background_open:
                    await self._end_turn()
                elif not self._connected() or not await self._until(lambda: self.pane._background_open, self.quiet):
                    return
        finally:
            self._draining = False

    async def _stop(self) -> None:
        await self.drain()
        pane = self.pane
        pane._turn_over()
        pane._println("\n" + INTERRUPTED_BANNER)
        if pane._at_prompt:
            pane._lines.show(pane._lines.prompt)  # before idle: the board may type as soon as it reads that
        if pane._background_open:  # past the limit, and Claude Code goes on starting turns
            pane._emit_background_start()
            return
        pane._turn_end("idle", "claude-sdk.Stop",
                       {"session_id": pane.session_id, "cwd": pane.cwd, "interrupted": True})

    async def _end_prompt(self, turn: asyncio.Task[Any]) -> None:
        pane, backend = self.pane, self.pane.backend
        give_up = time.monotonic() + self.connect_limit
        while not turn.done():
            prompt = getattr(backend, "_prompt", None)
            if prompt is None and getattr(backend, "connecting", False):  # ending the turn now would lose the line
                if time.monotonic() < give_up:
                    await asyncio.sleep(0.05)
                    continue
                pane._println(f"claude-sdk: Claude Code did not connect within {self.connect_limit:g} s; "
                              "the line was not sent")
                break
            if prompt is None:  # not sent yet, or a backend that does not say
                await pane._send_interrupt()
                await asyncio.sleep(0.2)
                if getattr(backend, "_prompt", None) is None:
                    break
                continue
            written = asyncio.create_task(prompt.written.wait())
            await asyncio.wait({written, turn}, timeout=self.grace, return_when=asyncio.FIRST_COMPLETED)
            written.cancel()
            if prompt.outcome.done() or turn.done():
                return
            prompt.turn_ended.clear()
            behind = pane._background_open  # the turn that runs is not the prompt's
            await pane._send_interrupt()
            if self._connected() and not await self._comes(prompt.turn_ended, self.once_more) and not behind:
                await pane._send_interrupt()  # Claude Code misses one that comes within 2 ms of the prompt
            if self._connected():
                await self._comes(prompt.turn_ended, self.grace)
            if prompt.outcome.done():
                return
            if not prompt.turn_ended.is_set():
                await backend._disconnect_client()
                if behind and not self._line_dropped:  # a new Claude Code is given it
                    pane._lines.put_back(prompt.text)
                break
            if not self._line_dropped:  # another turn ended, and Claude Code goes on to the prompt
                pane._turn_interrupted = False
                pane._println("Interrupted the turn before it; the prompt runs now")
                pane.hooks.emit("busy", KEPT_SOURCE, {"session_id": pane.session_id, "cwd": pane.cwd},
                                session_id=pane.session_id)
                return
        if not turn.done() and not self._draining:  # draining: the prompt's own turn is over
            turn.cancel()

    async def _comes(self, event: asyncio.Event, seconds: float) -> bool:
        try:
            return await asyncio.wait_for(event.wait(), seconds)
        except asyncio.TimeoutError:
            return False

    async def _end_turn(self) -> None:
        pane, turn = self.pane, self.pane._background_generation
        await pane._send_interrupt()
        if await self._until(lambda: not pane._background_open or pane._background_generation != turn, self.grace):
            return
        await pane.backend._disconnect_client()  # ends the turn first; the pane is idle once the client is closed

    def _connected(self) -> bool:
        """Whether a Claude Code is there to start a turn."""
        backend = self.pane.backend
        return getattr(backend, "_client", None) is not None and not backend._client_dead

    async def _until(self, met: Callable[[], bool], seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while not met():
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), deadline - time.monotonic())
            except asyncio.TimeoutError:
                return met()
        return True
