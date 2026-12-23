"""Per-ticket token usage capture for Claude JSONL, Codex JSONL, and agy allowance buckets (SYRD-1036).

Runs under the tenant owner inside the notify listener (never from boardsvc):
* Discovers missing `session_id`s from live pane hook state (`gate.state_store`) even on boards
  without a pull policy, for Router, implementers (ephemeral & persistent), and Audit.
* Windows shared persistent-role sessions (e.g., persistent Audit) by round `[since, until]`
  so each ticket/round is charged only its own messages/tokens.
* Upserts into `ticket_board.ticket_token_usage` keyed by `(ticket_id, role, round)` so
  `agy` allowance rows never duplicate across listener restarts.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import provider_fallback, session_context

USAGE_INTERVAL_SECONDS = 15.0
SESSION_BIND_WINDOW_SECONDS = 30.0


def _has_fn(conn: Any, signature: str) -> bool:
    try:
        row = conn.execute("SELECT to_regprocedure(%s) IS NOT NULL AS present", (signature,)).fetchone()
        return bool(row and (row["present"] if isinstance(row, dict) else row[0]))
    except Exception:
        return False


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray, memoryview)) else str(value)


def _epoch(value: Any) -> float:
    return value.timestamp() if hasattr(value, "timestamp") else float(value)


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _session_attached_elsewhere(conn: Any, role: str, ticket_id: str, session_id: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM ticket_board.ticket_role_sessions "
            "WHERE role = %s AND session_id = %s AND ticket_id <> %s LIMIT 1",
            (role, session_id, ticket_id),
        ).fetchone()
        return row is not None
    except Exception:
        return False


def parse_claude_usage(
    path: Path,
    *,
    since: float | None = None,
    until: float | None = None,
    allow_untimed: bool = True,
) -> dict[str, Any] | None:
    """Parse cumulative token usage from a Claude Code session JSONL file, deduped by message.id.

    When `since`/`until` are supplied (for a persistent role sharing one session across tickets),
    only messages whose `timestamp` falls within `[since, until]` are summed.
    """
    by_msg: dict[str, dict[str, Any]] = {}
    anon_idx = 0
    last_model = ""
    last_effort = ""
    any_ts = False
    windowed = since is not None or until is not None
    raw_entries: list[tuple[float | None, str, str, str, dict[str, Any]]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                ts = _parse_iso_ts(rec.get("timestamp"))
                if ts is not None:
                    any_ts = True
                eff = rec.get("effort").strip() if isinstance(rec.get("effort"), str) and rec["effort"].strip() else ""
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                mod = msg.get("model").strip() if isinstance(msg.get("model"), str) and msg["model"].strip() else ""
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                msg_id = str(msg.get("id") or "").strip()
                if not msg_id:
                    anon_idx += 1
                    msg_id = f"__anon_{anon_idx}"
                raw_entries.append((ts, msg_id, mod, eff, usage))
    except OSError:
        return None
    for ts, msg_id, mod, eff, usage in raw_entries:
        if windowed and any_ts:
            if ts is None:
                continue
            if since is not None and ts < since:
                continue
            if until is not None and ts > until:
                continue
        elif windowed and not any_ts and not allow_untimed:
            continue
        if mod:
            last_model = mod
        if eff:
            last_effort = eff
        by_msg[msg_id] = usage
    if not by_msg:
        return None
    inp = cached = cache_write = out = reasoning = 0
    for usage in by_msg.values():
        inp += int(usage.get("input_tokens") or 0)
        cached += int(usage.get("cache_read_input_tokens") or 0)
        cache_write += int(usage.get("cache_creation_input_tokens") or 0)
        out += int(usage.get("output_tokens") or 0)
        details = usage.get("output_tokens_details")
        if isinstance(details, dict):
            reasoning += int(details.get("thinking_tokens") or 0)
    total = inp + cached + cache_write + out
    return {
        "model": last_model,
        "effort": last_effort,
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_tokens": cache_write,
        "output_tokens": out,
        "reasoning_tokens": reasoning,
        "total_tokens": total,
        "allowance_bucket": "",
        "usage_source": "claude_jsonl",
    }


def parse_codex_usage(
    path: Path,
    *,
    since: float | None = None,
    until: float | None = None,
) -> dict[str, Any] | None:
    """Parse cumulative (or windowed delta) token usage from a Codex rollout JSONL file (`token_count` events)."""
    baseline_usage: dict[str, Any] | None = None
    latest_usage: dict[str, Any] | None = None
    last_model = ""
    last_effort = ""
    windowed = since is not None or until is not None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                ts = _parse_iso_ts(rec.get("timestamp"))
                rtype = rec.get("type")
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                if rtype in {"turn_context", "session_meta"}:
                    if isinstance(payload.get("model"), str) and payload["model"].strip():
                        last_model = payload["model"].strip()
                    if isinstance(payload.get("effort"), str) and payload["effort"].strip():
                        last_effort = payload["effort"].strip()
                elif rtype == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info")
                    if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                        tot_u = info["total_token_usage"]
                        if windowed and ts is not None:
                            if since is not None and ts < since:
                                baseline_usage = tot_u
                                continue
                            if until is not None and ts > until:
                                continue
                        latest_usage = tot_u
    except OSError:
        return None
    if latest_usage is None:
        return None

    def _val(key: str) -> int:
        cur = int(latest_usage.get(key) or 0)
        base = int((baseline_usage or {}).get(key) or 0) if windowed else 0
        return max(0, cur - base)

    inp = _val("input_tokens")
    cached = _val("cached_input_tokens")
    cache_write = _val("cache_write_input_tokens")
    out = _val("output_tokens")
    reasoning = _val("reasoning_output_tokens")
    raw_tot = _val("total_tokens")
    total = raw_tot if raw_tot > 0 else (inp + out)
    return {
        "model": last_model,
        "effort": last_effort,
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_tokens": cache_write,
        "output_tokens": out,
        "reasoning_tokens": reasoning,
        "total_tokens": total,
        "allowance_bucket": "",
        "usage_source": "codex_jsonl",
    }


def find_session_transcript(runtime: str, session_id: str, *, home: Path | None = None) -> Path | None:
    sid = (session_id or "").strip()
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    base = home or Path.home()
    rt = (runtime or "").strip().lower()
    if rt in {"claude", "claude-sdk", "claude-glm"}:
        projects = base / ".claude" / "projects"
        if projects.is_dir():
            for candidate in projects.glob(f"*/{sid}.jsonl"):
                if candidate.is_file():
                    return candidate
    elif rt == "codex":
        sessions = base / ".codex" / "sessions"
        if sessions.is_dir():
            for candidate in sessions.glob(f"*/*/*/rollout-*-{sid}.jsonl"):
                if candidate.is_file():
                    return candidate
    return None


def usage_for_session(
    runtime: str,
    model: str,
    session_id: str,
    *,
    home: Path | None = None,
    cache: dict[tuple[str, float | None, float | None], tuple[int, int, dict[str, Any]]] | None = None,
    since: float | None = None,
    until: float | None = None,
    allow_untimed: bool = True,
) -> dict[str, Any] | None:
    """Read token usage for one `(runtime, model, session_id)`, falling back to provider allowance bucket for agy."""
    rt = (runtime or "").strip().lower()
    if rt in {"claude", "claude-sdk", "claude-glm", "codex"}:
        path = find_session_transcript(rt, session_id, home=home)
        if path is None:
            return None
        try:
            st = path.stat()
        except OSError:
            return None
        key = (str(path), since, until)
        if cache is not None and key in cache and cache[key][0] == st.st_mtime_ns and cache[key][1] == st.st_size:
            return None  # unchanged since last recorded
        parsed = (
            parse_claude_usage(path, since=since, until=until, allow_untimed=allow_untimed)
            if rt in {"claude", "claude-sdk", "claude-glm"}
            else parse_codex_usage(path, since=since, until=until)
        )
        if parsed is not None and cache is not None:
            cache[key] = (st.st_mtime_ns, st.st_size, parsed)
        return parsed
    if rt == "agy":
        bucket = provider_fallback.provider_allowance("agy", model) or "gemini"
        return {
            "model": model,
            "effort": "",
            "input_tokens": None,
            "cached_input_tokens": None,
            "cache_write_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": None,
            "allowance_bucket": f"agy:{bucket}",
            "usage_source": "allowance",
        }
    return None


def _discover_missing_session_ids(
    listener: Any,
    conn: Any,
    gate: Any,
    records: list[dict[str, Any]],
    running_lookup: Any,
) -> None:
    """Fill missing `session_id`s from live pane hook state for non-pull boards, relaunches, Router, and persistent roles."""
    if gate is None or not hasattr(gate, "state_store"):
        return
    ephemeral_roles = getattr(listener, "ephemeral_roles", set())
    latest_by_role: dict[str, int] = {}
    for rec in records:
        latest_by_role[rec["role"]] = rec["id"]

    for rec in records:
        if rec["session_id"] or rec["id"] != latest_by_role.get(rec["role"]):
            continue
        role = rec["role"]
        start = session_context.last_session_start(gate, role)
        if not start or session_context._other_process(gate, role, start):
            continue
        sid = str(start.get("session_id") or "").strip()
        if not sid:
            continue
        if role in ephemeral_roles:
            if float(start.get("at", 0)) < rec["recorded_epoch"] - SESSION_BIND_WINDOW_SECONDS:
                continue
            if _session_attached_elsewhere(conn, role, rec["ticket_id"], sid):
                continue
        live_model, live_effort = running_lookup(gate, role, conn=conn)
        provider_fallback.note_session(
            conn, ticket_id=rec["ticket_id"], role=role, runtime=rec["runtime"],
            model=rec["model"] or (live_model or ""), effort=rec["effort"] or (live_effort or ""),
            complexity=rec["complexity"], session_id=sid,
        )
        rec["session_id"] = sid


def _ticket_complexity_level(conn: Any, ticket_id: str) -> int | None:
    try:
        row = conn.execute(
            "SELECT complexity FROM ticket_board.ticket_complexity WHERE ticket_id = %s", (ticket_id,),
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    return row["complexity"] if isinstance(row, dict) else row[0]


def on_delivered(
    listener: Any,
    conn: Any,
    *,
    ticket_id: str,
    target_role: str,
    kind: str,
    running_lookup: Any,
) -> None:
    """Record a role's session on delivery so Router, implementers, and persistent Audit are all tracked (F4)."""
    if kind not in {"transition", "awaiting_role"}:
        return
    gate = getattr(getattr(listener, "activity_gate", None), "__self__", None)
    runtime = getattr(listener, "role_runtimes", {}).get(target_role, "")
    if not runtime:
        return
    ephemeral = target_role in getattr(listener, "ephemeral_roles", set())
    live_model, live_effort = running_lookup(gate, target_role, conn=conn, runtime=runtime)
    level = _ticket_complexity_level(conn, ticket_id)
    sid = ""
    start = session_context.last_session_start(gate, target_role) if gate is not None else None
    if start and not session_context._other_process(gate, target_role, start):
        candidate = str(start.get("session_id") or "").strip()
        if not ephemeral:
            sid = candidate
        elif candidate and float(start.get("at", 0)) >= time.time() - SESSION_BIND_WINDOW_SECONDS:
            if not _session_attached_elsewhere(conn, target_role, ticket_id, candidate):
                sid = candidate
    provider_fallback.note_session(
        conn, ticket_id=ticket_id, role=target_role, runtime=runtime,
        model=live_model or "", effort=live_effort or "", complexity=level,
        session_id=sid, new_round=(not ephemeral and kind == "transition"),
    )


