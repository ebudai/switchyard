"""What a pane's screen says of a turn its record does not settle (SYRD-1128, SYRD-1183).

A pane's record can be wrong about a turn in two ways, both measured:

* **It says busy for ever.** A turn stopped with Escape runs no hook. Once the record is two minutes old the activity gate
  asks the screen.
* **The screen stands still in a live turn.** An answer that pauses changes nothing for minutes, so a still screen is no
  proof that the turn ended.

So the screen is read for what the CLI writes on it, not only for whether it moves.

**A turn is running, whatever the record says or how old it is**, while Claude Code or Codex says "esc to interrupt".
Codex says it in one of two places: in the footer once an answer has begun, else in its status row, under which the footer
is the idle one (0.177.4 to 0.180.0, tests/fixtures/syrd1128_codex_screens.json; 0.144.1 always shows the row). The row
counts only in its own place, above the prompt with nothing but waiting messages between: an answer or a command may quote
it. Both CLIs drop the words within 20 ms of their Stop hook (tests/fixtures/syrd1183_probe).

**What cannot be told leaves the record's busy standing.** The words are not always there in a live turn: the shortcut help
(`?`) replaces the footer and stands under Codex's row, and a narrow Claude Code footer leaves them out
(tests/fixtures/syrd1183_states.json). So an old busy record is over only when the screen also shows this:

* agy: its idle footer under an empty prompt. During a turn "esc to cancel" is there (1.5.1 to 1.6.4,
  tests/fixtures/syrd1128_agy_interrupt.json).
* Codex: today's footer ("← for agents"), or its own line that it was interrupted, under the last prompt it was given.
  0.166 has no such footer and shows no sign of a paused turn.
* Claude Code: its footer, with no spinner line above the prompt.

`restart-role` (scripts/restart_busy.py) and the gate both decide by this module.
"""

from __future__ import annotations

import re
from typing import Any, Iterator, Sequence

#: The gate's reason for a turn its screen shows. Busy.
REASON = "turn_on_screen"
#: A part of the footer of its own. Codex's status line, just above, names the conversation by its first prompt, which may
#: say the same words.
_INTERRUPT_HINT = re.compile(r"(?:^|· )\s*esc to interrupt\b")
#: Codex's status row, whose first words change: "• Working (3s • esc to interrupt)". A narrow pane cuts its end off.
_CODEX_STATUS = re.compile(r"[•◦] \S.*\(\d[\dhms ]*(?: •|…)")
#: Messages typed during a turn wait between the status row and the prompt, under one of these.
_CODEX_WAITING = ("• Queued follow-up inputs", "• Messages to be submitted")
#: How the footer of Codex 0.177 and later starts, at every width. 0.166's has none, and no sign of a turn in it either.
_CODEX_FOOTER = "← for agents"
#: Other lines that start with "■" are errors, also of a command that Codex refused while a turn went on.
_CODEX_PROMPT, _CODEX_ENDED = "› ", "■ Conversation interrupted"


def _composer_top(lines: Sequence[str], row: int) -> int:
    """The line above which the composer at `row` starts: its rule where it has one, else its prompt."""
    top = min(row, len(lines))
    while 0 < top < len(lines) and lines[top].lstrip()[:1] not in ("›", "❯", ">"):
        top -= 1  # a draft of several lines
    return top - 1 if top and lines[top - 1].startswith("────") else top


def _blocks_above(lines: Sequence[str], row: int) -> Iterator[str]:
    """The first line of each block of lines above the composer, the nearest block first."""
    first = ""
    for line in reversed(lines[:_composer_top(lines, row)]):
        if line.strip():
            first = line
        elif first:
            yield first
            first = ""
    if first:
        yield first


def _codex_status_row(lines: Sequence[str], row: int) -> bool:
    for first in _blocks_above(lines, row):
        if not first.startswith(_CODEX_WAITING):
            return _CODEX_STATUS.match(first) is not None
    return False


def shows_turn(lines: Sequence[str], row: int) -> bool:
    """Whether Claude Code or Codex says, under the composer at `row` or in Codex's status row, that a turn runs."""
    return any(_INTERRUPT_HINT.search(line) for line in lines[row + 1:]) or _codex_status_row(lines, row)


def _below(lines: Sequence[str], row: int) -> list[str]:
    return [line.strip() for line in lines[row + 1:] if line.strip()]


