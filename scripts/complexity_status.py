"""Read-only `switchyard status` projection of per-level complexity calibration and token usage (SYRD-1036)."""

from __future__ import annotations

import json
from typing import Any, Callable, Sequence
from urllib import request as urllib_request

PROBE_TIMEOUT_SECONDS = 3.0


def read_report(
    config: Any,
    *,
    opener: Callable[..., Any] = urllib_request.urlopen,
) -> dict[str, Any] | None:
    """Read `/api/complexity-report` from a project's board; None when unreachable or empty."""
    base = str(getattr(config, "board_url", "") or "").rstrip("/")
    if not base:
        return None
    try:
        with opener(f"{base}/api/complexity-report", timeout=PROBE_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    totals = data.get("totals") or {}
    if not (totals.get("rated_tickets") or totals.get("total_tokens") or totals.get("audit_verdicts")):
        return None
    return data


def format_project_lines(project: str, payload: dict[str, Any] | None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    by_level = payload.get("by_level") or {}
    lines: list[str] = []
    for bucket in ("1", "2", "3", "unrated"):
        row = by_level.get(bucket) or {}
        if not row.get("tickets"):
            continue
        v = row.get("verdicts") or {}
        t = row.get("tokens") or {}
        fpr = "-" if row.get("first_pass_rate") is None else f"{float(row['first_pass_rate']) * 100:.0f}%"
        avg = "-" if t.get("avg_total_tokens_per_ticket") is None else f"{float(t['avg_total_tokens_per_ticket']):,.0f} tok/tkt"
        buckets = t.get("allowance_buckets") or {}
        b_note = f"; {', '.join(f'{k}:{val}' for k, val in sorted(buckets.items()))}" if buckets else ""
        label = "unrated" if bucket == "unrated" else f"level {bucket}"
        lines.append(
            f"  {project}  {label:<7}  tickets={row['tickets']} done={row.get('completed', 0)} "
            f"1st-pass={fpr} raises={row.get('audit_raises', 0)} "
            f"verdicts={v.get('fit', 0)}/{v.get('too_high', 0)}/{v.get('too_low', 0)}/{v.get('unrated', 0)} "
            f"avg={avg}{b_note}"
        )
    warn = str(((payload.get("recent_pattern") or {}).get("anchoring_warning")) or "").strip()
    if warn:
        lines.append(f"  {project}  warning  {warn}")
    return lines


def status_json(
    configs: Sequence[Any],
    *,
    reader: Callable[[Any], dict[str, Any] | None] = read_report,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for config in configs:
        data = reader(config)
        if data is not None:
            out[config.project] = data
    return out


def status_lines(
    configs: Sequence[Any],
    *,
    reader: Callable[[Any], dict[str, Any] | None] = read_report,
) -> list[str]:
    body = [line for config in configs for line in format_project_lines(config.project, reader(config))]
    return ["COMPLEXITY & USAGE", *body] if body else []
