"""Per-ticket token usage capture for Claude JSONL, Codex JSONL, and agy allowance buckets (SYRD-1036).

Runs under the tenant owner inside the notify listener (never from boardsvc):
* Discovers missing `session_id`s from live pane hook state (`gate.state_store`) even on boards
  without a pull policy, for Router, implementers (ephemeral & persistent), and Audit.
* Windows shared persistent-role sessions (e.g., persistent Audit) by round `[since, until]`
  so each ticket/round is charged only its own messages/tokens.
* Upserts into `ticket_board.ticket_token_usage` keyed by `(ticket_id, role, round)` so
  `agy` allowance rows never duplicate across listener restarts.

Each round also counts its model calls (SYRD-1090), which a ticket's size is judged by. One call is one answer of the
provider: a Claude message id, over the session's own transcript and its subagents', or a Codex `token_count` event that
moved the total. agy leaves nothing to count, so its rounds have none. Past rounds are filled in, one a pass, from the
transcripts that are still there.

A conversation resumed for a ticket is counted from the hand-off on, and a transcript whose lines carry no time is
unknown rather than counted whole (SYRD-1100).
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import complexity_evidence as evidence, hermes_usage, model_cost, openrouter_free, provider_fallback, session_context

USAGE_INTERVAL_SECONDS = 15.0
SESSION_BIND_WINDOW_SECONDS = evidence.SESSION_BIND_WINDOW_SECONDS
CLAUDE_RUNTIMES = frozenset({"claude", "claude-sdk", "claude-glm"})
TRANSCRIPT_RUNTIMES = CLAUDE_RUNTIMES | {"codex"}
#: A session that began this long before its ticket was handed over did other work first: only what follows is counted.
EARLIER_WORK_SECONDS = 600.0
#: A row the commit record added by itself: it says who committed and when, not what was handed over, and names no session.
COMMIT_ONLY = ("({0}.session_id = '' AND {0}.commit_hash IS NOT NULL "
               "AND {0}.updated_at < {0}.recorded_at + interval '1 second')")
#: One after an earlier row of the same ticket and role is part of that round, and ends nothing. {1}: that row was given.
SAME_ROUND = ("(" + COMMIT_ONLY + " AND EXISTS (SELECT FROM ticket_board.ticket_role_sessions e WHERE e.ticket_id = {0}.ticket_id "
              "AND e.role = {0}.role AND e.id < {0}.id AND {1}))")
_GIVEN = "ticket_board.role_session_given({0}.handed_at)"
#: How many past rounds a pass may look for a transcript for; it reads one at most.
BACKFILL_LOOKUPS = 20
#: How long before its row was written a ticket's notice may have reached the pane: the row follows the confirmed send.
SEND_SECONDS = 15.0
#: How far back the work of a commit no hand-over was recorded for is looked for.
COMMIT_LOOKBACK_SECONDS = 86400.0
#: How long a pass may read transcripts to date older rows (SYRD-1161); it does one at least.
DATING_SECONDS = 0.5
SYNTHETIC_MODEL = "<synthetic>"  # Claude Code's own note in a transcript (an interrupt, an API error): no model call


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


def claude_transcript_files(path: Path) -> list[Path]:
    """A Claude session's transcript and those of its subagents, which Claude Code keeps in a directory named after it."""
    agents = path.with_suffix("") / "subagents"
    return [path, *sorted(agents.rglob("*.jsonl"))] if agents.is_dir() else [path]


