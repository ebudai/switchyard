"""The events that need the User, as this board recorded them, for the host's phone bridge (SYRD-714, SYRD-1018).

GET /api/user-events?after=<id>&limit=<n> answers `ticket_board.user_events_after`: at most 50 events after an id,
oldest first, each with its stable key, kind, ticket, short title and whether it still stands, and the latest id the
board holds. It is a read and nothing else: it acknowledges, suppresses and changes nothing, and it never reads the
role-pane notification queue. A board whose schema predates the record answers `{"available": false}`.

POST /api/user-events/delivery (root-only, SYRD-1018) records the host bridge's latest poll timestamp, non-secret
health, and per-event delivery outcomes (`pending`, `sent`, `dead`, `suppressed`, `drained`) so the tenant Director
can inspect delivery status via GET /api/user-notices and `ticket-board-read user-notices`.
"""

from __future__ import annotations

import json
import socket
from datetime import datetime, timezone
from typing import Any

from . import local_peer_authority, ui_user_identity

PATH = "/api/user-events"
DELIVERY_PATH = "/api/user-events/delivery"
NOTICES_PATH = "/api/user-notices"
MAX_EVENTS = 50
MAX_DELIVERY_STATUSES = 50
DELIVERY_STATES = frozenset({"pending", "sent", "dead", "suppressed", "drained"})
#: Peer UID allowed to report host bridge delivery status (0 = root; tests may override in-process).
TRUSTED_BRIDGE_UID = 0


def _number(query: dict[str, list[str]], name: str, default: int) -> int:
    text = (query.get(name) or [""])[0].strip()
    if not text:
        return default
    if not text.isdigit() or len(text) > 18:
        raise ValueError(f"{name} must be a non-negative whole number")
    return int(text)


def read(app: Any, query: dict[str, list[str]]) -> dict[str, Any]:
    after, limit = _number(query, "after", 0), min(max(_number(query, "limit", 20), 1), MAX_EVENTS)
    with app._pg_connect() as conn:
        row = conn.execute("SELECT to_regprocedure('ticket_board.user_events_after(bigint, integer)') IS NOT NULL "
                           "AS present").fetchone()
        if not (row["present"] if isinstance(row, dict) else row[0]):
            return {"available": False, "project": getattr(app, "project", "")}
        row = conn.execute("SELECT ticket_board.user_events_after(%s, %s) AS events", (after, limit)).fetchone()
    value = row["events"] if isinstance(row, dict) else row[0]
    answer = json.loads(value) if isinstance(value, str) else dict(value or {})
    return {"available": True, "project": getattr(app, "project", ""), **answer}


def _require_root_bridge(handler: Any) -> None:
    """Prove the caller is root's host bridge: Unix-socket SO_PEERCRED uid==0, or non-proxied loopback TCP uid==0.

    On a provisioned host board `allowed_peer_uids()` admits only the tenant account and board service, never uid 0;
    this route therefore reads kernel `SO_PEERCRED` directly instead of calling `require_allowed_peer()` (SYRD-1018).
    """
    if (getattr(handler, "role_authority", None) is not None
            or getattr(getattr(handler, "connection", None), "family", None) == socket.AF_UNIX):
        creds = getattr(handler, "_local_peer_credentials", None)
        if creds is None:
            creds = local_peer_authority.peer_credentials(handler.connection)
        if creds is None or creds.uid != TRUSTED_BRIDGE_UID:
            raise PermissionError("only root's host notification bridge may record delivery status")
        return
    if ui_user_identity.proxied(handler.headers):
        raise PermissionError("proxied requests may not record notification bridge delivery status")
    uid = ui_user_identity.tcp_peer_uid(handler.connection)
    if uid != TRUSTED_BRIDGE_UID:
        raise PermissionError("only root's host notification bridge may record delivery status")


