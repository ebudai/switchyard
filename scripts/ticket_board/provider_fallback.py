"""Ephemeral role provider fallbacks on quota hold (SYRD-1025).

* **Declaration & validation** (`validate_role_fallbacks`): mirrors Postgres
  `ticket_board.validate_role_fallbacks` so Python and SQL accept and reject
  the exact same workflow documents.
* **Model family & allowance** (`model_family`, `provider_allowance`):
  consistent across cross-model review independence checks and per-allowance
  quota hold checks (`agy` Gemini vs `agy` Claude vs separate CLIs).
* **Listener pass** (`run`):
  - When an ephemeral role with declared `fallbacks` hits a provider quota hold
    and is not mid-turn, spawns `scripts/provider_fallback_switch.py` to end
    its session and start a fresh session on the first unheld fallback, records
    the switch (`record_role_fallback_switch`), tells the Director once, flags
    any same-family review conflict, and continues the in-flight ticket there.
    Not for a hold that ends within minutes, and not when the account has
    answered by the time the old pane would be ended (`hold_recheck`).
  - Once primary's hold has cleared, restores primary at the next fresh-session
    boundary (never mid-turn), recording `end_role_fallback`.
* **Read-only status** (`status`, `GET /api/provider-fallbacks`): every active
  runtime role's actual runtime, model, mode (`primary` or `fallback N`), and
  reason.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from . import (agy_usage, api_credits, demand_start, hold_recheck, model_policy, openrouter_free, provider_fallback_ranked as ranked, provider_quota, quota_hold,
               role_session_loss, role_tickets, shared_allowance, switch_outcome, ticket_size, training_policy, zai_plan)
from .provider_fallback_ranked import (
    DEFAULT_PROVIDER_RANKING,
    RANKED_PROVIDERS,
    RANKED_PROVIDER_SPEC,
    parse_role_fallbacks,
    provider_id_for,
    resolve_ranked_candidates,
)

PATH = "/api/provider-fallbacks"
MAX_FALLBACKS = 8
#: What a role may fall back to. Not `claude-glm`: its endpoint is its own role's declaration (SYRD-1081).
RUNTIMES = frozenset({"claude", "claude-sdk", "codex", "agy", "hermes", "copilot"})
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,79}$")
EFFORT_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_OPENAI_RE = re.compile(r"(?:^|[^a-z0-9])(gpt|codex|o1|o3|o4)(?:[^a-z0-9]|$)")
_CLAUDE_RE = re.compile(r"(claude|opus|sonnet|haiku)")
_GEMINI_RE = re.compile(r"(gemini|orchestrator)")

SWITCH_SCRIPT = Path(__file__).resolve().parents[1] / "provider_fallback_switch.py"
BACKOFF_ENV = "TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS"
DEFAULT_BACKOFF_SECONDS = 30.0
_TRANSIENT_REFUSAL_FRAGMENTS = (
    "another restart of ",
    "is in flight",
    "lock held",
    "open execution lease",
    "detached child work",
    "pane hook state is ",
    "never switching mid-turn",
    "primary provider hold has not cleared",
)


def model_family(runtime: str, model: str = "") -> str:
    """Vendor model family (`claude`, `gemini`, `openai`, etc.), matching SQL `ticket_board.model_family`."""
    low_m = (model or "").strip().lower()
    if low_m:
        if _CLAUDE_RE.search(low_m):
            return "claude"
        if _GEMINI_RE.search(low_m):
            return "gemini"
        if _OPENAI_RE.search(low_m):
            return "openai"
        for fam in ("glm", "qwen", "llama", "deepseek", "mistral"):
            if fam in low_m:
                return fam
    low_r = (runtime or "").strip().lower()
    if low_r in ("claude", "claude-sdk"):
        return "claude"
    if low_r == "claude-glm":
        return "glm"
    if low_r == "codex":
        return "openai"
    if low_r == "agy":
        return "gemini"
    return ""


def provider_allowance(runtime: str, model: str = "", billing: str = "") -> str:
    """Quota allowance bucket for `(runtime, model, billing)`, matching SQL `ticket_board.provider_allowance`."""
    low_r = (runtime or "").strip().lower()
    if low_r == "claude":
        return ""
    if (billing or "").strip().lower() == api_credits.API_CREDITS_BILLING or low_r in api_credits.API_CREDITS_RUNTIMES:
        return api_credits.API_CREDITS_ALLOWANCE
    if low_r == "agy":
        return provider_quota._allowance_from_text(model or "")
    if low_r == openrouter_free.RUNTIME and openrouter_free.is_free_model(model):
        return openrouter_free.ALLOWANCE
    return ""


def role_allows_runtime(role_def: Mapping[str, Any] | None, runtime: str) -> bool:
    """Whether `runtime` is the role's primary runtime or one of its declared ephemeral fallbacks."""
    if not isinstance(role_def, Mapping) or not runtime:
        return False
    if role_def.get("runtime") == runtime:
        return True
    if role_def.get("ephemeral") is not True:
        return False
    is_ranked, exclude, entries = parse_role_fallbacks(role_def)
    if any(fb.get("runtime") == runtime for fb in entries):
        return True
    if is_ranked:
        if runtime == "claude" and "claude" not in exclude:
            return True
        if runtime == "codex" and "codex" not in exclude:
            return True
        if runtime == "agy" and ("agy-gemini" not in exclude or "agy-claude" not in exclude):
            return True
    return False


def _validate_fallback_entries(entries: list[Any], name: str, need: Callable[[bool, str], None]) -> None:
    need(
        len(entries) <= MAX_FALLBACKS,
        f"invalid fallbacks: at most {MAX_FALLBACKS} fallback entries are allowed: {name}",
    )
    seen: set[tuple[str, str, str]] = set()
    for entry in entries:
        need(
            isinstance(entry, dict),
            f"invalid fallbacks: each entry must be an object with runtime and model: {name}",
        )
        need(
            "api_key" not in entry and "anthropic_api_key" not in entry,
            f"invalid fallbacks: API keys must never be stored in the workflow document: {name}",
        )
        keys = set(entry)
        need(
            {"runtime", "model"} <= keys and keys <= {"runtime", "model", "effort", "billing", "max_size"},
            f"invalid fallbacks: each entry must name a valid runtime and model: {name}",
        )
        rt, model = entry.get("runtime"), entry.get("model")
        need(
            isinstance(rt, str) and rt in RUNTIMES and isinstance(model, str) and bool(MODEL_RE.fullmatch(model)),
            f"invalid fallbacks: each entry must name a valid runtime and model: {name}",
        )
        if "effort" in entry:
            effort = entry["effort"]
            need(
                isinstance(effort, str) and bool(EFFORT_RE.fullmatch(effort)),
                f"invalid fallbacks: effort must be a non-empty identifier: {name}",
            )
        ticket_size.validate_entry(entry, name, need)
        fb_billing = api_credits.PLAN_BILLING
        if "billing" in entry:
            fb_billing = entry["billing"]
            need(
                isinstance(fb_billing, str) and fb_billing in api_credits.BILLING_MODES,
                f"invalid fallbacks: billing must be plan or api_credits: {name}",
            )
            if fb_billing == api_credits.API_CREDITS_BILLING:
                need(
                    rt.strip().lower() != "claude",
                    f"invalid fallbacks: claude CLI cannot use api_credits (monthly API credits do not cover Claude Code): {name}",
                )
        pair = (rt, model, fb_billing)
        need(
            pair not in seen,
            f"invalid fallbacks: duplicate runtime/model entry {rt} / {model}: {name}",
        )
        seen.add(pair)