def run_usage(
    listener: Any,
    conn: Any,
    *,
    now: float | None = None,
    home: Path | None = None,
    reap_fn: Any = None,
    running_lookup: Any = None,
) -> int:
    """Reap async complexity switches and record per-ticket token usage / allowance buckets on a throttled pass."""
    gate = getattr(getattr(listener, "activity_gate", None), "__self__", None)
    if gate is None or not hasattr(gate, "state_store"):
        return 0
    if callable(reap_fn):
        reap_fn(listener, conn)

    now = time.monotonic() if now is None else now
    state = listener.__dict__.setdefault("_complexity_usage_state", {"last_run": None, "cache": {}})
    if state["last_run"] is not None and now - state["last_run"] < USAGE_INTERVAL_SECONDS:
        return 0
    state["last_run"] = now
    if not _has_fn(
        conn,
        "ticket_board.record_ticket_token_usage(text,text,integer,text,text,text,text,integer,text,"
        "bigint,bigint,bigint,bigint,bigint,bigint,text,text)",
    ):
        return 0
    try:
        rows = conn.execute(
            "SELECT s.id, s.ticket_id, s.role, s.runtime, s.model, s.effort, s.session_id, "
            "s.recorded_at, t.state, c.complexity, "
            "row_number() OVER (PARTITION BY s.ticket_id, s.role ORDER BY s.id) AS round_no "
            "FROM ticket_board.ticket_role_sessions s "
            "JOIN ticket_board.tickets t ON t.id = s.ticket_id "
            "LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = s.ticket_id "
            "WHERE t.state NOT IN ('done', 'cancelled') OR s.updated_at >= clock_timestamp() - interval '24 hours' "
            "ORDER BY s.id"
        ).fetchall()
    except Exception:
        return 0

    records: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, dict):
            records.append({
                "id": int(row["id"]), "ticket_id": _text(row["ticket_id"]), "role": _text(row["role"]),
                "runtime": _text(row["runtime"]), "model": _text(row["model"] or ""),
                "effort": _text(row["effort"] or ""), "session_id": _text(row["session_id"] or ""),
                "recorded_epoch": _epoch(row["recorded_at"]), "stage": _text(row["state"] or ""),
                "complexity": row["complexity"], "round_no": int(row["round_no"] or 1),
            })
        else:
            records.append({
                "id": int(row[0]), "ticket_id": _text(row[1]), "role": _text(row[2]),
                "runtime": _text(row[3]), "model": _text(row[4] or ""),
                "effort": _text(row[5] or ""), "session_id": _text(row[6] or ""),
                "recorded_epoch": _epoch(row[7]), "stage": _text(row[8] or ""),
                "complexity": row[9], "round_no": int(row[10] or 1),
            })

    if callable(running_lookup):
        _discover_missing_session_ids(listener, conn, gate, records, running_lookup)

    ephemeral_roles = getattr(listener, "ephemeral_roles", set())
    by_role_sid: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rec in records:
        if rec["session_id"]:
            by_role_sid.setdefault((rec["role"], rec["session_id"]), []).append(rec)

    recorded = 0
    cache: dict[tuple[str, float | None, float | None], tuple[int, int, dict[str, Any]]] = state["cache"]
    for rec in records:
        rt = rec["runtime"]
        sid = rec["session_id"]
        role = rec["role"]
        since: float | None = None
        until: float | None = None
        allow_untimed = True
        if sid and rt in {"claude", "claude-sdk", "claude-glm", "codex"}:
            siblings = by_role_sid.get((role, sid), [])
            shared = (role not in ephemeral_roles) or len(siblings) > 1
            if shared:
                idx = next((i for i, item in enumerate(siblings) if item["id"] == rec["id"]), -1)
                since = rec["recorded_epoch"] - session_context.CLEAR_SKEW_SECONDS
                if idx >= 0 and idx + 1 < len(siblings):
                    until = siblings[idx + 1]["recorded_epoch"] - session_context.CLEAR_SKEW_SECONDS
                allow_untimed = len(siblings) == 1
        usage = usage_for_session(
            rt, rec["model"], sid, home=home, cache=cache, since=since, until=until, allow_untimed=allow_untimed,
        )
        if usage is None:
            continue
        try:
            conn.execute(
                "SELECT ticket_board.record_ticket_token_usage("
                "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    rec["ticket_id"], role, rec["round_no"], rec["stage"], rt,
                    usage["model"] or rec["model"], usage["effort"] or rec["effort"],
                    rec["complexity"], sid,
                    usage["input_tokens"], usage["cached_input_tokens"], usage["cache_write_tokens"],
                    usage["output_tokens"], usage["reasoning_tokens"], usage["total_tokens"],
                    usage["allowance_bucket"], usage["usage_source"],
                ),
            )
            recorded += 1
        except Exception as exc:
            listener.logger.warning("token usage record failed for %s/%s: %s", rec["ticket_id"], role, exc)
    return recorded
