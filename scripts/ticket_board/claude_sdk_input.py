"""The `claude-sdk` pane's input line, whose unfinished text survives other output (SYRD-1110).

The terminal edits the line and hands it over on Enter, so the pane does not know what is being typed. When a
background turn prints below it, a bare new prompt would hide that text: the board reads the prompt's row to see
whether somebody is typing (`pane_composer`), would find it empty, and would type its notice into the hidden text and
send both. So `show()` takes the unfinished text back from the terminal and prints it behind the prompt again. Until
that text is sent or erased, the pane edits the line itself; at every other time the terminal does, as before.
"""

from __future__ import annotations

import asyncio
import codecs
import os
import select
import unicodedata
from collections import deque
from typing import Any

try:
    import termios
except ImportError:  # pragma: no cover - not a POSIX terminal
    termios = None  # type: ignore[assignment]

_ERASE, _KILL, _WORD_ERASE, _EOF = "\x7f\b", "\x15", "\x17", "\x04"


def _shown(text: str) -> str:
    """Control characters as the terminal echoes them (`^[`), so the text cannot move the cursor."""
    return "".join(f"^{chr(ord(ch) ^ 64)}" if ord(ch) < 32 or ch == "\x7f" else ch for ch in text)


def _columns(shown: str) -> int:
    return sum(0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in shown)


class PromptInput:
    def __init__(self, stream: Any, out: Any) -> None:
        self.stream, self.out = stream, out
        self.draft = ""
        self._lines: deque[str] = deque()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._ended = False
        self._ready = asyncio.Event()
        self._saved: list[Any] | None = None  # the terminal's own settings, while the pane edits the line
        self._fd = -1
        try:
            if termios is not None and stream.isatty():
                self._fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            pass

    def show(self, prompt: str) -> None:
        """Print the prompt, and behind it whatever has been typed and not sent.

        On a terminal it takes the place of a prompt already on the row: an empty line entered during a turn is read
        only once the next prompt is there. `directorctl` enters one when a notice's reply takes more than a moment.
        """
        if self._fd >= 0:
            self._edit_here()
            if self._saved is not None:
                while select.select([self._fd], [], [], 0)[0] and (data := self._read()):
                    self._take(data)
            if not self.draft:
                self._edit_in_terminal()
        self.out.write(("\r\x1b[K" if self._fd >= 0 else "") + prompt + _shown(self.draft))
        self.out.flush()

    def discard(self) -> None:
        """Ctrl-C: the terminal drops what it holds, so drop what was taken from it."""
        self.draft = ""
        self._lines.clear()
        self._edit_in_terminal()

    async def readline(self) -> str:
        """The next line with its newline, or "" at the end of input."""
        loop = asyncio.get_running_loop()
        if self._fd < 0:
            return await loop.run_in_executor(None, self.stream.readline)
        loop.add_reader(self._fd, self._on_input)
        try:
            while not self._lines and not self._ended:
                self._ready.clear()
                await self._ready.wait()
        finally:
            loop.remove_reader(self._fd)
            self._edit_in_terminal()  # a turn runs next: the terminal echoes what is typed during it
        return self._lines.popleft() if self._lines else ""

    def close(self) -> None:
        self._edit_in_terminal()

    def _on_input(self) -> None:
        if data := self._read():
            self._take(data, echo=self._saved is not None)
            if self._lines or not self.draft:
                self._edit_in_terminal()
            else:
                self._edit_here()
        else:
            self._ended = True
            self._ready.set()

    def _read(self) -> bytes:
        try:
            return os.read(self._fd, 65536)
        except OSError:  # EIO: the terminal is gone
            return b""

    def _take(self, data: bytes, *, echo: bool = False) -> None:
        for ch in self._decoder.decode(data):
            before = self.draft
            if ch in "\r\n":
                self._lines.append(before + "\n")
                self._ready.set()
                self.draft = ""
                if echo:
                    self.out.write("\n")
                continue
            if ch in _ERASE:
                self.draft = before[:-1]
            elif ch == _KILL:
                self.draft = ""
            elif ch == _WORD_ERASE:
                self.draft = before.rstrip()[: len(before.rstrip()) - len((before.split() or [""])[-1])]
            elif ch != _EOF:  # on a line with text, Ctrl-D is nothing to add
                self.draft = before + ch
                if echo:
                    self.out.write(_shown(ch))
                continue
            if echo:
                self.out.write("\b \b" * _columns(_shown(before[len(self.draft):])))
        if echo:
            self.out.flush()

    def _edit_here(self) -> None:
        if self._saved is not None:
            return
        try:
            saved = termios.tcgetattr(self._fd)
            mine = termios.tcgetattr(self._fd)
            mine[3] &= ~(termios.ICANON | termios.ECHO)
            mine[6][termios.VMIN], mine[6][termios.VTIME] = 1, 0
            termios.tcsetattr(self._fd, termios.TCSANOW, mine)
        except termios.error:
            return
        self._saved = saved

    def _edit_in_terminal(self) -> None:
        if self._saved is None:
            return
        try:
            termios.tcsetattr(self._fd, termios.TCSANOW, self._saved)
        except termios.error:
            pass
        self._saved = None