def validate_role_fallbacks(cfg: Mapping[str, Any], need: Callable[[bool, str], None]) -> None:
    """Validate `provider_ranking`, role `fallbacks` (array, `"ranked"`, or `{mode: "ranked", ...}`),
    and `fallback_level`, identically to SQL `validate_role_fallbacks`.

    Deliberately does not refuse retired models: `workflow_config.validate` also runs when reading or projecting an
    already-stored document (e.g. `notify_listener.refresh_workflow`, `workflow_launcher.project_roles`). Newly
    submitted documents are checked by `refuse_retired_role_fallbacks` (SYRD-1034).
    """
    ranked.validate_provider_ranking(cfg, need)

    for role in cfg.get("roles") or []:
        if not isinstance(role, Mapping):
            continue
        name = str(role.get("name") or "")
        need(
            "api_key" not in role and "anthropic_api_key" not in role,
            f"invalid role billing: API keys must never be stored in the workflow document: {name}",
        )
        if "billing" in role:
            role_billing = role["billing"]
            need(
                isinstance(role_billing, str) and role_billing in api_credits.BILLING_MODES,
                f"invalid role billing: must be plan or api_credits: {name}",
            )
            if role_billing == api_credits.API_CREDITS_BILLING:
                need(
                    role.get("runtime") is not None and role.get("ephemeral") is True,
                    f"invalid role billing: api_credits requires an ephemeral role with a declared runtime: {name}",
                )
                need(
                    str(role.get("runtime") or "").strip().lower() != "claude",
                    f"invalid role billing: claude CLI cannot use api_credits (monthly API credits do not cover Claude Code): {name}",
                )

        zai_plan.validate_role_endpoint(role, name, need)
        ticket_size.validate_role(role, name, need)

        is_ranked = False
        if "fallbacks" in role:
            need(
                role.get("runtime") is not None and role.get("ephemeral") is True,
                f"invalid fallbacks: only ephemeral roles with a declared runtime may declare provider fallbacks: {name}",
            )
            fallbacks = role["fallbacks"]
            entries_to_check: list[Any] | None = None
            if isinstance(fallbacks, list):
                entries_to_check = fallbacks
            elif fallbacks == "ranked":
                is_ranked = True
            elif isinstance(fallbacks, dict):
                is_ranked = True
                entries_to_check = ranked.validate_ranked_object(fallbacks, name, need)
            else:
                need(
                    False,
                    f'invalid fallbacks: must be an array of {{runtime, model}} entries, "ranked", or {{mode: "ranked"}}: {name}',
                )
            if entries_to_check is not None:
                _validate_fallback_entries(entries_to_check, name, need)

        ranked.validate_fallback_level(role, name, is_ranked=is_ranked, need=need)


def _role_model_entries(role: Mapping[str, Any]) -> list[Any]:
    fallbacks = role.get("fallbacks")
    if isinstance(fallbacks, list):
        return fallbacks
    if isinstance(fallbacks, Mapping) and isinstance(fallbacks.get("entries"), list):
        return fallbacks["entries"]
    return []


def retired_fallback_moves(cfg: Mapping[str, Any] | None) -> list[tuple[str, str, str, str]]:
    """Each stored role fallback naming a model retired outright: (role, runtime, old_model, new_model) (SYRD-1034)."""
    from .runtime_catalog import retired_model_replacement

    moves: list[tuple[str, str, str, str]] = []
    for role in (cfg or {}).get("roles") or []:
        if not isinstance(role, Mapping):
            continue
        entries = _role_model_entries(role)
        if not entries:
            continue
        name = str(role.get("name") or "")
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            rt, model = str(entry.get("runtime") or ""), str(entry.get("model") or "").strip()
            replacement = retired_model_replacement(rt, model)
            if replacement:
                moves.append((name, rt, model, replacement))
    return moves


def migrate_retired_fallbacks(cfg: Mapping[str, Any]) -> tuple[dict[str, Any], list[tuple[str, str, str, str]]]:
    """Copy of `cfg` with every retired fallback model moved to its replacement, deduplicated in order (SYRD-1034)."""
    import copy
    from .runtime_catalog import retired_model_replacement

    updated = copy.deepcopy(dict(cfg))
    moves: list[tuple[str, str, str, str]] = []
    for role in updated.get("roles") or []:
        if not isinstance(role, dict):
            continue
        fallbacks = role.get("fallbacks")
        if isinstance(fallbacks, list):
            entries = fallbacks
        elif isinstance(fallbacks, dict) and isinstance(fallbacks.get("entries"), list):
            entries = fallbacks["entries"]
        else:
            continue
        name = str(role.get("name") or "")
        rewritten: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                rewritten.append(entry)
                continue
            rt, model = str(entry.get("runtime") or ""), str(entry.get("model") or "").strip()
            replacement = retired_model_replacement(rt, model)
            if replacement:
                moves.append((name, rt, model, replacement))
                entry = {**entry, "model": replacement}
                model = replacement
            pair = (rt, model)
            if pair not in seen:
                seen.add(pair)
                rewritten.append(entry)
        if isinstance(fallbacks, list):
            role["fallbacks"] = rewritten
        else:
            fallbacks["entries"] = rewritten
    return updated, moves


