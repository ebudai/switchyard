"""The shared allowances in `switchyard status`: what is left of each, what is reserved, and by which project (SYRD-1104).

Every board keeps what the host's service last told it, names and amounts, so this asks the boards and needs no root. It
looks the same for a project on the host and inside a VM.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Sequence
from urllib import request as urllib_request

from scripts import shared_allowances_store as store
from scripts.ticket_board.shared_allowance import HEARD_SECONDS

PROBE_TIMEOUT_SECONDS = 3.0


def read_status(config: Any, *, opener: Callable[..., Any] = urllib_request.urlopen) -> dict[str, Any] | None:
    base = str(getattr(config, "board_url", "") or "").rstrip("/")
    if not base:
        return None
    try:
        with opener(f"{base}/api/shared-allowance", timeout=PROBE_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - a board that is down or older says nothing
        return None
    return data if isinstance(data, dict) and data.get("available") and data.get("heard_seconds") is not None else None


def status_json(configs: Sequence[Any], *, opener: Callable[..., Any] = urllib_request.urlopen) -> dict[str, Any]:
    """`{"allowances": [...], "problems": {project: why}}`; {} where no board ever heard of the service."""
    newest: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
    problems, heard = {}, False
    for config in configs:
        data = read_status(config, opener=opener)
        if data is None:
            continue
        heard, answer, age = True, data.get("answer") or {}, float(data["heard_seconds"])
        if answer.get("off"):
            problems[config.project] = "left out by the User; its tickets start without asking"
        elif answer.get("problem"):
            problems[config.project] = f"tickets start without asking: {answer['problem']}"
        elif age > HEARD_SECONDS:
            if (data.get("reading") or {}).get("uses"):
                problems[config.project] = f"tickets start without asking: the host's service has not answered for {age / 60:.0f} minutes"
            continue
        for one in answer.get("allowances") or []:
            key = one["allowance"], one["account"]
            if key not in newest or age < newest[key][0]:
                newest[key] = age, one
    return {"allowances": [one for _key, (_age, one) in sorted(newest.items())], "problems": problems} if heard else {}


def status_lines(configs: Sequence[Any], *, opener: Callable[..., Any] = urllib_request.urlopen) -> list[str]:
    found = status_json(configs, opener=opener)
    lines = store.lines(found.get("allowances") or [])
    lines += [f"  {project}: {why}" for project, why in sorted((found.get("problems") or {}).items())]
    return ["SHARED ALLOWANCES", *lines] if lines else []
