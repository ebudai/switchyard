"""A finished ticket's scratchpads go once nobody needs them (SYRD-1153).

Claude Code gives each session a scratchpad under `/tmp`, which on most hosts is memory, and removes it only together with
the transcript, 30 days later. An ephemeral role starts a session for every ticket and leaves clones of the repository
there: 39 GiB in two days on this host.

* **Which folder is whose is recorded, never guessed.** Claude Code tells the pane's hook the session's `scratchpad_dir`, and
  the hook keeps it in the pane's session record until the next session replaces it. The listener reads those records
  every `NOTE_SECONDS` and keeps session, role and folder in `session-scratchpads/known.json` in the project's session
  store. A folder no pane of this project recorded -- another project's, the User's own session's -- is never looked at.
* **A session's folder goes** when all of this holds:
  - the board has the session down for a ticket, and every ticket it has it down for is done or cancelled;
  - the session is over: no pane has it as its current one, and no running Claude Code says it is in it. A role whose
    record cannot be read counts as still in the last session it was seen in;
  - no open ticket names the folder in its text or a comment, since later rounds and Audit read files there;
  - no open ticket was given to the role in it whose session the board does not know;
  - the folder is ours, is no link, and no process uses it (`folder_removal`).
* **Everything else stays**, a session with no ticket included, and is looked at again in `CLEAN_SECONDS`. One round takes
  `ROUND` folders, those it has tried least recently first: a folder that has to stay holds up no other.

Codex, agy, Hermes and Copilot give a session no such folder. The removal runs in a process of its own, so that no notice
waits for it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .complexity_evidence import _store_of
from .complexity_usage import CLAUDE_RUNTIMES

NOTE_SECONDS = 15.0
CLEAN_SECONDS = 600.0
#: How many folders one round tries at most.
ROUND = 20
#: How much later than the hand-over the pane's own record of the session may be dated.
SKEW_SECONDS = 30.0
REMOVER = Path(__file__).resolve().parent / "folder_removal.py"

PANES_SQL = ("SELECT role, actual_target, session_dir FROM ticket_board.role_runtime_assignments "
             "WHERE coalesce(session_dir, '') <> '' AND coalesce(actual_target, '') <> ''")
TICKETS_SQL = """
SELECT s.session_id, s.ticket_id, t.state FROM ticket_board.ticket_role_sessions s
JOIN ticket_board.tickets t ON t.id = s.ticket_id
WHERE s.session_id = ANY(%s) AND ticket_board.role_session_given(s.handed_at)
UNION SELECT c.session_id, c.ticket_id, t.state FROM ticket_board.ticket_role_contexts c
JOIN ticket_board.tickets t ON t.id = c.ticket_id WHERE c.session_id = ANY(%s)
"""
UNKNOWN_SQL = """
SELECT s.role, extract(epoch FROM ticket_board.role_session_began(s.handed_at, s.recorded_at))
FROM ticket_board.ticket_role_sessions s JOIN ticket_board.tickets t ON t.id = s.ticket_id
WHERE s.session_id = '' AND s.runtime = ANY(%s) AND NOT t.state = ANY(%s) AND ticket_board.role_session_given(s.handed_at)
"""
NAMED_SQL = """
SELECT t.id FROM ticket_board.tickets t WHERE NOT t.state = ANY(%s) AND (
    position(%s IN concat_ws(' ', t.title, t.body, t.implementation, t.audit_prompt, t.blocked_reason)) > 0
    OR EXISTS (SELECT FROM ticket_board.ticket_comments c WHERE c.ticket_id = t.id AND position(%s IN c.text) > 0)) LIMIT 1