def _clean_text(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _iso_timestamp(value: object) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    text = str(value).strip()
    return text[:64] if text else None


def record_delivery(handler: Any, payload: Any) -> None:
    """POST /api/user-events/delivery: root's host bridge reports poll health and per-event delivery outcomes."""
    _require_root_bridge(handler)
    if not isinstance(payload, dict):
        raise ValueError("delivery status payload must be a JSON object")
    bridge_enabled = payload.get("bridge_enabled", False)
    if type(bridge_enabled) is not bool:
        raise ValueError("bridge_enabled must be true or false")
    bridge_problem = _clean_text(payload.get("bridge_problem"), 300)
    raw_statuses = payload.get("statuses", [])
    if not isinstance(raw_statuses, list) or len(raw_statuses) > MAX_DELIVERY_STATUSES:
        raise ValueError(f"statuses must be a list of at most {MAX_DELIVERY_STATUSES} entries")
    cleaned: list[dict[str, Any]] = []
    for item in raw_statuses:
        if not isinstance(item, dict):
            raise ValueError("each delivery status entry must be an object")
        event_id = item.get("event_id")
        state = str(item.get("state") or "").strip()
        attempts = item.get("attempts", 0)
        if type(event_id) is not int or event_id <= 0:
            raise ValueError("event_id must be a positive integer")
        if state not in DELIVERY_STATES:
            raise ValueError(f"state must be one of {', '.join(sorted(DELIVERY_STATES))}")
        if type(attempts) is not int or attempts < 0:
            raise ValueError("attempts must be a non-negative integer")
        cleaned.append({
            "event_id": event_id,
            "state": state,
            "reason": _clean_text(item.get("reason"), 300),
            "attempts": attempts,
            "receipt": _clean_text(item.get("receipt"), 128),
            "finished_at": _iso_timestamp(item.get("finished_at")),
        })
    with handler.app._pg_connect() as conn:
        with conn.transaction():
            present = conn.execute(
                "SELECT to_regprocedure('ticket_board.record_user_notice_status(boolean, text, jsonb)') IS NOT NULL AS present"
            ).fetchone()
            if not (present["present"] if isinstance(present, dict) else present[0]):
                handler.send_json({"available": False, "project": getattr(handler.app, "project", "")})
                return
            row = conn.execute(
                "SELECT ticket_board.record_user_notice_status(%s, %s, %s::jsonb) AS result",
                (bridge_enabled, bridge_problem, json.dumps(cleaned)),
            ).fetchone()
    value = row["result"] if isinstance(row, dict) else row[0]
    answer = json.loads(value) if isinstance(value, str) else dict(value or {})
    handler.send_json({"available": True, "project": getattr(handler.app, "project", ""), **answer})


def read_notices(app: Any, query: dict[str, list[str]]) -> dict[str, Any]:
    """GET /api/user-notices?limit=<n>: recorded Director `notify-user` notices and their bridge delivery status."""
    limit = min(max(_number(query, "limit", 20), 1), MAX_EVENTS)
    with app._pg_connect() as conn:
        present = conn.execute(
            "SELECT to_regprocedure('ticket_board.director_notices_status(integer)') IS NOT NULL AS present"
        ).fetchone()
        if not (present["present"] if isinstance(present, dict) else present[0]):
            return {"available": False, "project": getattr(app, "project", "")}
        row = conn.execute("SELECT ticket_board.director_notices_status(%s) AS status", (limit,)).fetchone()
    value = row["status"] if isinstance(row, dict) else row[0]
    answer = json.loads(value) if isinstance(value, str) else dict(value or {})
    return {"available": True, "project": getattr(app, "project", ""), **answer}


def describe_notices(payload: dict[str, Any]) -> str:
    """Human-readable summary for `ticket-board-read user-notices`."""
    if not payload.get("available"):
        return "User notice delivery status is not available on this board schema yet."
    bridge = payload.get("bridge") or {}
    if not bridge.get("seen"):
        lines = ["Bridge: not seen (no host notification bridge poll recorded on this board yet)"]
    else:
        state_word = "enabled" if bridge.get("enabled") else "disabled"
        poll_line = f"Bridge: {state_word}, last polled {bridge.get('last_poll_at') or '?'}"
        if bridge.get("problem"):
            poll_line += f" ({bridge['problem']})"
        lines = [poll_line]
    notices = payload.get("notices") or []
    if not notices:
        lines.append("Notices: none recorded.")
        return "\n".join(lines)
    lines.append(f"Notices ({len(notices)} latest):")
    for item in notices:
        delivery = item.get("delivery") or {}
        state = delivery.get("state") or "unknown"
        event_part = f" (event {item['event']})" if item.get("event") else ""
        ticket_part = f" [{item['ticket']}]" if item.get("ticket") else ""
        urgent_part = " [URGENT]" if item.get("urgent") else ""
        meta = []
        attempts = delivery.get("attempts") or 0
        if attempts:
            meta.append(f"{attempts} attempt{'s' if attempts != 1 else ''}")
        if delivery.get("receipt"):
            meta.append(f"receipt {delivery['receipt']}")
        reason = str(delivery.get("reason") or "").strip()
        tail = f" -- {reason}" if reason else ""
        if meta:
            tail += f" ({', '.join(meta)})"
        lines.append(f"  #{item.get('notice')}{event_part} [{state}]{urgent_part}{ticket_part} "
                     f"{item.get('at') or ''} {item.get('title')!r}{tail}")
    return "\n".join(lines)
