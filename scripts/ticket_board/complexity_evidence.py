"""What shows which conversation a round was worked in, and what it cost (SYRD-1100).

A ticket's notice can reach a pane minutes after the conversation it will be worked in was opened: a pane relaunched for
the ticket's complexity, or cleared and then found busy. The hand-off's own clear or relaunch says how old that
conversation may be. Where the pane's live record has moved on, the pane's own history still says which conversations it
held then, a resumed one among them. A `claude-sdk` pane also leaves what each turn cost beside those records.

`record_turn_cost` runs in the pane; the rest runs under the tenant owner inside the notify listener, and only reads.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from . import session_context

#: How long after a conversation opens its ticket's notice may still be on the way, with nothing else to go by.
SESSION_BIND_WINDOW_SECONDS = 30.0
#: A clear or relaunch older than this belongs to an earlier hand-off, and says nothing about this one.
HANDOFF_EVIDENCE_SECONDS = 3600.0
#: The pane hook's history of the conversations a role's pane has held, beside its session record.
HISTORY_GLOB = "*.resume.log"
COSTS_DIR = "costs"


def _value(row: Any) -> Any:
    return next(iter(row.values())) if isinstance(row, dict) else row[0]


def _handoff_times(conn: Any, ticket_id: str, role: str) -> list[float]:
    """When the board cleared the role's conversation for the ticket, and when it relaunched its pane for it."""
    found: list[float] = []
    for statement in (
        "SELECT max(cleared_at) FROM ticket_board.ticket_role_session_clears WHERE ticket_id = %s AND role = %s",
        "SELECT max(coalesce(switch_started_at, recorded_at)) FROM ticket_board.ticket_complexity_applications "
        "WHERE ticket_id = %s AND role = %s AND pane_relaunched",
    ):
        try:
            row = conn.execute(statement, (ticket_id, role)).fetchone()
            value = _value(row) if row else None
            if value is not None:
                found.append(value.timestamp() if hasattr(value, "timestamp") else float(value))
        except Exception:
            continue
    return found


def fresh_since(conn: Any, ticket_id: str, role: str, handed_at: float) -> float:
    """The earliest a conversation opened for this hand-off can have opened, and so the earliest its work can be."""
    since = handed_at - SESSION_BIND_WINDOW_SECONDS
    for at in _handoff_times(conn, ticket_id, role):
        if handed_at - HANDOFF_EVIDENCE_SECONDS <= at <= handed_at:
            since = min(since, at - session_context.CLEAR_SKEW_SECONDS)
    return since


def board_holds(conn: Any, ticket_id: str, role: str, session_id: str) -> bool:
    """Whether the board already has this conversation as the ticket's: an earlier round of it, or the one proven,
    restored or continued from a sibling for it. Such a one is the ticket's however long ago it opened."""
    for table in ("ticket_role_sessions", "ticket_role_contexts"):
        try:
            if conn.execute(f"SELECT 1 FROM ticket_board.{table} WHERE ticket_id = %s AND role = %s AND session_id = %s "
                            "LIMIT 1", (ticket_id, role, session_id)).fetchone() is not None:
                return True
        except Exception:
            continue
    return False


def _store_of(session_dir: Path) -> Path:
    """The project's shared pane-session store, given a role's own or the shared one."""
    return session_dir.parent.parent if session_dir.parent.name == "roles" else session_dir


def record_turn_cost(session_dir: str, session_id: str, cost: Any) -> None:
    """Keep what a `claude-sdk` turn cost beside the session records.

    The pane's own total goes when it starts fresh or restarts. One line a turn, filed under the conversation; never
    fatal.
    """
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not cost > 0:
        return
    if not session_dir or not session_id or "/" in session_id or session_id in (".", ".."):
        return
    costs = _store_of(Path(session_dir).expanduser()) / COSTS_DIR
    try:
        os.makedirs(costs, mode=0o700, exist_ok=True)
        fd = os.open(costs / f"{session_id}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": time.time(), "cost_usd": cost}, sort_keys=True) + "\n")
    except OSError:
        return


