"""The guides an upgrade left as they are: the Director is told of them, and of what is new in them (SYRD-1223).

An upgrade replaces a guide in the project's `docs/onboarding/` only while nobody has edited it. One it leaves was named in
the upgrade's output alone, so a project went on without what a release had added to it.

- **The upgrade** (`project_onboarding.upgrade_switchyard_onboarding_docs`) compares what the release has now with what the
  release the copy came from had (`change`), and writes two files (`files`): the report, with the changes of each guide,
  beside the project's other generated files, where every role can read it; and a list for the listener, in the state folder
  of the project's account. It runs before the new release's board does, so it can tell the board nothing itself.
- **The listener** (`run`) reads the list when it has changed and gives it to the board, which tells the Director once for
  each text a guide was given (`ticket_board.note_guides_left`, pgu1145): a second upgrade to the same text says nothing.

A guide with nothing new in it is not in the list. A guide is called edited only where the text its copy was made from was
found and differs. Where it cannot be found, the notice and the report say that this cannot be told, and that deleting an
unedited copy is enough; the report then compares with the copy itself.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable

NOTICE_KIND = "guides_left"
REPORT_NAME = "guides-left.md"
#: What the Director's pane is typed of one notice.
NOTICE_ROOM = 200


def list_path(home: str | Path, project: str) -> Path:
    """The listener's list. Not under XDG_STATE_HOME: the upgrade runs as root and does not have the account's settings."""
    return Path(home) / ".local/state/switchyard/guides-left" / f"{project}.json"


def change(name: str, *, copy: str, before: str | None, now: str, why: str) -> dict[str, Any] | None:
    """What is new for the project's `copy` of one guide, or None when nothing is. `before` is what the release the copy came
    from had, None when that cannot be found: then nobody can tell whether the copy was edited."""
    old = copy if before is None else before
    if old.strip() == now.strip():
        return None
    lines = list(difflib.unified_diff(old.splitlines(), now.splitlines(), "the copy here" if before is None else "before", "now",
                                      lineterm=""))
    return {"name": name, "digest": hashlib.sha256(now.encode("utf-8")).hexdigest(), "why": why,
            "edited": before is not None, "sections": _sections(old, now), "diff": "\n".join(lines)}


def _sections(old: str, now: str) -> list[str]:
    """The headings under which `now` has lines that `old` has not, in order."""
    found: list[str] = []
    lines = now.splitlines()
    headings, heading, fenced = [], "the beginning", False
    for line in lines:
        fenced ^= line.startswith("```")
        if line.startswith("#") and not fenced:
            heading = line.lstrip("#").strip()
        headings.append(heading)
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(), lines, autojunk=False).get_opcodes():
        if tag in ("insert", "replace"):
            found += [headings[j] for j in range(j1, j2) if lines[j].strip()]
    return list(dict.fromkeys(found))


def files(left: list[dict[str, Any]], *, report: Path, docs: Path, release: str,
          header: Callable[[str], str]) -> tuple[str, str]:
    """The report's text and the listener's list. `header` gives the line a guide of this release begins with."""
    edited, unknown = _by_edited(left)
    text = [f"# Guides the upgrade to {release[:12]} left as they are", ""]
    if edited:
        text += [f"Edited here, so the upgrade did not replace them: {', '.join(edited)}. Bring what is new in the release, "
                 "below, into your copy by hand, or give up your changes by deleting the copy, which the next upgrade installs "
                 "again.", ""]
    if unknown:
        text += [f"It cannot be told whether these were edited here, because the text they were made from was not found: "
                 f"{', '.join(unknown)}. If nobody here changed a copy, deleting it is enough: the next upgrade installs it "
                 "again. If somebody did, bring what is new, below, into it by hand.", ""]
    for guide in left:
        fence = "`" * 4
        while fence in guide["diff"]:
            fence += "`"
        text += [f"## {guide['name']}", "", f"Your copy: `{docs / guide['name']}` ({guide['why']}).", "",
                 f"When you have brought it in, let your copy begin with this line and an empty one, so that the "
                 "next upgrade tells you only what is new after it:", "", f"    {header(guide['name'])}", "",
                 "New or changed under: " + ("; ".join(guide["sections"]) or "nothing added, only lines taken out") + ".", ""]
        if not guide["edited"]:
            text += ["The text your copy was made from is not known, so this compares with the copy itself: `-` is what your "
                     "copy has and the release has not.", ""]
        text += [f"{fence}diff", guide["diff"], fence, ""]
    listed = {"release": release, "report": str(report), "guides": [{k: g[k] for k in ("name", "digest", "edited")} for g in left]}
    return "\n".join(text) if left else "", json.dumps(listed, indent=1) + "\n"


def _by_edited(guides: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """The names of the guides known to be edited here, and of those of which that cannot be told."""
    return [g["name"] for g in guides if g["edited"]], [g["name"] for g in guides if not g["edited"]]


def message(guides: list[dict[str, Any]], report: str) -> str:
    """The notice: what to do and where first, within what the Director's pane is typed; then as many names as fit."""
    edited, unknown = _by_edited(guides)
    if edited and unknown:
        said = f"GUIDES NOT UPGRADED: do as {report} says. {len(unknown)} may be unedited; edited here: "
    elif edited:
        said = f"GUIDES NOT UPGRADED, edited here: bring in what is new, from {report}: "
    else:
        said = f"GUIDES NOT UPGRADED, maybe unedited: delete a copy nobody changed, else see {report}: "
    names = edited or unknown
    for shown in range(len(names), 0, -1):
        left = len(names) - shown
        whole = said + ", ".join(names[:shown]) + (f" and {left} more" if left else "") + "."
        if len(whole) <= NOTICE_ROOM or shown == 1:
            return whole
    return said


def run(listener: Any, conn: Any, home: str | Path | None = None) -> str:
    """One listener pass: what the board answered, or "" when there is nothing to ask it."""
    path = list_path(home or os.environ.get("HOME") or Path.home(), listener.project)
    try:
        seen = path.stat()
    except OSError:
        return ""
    mark = (seen.st_mtime_ns, seen.st_size, seen.st_ino)
    if getattr(listener, "_guides_left_seen", None) == mark:
        return ""
    try:
        listed = json.loads(path.read_text(encoding="utf-8"))
        guides = [{"name": str(g["name"]), "digest": str(g["digest"]), "edited": g["edited"] is True} for g in listed["guides"]]
        report = str(listed["report"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        listener.logger.warning("the guides an upgrade left could not be read from %s: %s", path, exc)
        listener._guides_left_seen = mark
        return ""
    if not guides:
        listener._guides_left_seen = mark
        return ""
    try:
        row = conn.execute("SELECT ticket_board.note_guides_left(%s::jsonb, %s)",
                           (json.dumps(guides), message(guides, report))).fetchone()
        value = next(iter(row.values())) if isinstance(row, dict) else row[0]
        answer = value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)
    except Exception as exc:  # one pass's failure is logged; the next pass asks again
        listener.logger.warning("guides an upgrade left: %s", str(exc).splitlines()[0] if str(exc) else exc)
        return ""
    if answer != "later":
        listener._guides_left_seen = mark
    if answer == "told":
        listener.logger.info("guides an upgrade left: Director told of %s", ", ".join(g["name"] for g in guides))
    return answer
