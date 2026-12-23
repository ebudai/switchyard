"""Read-only `switchyard status` projection of each role's active runtime, model, and fallback state (SYRD-1025)."""

from __future__ import annotations

import json
from typing import Any, Callable, Sequence
from urllib import request as urllib_request

PROBE_TIMEOUT_SECONDS = 3.0


def read_status(
    config: Any,
    *,
    opener: Callable[..., Any] = urllib_request.urlopen,
) -> dict[str, Any] | None:
    """Read `/api/provider-fallbacks` from a project's board; None when unreachable or empty."""
    base = str(getattr(config, "board_url", "") or "").rstrip("/")
    if not base:
        return None
    try:
        with opener(f"{base}/api/provider-fallbacks", timeout=PROBE_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("roles"):
        return None
    return data


def _fmt_provider(runtime: str, model: str) -> str:
    return f"{runtime} / {model}" if model else runtime


def _fmt_credits_allowance(credits: Any) -> str:
    if not isinstance(credits, dict):
        return ""
    pos = str(credits.get("position") or "primary")
    if credits.get("held"):
        reason = str(credits.get("reason") or "api_credits_exhausted")
        return f"credits ({pos}): held - {reason}"
    return f"credits ({pos}): available"


def _fmt_level(level: Any, source: Any) -> str:
    if level is None:
        return ""
    src = str(source or "").strip()
    if src == "ticket_complexity":
        return f"level {level} from ticket complexity"
    if src == "role_level":
        return f"level {level} from role level"
    return f"level {level}"


def format_project_lines(project: str, payload: dict[str, Any] | None) -> list[str]:
    """One formatted line per active runtime role showing primary vs fallback N, credits allowance, and why."""
    if not isinstance(payload, dict):
        return []
    roles = payload.get("roles") or []
    if not isinstance(roles, list) or not roles:
        return []
    rows: list[tuple[str, str, str, str]] = []
    for entry in roles:
        if not isinstance(entry, dict):
            continue
        role = str(entry.get("role") or "")
        active = _fmt_provider(str(entry.get("active_runtime") or ""), str(entry.get("active_model") or ""))
        if entry.get("mode") == "fallback":
            idx = entry.get("fallback_index")
            reason = str(entry.get("reason") or "provider_quota_hold")
            primary = _fmt_provider(str(entry.get("primary_runtime") or ""), str(entry.get("primary_model") or ""))
            detail_parts = [reason]
            level_note = _fmt_level(entry.get("fallback_level"), entry.get("fallback_level_source"))
            if level_note:
                detail_parts.append(level_note)
            detail_parts.append(f"primary {primary}")
            if entry.get("until"):
                detail_parts.append(f"until {entry['until']}")
            if entry.get("primary_hold_cleared"):
                detail_parts.append("primary hold cleared; returns on next fresh session")
            state = f"fallback {idx} ({'; '.join(detail_parts)})"
        else:
            state = "primary"
        credits_note = _fmt_credits_allowance(entry.get("credits_allowance"))
        if credits_note:
            state = f"{state} [{credits_note}]"
        rows.append((project, role, active, state))
    if not rows:
        return []
    w0 = max(len(r[0]) for r in rows)
    w1 = max(len(r[1]) for r in rows)
    w2 = max(len(r[2]) for r in rows)
    return [f"  {r[0]:<{w0}}  {r[1]:<{w1}}  {r[2]:<{w2}}  {r[3]}" for r in rows]


def status_json(
    configs: Sequence[Any],
    *,
    reader: Callable[[Any], dict[str, Any] | None] = read_status,
) -> dict[str, Any]:
    """Per-project `/api/provider-fallbacks` map for `switchyard status --json`."""
    out: dict[str, Any] = {}
    for config in configs:
        data = reader(config)
        if data is not None:
            out[config.project] = data
    return out


def status_lines(
    configs: Sequence[Any],
    *,
    reader: Callable[[Any], dict[str, Any] | None] = read_status,
) -> list[str]:
    """`ROLE PROVIDERS` section for `switchyard status`; empty when no board answered."""
    body = [line for config in configs for line in format_project_lines(config.project, reader(config))]
    return ["ROLE PROVIDERS", *body] if body else []
