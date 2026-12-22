"""Autonomous mode: board-service operations, automatic Director-write turn-off, base lookup, and CLI helpers (SYRD-1038).

One per-board switch (`ticket_board.set_autonomous_mode`, `autonomous_mode_status`; pgu1088), off by default:

* While on (and the board is not paused: drain wins), tickets in Director-owned review stages (discovered from the
  workflow document: kind == 'review' and owners == ['director']) release their implementer's serial slot so queued
  work wakes. Each release is sticky per ticket until it leaves that stage.
* Only the User and the Director may toggle it; every change is recorded in `autonomous_mode_audit`.
* Any committed Director board write automatically turns it off (`on_caller_role`, called from `app._pg_set_caller_role`)
  and enqueues one `autonomous_mode_summary` notice listing every released ticket's stage, candidate and base.
"""

from __future__ import annotations

import argparse
import contextvars
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

OPERATIONS = frozenset({"set_autonomous_mode"})
CLI_COMMANDS = frozenset({"autonomous_mode", "set_autonomous_mode"})
PATH = "/api/autonomous-mode"
NOTICE_KIND = "autonomous_mode_summary"
_MAIN_REFS = ("refs/remotes/origin/main", "refs/heads/main")
_COMMIT_ID = re.compile(r"[0-9A-Fa-f]{7,40}")
_IN_SET_AUTONOMOUS_MODE: contextvars.ContextVar[bool] = contextvars.ContextVar("in_set_autonomous_mode", default=False)


def _plain(value: Any) -> Any:
    if isinstance(value, (str, bytes, bytearray)):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, (dict, list)):
                return _plain(parsed)
        except (ValueError, TypeError):
            pass
        return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray)) else value
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value.isoformat() if isinstance(value, datetime) else value


def _present(app: Any, conn: Any) -> bool:
    cached = getattr(app, "_autonomous_mode_present", None)
    if cached is True:
        return True
    row = conn.execute(
        "SELECT to_regprocedure('ticket_board.autonomous_mode_status()') IS NOT NULL AS present"
    ).fetchone()
    present = bool(row["present"] if isinstance(row, dict) else row[0]) if row is not None else False
    if present:
        app._autonomous_mode_present = True
    return present


def _resolve_merge_base(app: Any, candidate: str) -> str:
    raw = str(candidate or "").strip()
    if not _COMMIT_ID.fullmatch(raw):
        return ""
    git_dirs = getattr(app, "commit_git_dirs", ()) or ()
    if not git_dirs:
        return ""
    from . import commit_cache_reader, file_size_policy

    for git_dir in git_dirs:
        try:
            reader = commit_cache_reader.cache_reader(Path(git_dir))
            full_candidate = file_size_policy.resolve(reader, raw)
            main_commit = ""
            for ref in _MAIN_REFS:
                try:
                    main_commit = file_size_policy.resolve(reader, ref)
                    break
                except file_size_policy.ScanError:
                    continue
            if not main_commit:
                continue
            return file_size_policy.merge_base(reader, main_commit, full_candidate)
        except (PermissionError, ValueError, file_size_policy.ScanError):
            continue
    return ""


def backfill_bases(app: Any, conn: Any) -> None:
    """Resolve git merge-base for any open-session release whose base_commit is still blank."""
    if not (getattr(app, "commit_git_dirs", ()) or ()):
        return
    rows = conn.execute(
        """
        SELECT r.ticket_id, coalesce(nullif(t.commit_hash, ''), r.candidate, '') AS candidate
          FROM ticket_board.autonomous_mode_releases r
          JOIN ticket_board.autonomous_mode_sessions s ON s.id = r.session_id
          LEFT JOIN ticket_board.tickets t ON t.id = r.ticket_id
         WHERE s.ended_at IS NULL
           AND btrim(coalesce(r.base_commit, '')) = ''
           AND coalesce(nullif(t.commit_hash, ''), r.candidate, '') <> ''
        """
    ).fetchall()
    for row in rows:
        ticket_id = str(row["ticket_id"] if isinstance(row, dict) else row[0])
        candidate = str(row["candidate"] if isinstance(row, dict) else row[1])
        base = _resolve_merge_base(app, candidate)
        if base:
            conn.execute("SELECT ticket_board.record_autonomous_mode_release_base(%s, %s)", (ticket_id, base))


def on_caller_role(app: Any, conn: Any, caller_role: str) -> None:
    """Called from app._pg_set_caller_role: any Director board write automatically turns autonomous mode off."""
    if _IN_SET_AUTONOMOUS_MODE.get() or not getattr(app, "database_url", ""):
        return
    role = str(caller_role or "").strip().lower()
    if not role or role == "user":
        return
    if not _present(app, conn):
        return
    open_row = conn.execute("SELECT id FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL").fetchone()
    if open_row is None:
        return
    is_dir = conn.execute("SELECT ticket_board.actor_is_director(%s) AS yes", (role,)).fetchone()
    if not (is_dir and (is_dir["yes"] if isinstance(is_dir, dict) else is_dir[0])):
        return
    backfill_bases(app, conn)
    conn.execute("SELECT ticket_board.auto_disable_autonomous_mode_if_director()")