"""


def _rows(result: Any) -> list[tuple[Any, ...]]:
    found = [tuple(row.values()) if isinstance(row, dict) else tuple(row) for row in result.fetchall()]
    return [tuple(value.decode("utf-8", "replace") if isinstance(value, bytes) else value for value in row) for row in found]


def _json(path: Path) -> dict[str, Any]:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def is_scratchpad(path: str, session: str) -> bool:
    """Whether the path is one Claude Code gives a session of this account: `claude-<uid>/s/<number>/scratchpad`, or, as
    earlier versions had it, `claude-<uid>/<worktree>/<session>/scratchpad`."""
    return os.path.normpath(path) == path and re.fullmatch(
        rf"/(?:.+/)?claude-{os.geteuid()}/(?:s/[0-9]+|[^/]+/{re.escape(session)})/scratchpad", path) is not None


class Known:
    """The sessions this project's panes had, with their folders, kept in the project's session store."""

    def __init__(self, store: Path) -> None:
        self.path = store / "session-scratchpads" / "known.json"
        self.sessions: dict[str, dict[str, Any]] = {
            session: one for session, one in _json(self.path).items()
            if isinstance(one, dict) and isinstance(one.get("paths"), list) and isinstance(one.get("at"), (int, float))}

    def add(self, session: str, role: str, path: str, at: float) -> bool:
        one = self.sessions.setdefault(session, {"role": role, "paths": [], "at": at})
        if path in one["paths"]:
            return False
        one["paths"].append(path)
        return True

    def drop(self, path: str) -> None:
        for session in [s for s, one in self.sessions.items() if path in one["paths"]]:
            self.sessions[session]["paths"].remove(path)
            if not self.sessions[session]["paths"]:
                del self.sessions[session]

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fresh = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        fresh.write_text(json.dumps(self.sessions, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        fresh.chmod(0o600)
        fresh.replace(self.path)


def note(conn: Any, stores: dict[Path, Known]) -> set[str]:
    """Keep the folder of each pane's current session, and answer which sessions are current."""
    current: set[str] = set()
    for role, target, folder in _rows(conn.execute(PANES_SQL)):
        store = _store_of(Path(folder))
        known = stores.get(store) or stores.setdefault(store, Known(store))
        record = _json(Path(folder) / ("".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in target) + ".json"))
        session, payload = str(record.get("session_id") or ""), record.get("payload")
        if not session:  # none, or not readable now: the last one it had may still be its own
            its = [s for s, one in known.sessions.items() if one["role"] == role]
            current.update(sorted(its, key=lambda s: known.sessions[s]["at"])[-1:])
            continue
        current.add(session)
        path = payload.get("scratchpad_dir") if isinstance(payload, dict) and payload.get("session_id") == session else None
        if record.get("target") == target and isinstance(path, str) and is_scratchpad(path, session):
            if known.add(session, role, path, float(record.get("updated_at") or time.time())):
                known.save()
    return current


def running(home: Path, proc: Path = Path("/proc")) -> set[str]:
    """The sessions that running Claude Code processes of this account say they are in, outside the panes too."""
    try:
        records = [_json(path) for path in (home / ".claude" / "sessions").glob("*.json")]
    except OSError:
        return set()
    return {str(one["sessionId"]) for one in records if one.get("sessionId") and (proc / str(one.get("pid"))).exists()}


def finished(conn: Any, known: dict[str, dict[str, Any]], over: Iterable[str], terminal: set[str]) -> dict[str, list[str]]:
    """The folders nobody needs any more, each with the tickets it was for."""
    over, ends = sorted(over), sorted(terminal)
    if not over or not ends:
        return {}
    tickets: dict[str, dict[str, bool]] = {}
    for session, ticket, state in _rows(conn.execute(TICKETS_SQL, (over, over))):
        tickets.setdefault(session, {})[ticket] = state in terminal
    done = {session for session, of in tickets.items() if all(of.values())}
    for role, began in _rows(conn.execute(UNKNOWN_SQL, (sorted(CLAUDE_RUNTIMES), ends))):
        # An open ticket whose session the board has no name for: it was the one the role was in when it was given.
        then = [s for s, one in known.items() if one["role"] == role and one["at"] <= float(began) + SKEW_SECONDS]
        done.discard(max(then, key=lambda s: known[s]["at"], default=""))
    folders: dict[str, list[str]] = {}
    for session in sorted(done, key=lambda s: known[s]["at"]):
        for path in known[session]["paths"]:
            if any(path in one["paths"] for other, one in known.items() if other not in done):
                continue
            folder = os.path.dirname(path)
            if not _rows(conn.execute(NAMED_SQL, (ends, folder, folder))):
                folders.setdefault(path, []).extend(t for t in sorted(tickets[session]) if t not in folders.get(path, []))
    return folders