def session_dir(conn: Any, role: str) -> Path | None:
    """The pane-session directory the role's pane registered."""
    try:
        row = conn.execute("SELECT session_dir FROM ticket_board.role_runtime_assignments WHERE role = %s",
                           (role,)).fetchone()
        raw = _value(row) if row else None
    except Exception:
        return None
    if isinstance(raw, (bytes, bytearray, memoryview)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    return Path(str(raw)) if raw else None


def project_store(conn: Any, role: str) -> Path | None:
    """The project's shared pane-session store."""
    own = session_dir(conn, role)
    return _store_of(own) if own is not None else None


def held_sessions(own: Path, *, handed: float, until: float) -> tuple[list[str], list[str]]:
    """The conversation the role's pane held at `handed` (at most one), and those it took up to `until`, in order.

    Only a directory of the role's own says whose a conversation was; a shared one says nothing.
    """
    if own.parent.name != "roles":
        return [], []
    found: list[tuple[float, str]] = []
    for history in own.glob(HISTORY_GLOB):
        try:
            lines = history.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                record = json.loads(line)
                at = float(record["time"])
                if record["event"] in ("recorded", "resumed") and at <= until:  # resumed by the launcher (SYRD-1161)
                    found.append((at, str(record["session_id"])))
            except (ValueError, TypeError, KeyError):
                continue
    found.sort()
    held_then = [session for at, session in found if at <= handed][-1:]
    return held_then, [session for at, session in found if at > handed]


#: How a notice opens that gives a role its ticket, and one that only tells of a change to it.
_NAMES = re.compile(r"^(?:please read \S+ \()?(?:NUDGE )?([A-Z][A-Z0-9]*-\d+) (?:--|is) (.*)", re.M | re.S)
_GIVES = re.compile(r"\bentered \S|\bis active again in \S|\bcontinues here on \S|\bis still in progress\b|\bready for \S"
                    r"|\byour active ticket\b|\bwaiting in your\b|\bstill yours\b|\bit is yours in\b|\bnow assigned to you\b")
_TELLS = re.compile(r"\bthat you own\)|\bwas changed by\b|\bis queued for\b")
#: Prompts Claude Code writes itself, which may quote an earlier notice.
_NOT_A_NOTICE = ("<", "This session is being continued", "Base directory for this skill", "(Re")
#: A long notice arrives as a file to read. Its own text is in one of the next few tool results.
_FILE_LINES = 12


def _prompt_text(record: dict[str, Any], kind: str) -> str:
    content = (record.get("message") or {}).get("content") if isinstance(record.get("message"), dict) else None
    if isinstance(content, str):
        return content if kind == "text" else ""
    parts = [p for p in content if isinstance(p, dict) and p.get("type") == kind] if isinstance(content, list) else []
    texts: list[str] = []
    for part in parts:
        inner = part.get("text") if kind == "text" else part.get("content")
        if isinstance(inner, list):
            inner = " ".join(str(p.get("text") or "") for p in inner if isinstance(p, dict))
        texts.append(str(inner or ""))
    return "\n".join(texts)


def tickets_named(path: Path, parse_time: Any) -> list[tuple[float, str, bool]]:
    """The tickets a Claude conversation was told of, in order: when, which, and whether that gave the role the ticket."""
    found: list[tuple[float, str, bool]] = []
    waiting: tuple[int, int, str] | None = None  # a notice cut short: where it is in `found`, lines left to look in, ticket
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"user"' not in line:
                    continue
                result = '"tool_result"' in line
                if result and waiting is None:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("type") != "user" or record.get("isCompactSummary") or record.get("isMeta"):
                    continue
                if result:
                    index, left, ticket = waiting
                    whole = re.search(rf"{re.escape(ticket)} (?:--|is) (.*)", _prompt_text(record, "tool_result"))
                    if whole:
                        found[index] = (*found[index][:2], bool(_GIVES.search(whole[1])) and not _TELLS.search(whole[1]))
                    waiting = None if whole or left <= 1 else (index, left - 1, ticket)
                    continue
                text = _prompt_text(record, "text")
                at = parse_time(record.get("timestamp"))
                named = None if at is None or text.startswith(_NOT_A_NOTICE) else _NAMES.search(text)
                if named is None:
                    continue
                gives, tells = _GIVES.search(named[0]), _TELLS.search(named[0])
                found.append((at, named[1], bool(gives) and not tells))
                waiting = (len(found) - 1, _FILE_LINES, named[1]) if text.startswith("please read ") and not gives and not tells else None
    except OSError:
        return []
    return found


def cost_of(store: Path | None, session_id: str, *, since: float | None = None, until: float | None = None) -> float | None:
    """What the turns a `claude-sdk` pane recorded for this conversation cost in `[since, until]`; None when none did."""
    if store is None or not session_id or "/" in session_id or session_id in (".", ".."):
        return None
    total, seen = 0.0, False
    try:
        with (store / COSTS_DIR / f"{session_id}.jsonl").open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    record = json.loads(line)
                    at, cost = float(record["at"]), float(record["cost_usd"])
                except (ValueError, TypeError, KeyError):
                    continue
                if (since is None or at >= since) and (until is None or at <= until):
                    total, seen = total + cost, True
    except OSError:
        return None
    return round(total, 6) if seen else None
