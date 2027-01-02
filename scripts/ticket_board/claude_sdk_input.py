"""The foot of the `claude-sdk` pane: what is above the prompt, and the input line (SYRD-1110, SYRD-1111).

The board reads the prompt's row to see whether somebody is typing (`pane_composer`). Text typed and not sent must be
on that row whatever else prints, or the board would find it empty and type its notice into the hidden text and send
both. So on a terminal the pane edits the line itself for as long as it runs, and everything it prints goes above the
foot: the foot is taken off, the text written, and the foot drawn again, in one write. A line wider than the pane goes
on in rows indented under the prompt, which the board's reader takes together as one draft.

Plain rows and cursor movement only: no full-screen interface.
"""

from __future__ import annotations

import asyncio
import codecs
import os
import select
from collections import deque
from typing import Any, Callable

try:
    import termios
except ImportError:  # pragma: no cover - not a POSIX terminal
    termios = None  # type: ignore[assignment]

try:
    from .claude_sdk_view import columns, prompted
except ImportError:  # imported without its package
    from claude_sdk_view import columns, prompted  # type: ignore[no-redef]

_ERASE, _KILL, _WORD_ERASE, _EOF, _INTR = "\x7f\b", "\x15", "\x17", "\x04", "\x03"
_INDENT = "  "


def _shown(text: str) -> str:
    """Control characters as the terminal echoes them (`^[`), so the text cannot move the cursor."""
    return "".join(f"^{chr(ord(ch) ^ 64)}" if ord(ch) < 32 or ch == "\x7f" else ch for ch in text)


def _draft_rows(prompt: str, draft: str, width: int) -> list[str]:
    """The prompt and the unsent text as rows of at most `width` columns, every character kept.

    Broken after a space where there is one. No continuation row begins with a prompt glyph, which the board would
    take for another prompt's.
    """
    rows: list[str] = []
    head, rest = prompt, _shown(draft)
    while columns(head + rest) > width:
        take, used = 0, columns(head)
        while take < len(rest) and used + columns(rest[take]) <= width:
            used += columns(rest[take])
            take += 1
        space = rest.rfind(" ", 0, take)
        take = space + 1 if space > 0 else max(1, take)
        while 1 < take < len(rest) and prompted(rest[take:]):
            take -= 1
        rows.append(head + rest[:take])
        head, rest = _INDENT, rest[take:]
    return [*rows, head + rest]