def _human(size: int) -> str:
    return f"{size / 1024 ** 3:.1f} GiB" if size >= 1024 ** 3 else f"{size / 1024 ** 2:.0f} MiB"


def _start(state: dict[str, Any], folders: dict[str, list[str]], known: dict[str, dict[str, Any]]) -> None:
    tried = state["tried"] = {path: when for path, when in state.get("tried", {}).items() if path in folders}
    chosen = {path: folders[path] for path in sorted(folders, key=lambda path: tried.get(path, 0))[:ROUND]}  # else the oldest
    tried.update(dict.fromkeys(chosen, max(tried.values(), default=0) + 1))
    child = subprocess.Popen([sys.executable, "-I", "-B", str(REMOVER)], cwd="/", stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    state.update(child=child, folders=chosen)
    try:
        with child.stdin:
            json.dump([{"path": path, "words": [s for s, one in known.items() if path in one["paths"]], "with_empty_parent": True}
                       for path in chosen], child.stdin)
    except OSError:
        pass  # it ended at once; its exit says so


def _collect(listener: Any, state: dict[str, Any], stores: dict[Path, Known]) -> None:
    """What the removal did, once it has ended."""
    child = state.get("child")
    if child is None or child.poll() is None:
        return
    with child.stdout:
        lines = child.stdout.read().splitlines()
    folders, said = state.pop("folders"), state.setdefault("said", {})
    del state["child"]
    if child.returncode:
        listener.logger.warning("Removing finished tickets' scratchpads ended with exit %s: %s", child.returncode, " ".join(lines)[-500:])
    for line in lines:
        try:
            one = json.loads(line)
            path, outcome, why = one["path"], one["outcome"], one["why"]
        except (ValueError, KeyError, TypeError):
            continue
        whose = ", ".join(folders.get(path, []))
        if outcome in ("removed", "gone"):
            for known in stores.values():
                known.drop(path)
                known.save()
            said.pop(path, None)
            if outcome == "removed":
                listener.logger.info("Removed the scratchpad %s of finished %s: %s", path, whose, _human(one["bytes"]))
        elif said.get(path) != outcome:  # once, not every round: who uses it may change each time
            said[path] = outcome
            listener.logger.info("The scratchpad %s of finished %s stays for now, %s: %s", path, whose, outcome, why)


def run(listener: Any, conn: Any, *, now: float | None = None, home: Path | None = None) -> None:
    """One pass of the listener. Never fatal: a folder that stays costs memory, a pass that fails costs notices."""
    now = time.monotonic() if now is None else now
    state = listener.__dict__.setdefault("_session_scratchpads", {"stores": {}, "note_at": now, "clean_at": now})
    if now < state["note_at"]:
        return
    state["note_at"] = now + NOTE_SECONDS
    stores = state["stores"]
    try:
        current = note(conn, stores)
        _collect(listener, state, stores)
        if now < state["clean_at"] or state.get("child") is not None:
            return
        state["clean_at"] = now + CLEAN_SECONDS
        current |= running(home or Path.home())
        for known in stores.values():
            for path in {p for s, one in known.sessions.items() if s not in current for p in one["paths"]}:
                if not os.path.lexists(path):
                    known.drop(path)  # a restart emptied /tmp, or somebody removed it
                    known.save()
        known = {session: one for store in stores.values() for session, one in store.sessions.items()}
        folders = finished(conn, known, set(known) - current, listener.activity_hold._terminal_states())
        if folders:
            _start(state, folders, known)
    except Exception as exc:  # noqa: BLE001
        if state.get("failed") != str(exc):
            state["failed"] = str(exc)
            listener.logger.warning("Finished tickets' scratchpads were not looked at: %s", exc)