def _codex_footer(below: list[str]) -> str:
    """Which idle footer Codex drew under its prompt: "today", "older" (0.166's), or "" for neither."""
    from . import pane_composer

    if any(line.startswith(_CODEX_FOOTER) for line in below):
        return "today"
    return "older" if any(line.startswith(pane_composer.FOOTER_SHORTCUT_HINT) for line in below) else ""


def idle_prompt(lines: Sequence[str], row: int) -> bool:
    """Whether the composer at `row` is agy's, Codex's or Claude Code's with no turn running. `shows_turn` came first."""
    from . import claude_background_session as cbs, fresh_pane_motion, pane_composer

    if row >= len(lines):
        return False
    glyph, below = lines[row].lstrip()[:1], _below(lines, row)
    if glyph == ">":  # agy: "esc to cancel" stands here during a turn, and a list of tasks above it while one runs
        rules = [line for line in below if set(line) == {pane_composer.RULE_CHAR}]
        return len(rules) == 1 and len(below) == 2 and below[1].startswith(pane_composer.FOOTER_SHORTCUT_HINT)
    if glyph == "›":
        # Without today's footer, a prompt it was given may be a turn whose answer has paused: 0.166 shows no sign of one.
        # With it, the prompt may be an earlier one: a resumed conversation shows them, and has no record.
        footer = _codex_footer(below)
        return footer == "today" or footer == "older" and not any(line.startswith(_CODEX_PROMPT) for line in lines[:row])
    return glyph == "❯" and cbs.has_normal_claude_composer(lines) and fresh_pane_motion.footer_is_whole(lines) \
        and not fresh_pane_motion.shows_work(lines)


def _codex_untold(lines: Sequence[str], row: int) -> bool:
    """Whether Codex shows neither today's footer nor, under the last prompt it was given, that it was interrupted."""
    if _codex_footer(_below(lines, row)) == "today":
        return False
    above = lines[:_composer_top(lines, row)]
    given = max((at for at, line in enumerate(above) if line.startswith(_CODEX_PROMPT)), default=0)
    return not any(line.startswith(_CODEX_ENDED) for line in above[given:])


def _claude_untold(lines: Sequence[str], row: int) -> bool:
    """Whether Claude Code shows a turn's spinner line above its prompt, or something else in its footer's place."""
    from . import fresh_pane_motion, pane_composer

    if fresh_pane_motion.is_spinner(next(_blocks_above(lines, row), "")):
        return True
    return not any(fresh_pane_motion.is_mode_line(line) or line.startswith(pane_composer.FOOTER_SHORTCUT_HINT)
                   for line in _below(lines, row))


def _untold(source: str, lines: Sequence[str], row: int) -> bool:
    if source.startswith("codex."):
        return _codex_untold(lines, row)
    return _claude_untold(lines, row) if source.startswith("claude") else not idle_prompt(lines, row)


def _last_screen(gate: Any, target: str) -> tuple[list[str] | None, int]:
    """The lines and the cursor's row of the last capture `_target_cursor_state` took; None when it took none."""
    return gate.__dict__.get("_claude_screen_lines", {}).get(target), gate.__dict__.get("_screen_rows", {}).get(target, 0)


def live_trace(gate: Any, target: str) -> Any:
    """Busy while the gate's last capture shows a turn; None when it shows none, or there is no capture."""
    from . import notify_listener as listener

    lines, row = _last_screen(gate, target)
    return listener.ActivityTrace(True, REASON) if lines is not None and shows_turn(lines, row) else None


def unended_trace(gate: Any, target: str, state: Any) -> Any:
    """Look at a pane whose busy record is old: why its turn may still run, or None when the screen says that it ended.

    A question, a draft and a screen that cannot be read hold the pane too, and are named first.
    """
    from . import notify_listener as listener

    composing = gate._target_cursor_state(target)
    if (question := gate._open_prompt_trace(target)) is not None:
        return question
    lines, row = _last_screen(gate, target)
    if composing is None or lines is None:
        return listener.ActivityTrace(True, "cursor_state_unavailable")
    if composing:
        return listener.ActivityTrace(True, "human_composing")
    if (turn := live_trace(gate, target)) is not None:
        return turn
    # A hook that spoke meanwhile has begun or ended a turn: the next look reads its word.
    if _untold(state.source, lines, row) or gate.state_store.read(target) != state:
        return listener.ActivityTrace(True, "hook_busy")
    return None