def refuse_retired_role_fallbacks(cfg: Mapping[str, Any], *, existing: Mapping[str, Any] | None = None,
                                  project: str = "") -> None:
    """Refuse a newly submitted workflow document whose `fallbacks` introduce a retired model (SYRD-1034).

    Retired fallbacks already stored in `existing` are allowed through so unrelated workflow changes on a tenant not
    yet upgraded are not blocked; any new retired fallback (or any at all when `existing` is None) is refused,
    naming its replacement.

    With `project` (the board's own apply), a model that project may not use is refused the same way (SYRD-1092):
    one already stored is carried along, one the change introduces is not.
    """
    from .runtime_catalog import retired_model_refusal

    if project:
        model_policy.refuse_introduced(project, model_policy.workflow_choices(cfg),
                                       model_policy.workflow_choices(existing))

    carried = {(role, rt, old) for role, rt, old, _new in retired_fallback_moves(existing)}
    for role in cfg.get("roles") or []:
        if not isinstance(role, Mapping):
            continue
        entries = _role_model_entries(role)
        if not entries:
            continue
        name = str(role.get("name") or "")
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            rt, model = str(entry.get("runtime") or ""), str(entry.get("model") or "").strip()
            if (name, rt, model) in carried:
                continue
            refusal = retired_model_refusal(rt, model)
            if refusal:
                raise ValueError(f"invalid fallbacks: {refusal}: {name}")


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value.isoformat() if isinstance(value, datetime) else value


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray, memoryview)) else str(value)


def _json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = value.decode("utf-8", errors="replace")
    return json.loads(value) if isinstance(value, str) else value


def _has_fn(conn: Any, signature: str) -> bool:
    row = conn.execute("SELECT to_regprocedure(%s) IS NOT NULL AS present", (signature,)).fetchone()
    return bool(row and (row["present"] if isinstance(row, dict) else row[0]))


def runtime_match_clause(conn: Any) -> str:
    """SQL WHERE clause matching `a.runtime` against `r.definition`, supporting fallbacks on pgu1083+ DBs."""
    try:
        if _has_fn(conn, "ticket_board.role_allows_runtime(jsonb,text)"):
            return "ticket_board.role_allows_runtime(r.definition, a.runtime)"
    except Exception:
        pass
    return "r.definition->>'runtime' = a.runtime"


def status(app: Any, _query: Any = None) -> dict[str, Any]:
    """GET /api/provider-fallbacks, read-only; empty on boards older than pgu1083."""
    with app._pg_connect() as conn:
        if not _has_fn(conn, "ticket_board.provider_fallback_status(timestamptz)"):
            return {"roles": [], "active": [], "history": []}
        row = conn.execute("SELECT ticket_board.provider_fallback_status(clock_timestamp()) AS status").fetchone()
        recorded = _active_fallback_map(conn)
    raw = row["status"] if isinstance(row, dict) else (row[0] if row else None)
    answer = _plain(_json(raw) or {"roles": [], "active": [], "history": []})
    for item in answer.get("roles") or []:  # SYRD-1184: the effort its switch started it with, for a pane now gone
        item["active_effort"] = (recorded.get(item.get("role")) or {}).get("fallback_effort") or ""
    return answer


def active_fallbacks(conn: Any) -> list[dict[str, Any]]:
    """Active fallback list for embedding into /api/provider-holds; empty on older boards."""
    if not _has_fn(conn, "ticket_board.provider_fallback_status(timestamptz)"):
        return []
    row = conn.execute("SELECT ticket_board.provider_fallback_status(clock_timestamp()) AS status").fetchone()
    raw = _json(row["status"] if isinstance(row, dict) else (row[0] if row else None)) or {}
    return _plain(raw.get("active") or [])


def note_session(
    conn: Any,
    *,
    ticket_id: str,
    role: str,
    runtime: str = "",
    model: str = "",
    session_id: str = "",
    generation: int | None = None,
    commit_hash: str | None = None,
    effort: str = "",
    complexity: int | None = None,
    new_round: bool = False,
) -> dict[str, Any] | None:
    """Record a role's active session/model/effort/complexity on a ticket when pgu1083/pgu1087 is installed."""
    if not ticket_id or not role:
        return None
    try:
        if _has_fn(conn, "ticket_board.note_ticket_role_session(text,text,text,text,text,bigint,text,text,integer,boolean)"):
            row = conn.execute(
                "SELECT ticket_board.note_ticket_role_session(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) AS res",
                (ticket_id, role, runtime or "", model or "", session_id or "", generation, commit_hash,
                 effort or "", complexity, bool(new_round)),
            ).fetchone()
            raw = row["res"] if isinstance(row, dict) else (row[0] if row else None)
            return _json(raw) if raw is not None else None
        if not _has_fn(conn, "ticket_board.note_ticket_role_session(text,text,text,text,text,bigint,text)"):
            return None
        row = conn.execute(
            "SELECT ticket_board.note_ticket_role_session(%s, %s, %s, %s, %s, %s, %s) AS res",
            (ticket_id, role, runtime or "", model or "", session_id or "", generation, commit_hash),
        ).fetchone()
        raw = row["res"] if isinstance(row, dict) else (row[0] if row else None)
        return _json(raw) if raw is not None else None
    except Exception:
        return None


def _present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_provider_fallbacks_present", None)
    if present is None:
        present = _has_fn(
            conn,
            "ticket_board.record_role_fallback_switch(text,integer,text,text,text,text,text,text,text,bigint,timestamptz,text)",
        )
        listener._provider_fallbacks_present = present
    return present


def _backoff_seconds(environ: Mapping[str, str]) -> float:
    try:
        val = float(environ.get(BACKOFF_ENV, "") or DEFAULT_BACKOFF_SECONDS)
    except ValueError:
        return DEFAULT_BACKOFF_SECONDS
    return max(0.0, val)


def _target_hold(conn: Any, runtime: str, model: str, *, billing: str = "", allowance: str = "") -> dict[str, Any]:
    resolved = allowance or provider_allowance(runtime, model, billing)
    row = conn.execute(
        "SELECT ticket_board.provider_target_hold_until(%s, %s, clock_timestamp()) AS h",
        (runtime, resolved),
    ).fetchone()
    raw = row["h"] if isinstance(row, dict) else (row[0] if row else None)
    return _json(raw) or {"held": False}


def _api_credits_ops_present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_api_credits_ops_present", None)
    if present is None:
        present = _has_fn(conn, "ticket_board.resolve_api_credits_hold(text)") and _has_fn(
            conn, "ticket_board.defer_api_credits_hold(timestamptz,text)"
        )
        listener._api_credits_ops_present = present
    return present


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _maybe_probe_api_credits(
    listener: Any,
    conn: Any,
    *,
    environ: Mapping[str, str],
    clock: Callable[[], float],
) -> bool:
    """Bounded, non-blocking refill probe while an `anthropic_api_credits` hold stands."""
    return api_credits.maybe_probe_credits(
        listener,
        conn,
        environ=environ,
        clock=clock,
        ops_present=_api_credits_ops_present(listener, conn),
    )


