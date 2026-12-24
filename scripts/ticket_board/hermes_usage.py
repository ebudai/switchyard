"""What a free OpenRouter round of a Hermes role used, from Hermes's own session store (SYRD-1102).

Hermes keeps running totals for each session in `state.db`, and starts a child session when it shortens a conversation,
so a conversation is its session and every one after it. A second round of the same conversation is what was added to it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Mapping

_CHAIN = """
WITH RECURSIVE chain(id) AS (
    SELECT id FROM sessions WHERE id = ? UNION SELECT s.id FROM sessions s JOIN chain c ON s.parent_session_id = c.id)
SELECT count(*), sum(input_tokens), sum(cache_read_tokens), sum(cache_write_tokens), sum(output_tokens), sum(reasoning_tokens),
       sum(api_call_count), sum(input_tokens IS NULL OR output_tokens IS NULL OR cache_read_tokens IS NULL)
  FROM sessions WHERE id IN (SELECT id FROM chain)"""
KEYS = ("input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens", "model_calls")


def totals(session_dir: Path | None, session_id: str) -> dict[str, int] | None:
    """The conversation's totals so far, or None where no store of the role's knows it."""
    if session_dir is None or not session_id:
        return None
    for store in sorted((session_dir.parent / "hermes-homes").glob("*/state.db")):
        try:
            conn = sqlite3.connect(f"{store.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)
            try:
                found, *values, unknown = conn.execute(_CHAIN, (session_id,)).fetchone()
            finally:
                conn.close()
        except (OSError, sqlite3.Error):
            continue
        if found:
            return None if unknown else {key: int(value or 0) for key, value in zip(KEYS, values)}
    return None


def since(now: Mapping[str, int], before: list[Mapping[str, Any]]) -> dict[str, int] | None:
    """What was added after the conversation's earlier rounds; None when one of them was not counted."""
    out = {}
    for key in KEYS:
        if any(one[key] is None for one in before):
            return None
        out[key] = now[key] - sum(int(one[key]) for one in before)
    return out if min(out.values()) >= 0 else None
