"""What is settled about a Hermes role that names no model, kept beside its session record (SYRD-1141).

Such a role runs the default model of its account's Hermes setup, which can cost money on OpenRouter
(`scripts/hermes_default_model.py`). One small file in the role's session store says, for the default it was last found
with, whether a person accepted that and whether the Director was told. So a start says it once, and again only when
the account's default changes. The runtime registration takes what is not told yet to the board, which tells the
Director (`note_hermes_default`), and only the board's answer marks it told.

The pane's registration script reads this file standalone, so it imports only the standard library.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from typing import Any

SUFFIX = ".hermes_default"
#: What the default is: free, paid, or not known (it cannot be read, or names no model).
FREE, PAID, UNKNOWN = "free", "paid", "unknown"
MAX_BYTES = 4096


def path(target: str, session_dir: Path | str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in target)
    return Path(session_dir).expanduser() / f"{safe}{SUFFIX}"


def parsed(text: str) -> dict[str, Any]:
    """The note in `text`, or {} for anything that is not one."""
    try:
        found = json.loads(text[:MAX_BYTES])
    except ValueError:
        return {}
    if not isinstance(found, dict) or found.get("kind") not in (FREE, PAID, UNKNOWN) or not isinstance(found.get("model"), str):
        return {}
    return {"kind": found["kind"], "model": found["model"], "accepted": found.get("accepted") is True,
            "told": found.get("told") is True}


def read(target: str, session_dir: Path | str) -> dict[str, Any]:
    try:
        return parsed(path(target, session_dir).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return {}


def write(target: str, session_dir: Path | str, note: dict[str, Any]) -> None:
    """Best effort: a start never depends on it, and what is not kept is said again."""
    place = path(target, session_dir)
    staged = place.with_name(f".{place.name}.{os.getpid()}.tmp")
    try:
        place.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        staged.write_text(json.dumps(note, sort_keys=True) + "\n", encoding="utf-8")
        staged.replace(place)
    except OSError:
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)


def pending(target: str, session_dir: Path | str) -> dict[str, str] | None:
    """What the Director has still to be told of this pane's role, or None."""
    note = read(target, session_dir)
    if not note or note["accepted"] or note["told"]:
        return None
    return {"kind": note["kind"], "model": note["model"]}


def told(target: str, session_dir: Path | str) -> None:
    note = read(target, session_dir)
    if note:
        write(target, session_dir, {**note, "told": True})