def _active_fallback_map(conn: Any) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, role, fallback_index, primary_runtime, primary_model, primary_allowance, "
        "from_runtime, from_model, fallback_runtime, fallback_model, fallback_effort, "
        "fallback_allowance, reason, hold_id, primary_hold_until "
        "FROM ticket_board.role_provider_fallbacks WHERE ended_at IS NULL"
    ).fetchall()
    keys = (
        "id", "role", "fallback_index", "primary_runtime", "primary_model", "primary_allowance",
        "from_runtime", "from_model", "fallback_runtime", "fallback_model", "fallback_effort",
        "fallback_allowance", "reason", "hold_id", "primary_hold_until",
    )
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = (
            {k: (row[k] if k in {"id", "fallback_index", "hold_id", "primary_hold_until"} or row[k] is None else _text(row[k]))
             for k in keys}
            if isinstance(row, dict)
            else {k: (v if k in {"id", "fallback_index", "hold_id", "primary_hold_until"} or v is None else _text(v))
                  for k, v in zip(keys, row)}
        )
        out[item["role"]] = item
    return out


def _active_quota_holds(conn: Any) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT h.id, h.role, h.runtime, h.evidence->>'limit' AS lim, h.deadline, coalesce(h.evidence->>'account', '') AS account, "
        "extract(epoch FROM greatest(h.evidence_at, (SELECT max(o.evidence_at) FROM ticket_board.provider_quota_holds o "
        "WHERE o.evidence->>'account' = nullif(h.evidence->>'account', '')))) AS refused_at "
        "FROM ticket_board.provider_quota_holds h "
        "JOIN ticket_board.role_runtime_assignments a ON a.role = h.role AND a.generation = h.generation "
        "WHERE h.state = 'held' AND h.deadline > clock_timestamp() "
        "ORDER BY h.id DESC"
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        role = _text(row["role"] if isinstance(row, dict) else row[1])
        if role in out:
            continue
        out[role] = {
            "id": int(row["id"] if isinstance(row, dict) else row[0]),
            "role": role,
            "runtime": _text(row["runtime"] if isinstance(row, dict) else row[2]),
            "limit": _text((row["lim"] if isinstance(row, dict) else row[3]) or ""),
            "deadline": row["deadline"] if isinstance(row, dict) else row[4],
            "account": _text(row["account"] if isinstance(row, dict) else row[5]),
            "refused_at": row["refused_at"] if isinstance(row, dict) else row[6],
        }
    return out


def _open_lease_roles(conn: Any) -> set[str]:
    try:
        rows = conn.execute(
            "SELECT DISTINCT role FROM ticket_board.execution_leases WHERE ended_at IS NULL"
        ).fetchall()
    except Exception:
        return set()
    return {_text(r["role"] if isinstance(r, dict) else r[0]) for r in rows}


def _in_flight_tickets_for_role(conn: Any, role: str) -> list[str]:
    """What the role is on, or the one ticket it takes next; never the rest of its queue (SYRD-1167)."""
    return role_tickets.current(conn, role)


def _all_clears_pending(conn: Any, tickets: list[str], role: str) -> bool:
    for ticket_id in tickets:
        row = conn.execute(
            "SELECT ticket_board.role_session_clear_pending(%s::text, %s::text) AS pending",
            (ticket_id, role),
        ).fetchone()
        pending = bool(row and (row["pending"] if isinstance(row, dict) else row[0]))
        if not pending:
            return False
    return True


def _pane_is_safe_to_switch(gate: Any, role: str, target: str, reg: dict[str, Any], *, on_quota_hold: bool) -> bool:
    """True only when the role is NOT mid-turn and has no live child work running."""
    try:
        state = gate.state_store.read(target)
    except OSError:
        return False
    if state is None:
        return False
    runtime = reg.get("runtime", "")
    idle_ok = state.state == "idle" or (
        on_quota_hold and runtime == "codex" and (state.state, state.source) in quota_hold.CODEX_UNENDED
    )
    if not idle_ok:
        return False
    table_reader = getattr(gate, "process_table_reader", None)
    if callable(table_reader) and reg.get("pid"):
        try:
            from . import claude_background_session as cbs, notify_listener as nl

            table = list(table_reader())
            sample = nl.descendant_work_sample(int(reg["pid"]), table)
            if getattr(sample, "observed", False):
                _daemons, other_detached = cbs.partition_detached(sample, table=table, proc_root=Path(gate.proc_root))
                if other_detached:
                    return False
        except Exception:
            pass
    return True


def _health_models(conn: Any) -> dict[str, str]:
    try:
        row = conn.execute("SELECT ticket_board.provider_fallback_status(clock_timestamp()) AS st").fetchone()
    except Exception:
        return {}
    st = _json(row["st"] if isinstance(row, dict) else (row[0] if row else None)) or {}
    return {
        str(entry["role"]): str(entry.get("active_model") or "")
        for entry in (st.get("roles") or [])
        if isinstance(entry, dict) and entry.get("role") and entry.get("active_model")
    }


def _live_model(reg: dict[str, Any], active_fb: dict[str, Any] | None, *, role: str = "", health_models: Mapping[str, str] = ()) -> str:
    if active_fb and active_fb.get("fallback_runtime") == reg.get("runtime"):
        return str(active_fb.get("fallback_model") or "")
    pid = reg.get("pid")
    if pid:
        from . import listener_health

        found = listener_health.model_of(int(pid))
        if found:
            return found
    return str(health_models.get(role) or "") if isinstance(health_models, Mapping) else ""


def _failure_note_present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_provider_fallback_failure_note_present", None)
    if present is None:
        row = conn.execute(
            "SELECT to_regprocedure('ticket_board.note_provider_fallback_failure(text, text, text)') IS NOT NULL"
        ).fetchone()
        val = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else False
        present = listener._provider_fallback_failure_note_present = val is True or val in ("t", b"t", 1)
    return present


def _alert_director_failure(listener: Any, conn: Any, role: str, episode: str, message: str) -> bool:
    if not _failure_note_present(listener, conn):
        return False
    row = conn.execute(
        "SELECT ticket_board.note_provider_fallback_failure(%s, %s, %s)",
        (role, episode, message),
    ).fetchone()
    val = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else False
    return bool(val is True or val in ("t", b"t", 1))


