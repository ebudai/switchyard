"""What a `claude-sdk` pane shows and counts (SYRD-1111): the running turn above the prompt, what prints, and usage.

`PaneDisplay` is the printing half of the pane's controller (`claude_sdk_pane.ClaudeSdkPane`), which owns the turns,
the board's hooks and the input line. How text is laid out is `claude_sdk_view`; the foot it is printed above is
`claude_sdk_input`.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

try:
    from . import claude_sdk_view as _view
except ImportError:  # imported without its package
    import claude_sdk_view as _view  # type: ignore[no-redef]


_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_MODEL_TOKEN_KEYS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")


def usage_tokens(usage: Any) -> int:
    return sum(int(usage.get(key) or 0) for key in _TOKEN_KEYS) if isinstance(usage, Mapping) else 0


def model_usage_tokens(model_usage: Any) -> int | None:
    """All tokens in a per-model usage record (every model, sub-agents too); None when there is none."""
    if not isinstance(model_usage, Mapping) or not model_usage:
        return None
    return sum(int(model.get(key) or 0) for model in model_usage.values() if isinstance(model, Mapping)
               for key in _MODEL_TOKEN_KEYS)


def last_cost_state(path: Path | None) -> dict[str, Any]:
    """The last `cost-state` entry of a Claude transcript, which a resumed session counts on from; {} without one."""
    found: dict[str, Any] = {}
    if path is None or not path.is_file():
        return found
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"cost-state"' not in line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("type") == "cost-state":
                found = obj
    except Exception:
        return found
    return found


def transcript_cost_state(path: Path | None) -> float:
    """Return `totalCostUSD` from the last `cost-state` entry in a Claude transcript, or 0.0."""
    val = last_cost_state(path).get("totalCostUSD")
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0 else 0.0


def _spent(requests: int, tokens: int, cost_usd: float) -> str:
    return f"{requests:,} request{'' if requests == 1 else 's'}, {tokens:,} token{'' if tokens == 1 else 's'}, ${cost_usd:.4f}"


@dataclass
class UsageTotals:
    """What the session has spent: requests to the API, tokens of every kind, and dollars."""

    requests: int = 0
    tokens: int = 0
    total_cost_usd: float = 0.0
    turns: int = 0

    def add(
        self, usage: Mapping[str, Any] | None, cost_usd: float | None = None, *, session_cost_usd: float | None = None,
        requests: int = 0, tokens: int | None = None, session_tokens: int | None = None,
    ) -> str:
        """Count one turn; return what it spent, in words. `tokens` and `session_tokens` are the connection's own
        counts where it gives them, else the turn's `usage` is added up."""
        turn_tokens = usage_tokens(usage) if tokens is None else tokens
        before = self.total_cost_usd
        if isinstance(session_cost_usd, (int, float)) and not isinstance(session_cost_usd, bool):
            self.total_cost_usd = max(self.total_cost_usd, float(session_cost_usd))
        elif isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool):
            self.total_cost_usd += float(cost_usd)
        turn_cost = float(cost_usd) if isinstance(cost_usd, (int, float)) and cost_usd else self.total_cost_usd - before
        self.requests += requests
        self.tokens = self.tokens + turn_tokens if session_tokens is None else session_tokens
        self.turns += 1
        return _spent(requests, turn_tokens, turn_cost)

    def session_words(self) -> str:
        return _spent(self.requests, self.tokens, self.total_cost_usd)


class PaneDisplay:
    """Printing for `ClaudeSdkPane`. Its controller sets `out`, `err`, `environ`, `totals`, `activity`, `_lines` (none
    until the REPL runs), `_ticker`, `_background_open` and `_active_turn_task`, and says how text is redacted."""

    def _heard(self, message: Any) -> None:
        if message is None:
            self.activity.background = []
        else:
            self.activity.note(message)
        self._show_activity()

    def _show_activity(self) -> None:
        """The turn's line and the background work's, above the prompt."""
        if self._lines is not None and self._lines.live:
            self._lines.set_above(self.activity.lines(self._width() - 1, self._redacted))

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(0.5)
            self._show_activity()

    def _turn_starts(self) -> None:
        self.activity.begin()
        if self._ticker is None and self._lines is not None and self._lines.live:
            self._ticker = asyncio.create_task(self._tick())
        self._show_activity()

    def _turn_over(self) -> None:
        """Take the turn's line away, unless another turn still runs. Before the board hears of it."""
        if self._background_open:
            return
        self.activity.end()
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
        self._show_activity()

    def _width(self) -> int:
        """The pane's columns now, or 0 where there is no terminal to fit."""
        return self._lines.size()[0] if self._lines is not None else 0

    def _rows(self, rows: list[str], stream: Any = None) -> None:
        """Print above the prompt; errors go to stderr when it is not the same terminal."""
        stream = stream or self.out
        if self._lines is not None and self._lines.live and getattr(stream, "isatty", lambda: False)():
            self._lines.print(rows)
            return
        stream.write("".join(row + "\n" for row in rows))
        stream.flush()

    def _plain(self, text: str, first: str = "", indent: str = "") -> list[str]:
        width, rows = self._width(), []
        for line in _view.clean(text).split("\n"):
            rows += _view.wrap(line, width, first if not rows else indent, indent)
        return rows

    def _println(self, text: str) -> None:
        self._rows(self._plain(text))

    def _eprintln(self, text: str) -> None:
        self._rows(self._plain(text), self.err)

    def _say(self, markdown: str, label: str = "") -> None:
        """A role's reply, readable. The transcript keeps it as written."""
        width = self._width()
        style = width > 0 and not self.environ.get("NO_COLOR") and self.environ.get("TERM") != "dumb"
        rows = _view.render(markdown, width, style)
        if label and rows:
            fits = not width or _view.columns(label) + _view.columns(rows[0]) <= width
            rows = [label + rows[0], *rows[1:]] if fits else [label.rstrip(), *rows]
        self._rows(rows)

    def _wrote(self, text: str, background: bool, follows: bool) -> None:
        """A message the role wrote, as soon as it is complete (SYRD-1133), a blank line after the turn's earlier one."""
        if background or follows:
            self._println("")
        self._say(text, "[background] " if background else "")

    def _print_usage(self, result: Any) -> None:
        turn = self.totals.add(
            result.usage, result.cost_usd, session_cost_usd=result.session_cost_usd,
            requests=result.requests, tokens=result.tokens, session_tokens=result.session_tokens,
        )
        line, session = f"usage: this turn {turn}", f"session {self.totals.session_words()}"
        joined = f"{line} | {session}"
        fits = not self._width() or len(joined) <= self._width()
        self._rows([joined] if fits else [*self._plain(line, indent="  "), *self._plain(session, "  ", "  ")])

    def _echo(self, sent: str, label: str) -> list[str]:
        """A sent line as the pane keeps it: a board notice by its ticket line."""
        return self._plain(_view.notice_line(sent), label, "  ")

    def _queued(self, sent: str) -> None:
        if not sent.strip():
            return
        if (self._active_turn_task is not None or self._next_line
                or (self._lines is not None and len(self._lines.waiting()) > 1)):
            self._rows([*self._echo(sent, "queued: "), ""])
