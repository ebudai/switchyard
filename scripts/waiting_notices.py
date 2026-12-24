"""`switchyard status`'s lines for roles whose notice waits for their pane, and why (SYRD-1089).

A fresh pane whose notice is held looks empty and idle: on 2026-12-23 the User took one for a stuck role and resumed its
old conversation by hand. Each project's own board answers, over `/api/diagnostics`.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Sequence
from urllib import request as urllib_request

PROBE_TIMEOUT_SECONDS = 3.0


def read_waiting(config: Any, *, opener: Callable[..., Any] = urllib_request.urlopen) -> list[dict[str, Any]]:
    """The notices a project's board says a pane holds back; none when the board cannot say."""
    base = str(getattr(config, "board_url", "") or "").rstrip("/")
    if not base:
        return []
    try:
        with opener(f"{base}/api/diagnostics", timeout=PROBE_TIMEOUT_SECONDS) as response:
            entries = json.loads(response.read().decode("utf-8"))["held_by_pane"]
    except Exception:  # noqa: BLE001 - a board that is down, older or slow says nothing here
        return []
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def _age(seconds: Any) -> str:
    try:
        whole = max(0, int(seconds))
    except (TypeError, ValueError):
        return "an unknown time"
    return f"{whole}s" if whole < 60 else f"{whole // 60}m{whole % 60:02d}s"


def project_lines(project: str, entries: Sequence[dict[str, Any]]) -> list[str]:
    """One line per role. The board's words are the tenant's, so they are shown as plain text (SYRD-766)."""
    from scripts.ticket_board.phone_text import clean_text

    lines = []
    for entry in entries:
        many = entry.get("count") if isinstance(entry.get("count"), int) else 1
        what = "1 notice waits" if many == 1 else f"{many} notices wait"
        lines.append(f"switchyard: {project}: {what} for {clean_text(entry.get('role'), 64)}'s pane, "
                     f"{_age(entry.get('oldest_age_seconds'))} so far: {clean_text(entry.get('why'), 200)}. "
                     "The board delivers when the pane is free.")
    return lines


def status_json(configs: Sequence[Any], *, reader: Callable[[Any], list] = read_waiting) -> dict[str, list]:
    return {config.project: entries for config in configs if (entries := reader(config))}


def status_lines(configs: Sequence[Any], *, reader: Callable[[Any], list] = read_waiting) -> list[str]:
    return [line for config in configs for line in project_lines(config.project, reader(config))]