def _started_at(path: Path) -> float | None:
    """When a transcript's first dated line was written."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    at = _parse_iso_ts(rec.get("timestamp"))
                    if at is not None:
                        return at
    except OSError:
        return None
    return None


def _name_model(models: list[dict[str, str]], model: str, effort: str) -> None:
    """Add a model that answered in the round, once for each effort. A line without its effort adds nothing to one that says."""
    if not any(m["model"] == model and effort in ("", m["effort"]) for m in models):
        models[:] = [m for m in models if m != {"model": model, "effort": ""}] + [{"model": model, "effort": effort}]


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
    models: list[dict[str, str]] = []
    any_ts = False
    windowed = since is not None or until is not None
    raw_entries: list[tuple[float | None, str, str, str, dict[str, Any], str]] = []
    for source in claude_transcript_files(path):
        try:
            with source.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if any_ts and '"usage"' not in line:
                        continue  # most lines are tool output; only a message with its usage counts
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    ts = _parse_iso_ts(rec.get("timestamp"))
                    if ts is not None:
                        any_ts = True
                    eff = rec["effort"].strip() if isinstance(rec.get("effort"), str) else ""
                    msg = rec.get("message")
                    if not isinstance(msg, dict):
                        continue
                    mod = msg["model"].strip() if isinstance(msg.get("model"), str) else ""
                    usage = msg.get("usage")
                    if not isinstance(usage, dict) or mod == SYNTHETIC_MODEL:
                        continue
                    msg_id = str(msg.get("id") or "").strip()
                    if not msg_id:
                        anon_idx += 1
                        msg_id = f"__anon_{anon_idx}"
                    answered = mod
                    if source is not path:
                        mod = eff = ""  # a subagent may run another model than the role
                    raw_entries.append((ts, msg_id, mod, eff, usage, answered))
        except OSError:
            if source is path:
                return None
    rated: dict[str, float | None] = {}
    for ts, msg_id, mod, eff, usage, answered in raw_entries:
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
            _name_model(models, mod, eff)
        if eff:
            last_effort = eff
        by_msg[msg_id] = usage
        rated[msg_id] = model_cost.rated_usd(answered, usage)
    if not by_msg and not (until is not None and any_ts):  # a round that is over and had no call is measured: none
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
        "model_calls": len(by_msg),
        "models": models,
        "rated_usd": None if None in rated.values() else sum(rated.values()),  # with one unknown price, all of it is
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
    models: list[dict[str, str]] = []
    calls = 0
    last_total: Any = None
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
                                last_total = tot_u.get("total_tokens")
                                continue
                            if until is not None and ts > until:
                                continue
                        latest_usage = tot_u
                        if tot_u.get("total_tokens") != last_total:  # it is also written again with the same total
                            last_total = tot_u.get("total_tokens")
                            calls += 1
                            if last_model:
                                _name_model(models, last_model, last_effort)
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
        "model_calls": calls,
        "models": models,
        "allowance_bucket": "",
        "usage_source": "codex_jsonl",
    }


def find_session_transcript(runtime: str, session_id: str, *, home: Path | None = None) -> Path | None:
    sid = (session_id or "").strip()
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    base = home or Path.home()
    rt = (runtime or "").strip().lower()
    if rt in CLAUDE_RUNTIMES:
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
    if rt in TRANSCRIPT_RUNTIMES:
        path = find_session_transcript(rt, session_id, home=home)
        if path is None:
            return None
        try:
            stats = [f.stat() for f in (claude_transcript_files(path) if rt in CLAUDE_RUNTIMES else [path])]
        except OSError:
            return None
        changed, size = max(st.st_mtime_ns for st in stats), sum(st.st_size for st in stats)
        key = (str(path), since, until)
        if cache is not None and key in cache and cache[key][:2] == (changed, size):
            return None  # unchanged since last recorded
        parsed = (
            parse_claude_usage(path, since=since, until=until, allow_untimed=allow_untimed)
            if rt in CLAUDE_RUNTIMES
            else parse_codex_usage(path, since=since, until=until)
        )
        if parsed is not None and cache is not None:
            cache[key] = (changed, size, parsed)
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
            "model_calls": None,
            "models": None,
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
    home: Path | None,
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
        if role in ephemeral_roles and not evidence.board_holds(conn, rec["ticket_id"], role, sid):
            if float(start.get("at", 0)) < evidence.fresh_since(conn, rec["ticket_id"], role, rec["recorded_epoch"]):
                continue
            if start.get("source") != "resume" and _session_attached_elsewhere(conn, role, rec["ticket_id"], sid):
                continue
            # A pane relaunched and then resumed elsewhere leaves a conversation that never answers.
            if rec["runtime"] in TRANSCRIPT_RUNTIMES and find_session_transcript(rec["runtime"], sid, home=home) is None:
                continue
        live_model, live_effort = running_lookup(gate, role, conn=conn)
        provider_fallback.note_session(
            conn, ticket_id=rec["ticket_id"], role=role, runtime=rec["runtime"],
            model=rec["model"] or (live_model or ""), effort=rec["effort"] or (live_effort or ""),
            complexity=rec["complexity"], session_id=sid,
        )
        rec["session_id"] = sid


def _attached_later(conn: Any, role: str, rec: dict[str, Any], session_id: str) -> bool:
    """Whether a later round of another ticket has the conversation: then it was opened for that one."""
    try:
        return conn.execute(
            "SELECT 1 FROM ticket_board.ticket_role_sessions WHERE role = %s AND session_id = %s AND id > %s "
            "AND ticket_id <> %s LIMIT 1", (role, session_id, rec["id"], rec["ticket_id"]),
        ).fetchone() is not None
    except Exception:
        return True


def _conversation_of(
    listener: Any, conn: Any, rec: dict[str, Any], *, home: Path | None, searched: dict[Any, Any],
) -> tuple[str, bool]:
    """The conversation an ephemeral role's round was worked in, and whether it had to be found in the pane's history.

    A round the board has no conversation for takes the one the pane held at its hand-off or took up after, that answered in the
    round's time: one no other ticket has before one resumed from another. A round named for a conversation that never got
    a transcript takes one only from those the pane moved on to after it; a transcript merely gone is left unknown.
    It is written on the round, so that the earlier round in the same conversation ends where this one begins.
    """
    rt, role, sid = rec["runtime"], rec["role"], rec["session_id"]
    own = evidence.session_dir(conn, role)
    if rt not in TRANSCRIPT_RUNTIMES or role not in getattr(listener, "ephemeral_roles", set()) or own is None:
        return sid, False
    skew = session_context.CLEAR_SKEW_SECONDS
    handed = rec["recorded_epoch"]
    end = rec["following_epoch"] - skew if rec["following_epoch"] is not None else None
    until = handed + evidence.HANDOFF_EVIDENCE_SECONDS
    held_then, taken_up = evidence.held_sessions(own, handed=handed, until=until if end is None else min(until, end))
    held = held_then + taken_up
    if sid:
        held = held[held.index(sid) + 1:] if sid in held else []
    held = [one for one in dict.fromkeys(held) if one != sid and not _attached_later(conn, role, rec, one)]
    if not held or (sid and find_session_transcript(rt, sid, home=home) is not None) or not _has_fn(conn, _REBIND_FN):
        return sid, False
    for found in sorted(held, key=lambda one: _session_attached_elsewhere(conn, role, rec["ticket_id"], one)):
        told = _tickets_named(rt, found, home=home)
        if told and all(ticket != rec["ticket_id"] for _at, ticket, _gives in told):
            continue  # it was given other tickets, and never this one (SYRD-1161)
        used = usage_for_session(rt, rec["model"], found, home=home, since=handed - skew, until=end, allow_untimed=False,
                                 cache=searched)  # an unchanged transcript is not read again
        if used and used["model_calls"]:
            try:
                conn.execute("SELECT ticket_board.rebind_ticket_role_session(%s::bigint, %s::text)", (rec["id"], found))
            except Exception as exc:
                listener.logger.warning("could not name the conversation of %s/%s: %s", rec["ticket_id"], role, exc)
                break
            return found, True
    return sid, False


_NAMED: dict[str, tuple[int, int, list[tuple[float, str, bool]]]] = {}


def _tickets_named(runtime: str, session_id: str, *, home: Path | None) -> list[tuple[float, str, bool]] | None:
    """`evidence.tickets_named` of a Claude conversation, read again only when it has grown; None without a transcript."""
    path = find_session_transcript(runtime, session_id, home=home) if runtime in CLAUDE_RUNTIMES else None
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    known = _NAMED.get(str(path))
    if known is None or known[:2] != (stat.st_mtime_ns, stat.st_size):
        known = _NAMED[str(path)] = (stat.st_mtime_ns, stat.st_size, evidence.tickets_named(path, _parse_iso_ts))
    return known[2]


def _undated(listener: Any, conn: Any, tried: set[int]) -> list[dict[str, Any]]:
    """The rows of ephemeral roles from before the board recorded when a ticket was given to its pane, newest first.

    A row a commit added after another one belongs to that round, unless another CLI had that one: it can then be a round of
    its own whose hand-over was not recorded. It is read either way when it does not say its effort, for what ran is not known.
    """
    roles, claude = sorted(getattr(listener, "ephemeral_roles", set())), sorted(CLAUDE_RUNTIMES)
    names = ("id", "ticket_id", "role", "runtime", "session_id", "recorded_at", "committed", "commit_only", "no_effort",
             "previous_at", "previous_runtime", "next_at", "left_at")
    try:
        rows = conn.execute(
            "SELECT * FROM (SELECT s.id, s.ticket_id, s.role, s.runtime, s.session_id, s.recorded_at, "
            f"s.commit_hash IS NOT NULL AS committed, {COMMIT_ONLY.format('s')} AS commit_only, s.effort = '' AS no_effort, "
            "e.recorded_at AS previous_at, e.runtime AS previous_runtime, "
            "(SELECT min(n.recorded_at) FROM ticket_board.ticket_role_sessions n WHERE n.ticket_id = s.ticket_id AND n.id > s.id "
            f"AND n.role = ANY(%s) AND NOT {SAME_ROUND.format('n', _GIVEN.format('e'))}) AS next_at, "
            "(SELECT min(n.recorded_at) FROM ticket_board.ticket_role_sessions n WHERE n.role = s.role AND n.id > s.id "
            f"AND n.runtime <> s.runtime AND NOT {COMMIT_ONLY.format('n')}) AS left_at "
            "FROM ticket_board.ticket_role_sessions s LEFT JOIN LATERAL (SELECT p.recorded_at, p.runtime "
            "FROM ticket_board.ticket_role_sessions p WHERE p.ticket_id = s.ticket_id AND p.role = s.role AND p.id < s.id "
            "ORDER BY p.id DESC LIMIT 1) e ON true WHERE s.handed_at IS NULL AND s.role = ANY(%s) AND s.runtime = ANY(%s) "
            "AND NOT s.id = ANY(%s)) r WHERE NOT r.commit_only OR r.no_effort OR r.previous_at IS NULL ORDER BY r.id DESC",
            (roles, roles, claude, sorted(tried)),
        ).fetchall()
    except Exception as exc:
        listener.logger.warning("could not read the older session rows: %s", exc)
        return []
    found = []
    for row in rows:
        val = dict(zip(names, row.values() if isinstance(row, dict) else row))
        found.append({**{key: _text(val[key] or "") for key in ("ticket_id", "role", "runtime", "session_id", "previous_runtime")},
                      **{key: bool(val[key]) for key in ("committed", "commit_only", "no_effort")}, "id": int(val["id"]),
                      **{key: None if val[key] is None else _epoch(val[key]) for key in ("recorded_at", "previous_at", "next_at", "left_at")}})
    return found


def _given_in(told: list[tuple[float, str, bool]], ticket: str, start: float, end: float) -> float | None:
    """When a conversation was given `ticket` in that time. One resumed for its ticket may first be told of a change to it:
    it is at work on it from there, if it was given no other ticket before or next."""
    gave = [other for _at, other, gives in told if gives] or [other for _at, other, _gives in told]
    for at, other, gives in told:
        if other == ticket and start <= at < end and (gives or gave[0] == ticket):
            return at
    return None


def _at_work_before(row: dict[str, Any], first: tuple[float, str], *, home: Path | None) -> bool:
    """Whether the round's conversation answered after the row was written and before any notice that can be read: then its
    hand-over cannot be, and the first one that can is a later one. Dated from that, the round would lose what it used."""
    for session in dict.fromkeys((first[1], row["session_id"])):
        told = _tickets_named(row["runtime"], session, home=home) if session else None
        until = min([first[0]] + [at for at, _ticket, _gives in told or []][:1])
        if told is None or until <= row["recorded_at"]:
            continue
        used = usage_for_session(row["runtime"], "", session, home=home, since=row["recorded_at"], until=until, allow_untimed=False)
        if used and used["model_calls"]:
            return True
    return False


def _when_given(conn: Any, row: dict[str, Any], *, home: Path | None) -> tuple[float | None, str] | None:
    """When a row's ticket was given to its pane, and in which conversation; (None, "") when the transcripts show that it
    never was; None when they do not say."""
    own = evidence.session_dir(conn, row["role"])
    if own is None or (row["commit_only"] and row["previous_runtime"] in CLAUDE_RUNTIMES):
        return None
    if row["next_at"] is not None and row["next_at"] - row["recorded_at"] < 1.0 and not row["committed"]:
        return None, ""  # a switch wrote the row again: one hand-over, and the last row has it
    start = row["recorded_at"] - SEND_SECONDS
    end = min((at for at in (row["next_at"], row["left_at"]) if at is not None), default=time.time())
    if row["commit_only"]:  # the work ended there
        start, end = max(row["recorded_at"] - COMMIT_LOOKBACK_SECONDS, row["previous_at"] or 0.0), row["recorded_at"]
    held_then, taken_up = evidence.held_sessions(own, handed=start, until=end)
    whole, first = bool(held_then), None
    for session in dict.fromkeys(held_then + taken_up + ([row["session_id"]] if row["session_id"] else [])):
        told = _tickets_named(row["runtime"], session, home=home)
        if not told:
            whole = False  # another CLI's, gone, or without a notice that can be read: what it was told is not known
            continue
        whole = whole and not any(ticket == row["ticket_id"] and start <= at < end for at, ticket, _gives in told)
        at = _given_in(told, row["ticket_id"], start, end)
        if at is not None and (first is None or at < first[0]):
            first = (at, session)
    if first is not None:
        return None if _at_work_before(row, first, home=home) else first
    return (None, "") if whole and not row["committed"] else None


def _ran_at_commit(conn: Any, row: dict[str, Any], *, home: Path | None) -> tuple[str, str] | None:
    """The model and effort that ran when a commit was recorded: the last that answered before it, in the conversation the
    pane held, if that was at work on the ticket."""
    own, at = evidence.session_dir(conn, row["role"]), row["recorded_at"]
    held = evidence.held_sessions(own, handed=at, until=at)[0] if own is not None else []
    if not held:
        return None
    told = [one for one in _tickets_named(row["runtime"], held[0], home=home) or [] if one[0] <= at]
    if [ticket for _at, ticket, gives in told if gives or not any(one[2] for one in told)][-1:] != [row["ticket_id"]]:
        return None
    used = usage_for_session(row["runtime"], "", held[0], home=home, until=at, allow_untimed=False)
    return (used["model"], used["effort"]) if used and used["model"] else None


def _date_older_rows(listener: Any, conn: Any, tried: set[int], *, home: Path | None) -> None:
    """Say of rows from before SYRD-1161 when their ticket was given to the pane, and with what a commit was made, from the
    transcripts."""
    began = time.monotonic()
    for row in _undated(listener, conn, tried):
        tried.add(row["id"])
        given = _when_given(conn, row, home=home)
        ran = _ran_at_commit(conn, row, home=home) if row["commit_only"] and row["no_effort"] else None
        try:
            if given is not None:
                conn.execute("SELECT ticket_board.record_role_session_handed(%s::bigint, to_timestamp(%s::double precision), %s::text)",
                             (row["id"], *given))
            if ran is not None:
                conn.execute("SELECT ticket_board.record_role_session_model(%s::bigint, %s::text, %s::text)", (row["id"], *ran))
        except Exception as exc:
            listener.logger.warning("could not date %s/%s: %s", row["ticket_id"], row["role"], exc)
        if time.monotonic() - began > DATING_SECONDS:
            return


def _second_conversation(
    conn: Any, rec: dict[str, Any], sid: str, *, home: Path | None, searched: dict[Any, Any],
) -> str:
    """Another conversation the pane answered in while the round ran, or "".

    A restart or a lost pane leaves part of a round in a second one. No row says when the pane moved on from it to other
    work, so the round's count is not added to but left unknown (SYRD-1100).
    """
    skew = session_context.CLEAR_SKEW_SECONDS
    end = rec["following_epoch"] - skew if rec["following_epoch"] is not None else None
    for one in _others_held(conn, rec, sid):
        told = _tickets_named(rec["runtime"], one, home=home)
        if told and all(ticket != rec["ticket_id"] for _at, ticket, _gives in told):
            continue  # it was given other tickets, and never this one (SYRD-1161)
        used = usage_for_session(rec["runtime"], rec["model"], one, home=home, since=rec["recorded_epoch"] - skew, until=end,
                                 allow_untimed=False, cache=searched)
        if used and used["model_calls"]:
            return one
    return ""


def _others_held(conn: Any, rec: dict[str, Any], sid: str) -> list[str]:
    """The conversations besides `sid` that the pane held in the round's time and that may be this round's."""
    role = rec["role"]
    own = evidence.session_dir(conn, role)
    if own is None:
        return []
    end = rec["following_epoch"] - session_context.CLEAR_SKEW_SECONDS if rec["following_epoch"] is not None else None
    held_then, taken_up = evidence.held_sessions(own, handed=rec["recorded_epoch"], until=end if end is not None else float("inf"))
    # One held at the hand-over may be the last ticket's, still finishing. One taken up since counts even if a later round
    # names it: what it answered before that round's row was still in this one.
    others = [one for one in held_then if not _session_attached_elsewhere(conn, role, rec["ticket_id"], one)] + taken_up
    return [one for one in dict.fromkeys(others) if one != sid]


def _models_of_all(
    conn: Any, rec: dict[str, Any], sid: str, *, home: Path | None, cache: dict[Any, Any],
) -> list[dict[str, str]] | None:
    """Every model that answered in the round, in whichever conversation (SYRD-1101); None when the round's own cannot be
    read. Its count stays unknown, but who worked on it does not have to."""
    skew = session_context.CLEAR_SKEW_SECONDS
    end = rec["following_epoch"] - skew if rec["following_epoch"] is not None else None
    named: dict[str, list[dict[str, str]]] = cache.setdefault(("named", rec["id"]), {})
    read = cache.setdefault(("read", rec["id"]), {})
    for one in [sid, *_others_held(conn, rec, sid)]:
        used = usage_for_session(rec["runtime"], rec["model"], one, home=home, since=rec["recorded_epoch"] - skew, until=end,
                                 allow_untimed=False, cache=read)
        if used:  # None for an unchanged one, which is named already
            named[one] = used["models"] or []
    if sid not in named:
        return None
    models: list[dict[str, str]] = []
    for found in named.values():
        for each in found:
            _name_model(models, each["model"], each["effort"])
    return models


def _record_partial(listener: Any, conn: Any, rec: dict[str, Any], sid: str, models: list[dict[str, str]] | None) -> bool:
    """Say that a round's count cannot be established, over anything counted for it earlier. It stays so. The models named
    for it earlier were only the first conversation's, so they go with the count: `models` is all of them, or not known."""
    if not _has_fn(conn, _PARTIAL_FN):
        return False
    try:
        with conn.transaction():
            conn.execute("SELECT ticket_board.record_ticket_usage_partial(%s::text, %s::text, %s::integer, %s::text, %s::text, %s::text)",
                         (rec["ticket_id"], rec["role"], rec["round_no"], rec["stage"], rec["runtime"], sid))
            if _has_fn(conn, _MODELS_FN):
                conn.execute(_NAME_MODELS, _named(rec, models))
    except Exception as exc:
        listener.logger.warning("could not mark %s/%s partly counted: %s", rec["ticket_id"], rec["role"], exc)
        return False
    return True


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


