"""OpenRouter's free models: what a refusal means, and what a role's proxy recorded of it (SYRD-1091).

A model whose id ends in `:free` costs nothing and has three limits, all of them the account's, not the key's
(openrouter.ai/docs, "Limits" and "Errors", read 2026-12-24):

* a number of requests a UTC day: 50, or 1,000 once the account has bought 10 credits. An HTTP 429 naming
  `free-models-per-day`, with the reset in `X-RateLimit-Reset` (epoch milliseconds). `GET /api/v1/key` says how many
  are used, asking no model;
* 20 requests a minute: a 429 naming `free-models-per-min`;
* no negative balance: a 402, also on a free model.

Besides those, the one provider behind a free model is often full: a 429 or 5xx naming neither limit. Measured
2026-12-24: 88 such refusals left the day's counter at 1, so asking again costs nothing.

`classify` tells them apart. `hermes_openrouter`'s proxy waits out the short ones and writes the others, with every
answer, to a record beside the pane's hook state (`record_path`), which the listener's quota pass reads here.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

FREE_SUFFIX = ":free"
#: The runtime whose free roles this covers, and the allowance they share, as SQL `provider_allowance` names them.
RUNTIME = "hermes"
ALLOWANCE = "openrouter_free"
SOURCE = "openrouter.proxy"
SHARED_SOURCE = "openrouter.shared_account"
#: What the pane hook files a turn under that OpenRouter ended: Hermes itself runs no hook then (0.15.2).
DEAD_TURN_SOURCE = "hermes.StopFailure"

#: A refusal's kind: the day's requests are used up; only money or a person ends it; it passes by itself; anything else.
DAY, CREDIT, WAIT, OTHER = "day", "credit", "wait", "other"
#: Beside every 5xx: OpenRouter gives a 500 for an upstream error it cannot place.
WAIT_STATUSES = frozenset({408, 429})
#: A stated reset further off than this is the day's, not the minute's.
MINUTE_SECONDS = 120.0
MESSAGE_CHARS = 240


def is_free_model(model: Any) -> bool:
    return isinstance(model, str) and "/" in model and model.strip().lower().endswith(FREE_SUFFIX)


def next_utc_day(now: float) -> float:
    day = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return (day + timedelta(days=1)).timestamp()


def utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _number(value: Any) -> float | None:
    try:
        found = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return found if found == found and abs(found) != float("inf") else None


def _header(name: str, headers: Mapping[str, Any], metadata: Mapping[str, Any]) -> Any:
    """A header of the answer, or the copy of it OpenRouter puts in `error.metadata.headers`."""
    copied = metadata.get("headers")
    for source in (headers, copied if isinstance(copied, Mapping) else {}):
        for key, value in source.items():
            if str(key).lower() == name:
                return value
    return None


def _iso(value: Any) -> float | None:
    try:
        at = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def error_of(body: Any) -> dict[str, Any] | None:
    """The `error` of an answer: its own, or the one its only choice carries under a 200."""
    if not isinstance(body, dict):
        return None
    if isinstance(body.get("error"), dict):
        return body["error"]
    choices = body.get("choices")
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    return first["error"] if isinstance(first.get("error"), dict) else None


def classify(status: int, headers: Mapping[str, Any], error: Mapping[str, Any] | None, *, now: float) -> dict[str, Any]:
    """`{"kind", "status", "reset_at", "delay", "message"}` of a refusal; `delay` is how long OpenRouter asks to wait,
    or None. A 200 that carries an error is judged by the error's own code."""
    error = error if isinstance(error, Mapping) else {}
    metadata = error.get("metadata") if isinstance(error.get("metadata"), Mapping) else {}
    code = _number(error.get("code"))
    status = int(code) if status < 400 and code is not None and 400 <= code < 600 else int(status)
    message = " ".join(str(error.get("message") or f"HTTP {status}").split())[:MESSAGE_CHARS]
    retry_after = _number(_header("retry-after", headers, metadata))
    reset = _number(_header("x-ratelimit-reset", headers, metadata))
    reset = reset / 1000.0 if reset is not None and reset > 1e11 else reset
    limit_source = str(metadata.get("limit_source") or "")
    found = {"kind": OTHER, "status": status, "reset_at": None, "delay": None, "message": message}
    if status == 402:
        # Only money already promised to running requests comes back by itself, and then a Retry-After says when.
        if retry_after is not None and limit_source in ("", "openrouter_in_flight_budget"):
            return {**found, "kind": WAIT, "delay": retry_after}
        return {**found, "kind": CREDIT}
    if status == 403 and limit_source:
        resets = _iso(metadata.get("resets_at"))
        return {**found, "kind": CREDIT, "reset_at": resets if resets is not None and resets > now else None}
    if status == 429:
        named = re.search(r"free-models-per-(day|min)", message, re.IGNORECASE)
        ahead = reset - now if reset is not None else None
        if named and named[1].lower() == "day" or not named and ahead is not None and ahead > MINUTE_SECONDS:
            # The counter is one UTC day's: no reset can lie further off than the next one.
            day = next_utc_day(now)
            return {**found, "kind": DAY, "reset_at": reset if ahead is not None and 0 < ahead <= day - now + 60 else day}
        if retry_after is None and ahead is not None:
            retry_after = max(ahead, 0.0) + 1.0
    if status in WAIT_STATUSES or status >= 500:
        return {**found, "kind": WAIT, "delay": retry_after}
    return found