def _is_transient_refusal(answer: Mapping[str, Any]) -> bool:
    if str(answer.get("status") or "") != "refused":
        return False
    if isinstance(answer.get("transient"), bool):
        return bool(answer["transient"])
    detail = str(answer.get("detail") or "").strip().lower()
    return detail == "busy" or any(frag in detail for frag in _TRANSIENT_REFUSAL_FRAGMENTS)


def _fmt_provider(runtime: str, model: str) -> str:
    rt = (runtime or "").strip()
    md = (model or "").strip()
    if rt and md:
        return f"{rt} / {md}"
    return rt or md or "unknown"


def _failure_episode(meta: Mapping[str, Any], status_val: str) -> str:
    action = str(meta.get("action") or "switch")
    norm_status = "refused" if status_val == "refused" else "failed"
    if action == "switch":
        return (
            f"switch:hold:{meta.get('hold_id') or 0}:fb:{meta.get('fallback_index') or 0}:"
            f"{meta.get('fallback_runtime') or ''}:{meta.get('fallback_model') or ''}:{norm_status}"
        )
    return (
        f"restore:fb:{meta.get('fallback_id') or 0}:"
        f"{meta.get('primary_runtime') or ''}:{meta.get('primary_model') or ''}:{norm_status}"
    )


def _reserved_ticket(conn: Any, role: str) -> str:
    """The ticket the role is on: its active one, as the launcher and `restart-role` name it, else the lowest it has."""
    try:
        row = conn.execute("SELECT q.ticket_id FROM ticket_board.serial_queue() q WHERE q.implementer = %s AND q.active "
                           "ORDER BY q.queue_position LIMIT 1", (role,)).fetchone()
        val = (row["ticket_id"] if isinstance(row, dict) else row[0]) if row else None
        if val:
            return _text(val)
    except Exception:
        pass
    in_flight = _in_flight_tickets_for_role(conn, role)
    return in_flight[0] if in_flight else ""


def _format_failure_message(
    listener: Any,
    meta: Mapping[str, Any],
    status_val: str,
    detail: str,
    *,
    pane_killed: bool | None,
    replacement: str = "",
    held_ticket: str = "",
    starts_again: bool = False,
) -> str:
    action = str(meta.get("action") or "switch")
    role = str(meta.get("role") or "")
    from_desc = _fmt_provider(str(meta.get("from_runtime") or ""), str(meta.get("from_model") or ""))
    if action == "switch":
        to_desc = _fmt_provider(str(meta.get("fallback_runtime") or ""), str(meta.get("fallback_model") or ""))
    else:
        to_desc = _fmt_provider(str(meta.get("primary_runtime") or ""), str(meta.get("primary_model") or ""))
    primary_desc = _fmt_provider(str(meta.get("primary_runtime") or ""), str(meta.get("primary_model") or ""))
    clean_detail = switch_outcome.short(detail) or f"status={status_val or 'unknown'}"
    if status_val == "refused" and pane_killed is not True:
        return (
            f"Provider fallback {action} refused for {role} (from {from_desc} to {to_desc}): "
            f"{clean_detail}. The existing pane was left untouched."
        )
    project = str(getattr(listener, "project", "") or "").strip()
    base_cmd = f"switchyard restart-role {project} {role}" if project else f"switchyard restart-role <project> {role}"
    cmd = f"{base_cmd} --while-holding {held_ticket}" if held_ticket else base_cmd
    stopped = switch_outcome.describe(role, pane_killed, replacement)
    if starts_again:
        stopped = f"{stopped} {switch_outcome.starts_again(role)}"
    if action == "switch":
        recovery = (
            f"While the primary quota hold stands, `switchyard restart-role` refuses; first clear the hold with "
            f"`ticket-board-write clear-provider-hold {role} --reason-file PATH` (or wait for the hold to expire), "
            f"then recover with `{cmd}`, which starts {role} on its primary provider ({primary_desc}), not the fallback."
        )
    else:
        recovery = f"Recover with `{cmd}`, which starts {role} on its primary provider ({primary_desc}), not the fallback."
    return (
        f"Provider fallback {action} failed for {role} (from {from_desc} to {to_desc}): "
        f"{clean_detail}. {stopped} {recovery}"
    )


def _record_switch_14_present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_provider_fallback_14_present", None)
    if present is None:
        present = _has_fn(
            conn,
            "ticket_board.record_role_fallback_switch("
            "text,integer,text,text,text,text,text,text,text,bigint,timestamptz,text,integer,text)",
        )
        listener._provider_fallback_14_present = present
    return present


def _apply_switch_result(listener: Any, conn: Any, meta: dict[str, Any], answer: dict[str, Any]) -> bool:
    action = meta["action"]
    role = meta["role"]
    status_val = str(answer.get("status") or "")
    if action == "switch" and status_val == "switched":
        if _record_switch_14_present(listener, conn):
            conn.execute(
                "SELECT ticket_board.record_role_fallback_switch("
                "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    role,
                    int(meta["fallback_index"]),
                    meta["primary_runtime"],
                    meta["primary_model"],
                    meta["from_runtime"],
                    meta["from_model"],
                    meta["fallback_runtime"],
                    meta["fallback_model"],
                    meta.get("fallback_effort") or "",
                    meta.get("hold_id"),
                    meta.get("until"),
                    meta.get("reason") or "provider_quota_hold",
                    meta.get("fallback_level"),
                    meta.get("fallback_level_source") or "",
                ),
            )
        else:
            conn.execute(
                "SELECT ticket_board.record_role_fallback_switch("
                "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    role,
                    int(meta["fallback_index"]),
                    meta["primary_runtime"],
                    meta["primary_model"],
                    meta["from_runtime"],
                    meta["from_model"],
                    meta["fallback_runtime"],
                    meta["fallback_model"],
                    meta.get("fallback_effort") or "",
                    meta.get("hold_id"),
                    meta.get("until"),
                    meta.get("reason") or "provider_quota_hold",
                ),
            )
        listener.refresh_workflow(conn)
        listener.logger.info(
            "Provider fallback: switched %s from %s (%s) to fallback %s (%s / %s)",
            role, meta["from_runtime"], meta["from_model"], meta["fallback_index"],
            meta["fallback_runtime"], meta["fallback_model"],
        )
        return True
    if action == "restore" and status_val == "restored":
        if meta.get("handover") and _has_fn(conn, "ticket_board.end_role_fallback(text,text,boolean,boolean)"):
            conn.execute(
                "SELECT ticket_board.end_role_fallback(%s, %s, %s, %s)",
                (role, meta.get("reason") or "primary_hold_cleared", True, True),
            )
        else:
            conn.execute(
                "SELECT ticket_board.end_role_fallback(%s, %s, %s)",
                (role, meta.get("reason") or "primary_hold_cleared", True),
            )
        listener.refresh_workflow(conn)
        listener.logger.info(
            "Provider fallback: restored %s to primary (%s / %s)",
            role, meta.get("primary_runtime") or "", meta.get("primary_model") or "",
        )
        return True
    detail = switch_outcome.short(str(answer.get("detail") or ""))
    listener.logger.warning(
        "Provider fallback %s for %s did not complete (status=%s): %s",
        action, role, status_val or "unknown", detail,
    )
    if _is_transient_refusal(answer):
        hold_recheck.end_answered(listener, conn, answer.get("answered"))
        return False
    pane_killed = answer.get("pane_killed") if isinstance(answer.get("pane_killed"), bool) else None
    held_ticket = "" if (status_val == "refused" and pane_killed is not True) else _reserved_ticket(conn, role)
    episode = _failure_episode(meta, status_val)
    lost = role_session_loss.note(listener, conn, role, answer, action=action, ticket_id=held_ticket, switch=meta)
    message = _format_failure_message(
        listener, meta, status_val, detail, pane_killed=pane_killed,
        replacement=switch_outcome.replacement_of(answer), held_ticket=held_ticket, starts_again=lost,
    )
    _alert_director_failure(listener, conn, role, episode, message)
    return False