def _new_round(conn: Any, ticket_id: str, role: str) -> bool:
    """Whether the ticket came back to the role since its last session on it was recorded: that is another round, even in
    the conversation the first one had."""
    try:
        row = conn.execute(
            "SELECT max(s.recorded_at) < (SELECT greatest(n.entered_current_state_at, n.current_assignment_at) "
            "FROM ticket_board.ticket_notification_state n WHERE n.ticket_id = %s) AS came_back "
            "FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = %s AND s.role = %s",
            (ticket_id, ticket_id, role),
        ).fetchone()
    except Exception:
        return False
    return bool(row and (row["came_back"] if isinstance(row, dict) else row[0]))


def _starts_work(listener: Any, conn: Any, ticket_id: str, role: str, runtime: str, *, ephemeral: bool) -> bool:
    """Whether a notice that is no hand-off starts the work all the same: the ticket is the one the role is to work on, and
    this pane was not given it yet.

    That is so when the role's newest row for the ticket was written ahead for it, or is of another CLI's pane: a move to
    another provider sends no hand-off when a notice is queued already, and a hand-off that is queued waits for the pane to
    be done with this one. Else the ticket must have come to an ephemeral role since that row, with no hand-off on its way: one
    that was given up on, or a ticket freed before SYRD-1150, whose owner was only told of the change.
    """
    try:
        row = conn.execute(
            "SELECT EXISTS (SELECT FROM ticket_board.tickets t "
            "JOIN LATERAL (SELECT greatest(n.entered_current_state_at, n.current_assignment_at) AS since "
            "FROM ticket_board.ticket_notification_state n WHERE n.ticket_id = t.id) came ON true "
            "LEFT JOIN LATERAL (SELECT s.runtime, ticket_board.role_session_given(s.handed_at) AS given, "
            "ticket_board.role_session_began(s.handed_at, s.recorded_at) AS began FROM ticket_board.ticket_role_sessions s "
            "WHERE s.ticket_id = t.id AND s.role = t.assignee ORDER BY s.id DESC LIMIT 1) l ON true "
            "WHERE t.id = %s AND t.assignee = %s "
            "AND (EXISTS (SELECT FROM ticket_board.serial_focus f WHERE f.ticket_id = t.id AND f.implementer = t.assignee) "
            "OR (SELECT x->>'kind' FROM jsonb_array_elements(ticket_board.declared_workflow()->'stages') x "
            "WHERE x->>'name' = t.state) <> 'implementation') "  # only an implementer has one ticket at a time
            "AND NOT EXISTS (SELECT FROM ticket_board.ticket_blockers b WHERE b.ticket_id = t.id AND NOT b.resolved) "
            "AND (NOT l.given OR (l.began >= came.since AND l.runtime <> %s) "
            "OR (%s AND coalesce(l.began < came.since, true) "
            "AND NOT EXISTS (SELECT FROM ticket_board.ticket_notification_queue q WHERE q.ticket_id = t.id "
            "AND q.target_role = t.assignee AND q.kind = 'transition' AND q.dead_lettered_at IS NULL)))) AS starts",
            (ticket_id, role, runtime, ephemeral)).fetchone()
    except Exception as exc:
        listener.logger.warning("could not tell whether %s starts on %s: %s", role, ticket_id, exc)
        return False
    return bool(row and (row["starts"] if isinstance(row, dict) else row[0]))


