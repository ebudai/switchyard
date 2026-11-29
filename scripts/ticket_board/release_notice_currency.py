"""Whether a held "release ready" notice still says something true when it is about to be delivered (SYRD-918).

root's `./install` tells each tenant's Director that a release is ready (`scripts/release_notice.py`,
`ticket_board.note_release_available`), with a text fixed when it is queued: "Release <new> is installed on this
host and ready for <project>, which runs <current>". A notice is held while the Director's pane cannot take it --
sapi was drained for a day -- and was then delivered as queued: sapi's Director, already upgraded to 9b8642e3, was
told one by one of d5cdb26c, 1d116d91 (whose deploy had rolled back on syrd) and 17f3ee55, each "which runs f05a1b37".

So the listener asks, for each release notice, at claim and again just before the send
(`notification_eligibility`), and drops it as stale when:
* **its release is the one running.** That is the listener's own release, read from the path it runs from: a deploy
  stops the listener, switches the release and starts it again, so it runs what was deployed;
* **a later release was announced on this board since.** The board's own record of root's announcements
  (`release_notices.noticed_at`) orders them, and the newest supersedes every older one still held;
* **the project deployed another release since it was queued** (running is not the notice's `current`), **and that
  release is the newer one.** It is ordered by the same record, or, for a running release root never announced here,
  by when the two release directories were installed beside the listener's own.

A notice still current is delivered saying what runs now (`current_text`). Root's own side skips a release the
deployed one already contains (`release_notice.run`, by ancestry in the installing checkout).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .build_identity import build_id_from_release_path

KIND = "release_available"
COMMIT = re.compile(r"[0-9a-f]{40}")


def running_release(module: Path | None = None) -> str:
    """The release this listener runs: the `releases/<commit>` its own code is in; '' when it runs from a checkout."""
    return build_id_from_release_path(module or Path(__file__))


def release_root(module: Path | None = None) -> Path | None:
    """The directory the running release was installed in, beside the others: `releases/`; None from a checkout."""
    parts = (module or Path(__file__)).resolve().parts
    for index, part in enumerate(parts[:-1]):
        if part == "releases" and COMMIT.fullmatch(parts[index + 1]):
            return Path(*parts[: index + 1])
    return None


def _value(row: Any, key: str, index: int) -> Any:
    if row is None:
        return None
    return row[key] if isinstance(row, dict) else row[index]


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray, memoryview)) else str(value or "")


def _installed_before(older: str, newer: str, root: Path | None) -> bool | None:
    """Whether release `older` was installed before `newer`, by their directories; None when that cannot be told."""
    if root is None:
        return None
    try:
        return os.stat(root / older).st_mtime < os.stat(root / newer).st_mtime
    except OSError:
        return None


def stale_reason(conn: Any, parsed: dict, *, running: str | None = None, root: Path | None = None) -> str | None:
    """Why a held release notice no longer holds, or None while it does."""
    commit, told = str(parsed.get("commit") or ""), str(parsed.get("current") or "")
    if not COMMIT.fullmatch(commit):
        return None
    running = running_release() if running is None else running
    if running == commit:
        return f"it runs {commit[:12]} already"
    later = conn.execute(
        "SELECT later.commit AS commit FROM ticket_board.release_notices later, ticket_board.release_notices this "
        "WHERE this.commit = %s AND later.noticed_at > this.noticed_at ORDER BY later.noticed_at DESC LIMIT 1",
        (commit,)).fetchone()
    if later is not None:
        return f"a later release, {_text(_value(later, 'commit', 0))[:12]}, was announced since"
    if not COMMIT.fullmatch(running or "") or running == told:
        return None  # nothing deployed since it was queued, or this listener cannot say what runs: it holds
    announced = conn.execute(
        "SELECT running.noticed_at < this.noticed_at AS older FROM ticket_board.release_notices running, "
        "ticket_board.release_notices this WHERE running.commit = %s AND this.commit = %s", (running, commit)).fetchone()
    older = _value(announced, "older", 0)
    if older is None:
        older = _installed_before(running, commit, release_root() if root is None else root)
    if older is False:
        return f"it deployed {running[:12]} since, which is the newer release"
    return None


def current_text(parsed: dict, message: str, *, running: str | None = None) -> str:
    """The notice as it is delivered: naming the release the project runs now, when that changed since it was queued."""
    told = str(parsed.get("current") or "")
    running = running_release() if running is None else running
    if not COMMIT.fullmatch(running or "") or not COMMIT.fullmatch(told) or running == told:
        return message
    text = message.replace(f", which runs {told}.", f", which runs {running}.", 1)
    return text.replace("What changed (", f"What changed since {told[:12]}, which it ran when this was queued (", 1)


def _parsed(kind: str, payload: str) -> dict | None:
    if kind != KIND:
        return None
    try:
        parsed = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def premise(conn: Any, kind: str, payload: str) -> str | None:
    """For a dropped notice's trace: why a release notice went stale; None for any other notice."""
    parsed = _parsed(kind, payload)
    return stale_reason(conn, parsed) if parsed is not None else None


def delivered_text(kind: str, payload: str, message: str) -> str:
    """The text a notice is typed with: a release notice names what runs now; any other notice as it is."""
    parsed = _parsed(kind, payload)
    return current_text(parsed, message) if parsed is not None else message