def _reap_child(listener: Any, conn: Any, child: Any) -> bool:
    child.wait()
    out = err = ""
    for handle, name in zip(getattr(child, "outputs", None) or (), ("out", "err")):
        handle.seek(0)
        if name == "out":
            out = handle.read()
        else:
            err = handle.read()
        handle.close()
    lines = [line for line in str(out or "").strip().splitlines() if line.strip()]
    answer: dict[str, Any] = {}
    if lines:
        try:
            parsed = json.loads(lines[-1])
            if isinstance(parsed, dict):
                answer = parsed
        except ValueError:
            pass
    if "status" not in answer:
        answer["status"] = "failed"
    if "detail" not in answer:
        answer["detail"] = (err or "").strip() or f"helper exited {getattr(child, 'returncode', None)} without an answer"
    return _apply_switch_result(listener, conn, getattr(child, "meta", {}), answer)


def _start_switch(
    listener: Any,
    conn: Any,
    meta: dict[str, Any],
    *,
    environ: Mapping[str, str],
    spawn: Callable[..., Any],
    clock: Callable[[], float],
) -> bool:
    """Run the switch via an injected test switcher or the bounded project-account helper."""
    switcher = getattr(listener, "fallback_switcher", None)
    if callable(switcher):
        answer = switcher(dict(meta))
        return _apply_switch_result(listener, conn, meta, answer if isinstance(answer, dict) else {})
    if str(environ.get("TICKET_BOARD_PROCESS_AUTHORITY") or "").strip() != "1":
        return False
    project = str(getattr(listener, "project", "") or "")
    if not project:
        return False
    config_path = demand_start._config_path(project, environ)
    cmd = [sys.executable, str(SWITCH_SCRIPT), meta["action"], project, "--config", str(config_path), "--role", meta["role"]]
    if meta["action"] == "switch":
        cmd.extend(["--runtime", meta["fallback_runtime"], "--model", meta["fallback_model"]])
        if meta.get("fallback_effort"):
            cmd.extend(["--effort", meta["fallback_effort"]])
        cmd.extend(["--billing", meta.get("fallback_billing") or api_credits.PLAN_BILLING])
    if meta.get("held_since") is not None:  # SYRD-1170: it looks at the hold again before it ends the pane
        cmd.extend(["--held-since", repr(meta["held_since"]), "--held-account", meta["held_account"]])
    out, err = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
    try:
        proc = spawn(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, text=True, start_new_session=True)
    except Exception as exc:
        out.close()
        err.close()
        _apply_switch_result(
            listener, conn, meta,
            {"status": "refused", "transient": False, "pane_killed": False,
             "detail": f"could not start fallback helper: {exc}"},
        )
        return False
    proc.outputs = (out, err)
    proc.meta = meta
    listener._provider_fallback_child = proc
    listener.__dict__.setdefault("_provider_fallback_attempt_at", {})[meta["role"]] = clock()
    return True