def _announces_a_queue(listener: Any, payload: str) -> bool:
    """Being told that a ticket is reserved for later is not being given it."""
    read = getattr(getattr(listener, "eligibility", None), "_announced_queue_identity", None)
    return bool(payload and callable(read) and read(payload) is not None)


def on_delivered(
    listener: Any,
    conn: Any,
    *,
    ticket_id: str,
    target_role: str,
    kind: str,
    running_lookup: Any,
    payload: str = "",
) -> None:
    """Record a role's session on delivery so Router, implementers, and persistent Audit are all tracked (F4), and that the
    pane has the ticket from here on (SYRD-1161)."""
    runtime = getattr(listener, "role_runtimes", {}).get(target_role, "")
    ephemeral = target_role in getattr(listener, "ephemeral_roles", set())
    if not runtime:
        return
    if kind not in {"transition", "awaiting_role"}:
        if not _starts_work(listener, conn, ticket_id, target_role, runtime, ephemeral=ephemeral):
            return
    elif _announces_a_queue(listener, payload):
        return
    gate = getattr(getattr(listener, "activity_gate", None), "__self__", None)
    live_model, live_effort = running_lookup(gate, target_role, conn=conn, runtime=runtime)
    level = _ticket_complexity_level(conn, ticket_id)
    sid = ""
    start = session_context.last_session_start(gate, target_role) if gate is not None else None
    if start and not session_context._other_process(gate, target_role, start):
        candidate = str(start.get("session_id") or "").strip()
        if not ephemeral or (candidate and evidence.board_holds(conn, ticket_id, target_role, candidate)):
            sid = candidate
        elif candidate and float(start.get("at", 0)) >= evidence.fresh_since(conn, ticket_id, target_role, time.time()):
            if start.get("source") == "resume" or not _session_attached_elsewhere(conn, target_role, ticket_id, candidate):
                sid = candidate
    noted = provider_fallback.note_session(
        conn, ticket_id=ticket_id, role=target_role, runtime=runtime,
        model=live_model or "", effort=live_effort or "", complexity=level,
        session_id=sid, new_round=kind != "awaiting_role" and (not ephemeral or _new_round(conn, ticket_id, target_role)),
    )
    if noted and noted.get("id") is not None and _has_fn(conn, _HANDED_FN):
        try:
            # Only one written ahead. A row from before this was recorded has been a round since it was written (NULL).
            conn.execute("SELECT ticket_board.record_role_session_handed(id, clock_timestamp(), '') FROM ticket_board.ticket_role_sessions "
                         "WHERE id = %s AND NOT ticket_board.role_session_given(handed_at)", (noted["id"],))
        except Exception as exc:
            listener.logger.warning("could not record that %s has %s: %s", target_role, ticket_id, exc)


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
    counts_calls = _has_fn(conn, f"{_RECORD}({_RECORD_TYPES},bigint)")
    if not counts_calls and not _has_fn(conn, f"{_RECORD}({_RECORD_TYPES})"):
        return 0
    sought: set[int] = state.setdefault("sought", set())
    dated: set[int] = state.setdefault("dated", set())
    if _has_fn(conn, _HANDED_FN):
        _date_older_rows(listener, conn, dated, home=home)
        state["undated"] = {row["id"] for row in _undated(listener, conn, dated)}
    records = _rounds(conn)
    if callable(running_lookup):
        before = [rec["session_id"] for rec in records]
        _discover_missing_session_ids(listener, conn, gate, records, running_lookup, home)
        if before != [rec["session_id"] for rec in records]:
            records = _rounds(conn)  # a session just named may be one an earlier round used

    recorded = 0
    cache: dict[tuple[str, float | None, float | None], tuple[int, int, dict[str, Any]]] = state["cache"]
    waiting: set[int] = state.get("undated") or set()  # not to be counted from a time that may be wrong
    for rec in records:
        if rec["id"] not in waiting:
            recorded += _record_round(listener, conn, rec, home=home, cache=cache, counts_calls=counts_calls)
    if counts_calls and not waiting and not state.get("past_done"):
        past = _rounds(conn, past_but=sought)
        state["past_done"] = not past
        for rec in past:  # each is looked for once, and one a pass is read
            sought.add(rec["id"])
            if _record_round(listener, conn, rec, home=home, cache={}, counts_calls=True):
                recorded += 1
                break
    return recorded