def free_requests(answer: Any, *, now: float) -> dict[str, Any] | None:
    """The day's counter from `GET /api/v1/key`, or None when it does not say."""
    data = answer.get("data") if isinstance(answer, dict) else None
    counter = data.get("free_model_daily_requests") if isinstance(data, dict) else None
    if not isinstance(counter, dict):
        return None
    kept = {key: counter.get(key) for key in ("used", "limit", "remaining")}
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in kept.values()):
        return None
    return {**kept, "read_at": now}


def counter_words(counter: Any, *, now: float) -> str:
    """The counter for a person, or "" when there is none for the current UTC day."""
    if not isinstance(counter, Mapping) or not isinstance(counter.get("read_at"), (int, float)) \
            or next_utc_day(float(counter["read_at"])) != next_utc_day(now):
        return ""
    return f"{counter.get('remaining')} of {counter.get('limit')} free requests left today"


# -- the record a role's proxy keeps ---------------------------------------------------------------------------


def key_ready(home: Path | None = None) -> bool:
    """Whether Hermes has an OpenRouter key where `hermes model` puts it."""
    try:
        text = ((home or Path.home()) / ".hermes" / ".env").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(name.strip().removeprefix("export ") == "OPENROUTER_API_KEY" and value.strip().strip("'\"")
               for name, _, value in (line.partition("=") for line in text.splitlines()))


def record_path(state_dir: str | Path, target: str) -> Path:
    """Beside the pane's hook state, under the same name (`PaneHookStateStore._target_path`)."""
    safe = "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in target)
    return Path(state_dir).expanduser() / f"{safe}.openrouter.json"


#: Beside the records: how many requests a minute each role may send, while other projects use the account too (SYRD-1104).
PACE_FILE, PACE_FRESH_SECONDS = "openrouter-pace.json", 300.0