def run(
    listener: Any,
    conn: Any,
    *,
    environ: Mapping[str, str] | None = None,
    spawn: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> int:
    """One listener pass: switch held ephemeral roles to unheld fallbacks, and restore primary once cleared."""
    gate = getattr(listener.activity_gate, "__self__", None)
    if gate is None or not hasattr(gate, "state_store") or not _present(listener, conn):
        return 0
    workflow = getattr(listener, "workflow", None)
    if not isinstance(workflow, Mapping):
        return 0
    environ = os.environ if environ is None else environ
    spawn = subprocess.Popen if spawn is None else spawn
    clock = time.monotonic if clock is None else clock
    actions = 0
    try:
        child = getattr(listener, "_provider_fallback_child", None)
        if child is not None:
            if child.poll() is None:
                return 0
            if _reap_child(listener, conn, child):
                actions += 1
            listener._provider_fallback_child = None

        if _maybe_probe_api_credits(listener, conn, environ=environ, clock=clock):
            actions += 1
        models_cache = getattr(listener, "_agy_models_cache", None)
        if isinstance(models_cache, ranked.AgyModelsCache):
            models_cache.reap(clock())

        registrations = {
            _text(row["role"] if isinstance(row, dict) else row[0]): {
                "runtime": _text(row["runtime"] if isinstance(row, dict) else row[1]),
                "generation": int(row["generation"] if isinstance(row, dict) else row[2]),
                "pid": int(row["process_pid"] if isinstance(row, dict) else row[3]),
                "start_time": int(row["process_start_time"] if isinstance(row, dict) else row[4]),
            }
            for row in conn.execute(
                "SELECT role, runtime, generation, process_pid, process_start_time "
                "FROM ticket_board.role_runtime_assignments WHERE process_pid IS NOT NULL"
            ).fetchall()
        }
        active_fbs = _active_fallback_map(conn)
        holds = _active_quota_holds(conn)
        for waiting in hold_recheck.ending_soon(listener, conn):  # SYRD-1170: a switch would cost more than the wait
            holds.pop(waiting, None)
        leased_roles = _open_lease_roles(conn) | role_session_loss.open_losses(listener, conn).keys()  # nothing to switch
        health_models = _health_models(conn)
        backoff = _backoff_seconds(environ)
        last_attempt: dict[str, float] = listener.__dict__.setdefault("_provider_fallback_attempt_at", {})
        # SYRD-1092, SYRD-1180: a fallback is a new choice, so a host or account the project may not use is passed over.
        policy = model_policy.read_policy(str(getattr(listener, "project", "") or ""))

        for role_def in workflow.get("roles") or []:
            if not isinstance(role_def, Mapping) or not role_def.get("active"):
                continue
            role = str(role_def.get("name") or "")
            if role_def.get("ephemeral") is not True:
                continue
            is_ranked, exclude_providers, model_entries = parse_role_fallbacks(role_def)
            if not is_ranked and not model_entries:
                continue
            reg = registrations.get(role)
            target = gate.role_targets.get(role)
            if reg is None or not target:
                continue
            active_fb = active_fbs.get(role)

            # Reconcile if operator/manual restart moved the role away from its recorded fallback runtime.
            if active_fb is not None and reg["runtime"] != active_fb["fallback_runtime"] \
                    and not role_session_loss.switching(listener, role):  # its own start is recorded as it ends
                conn.execute("SELECT ticket_board.end_role_fallback(%s, %s, %s)", (role, "external_runtime_change", False))
                active_fb = None

            if role in leased_roles:
                continue
            if clock() - last_attempt.get(role, float("-inf")) < backoff:
                continue

            # 1) Switch on quota hold (Ask 3 / SYRD-1039 lazy non-blocking ranked walk)
            hold = (holds.get(role) or ticket_size.outgrown_hold(conn, role_def, role, active_fb)  # SYRD-1090
                    or shared_allowance.refused_hold(listener, conn, role_def, role, reg, active_fb))  # SYRD-1104
            if hold is not None:
                if not _pane_is_safe_to_switch(gate, role, target, reg, on_quota_hold="outgrown" not in hold):
                    continue
                limits = ticket_size.FallbackLimits(listener, conn, role_def, role)
                cur_runtime = reg["runtime"]
                cur_model = _live_model(reg, active_fb, role=role, health_models=health_models)
                primary_runtime = active_fb["primary_runtime"] if active_fb else str(role_def.get("runtime") or cur_runtime)
                primary_model = active_fb["primary_model"] if active_fb else cur_model
                if active_fb is None and primary_runtime != cur_runtime:  # a ticket started it on another CLI (SYRD-1102)
                    from .complexity_session import _configured_primary_model_effort

                    primary_model = (_configured_primary_model_effort(role, environ) or ("",))[0]
                fallback_level: int | None = None
                fallback_level_source = ""
                chosen: tuple[int, Mapping[str, Any]] | None = None
                restore_to_primary = False
                usage_waiting = False
                usage_enabled = agy_usage.is_enabled(listener, gate, environ)
                tracker = agy_usage.tracker_for(gate) if usage_enabled else None
                now_wall = quota_hold._wall_clock(gate)
                if tracker is not None:
                    tracker.reap(now_wall, environ=environ, logger=listener.logger)

                if is_ranked:
                    in_flight = _in_flight_tickets_for_role(conn, role)
                    fallback_level, fallback_level_source, allow_fable = ranked.resolve_fallback_level(
                        conn, role_def, role, in_flight, reserved_ticket_fn=_reserved_ticket
                    )
                    if fallback_level is not None:
                        demoted = ranked.review_independence_demoted_families(
                            conn, workflow, role_def, role, registrations, active_fbs, health_models, role_tickets.queue(conn, role),
                            model_family_fn=model_family, live_model_fn=_live_model, logger=listener.logger,
                        )
                        proj_mappings, proj_fable = ranked.project_complexity_config(conn)
                        ranking = workflow.get("provider_ranking") or list(DEFAULT_PROVIDER_RANKING)
                        cur_provider = provider_id_for(cur_runtime, cur_model, limit=str(hold.get("limit") or ""))
                        primary_provider = "" if active_fb is None else provider_id_for(
                            primary_runtime, primary_model, limit=str(active_fb.get("primary_allowance") or ""))
                        ordered_provs = ranked.order_ranked_providers(
                            ranking, cur_provider=cur_provider, exclude=exclude_providers, demoted_families=demoted,
                        )
                        avail_by_prov = getattr(listener, "ranked_available_models", None)
                        explicit_agy_reader = getattr(listener, "agy_models_reader", None)

                        def _nonblocking_agy_reader() -> list[str]:
                            if callable(explicit_agy_reader):
                                return list(explicit_agy_reader())
                            return ranked.agy_models_cache_for(listener).get_models(clock(), logger=listener.logger)

                        valid_idx = 0
                        for prov in ordered_provs:
                            spec = RANKED_PROVIDER_SPEC[prov]
                            fb_rt = spec["runtime"]
                            fb_al = spec["allowance"]
                            if hold.get("limit") and fb_al == hold["limit"] and fb_rt == cur_runtime:
                                continue
                            if fb_rt == "agy" and tracker is not None:
                                if not tracker.is_fresh(now_wall, environ=environ) and not tracker.in_failure_backoff(now_wall, environ=environ):
                                    tracker.trigger(listener, gate, now_wall, environ=environ, logger=listener.logger)
                                    if tracker.in_flight():
                                        usage_waiting = True
                                        break
                                if tracker.reading is not None and tracker.reading.ok and tracker.is_fresh(now_wall, environ=environ):
                                    fb_st = tracker.reading.allowance(fb_al or "gemini")
                                    if fb_st is not None and fb_st.out is True:
                                        continue
                            if active_fb is not None and prov == primary_provider:
                                if _target_hold(
                                    conn,
                                    primary_runtime,
                                    primary_model,
                                    billing=str(role_def.get("billing") or ""),
                                    allowance=str(active_fb.get("primary_allowance") or ""),
                                ).get("held"):
                                    continue
                                restore_to_primary = True
                                break
                            if limits.refuse(limits.by_provider.get(prov), prov) or _target_hold(
                                    conn, fb_rt, spec["probe_model"], allowance=fb_al).get("held"):
                                continue
                            entry = ranked.resolve_provider_candidate(
                                prov,
                                level=fallback_level,
                                demoted_families=demoted,
                                project_mappings=proj_mappings,
                                allow_fable=allow_fable,
                                project_fable_enabled=proj_fable,
                                available_models_by_provider=avail_by_prov,
                                agy_models_reader=_nonblocking_agy_reader,
                                model_family_fn=model_family,
                            )
                            if entry is None:
                                continue
                            ent_rt = str(entry["runtime"])
                            ent_ep = str(role_def.get("endpoint") or "") if ent_rt == "claude-glm" else ""
                            if model_policy.refusal(
                                    policy, ent_rt, entry["model"],
                                    accounts=training_policy.own_accounts(
                                        ent_rt, env={"SWITCHYARD_GLM_ENDPOINT": ent_ep} if ent_ep else None),
                                    held=ent_rt == cur_runtime, endpoint=ent_ep):
                                continue
                            valid_idx += 1
                            chosen = (valid_idx, entry)
                            break
                        candidates: list[Mapping[str, Any]] = []
                    else:
                        candidates = list(model_entries)
                        fallback_level_source = ""
                else:
                    candidates = list(model_entries)

                if restore_to_primary and active_fb is not None:
                    meta = {
                        "action": "restore",
                        "role": role,
                        "fallback_id": active_fb["id"],
                        "fallback_index": active_fb["fallback_index"],
                        "from_runtime": cur_runtime,
                        "from_model": cur_model,
                        "primary_runtime": primary_runtime,
                        "primary_model": primary_model,
                        "reason": "primary_hold_cleared",
                        "handover": True,
                        **hold_recheck.arguments(hold),
                    }
                    last_attempt[role] = clock()
                    if _start_switch(listener, conn, meta, environ=environ, spawn=spawn, clock=clock):
                        actions += 1
                        break
                    continue

                if chosen is None and not usage_waiting and candidates:
                    for idx, entry in shared_allowance.ordered(conn, candidates):
                        fb_rt = str(entry["runtime"])
                        fb_model = str(entry["model"])
                        fb_billing = str(entry.get("billing") or "")
                        fb_ep = str(role_def.get("endpoint") or "") if fb_rt == "claude-glm" else ""
                        if (model_policy.refusal(
                                policy, fb_rt, fb_model,
                                accounts=training_policy.own_accounts(
                                    fb_rt, env={"SWITCHYARD_GLM_ENDPOINT": fb_ep} if fb_ep else None),
                                held=fb_rt == cur_runtime, endpoint=fb_ep)
                                or limits.refuse(entry.get("max_size"), f"{fb_rt} / {fb_model}")):
                            continue
                        fb_al = provider_allowance(fb_rt, fb_model, fb_billing)
                        cur_billing = str(role_def.get("billing") or "") if active_fb is None else ""
                        if (fb_rt, fb_model) == (cur_runtime, cur_model) and fb_al == provider_allowance(cur_runtime, cur_model, cur_billing):
                            continue
                        # Never jump onto the exact allowance that just got held (including anthropic_api_credits).
                        if hold.get("limit") and fb_al == hold["limit"] and (
                            fb_rt == cur_runtime or fb_al == api_credits.API_CREDITS_ALLOWANCE
                        ):
                            continue
                        if fb_rt == "agy" and tracker is not None:
                            if not tracker.is_fresh(now_wall, environ=environ) and not tracker.in_failure_backoff(now_wall, environ=environ):
                                tracker.trigger(listener, gate, now_wall, environ=environ, logger=listener.logger)
                                if tracker.in_flight():
                                    usage_waiting = True
                                    break
                            if tracker.reading is not None and tracker.reading.ok and tracker.is_fresh(now_wall, environ=environ):
                                fb_allow = provider_allowance("agy", fb_model) or "gemini"
                                fb_st = tracker.reading.allowance(fb_allow)
                                if fb_st is not None and fb_st.out is True:
                                    continue
                        if not _target_hold(conn, fb_rt, fb_model, billing=fb_billing).get("held"):
                            share = shared_allowance.candidate(listener, conn, role_def, role, fb_rt, fb_model, fb_billing)
                            if share is not False:  # SYRD-1104: None while the host has not answered
                                usage_waiting, chosen = share is None, (idx, entry)
                                break
                if usage_waiting or chosen is None:
                    if not usage_waiting:
                        shared_allowance.no_other_choice(listener, hold)
                    continue
                idx, entry = chosen
                meta = {
                    "action": "switch",
                    "role": role,
                    "fallback_index": idx,
                    "fallback_level": fallback_level,
                    "fallback_level_source": fallback_level_source,
                    "primary_runtime": primary_runtime,
                    "primary_model": primary_model,
                    "from_runtime": cur_runtime,
                    "from_model": cur_model,
                    "fallback_runtime": str(entry["runtime"]),
                    "fallback_model": str(entry["model"]),
                    "fallback_effort": str(entry.get("effort") or ""),
                    "fallback_billing": str(entry.get("billing") or ""),
                    "hold_id": hold["id"],
                    "until": hold["deadline"],
                    "reason": hold["reason"] if "reason" in hold else ticket_size.HOLD_ERROR if "outgrown" in hold else "api_credits_exhausted" if hold.get("limit") == api_credits.API_CREDITS_ALLOWANCE else "provider_quota_hold",
                    **hold_recheck.arguments(hold),
                }
                last_attempt[role] = clock()
                if _start_switch(listener, conn, meta, environ=environ, spawn=spawn, clock=clock):
                    actions += 1
                    break
                continue

            # 2) Switch back when primary hold clears, at a fresh-session boundary (Ask 4)
            if active_fb is not None:
                # The ticket it is on keeps its working fallback conversation; the role goes back before it starts another.
                # What waits in its queue has no conversation to lose (SYRD-1167).
                if (not _pane_is_safe_to_switch(gate, role, target, reg, on_quota_hold=False)
                        or not role_tickets.goes_back(conn, role_def, role, active_fb)):
                    continue
                meta = {
                    "action": "restore",
                    "role": role,
                    "fallback_id": active_fb["id"],
                    "fallback_index": active_fb["fallback_index"],
                    "from_runtime": active_fb["fallback_runtime"],
                    "from_model": active_fb["fallback_model"],
                    "primary_runtime": active_fb["primary_runtime"],
                    "primary_model": active_fb["primary_model"],
                    "reason": "primary_hold_cleared",
                }
                last_attempt[role] = clock()
                if _start_switch(listener, conn, meta, environ=environ, spawn=spawn, clock=clock):
                    actions += 1
                    break
    except Exception as exc:
        listener.logger.warning("Provider fallback pass failed: %s", exc)
    return actions