_RECORD = "ticket_board.record_ticket_token_usage"
_PARTIAL_FN = "ticket_board.record_ticket_usage_partial(text,text,integer,text,text,text)"
_HANDED_FN = "ticket_board.record_role_session_handed(bigint,timestamp with time zone,text)"
_REBIND_FN = "ticket_board.rebind_ticket_role_session(bigint,text)"
_COST_FN = "ticket_board.record_ticket_token_cost(text,text,integer,numeric)"
_MODELS_FN = "ticket_board.record_ticket_round_models(text,text,integer,jsonb)"
_USE_FN = "ticket_board.record_ticket_round_use(text,text,integer,numeric,numeric)"
_RECORD_TYPES = ("text,text,integer,text,text,text,text,integer,text,"
                 "bigint,bigint,bigint,bigint,bigint,bigint,text,text")


def _rounds(conn: Any, *, past_but: set[int] | None = None) -> list[dict[str, Any]]:
    """The rounds of open and just finished tickets, oldest first; or, given the past rounds already looked for, the
    newest of the other past ones whose model calls, or models, are not recorded.

    A round is numbered among all of its ticket's, not only those read here. It ends where the role's next one begins in
    the same session, or in one the board has no name for yet. A row whose ticket the pane was not given is no round, and
    ends none (SYRD-1161).
    """
    dated = _has_fn(conn, _HANDED_FN)
    began = "ticket_board.role_session_began({0}.handed_at, {0}.recorded_at)" if dated else "{0}.recorded_at"
    given = _GIVEN if dated else "true"
    later = (f"n.role = s.role AND n.id <> s.id AND {given.format('n')} AND NOT {SAME_ROUND.format('n', given.format('e'))} "
             f"AND ({began.format('n')}, n.id) > ({began.format('s')}, s.id)")
    is_open = "(t.state NOT IN ('done', 'cancelled') OR s.updated_at >= clock_timestamp() - interval '24 hours')"
    if past_but is None:
        chosen, parameters = is_open, ()
    else:
        counted = ("(u.model_calls IS NOT NULL OR u.usage_source = 'partial') AND u.models IS NOT NULL"
                   if _has_fn(conn, _MODELS_FN) else "u.model_calls IS NOT NULL")
        chosen = (f"NOT {is_open} AND s.runtime = ANY(%s) AND NOT s.id = ANY(%s) AND NOT EXISTS ("
                  "SELECT FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = s.ticket_id AND u.role = s.role "
                  f"AND u.round = s.round_no AND {counted}) ORDER BY s.id DESC LIMIT {BACKFILL_LOOKUPS}")
        parameters = (sorted(TRANSCRIPT_RUNTIMES), sorted(past_but))
    try:
        rows = conn.execute(
            f"SELECT s.id, s.ticket_id, s.role, s.runtime, s.model, s.effort, s.session_id, {began.format('s')} AS began_at, s.state, "
            "s.complexity_level, s.round_no, "
            f"(SELECT min({began.format('n')}) FROM ticket_board.ticket_role_sessions n WHERE {later} "
            "AND n.session_id IN (s.session_id, '')) AS next_at, "
            f"(SELECT min({began.format('n')}) FROM ticket_board.ticket_role_sessions n WHERE {later}) AS following_at, "
            "EXISTS (SELECT FROM ticket_board.ticket_role_sessions n WHERE n.role = s.role AND n.id <> s.id "
            "AND n.session_id = s.session_id) AS shared, "
            "EXISTS (SELECT FROM ticket_board.ticket_token_usage p WHERE p.ticket_id = s.ticket_id AND p.role = s.role "
            "AND p.round = s.round_no AND p.usage_source = 'partial') AS partial "
            "FROM (SELECT s.*, t.state, c.complexity AS complexity_level "
            "FROM (SELECT x.*, row_number() OVER (PARTITION BY x.ticket_id, x.role ORDER BY x.id) AS round_no "
            "FROM ticket_board.ticket_role_sessions x) s "
            "JOIN ticket_board.tickets t ON t.id = s.ticket_id "
            "LEFT JOIN ticket_board.ticket_complexity c ON c.ticket_id = s.ticket_id "
            f"WHERE NOT {COMMIT_ONLY.format('s')} AND {given.format('s')} AND {chosen}) s ORDER BY "
            + (f"{began.format('s')}, s.id" if past_but is None else "s.id DESC"),
            parameters,
        ).fetchall()
    except Exception:
        return []
    names = ("id", "ticket_id", "role", "runtime", "model", "effort", "session_id", "recorded_at", "state", "complexity",
             "round_no", "next_at", "following_at", "shared", "partial")
    records: list[dict[str, Any]] = []
    for row in rows:
        val = dict(zip(names, row.values() if isinstance(row, dict) else row))
        records.append({
            **{key: _text(val[key] or "") for key in ("ticket_id", "role", "runtime", "model", "effort", "session_id")},
            "id": int(val["id"]), "recorded_epoch": _epoch(val["recorded_at"]), "complexity": val["complexity"],
            "round_no": int(val["round_no"] or 1), "shared": bool(val["shared"]),
            "stage": _text(val["state"] or "") if past_but is None else "",  # a past round keeps the stage it has
            "next_epoch": _epoch(val["next_at"]) if val["next_at"] is not None else None,
            "following_epoch": _epoch(val["following_at"]) if val["following_at"] is not None else None,
            "partial": bool(val["partial"]),
        })
    return records


