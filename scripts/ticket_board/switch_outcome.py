"""What is left of a role after its pane was replaced and the replacement did not come up (SYRD-1126).

The Director's alert once said "no replacement session is running" for four sessions that were all alive: it knew only
that the start had failed. The switch helper (`scripts/provider_fallback_switch.py`) now looks, ends a session that is
still there, and answers `replacement`; only that answer is repeated here.
"""

from __future__ import annotations

from typing import Any, Mapping


def replacement_of(answer: Mapping[str, Any]) -> str:
    """The helper's own word on its replacement session: `none`, `ended`, `running`, or "" when it did not say."""
    word = answer.get("replacement")
    return word if word in ("none", "ended", "running") else ""


def describe(role: str, pane_killed: bool | None, replacement: str = "") -> str:
    """One sentence on what runs for `role` now; what nobody checked is said as not known."""
    old = {True: "The old pane was stopped", False: "There was no old pane"}.get(pane_killed)
    if replacement == "none":
        return f"{old or 'The old pane may have been stopped'} and no replacement session is running for {role}."
    if replacement == "ended":
        return (f"{old or 'The old pane may have been stopped'}. The replacement session was running, but its start "
                f"could not be confirmed, so it was ended: nothing is running for {role}.")
    if replacement == "running":
        return (f"{old or 'The old pane may have been stopped'}. The replacement's start could not be confirmed, "
                f"and the session could not be ended: it is STILL RUNNING for {role}, without a window slot or notices.")
    return f"{old or 'The old pane may have been stopped'}; a replacement may be running unrecorded for {role}."


def short(text: str, limit: int = 600) -> str:
    """`text` on one line, cut in its middle: a reason starts with what was refused and may end with its cause."""
    line = " ".join(str(text or "").split())
    if len(line) <= limit:
        return line
    head = limit * 2 // 3
    return f"{line[:head].rstrip()} [...] {line[-(limit - head):].lstrip()}"


def launcher_words(said: str) -> str:
    """What the launcher printed during a start, for a notice: each line once, without its own name (SYRD-1155)."""
    lines = [line.strip().removeprefix("team-launcher: ") for line in said.splitlines() if line.strip()]
    return short(" / ".join(dict.fromkeys(lines)))


def starts_again(role: str) -> str:
    """What the board does next for a role it recorded as left without a session (`role_session_loss`)."""
    return (f"The board starts {role} again by itself, at once and then when its provider's hold ends; "
            "you are told if that fails too. To do it by hand:")
