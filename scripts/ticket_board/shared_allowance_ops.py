"""The board service's side of the shared allowances: root's service reads and answers here (SYRD-1104).

GET shows no ticket and no role: how much each share is, and what the host said of all projects, which is names and
amounts. POST is taken only from root on this machine, or from the VM supervisor's root lane, as the kernel names the
peer (`user_events._require_root_bridge`): it carries the grants.
"""

from __future__ import annotations

import json
from typing import Any

from . import user_events

PATH = "/api/shared-allowance"
#: What an ask shows. The ticket and the role stay on this board.
ASK_FIELDS = ("id", "allowance", "need", "started", "answer", "ended", "asked_at", "used")
MAX_ANSWER_BYTES = 32 << 10


def status(app: Any, _query: Any = None) -> dict[str, Any]:
    from .shared_allowance import state_of

    with app._pg_connect() as conn:
        state = state_of(conn)
    if not state:
        return {"available": False}
    return {"available": True, **{key: state[key] for key in ("heard_seconds", "answer", "reading", "read_seconds", "refused")},
            "asks": [{key: ask[key] for key in ASK_FIELDS} for ask in state["asks"]]}


def record(handler: Any, payload: Any) -> None:
    """`{"answer": {...}, "asks": {id: {"answer": "granted" or "refused", "why": ...}}}`"""
    user_events._require_root_bridge(handler)
    answer, asks = (payload.get("answer"), payload.get("asks")) if isinstance(payload, dict) else (None, None)
    if not isinstance(answer, dict) or not isinstance(asks, dict) or len(json.dumps(payload)) > MAX_ANSWER_BYTES or any(
            not isinstance(one, dict) or one.get("answer") not in ("granted", "refused") for one in asks.values()):
        raise ValueError("expected an answer object, and granted or refused for each ask")
    with handler.app._pg_connect() as conn:
        with conn.transaction():
            row = conn.execute("SELECT ticket_board.answer_shared_allowance(%s::jsonb, %s::jsonb) AS n",
                               (json.dumps(answer), json.dumps(asks))).fetchone()
    handler.send_json({"answered": row["n"] if isinstance(row, dict) else row[0]})