def _record_round(
    listener: Any, conn: Any, rec: dict[str, Any], *, home: Path | None, cache: dict[Any, Any], counts_calls: bool,
) -> bool:
    """Record what one round used, from the part of its session that is its own."""
    if rec["partial"]:
        return _name_partial(listener, conn, rec, home=home, cache=cache)
    rt, role = rec["runtime"], rec["role"]
    # Kept apart from the recording cache, which would take the same window for one already recorded.
    sid, found = _conversation_of(listener, conn, rec, home=home, searched=cache.setdefault(("searched",), {}))
    if sid and rt in TRANSCRIPT_RUNTIMES and _second_conversation(
            conn, rec, sid, home=home, searched=cache.setdefault(("second", rec["id"]), {})):
        return _record_partial(listener, conn, rec, sid, _models_of_all(conn, rec, sid, home=home, cache=cache))
    since: float | None = None
    until: float | None = None
    if sid and rt in TRANSCRIPT_RUNTIMES:
        skew = session_context.CLEAR_SKEW_SECONDS
        until = rec["next_epoch"] - skew if rec["next_epoch"] is not None else None
        if found:  # up to the role's next round, in whatever conversation
            until = rec["following_epoch"] - skew if rec["following_epoch"] is not None else None
        if found or rec["shared"] or role not in getattr(listener, "ephemeral_roles", set()):
            since = rec["recorded_epoch"] - skew
        else:  # a session of the ticket's own counts whole, unless it had been at other work before, or does not say
            path = find_session_transcript(rt, sid, home=home)
            began = _started_at(path) if path is not None else None
            if began is None or began < rec["recorded_epoch"] - EARLIER_WORK_SECONDS:
                since = rec["recorded_epoch"] - skew
    if rt == openrouter_free.RUNTIME:
        usage = _free_usage(conn, rec, sid, cache)
    else:
        usage = usage_for_session(
            rt, rec["model"], sid, home=home, cache=cache, since=since, until=until, allow_untimed=False,
        )
    _note_use(listener, rec, usage, cache)
    if usage is None:
        _say_use(listener, conn, rec, cache)
        _record_cost(listener, conn, rec, sid, since=since, until=until, cache=cache)
        return False
    values = (
        rec["ticket_id"], role, rec["round_no"], rec["stage"], rt,
        usage["model"] or rec["model"], usage["effort"] or rec["effort"], rec["complexity"], sid,
        usage["input_tokens"], usage["cached_input_tokens"], usage["cache_write_tokens"],
        usage["output_tokens"], usage["reasoning_tokens"], usage["total_tokens"],
        usage["allowance_bucket"], usage["usage_source"], *((usage["model_calls"],) if counts_calls else ()),
    )
    try:
        conn.execute(f"SELECT {_RECORD}({', '.join(['%s'] * len(values))})", values)
    except Exception as exc:
        listener.logger.warning("token usage record failed for %s/%s: %s", rec["ticket_id"], role, exc)
        return False
    _record_models(listener, conn, rec, usage["models"])
    _say_use(listener, conn, rec, cache)
    _record_cost(listener, conn, rec, sid, since=since, until=until, cache=cache)
    return True