def pace(record: Path | None, *, now: float) -> int | None:
    """The role's requests a minute as the listener last wrote them; None when nobody shares them out."""
    try:
        found = json.loads(record.with_name(PACE_FILE).read_text(encoding="utf-8")) if record is not None else None
        return int(found["a_minute"]) if found and 0 <= now - float(found["at"]) < PACE_FRESH_SECONDS and int(found["a_minute"]) >= 1 else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def write_record(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


def read_record(state_dir: str | Path, target: str) -> dict[str, Any] | None:
    path = record_path(state_dir, target)
    try:
        # O_NOFOLLOW | O_NONBLOCK so root's `switchyard status` never follows a
        # link or waits on a named pipe a tenant put in place of its record.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as stream:
            parsed = json.loads(stream.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    return parsed if isinstance(parsed, dict) else None


def _at(part: Any, key: str = "at") -> float | None:
    value = part.get(key) if isinstance(part, Mapping) else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def waited(record: Mapping[str, Any], since: float, until: float | None, *, now: float) -> float:
    """Seconds between two moments in which the provider had no room, each counted once however many requests waited."""
    waits = [(one[0], one[1]) for one in record.get("waits") or [] if isinstance(one, list) and len(one) == 2]
    going = _at(record.get("waiting"), "since")
    total, end = 0.0, since
    for began, ended in sorted([*waits, *([(going, now)] if going is not None else [])]):
        began, ended = max(began, end), min(ended, now if until is None else until)
        if ended > began:
            total, end = total + ended - began, ended
    return total


def of_process(record: Any, registration: Mapping[str, Any]) -> dict[str, Any] | None:
    """`record` when the registered provider process's own proxy wrote it."""
    if not isinstance(record, dict) or registration.get("runtime") != RUNTIME:
        return None
    try:
        same = (int(record["pane_pid"]), int(record["pane_start_time"])) == (registration["pid"], registration["start_time"])
    except (KeyError, TypeError, ValueError):
        return None
    return record if same else None


def standing_refusal(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The refusal that holds the role: the latest, unless a request sent after it was answered."""
    refused = record.get("refused")
    at = _at(refused)
    if at is None or refused.get("kind") not in (DAY, CREDIT):
        return None
    answered = _at(record.get("answered"), "started_at")
    return None if answered is not None and answered > at else dict(refused)


def answered(record: Mapping[str, Any]) -> tuple[str, float] | None:
    """The account whose latest request was answered, and when that request was sent."""
    started, account = _at(record.get("answered"), "started_at"), str(record.get("account") or "")
    return (account, started) if account and started is not None else None


def refusal_words(refused: Mapping[str, Any], counter: Any, *, now: float) -> str:
    """What the board and the pane say of a refusal. The pane's Hermes shows it too."""
    left = counter_words(counter, now=now)
    if refused.get("kind") == DAY:
        reset = _at(refused, "reset_at") or next_utc_day(now)
        return f"OpenRouter: this account's free requests for today are used up{f' ({left})' if left else ''}; more from {utc(reset)}"
    return (f"OpenRouter refused for want of credit (HTTP {refused.get('status')}); a person has to look at the account's "
            f"balance and key limit{f'; {left}' if left else ''}")


def evidence(record: Mapping[str, Any], registration: Mapping[str, Any], *, target: str, session: str,
             grace: float, recheck: float) -> dict[str, Any] | None:
    """The quota evidence a role's proxy recorded, as `note_provider_quota` takes it; None while nothing refuses it."""
    from . import provider_quota

    refused = standing_refusal(record)
    if refused is None:
        return None
    at = _at(refused)
    return {
        "runtime": registration["runtime"], "generation": registration["generation"], "pid": registration["pid"],
        "start_time": registration["start_time"], "session": session, "target": target, "source": SOURCE,
        "observed_at": provider_quota.iso(at), "turn": f"openrouter:{at}", "limit": ALLOWANCE,
        "message": refusal_words(refused, record.get("free_requests"), now=at)[:MESSAGE_CHARS],
        "reset_at": provider_quota.iso(_at(refused, "reset_at")), "account": str(record.get("account") or ""),
        "grace_seconds": grace, "recheck_seconds": recheck,
    }


def status_words(record: Mapping[str, Any] | None, *, now: float | None = None) -> str:
    """One role's line in `switchyard status`."""
    now = time.time() if now is None else now
    if record is None:
        return "not started yet"
    counter = record.get("free_requests")
    left = counter_words(counter, now=now)
    parts = [f"{left} (read {utc(float(counter['read_at']))})" if left else "requests left today: not read yet"]
    refused, waiting = standing_refusal(record), record.get("waiting")
    if refused is not None:
        parts.append(refusal_words(refused, None, now=now))
    elif _at(waiting, "since") is not None:
        parts.append(f"waiting since {utc(_at(waiting, 'since'))}: {str(waiting.get('why') or '')[:MESSAGE_CHARS]}")
    return "; ".join(parts)
