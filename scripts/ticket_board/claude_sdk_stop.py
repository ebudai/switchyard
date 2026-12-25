"""Ctrl-C in a `claude-sdk` pane, until nothing runs (SYRD-1116).

Claude Code starts a turn by itself for each background command that finished, one at a time. The next one begins as soon
as the turn before it ends, also when that one was interrupted: measured on claude-agent-sdk 0.2.204, 0.06 s after the
interrupted turn's result. So one interrupt does not stop the role while such news waits.

`TurnStop` interrupts the running turn and each one that follows it at once, and only then is the pane idle. The news of
an interrupted turn stays in the conversation: the next prompt's request carries it. A command that finishes later wakes
the role as before.

A prompt typed meanwhile waits for the stop to end (`over`): Claude Code drops a prompt that is queued behind a turn when
that turn is interrupted, and one sent to a client that is being closed is lost.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

INTERRUPTED_BANNER = "Interrupted · ready for next prompt"  # work_pause reads it on the screen


class TurnStop:
    """One pane's stop. The pane tells it of each background turn's start and end (`changed`)."""

    def __init__(self, pane: Any) -> None:
        self.pane = pane
        self.grace = 5.0  # for an interrupted turn to end, before its client is closed
        self.quiet = 1.0  # with no new turn, before the pane is idle
        self.limit = 10.0  # after which no further turn is interrupted: news without end must not hold the prompt
        self._draining = False
        self._task: asyncio.Task[Any] | None = None
        self._line_dropped = False
        self._changed = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._draining or (self._task is not None and not self._task.done())

    def changed(self) -> None:
        self._changed.set()

    def begin(self) -> None:
        """Stop the background turn that runs."""
        self._task = asyncio.create_task(self._stop())

    def again(self) -> None:
        """Ctrl-C during a stop: it goes on, and a line that waits for it is not sent."""
        self._line_dropped = True

    def cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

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
        pane.hooks.emit("idle", "claude-sdk.Stop", {"session_id": pane.session_id, "cwd": pane.cwd, "interrupted": True},
                        session_id=pane.session_id)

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