def _free_usage(conn: Any, rec: dict[str, Any], sid: str, cache: dict[Any, Any]) -> dict[str, Any] | None:
    """What a free OpenRouter round used. One that a later round of the same conversation followed keeps what it has."""
    if not sid or not openrouter_free.is_free_model(rec["model"]) or rec["next_epoch"] is not None:
        return None
    now = hermes_usage.totals(evidence.session_dir(conn, rec["role"]), sid)
    key = ("hermes", rec["id"])
    if now is None or cache.get(key) == now:
        return None
    before = conn.execute(
        "SELECT u.input_tokens, u.cached_input_tokens, u.cache_write_tokens, u.output_tokens, u.reasoning_tokens, u.model_calls "
        "FROM ticket_board.ticket_role_sessions s JOIN (SELECT x.id, row_number() OVER (PARTITION BY x.ticket_id, x.role "
        "ORDER BY x.id) AS round_no FROM ticket_board.ticket_role_sessions x) n ON n.id = s.id "
        "LEFT JOIN ticket_board.ticket_token_usage u ON u.ticket_id = s.ticket_id AND u.role = s.role AND u.round = n.round_no "
        "WHERE s.role = %s AND s.session_id = %s AND s.id < %s", (rec["role"], sid, rec["id"])).fetchall()
    used = hermes_usage.since(now, [dict(zip(hermes_usage.KEYS, row.values() if isinstance(row, dict) else row)) for row in before])
    if used is None:
        return None
    cache[key] = now
    kinds = ("input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens")
    return {**used, "model": rec["model"], "effort": rec["effort"], "total_tokens": sum(used[kind] for kind in kinds),
            "models": [{"model": rec["model"], "effort": rec["effort"]}], "allowance_bucket": "", "usage_source": "hermes_state"}