class PromptInput:
    def __init__(self, stream: Any, out: Any) -> None:
        self.stream, self.out = stream, out
        self.draft = ""
        self.prompt = ""  # none until the first `show`: nothing is drawn below what prints
        self.above: list[str] = []  # the rows between what was printed and the prompt
        self.on_line: Callable[[str], None] | None = None  # told each line as it is sent
        self.on_interrupt: Callable[[], None] | None = None  # Ctrl-C, read here so ISIG never signals child processes
        self._drawn: list[str] = []  # the foot's rows as they are on the screen
        self._lines: deque[str] = deque()
        self._waited = 0  # how many of them, from the first, a Ctrl-C has left waiting
        self.kept = False  # whether the line last read was one of those
        self._interrupt_first = False  # Ctrl-C arrived for the first pending line before its turn began
        self.interrupted = False  # whether the line last read was hit by Ctrl-C before its turn began
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._ended = False
        self._ready = asyncio.Event()
        self._saved: list[Any] | None = None  # the terminal's own settings, while the pane edits the line
        self._loop: asyncio.AbstractEventLoop | None = None
        self._fd = -1
        try:
            if termios is not None and stream.isatty():
                self._fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            pass

    @property
    def live(self) -> bool:
        """Whether this is a terminal, whose foot can be drawn again."""
        return self._fd >= 0

    def size(self) -> tuple[int, int]:
        """The terminal's columns and rows now; (0, 0) when there is no terminal."""
        if not self.live:
            return 0, 0
        try:
            found = os.get_terminal_size(self._fd)
        except OSError:
            return 80, 24
        return found.columns or 80, found.lines or 24

    def show(self, prompt: str) -> None:
        """Print the prompt, and behind it whatever has been typed and not sent."""
        self.prompt = prompt
        if not self.live:
            self._write(prompt)
            return
        self._edit_here()
        while select.select([self._fd], [], [], 0)[0] and (data := self._read()):
            self._take(data)
        self.redraw()

    def set_above(self, rows: list[str]) -> None:
        """The rows kept between what was printed and the prompt; drawn again only when they change."""
        if self.live and rows != self.above:
            self.above = list(rows)
            if self._drawn:
                self.redraw()

    def print(self, rows: list[str]) -> None:
        """Rows that stay, above the foot. One that would read as a prompt is never left directly above the foot."""
        text = "".join(row + "\n" for row in rows)
        if not self.live:
            self._write(text)
            return
        if rows and prompted(rows[-1]):
            text += "\n"
        if self._drawn:
            self.redraw(text)
        else:
            self._write(text)

    def redraw(self, printed: str = "") -> None:
        """Take the foot off, write `printed`, draw the foot again; also after the pane was resized."""
        if not (self.live and self.prompt):
            return
        width, height = self.size()
        rows = _draft_rows(self.prompt, self.draft, width)
        most = max(1, height - len(self.above) - 2)  # a longer draft shows its end, as a scrolled composer does
        if len(rows) > most:
            rows = [self.prompt + rows[-most].lstrip(), *rows[len(rows) - most + 1:]]
        foot = [*self.above, *rows]
        self._write(self._erase(width) + printed + "\n".join(foot))
        self._drawn = foot

    def _erase(self, width: int) -> str:
        """Move to the foot's first row and clear from there down. A resize may have rewrapped its rows.

        The first row by itself and the rest from the row below: tmux keeps a copy in its scrollback of a screen
        cleared from its top-left corner, which the foot is on in a new or reset pane.
        """
        taken = sum(max(1, -(-columns(row) // width)) for row in self._drawn)
        return (f"\x1b[{taken - 1}A" if taken > 1 else "") + "\r\x1b[2K\x1b7\x1b[1B\x1b[J\x1b8"

    def _write(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()

    def discard(self, *, waiting: bool) -> str:
        """Ctrl-C: drop what is typed, and say what was dropped. The lines that wait go too when `waiting`; else they
        run after the turn that is interrupted."""
        dropped, self.draft = self.draft, ""
        if waiting:
            self._lines.clear()
            self._interrupt_first = False
        self._waited = len(self._lines)
        return dropped

    def put_back(self, line: str) -> None:
        """A line that was read and has not run: it is the next one again."""
        self._lines.appendleft(line + "\n")
        self._waited += 1
        self._interrupt_first = False
        self._ready.set()

    def waiting(self) -> list[str]:
        """The non-empty lines that wait to start their turn, in order."""
        return [line.strip() for line in self._lines if line.strip()]

    def interrupt_pending(self) -> bool:
        """Mark the next non-empty pending line as interrupted before its turn begins.

        A second Ctrl-C while it is already marked drops any lines waiting behind it.
        """
        while self._lines and not self._lines[0].strip():
            self._lines.popleft()
            self._waited = max(0, self._waited - 1)
        if not self._lines:
            self._interrupt_first = False
            return False
        if self._interrupt_first:
            first = self._lines[0]
            self._lines.clear()
            self._lines.append(first)
            self._waited = min(self._waited, 1)
        else:
            self._interrupt_first = True
        return True

    def open(self) -> None:
        """Start reading the terminal and editing its line, until `close`."""
        if self.live and self._loop is None:
            self._edit_here()
            self._loop = asyncio.get_running_loop()
            self._loop.add_reader(self._fd, self._on_input)

    async def readline(self) -> str:
        """The next line with its newline, or "" at the end of input."""
        self.kept = False
        self.interrupted = False
        if not self.live and not self._lines:
            return await asyncio.get_running_loop().run_in_executor(None, self.stream.readline)
        self.open()
        while not self._lines and not self._ended:
            self._ready.clear()
            await self._ready.wait()
        self.kept, self._waited = self._waited > 0, max(0, self._waited - 1)
        if self._lines:
            self.interrupted, self._interrupt_first = self._interrupt_first, False
            return self._lines.popleft()
        return ""

    def close(self) -> None:
        """Take the foot off and give the terminal its own settings back."""
        if self._loop is not None:
            self._loop.remove_reader(self._fd)
            self._loop = None
        if self._drawn:
            self._write(self._erase(self.size()[0]))
            self._drawn, self.prompt = [], ""
        self._edit_in_terminal()

    def _on_input(self) -> None:
        if not select.select([self._fd], [], [], 0)[0]:
            return  # `show` has read it since the loop saw it: reading again would stop the pane
        if data := self._read():
            self._take(data)
            self.redraw()
        else:
            self._ended = True
            self._ready.set()
            if self._loop is not None:
                self._loop.remove_reader(self._fd)

    def _read(self) -> bytes:
        try:
            return os.read(self._fd, 65536)
        except OSError:  # EIO: the terminal is gone
            return b""

    def _take(self, data: bytes) -> None:
        for ch in self._decoder.decode(data):
            before = self.draft
            if ch in "\r\n":  # an empty line, as `directorctl`'s second Enter is, sends nothing
                self.draft = ""
                if before:
                    self._lines.append(before + "\n")
                    self._ready.set()
                    if self.on_line is not None:
                        self.on_line(before)
            elif ch in _ERASE:
                self.draft = before[:-1]
            elif ch == _KILL:
                self.draft = ""
            elif ch == _WORD_ERASE:
                self.draft = before.rstrip()[: len(before.rstrip()) - len((before.split() or [""])[-1])]
            elif ch == _INTR:
                if self.on_interrupt is not None:
                    self.on_interrupt()
            elif ch != _EOF:
                self.draft = before + ch
            elif not before:  # Ctrl-D on an empty line ends the input; on a line with text it is nothing to add
                self._ended = True
                self._ready.set()

    def _edit_here(self) -> None:
        if self._saved is not None:
            return
        try:
            saved = termios.tcgetattr(self._fd)
            mine = termios.tcgetattr(self._fd)
            mine[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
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