def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str,
            ticket_id: str | None = None) -> dict[str, Any]:
    if operation not in OPERATIONS:
        raise ValueError(f"unknown operation {operation}")
    if ticket_id is not None:
        raise ValueError(f"{operation} is the project's, not a ticket's")
    unknown = set(payload) - {"enabled", "reason"}
    if unknown:
        raise ValueError(f"{operation} does not take {', '.join(sorted(unknown))}")
    enabled = payload.get("enabled")
    if type(enabled) is not bool:
        raise ValueError(f"{operation} takes enabled: true or false")
    reason = payload.get("reason")
    if reason is None:
        reason = ""
    if not isinstance(reason, str):
        raise ValueError(f"{operation}'s reason is text")
    if enabled and not reason.strip():
        raise ValueError("turning autonomous mode on needs a reason")
    token = _IN_SET_AUTONOMOUS_MODE.set(True)
    try:
        with app._pg_connect() as conn:
            with conn.transaction():
                app._pg_set_caller_role(conn, caller_role)
                if not enabled:
                    backfill_bases(app, conn)
                row = conn.execute("SELECT ticket_board.set_autonomous_mode(%s, %s) AS result",
                                   (enabled, reason.strip())).fetchone()
                if enabled:
                    backfill_bases(app, conn)
    finally:
        _IN_SET_AUTONOMOUS_MODE.reset(token)
    return {"autonomous_mode": _plain(row["result"] if isinstance(row, dict) else row[0])}


def status(app: Any, _query: Any = None) -> dict[str, Any]:
    """Autonomous mode state, released tickets, and recent audit, read-only."""
    with app._pg_connect() as conn:
        if not _present(app, conn):
            return {"available": False, "enabled": False, "paused": False, "director_review_stages": [],
                    "session": None, "active_releases": [], "recent": [], "audit": []}
        row = conn.execute("SELECT ticket_board.autonomous_mode_status() AS status").fetchone()
    return {"available": True, **_plain(row["status"] if isinstance(row, dict) else row[0])}


def describe(payload: dict[str, Any]) -> str:
    """`ticket-board-read autonomous`: current switch state, released tickets, and audit."""
    if not payload.get("available", True):
        return "Autonomous mode is not available on this board."
    if not payload.get("enabled"):
        lines = ["Autonomous mode is OFF."]
        active = payload.get("active_releases") or []
        if active:
            lines.append("  sticky releases still in stage: "
                         + ", ".join(f"{r['ticket_id']} ({r['stage']})" for r in active))
        for item in (payload.get("recent") or [])[:1]:
            lines.append(
                f"  last session {item['id']}: enabled by {item['began_by']} at {item['began_at']} -- "
                f"{item['reason']}; ended by {item.get('ended_by')} ({item.get('end_trigger')}) at "
                f"{item.get('ended_at')}" + (f" -- {item['end_reason']}" if item.get("end_reason") else "")
                + f" ({item.get('released_count', 0)} ticket(s) released)"
            )
        return "\n".join(lines)
    session = payload.get("session") or {}
    lines = [
        "AUTONOMOUS MODE -- ON" + (" (board is paused; drain wins -- nothing starts while paused)"
                                   if payload.get("paused") else ""),
        f"  session {session.get('id')}, enabled by {session.get('began_by')} at {session.get('began_at')}: "
        f"{session.get('reason')}",
    ]
    stages = payload.get("director_review_stages") or []
    if stages:
        lines.append("  Director-owned review stages: " + ", ".join(stages))
    released = session.get("released") or []
    if released:
        lines.append(f"  released tickets ({len(released)}):")
        for r in released:
            cand = r.get("candidate") or "(none)"
            base = r.get("base") or ("(none)" if cand == "(none)" else "(unknown)")
            lines.append(f"    - {r['ticket_id']}: stage={r['stage']}, candidate={cand}, base={base}")
    else:
        lines.append("  released tickets: none yet")
    lines.append("  turns off automatically on the Director's first board write or when the Director's quota hold clears")
    lines.append("  turn off now: ticket-board-write autonomous-mode --off [--reason-file PATH]")
    return "\n".join(lines)


def add_write_parsers(subparsers: Any, free_text: Callable[..., Any]) -> None:
    """Register `autonomous-mode` (alias `set-autonomous-mode`) on `ticket-board-write`."""
    help_text = ("turn autonomous mode on or off (User or Director only): releases implementers' serial hold in "
                 "Director-owned review stages while the Director is out of quota; turns off automatically on the "
                 "Director's first board write (SYRD-1038)")
    parser = subparsers.add_parser("autonomous-mode", aliases=["set-autonomous-mode"], help=help_text,
                                   description=help_text)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--on", dest="enabled", action="store_true", help="turn autonomous mode on (needs --reason)")
    group.add_argument("--off", dest="enabled", action="store_false", help="turn autonomous mode off")
    free_text(parser, "--reason", help="why (required to turn on; optional to turn off)")


def dispatch_write(client: Any, args: argparse.Namespace, _command: str) -> dict[str, Any]:
    return client.set_autonomous_mode(bool(args.enabled), reason=args.reason or "")