def _note_use(listener: Any, rec: dict[str, Any], usage: dict[str, Any] | None, cache: dict[Any, Any]) -> None:
    """Keep what the round's tokens are worth, and how long a free model's provider had no room in it, until the round's
    row can take them: the row may come after them, or be there already."""
    kept = cache.setdefault(("use", rec["id"]), {"rated_usd": None, "waited": None, "read": False, "said": None})
    if usage is not None:
        kept["rated_usd"], kept["read"] = usage.get("rated_usd"), True
    if rec["runtime"] == openrouter_free.RUNTIME and openrouter_free.is_free_model(rec["model"]):
        gate = getattr(getattr(listener, "activity_gate", None), "__self__", None)
        folder = getattr(getattr(gate, "state_store", None), "state_dir", None)
        target = (getattr(gate, "role_targets", None) or {}).get(rec["role"])
        record = openrouter_free.read_record(folder, target) if folder and target else None
        if record is not None:
            waited = openrouter_free.waited(record, rec["recorded_epoch"], rec["following_epoch"], now=time.time())
            kept["waited"] = max(waited, kept["waited"] or 0.0)


def _say_use(listener: Any, conn: Any, rec: dict[str, Any], cache: dict[Any, Any]) -> None:
    kept = cache[("use", rec["id"])]
    said = (kept["rated_usd"], kept["waited"])
    if said == kept["said"] or not (kept["read"] or kept["waited"] is not None) or not _has_fn(conn, _USE_FN):
        return
    try:
        row = conn.execute("SELECT ticket_board.record_ticket_round_use(%s::text, %s::text, %s::integer, %s::numeric, %s::numeric) AS recorded",
                           (rec["ticket_id"], rec["role"], rec["round_no"], *said)).fetchone()
        if row and (row["recorded"] if isinstance(row, dict) else row[0]):
            kept["said"] = said
    except Exception as exc:
        listener.logger.warning("use record failed for %s/%s: %s", rec["ticket_id"], rec["role"], exc)


def _name_partial(listener: Any, conn: Any, rec: dict[str, Any], *, home: Path | None, cache: dict[Any, Any]) -> bool:
    """Keep the models of a round without a count up to date: its second conversation may switch, and a third may follow."""
    sid = rec["session_id"]
    models = _models_of_all(conn, rec, sid, home=home, cache=cache) if sid and _has_fn(conn, _MODELS_FN) else None
    if models is None or cache.get(("said", rec["id"])) == models:
        return False
    _record_models(listener, conn, rec, models)
    cache[("said", rec["id"])] = models
    return True


_NAME_MODELS = "SELECT ticket_board.record_ticket_round_models(%s::text, %s::text, %s::integer, %s::jsonb)"


def _named(rec: dict[str, Any], models: list[dict[str, str]] | None) -> tuple[Any, ...]:
    return rec["ticket_id"], rec["role"], rec["round_no"], None if models is None else json.dumps(models)


def _record_models(listener: Any, conn: Any, rec: dict[str, Any], models: list[dict[str, str]] | None) -> None:
    """Record every model that answered in the round (SYRD-1101): a switch in the middle leaves more than one."""
    if models is None or not _has_fn(conn, _MODELS_FN):
        return
    try:
        conn.execute(_NAME_MODELS, _named(rec, models))
    except Exception as exc:
        listener.logger.warning("model record failed for %s/%s: %s", rec["ticket_id"], rec["role"], exc)


def _record_cost(
    listener: Any, conn: Any, rec: dict[str, Any], sid: str, *, since: float | None, until: float | None,
    cache: dict[Any, Any],
) -> None:
    """Record what a `claude-sdk` round cost, from the turns its pane wrote down."""
    if rec["runtime"] != "claude-sdk" or not sid or not _has_fn(conn, _COST_FN):
        return
    cost = evidence.cost_of(evidence.project_store(conn, rec["role"]), sid, since=since, until=until)
    key = ("cost", rec["ticket_id"], rec["role"], rec["round_no"])
    if cost is None or cache.get(key) == cost:
        return
    try:
        row = conn.execute("SELECT ticket_board.record_ticket_token_cost(%s::text, %s::text, %s::integer, %s::numeric) AS recorded",
                           (rec["ticket_id"], rec["role"], rec["round_no"], cost)).fetchone()
        if row and (row["recorded"] if isinstance(row, dict) else row[0]):
            cache[key] = cost
    except Exception as exc:
        listener.logger.warning("cost record failed for %s/%s: %s", rec["ticket_id"], rec["role"], exc)
