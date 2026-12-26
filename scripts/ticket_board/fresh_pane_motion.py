"""A fresh Claude pane whose screen moves although nothing runs in it is ready for its notice (SYRD-1089).

Until a provider's first turn ends, the board has only the launcher's or SessionStart's word that its pane is idle, so
the gate compares a few captures and takes any change for work. On 2026-12-23 Claude Code 2.1.354 drew falling snow over
every fresh prompt for about a minute: each role started for its next ticket was held as `pane_content_changed` until it
stopped, and by then the retries had backed off. Five of app's notices in a row waited about two minutes; with the snow
off, the next fresh starts of app and ops were never held. A status line that refreshes each second does the same for ever.

Movement alone therefore says nothing here. What does is proof that no turn can be running:

* **no turn has begun in this process.** `turnless_since` proves it from the hooks and the process's start time, and no
  tool call was recorded since. This is what limits the rule to a fresh pane. Later turns do not all begin with a typed
  prompt, and while an answer streams the footer's "esc to interrupt" is the only sign of one (measured,
  `tests/fixtures/syrd1089_claude_fresh_screens.json`): one phrase of the CLI's is too little to type a notice on;
* **the prompt is there and empty.** Claude's own ruled composer is drawn, holds no text, and no question or menu is
  open. A CLI still starting has not drawn it, and stays held;
* **no working sign.** No spinner line, and in the footer no "esc to interrupt" and no "1 shell": a command a person
  starts with `!` begins no turn, so the process tree is not asked about it either (SYRD-589);
* **the footer can say so.** It is the only sign of some work, and a narrow pane cuts it: at 44 columns to
  "esc to inter…", at 36 to "1 she", and at 28 nothing is left of either, the ready footer exactly (measured at each
  width from 20, in four permission modes). So the pane is wide enough for the whole hint, and its mode line is uncut.

All of it must hold on each of several looks. Then nothing is left for the comparison to find, and it is not made.
Anything else leaves the pane to that comparison, or names the draft or the question that was found. Only Claude Code's
working signs were measured, so every other runtime keeps the plain comparison.
"""

from __future__ import annotations

import re
from typing import Any, Sequence

#: The gate's reason for a fresh pane that is ready, whether or not its screen moves. Not busy.
READY_REASON = "fresh_pane_ready"
#: How often the prompt is looked at, and how far apart.
LOOKS = 3
LOOK_GAP_SECONDS = 0.3
#: The narrowest pane whose footer is believed. Every permission mode shows its whole "esc to interrupt" from 47 columns.
MIN_COLUMNS = 50

#: Claude Code's spinner line: a glyph in the first column, then a word and an ellipsis ("✽ Wibbling…"). A finished
#: turn's line ("✻ Churned for 9s · done 11:42 PM") has none. Transcript bullets, prompts and rules are other glyphs.
_SPINNER = re.compile(r"^[^\w\s●❯>⏵─│╭╰] \S.*(?:…|\.\.\.)")
_INTERRUPT_HINT = "esc to interrupt"
#: The footer while commands run in the background: "⏵⏵ bypass permissions on · 2 shells · ↓ to manage". Looked for below
#: the composer only: a resumed transcript keeps a finished turn's "· 1 shell still running".
_BACKGROUND = re.compile(r"· \d+ shells?\b|· ↓ to manage")
#: The footer line with the permission mode, which these hints follow. A status line or a notice may stand beside it.
_MODE_LINE = re.compile(r"[⏵⏸]+ \S")


def is_spinner(line: str) -> bool:
    """Whether Claude Code draws this line while a turn runs: "✽ Baking… (5s · ↓ 8 tokens)"."""
    return _SPINNER.match(line) is not None


def is_mode_line(line: str) -> bool:
    return _MODE_LINE.search(line) is not None


def _footer(lines: Sequence[str]) -> tuple[int, list[str]]:
    """The composer's width, and the lines under its lower rule."""
    rules = [at for at, line in enumerate(lines) if line.startswith("────")]
    return (len(lines[rules[-1]].rstrip()), list(lines[rules[-1] + 1:])) if rules else (0, [])


def footer_is_whole(lines: Sequence[str]) -> bool:
    """Whether a working sign would have been seen in this footer, had there been one."""
    columns, footer = _footer(lines)
    mode_lines = [line for line in footer if _MODE_LINE.search(line)]
    return columns >= MIN_COLUMNS and bool(mode_lines) and not any("…" in line for line in mode_lines)


def shows_work(lines: Sequence[str]) -> bool:
    """Whether a Claude Code screen shows a turn or a command running."""
    return (any(_INTERRUPT_HINT in line.lower() or _SPINNER.match(line) for line in lines)
            or any(_BACKGROUND.search(line) for line in _footer(lines)[1]))


def _called_a_tool_since(state: Any, started: float) -> bool:
    activity = getattr(state, "tool_activity", None)
    if not isinstance(activity, dict):
        return False
    try:
        return float(activity["at"]) >= started
    except (KeyError, TypeError, ValueError):
        return True  # a record that cannot be read is no proof that nothing ran


def trace(gate: Any, target: str, state: Any) -> Any:
    """The verdict on an idle pane that is provably fresh, or None to compare its screen."""
    from . import claude_background_session, notify_listener as listener

    if not claude_background_session._is_claude_target(gate, target, state):
        return None
    started = gate.turnless_since(target, state)
    if started is None or _called_a_tool_since(state, started):
        return None
    for look in range(LOOKS):
        if look:
            gate.sleeper(LOOK_GAP_SECONDS)
        composing = gate._target_cursor_state(target)
        if (question := gate._open_prompt_trace(target)) is not None:
            return question
        if composing is None:
            return None
        if composing:
            return listener.ActivityTrace(True, "human_composing")
        lines = gate.__dict__.get("_claude_screen_lines", {}).get(target)
        if not lines or not claude_background_session.has_normal_claude_composer(lines)\
                or not footer_is_whole(lines) or shows_work(lines):
            return None
    return listener.ActivityTrace(False, READY_REASON)


def idle_screen_trace(gate: Any, target: str, state: Any) -> Any:
    """What an idle pane's screen says: a fresh Claude pane's by what it shows, any other's by whether it moves."""
    return trace(gate, target, state) or gate._working_timer_idle_probe_trace(target)
