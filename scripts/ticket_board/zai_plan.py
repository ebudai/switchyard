"""What a `claude-glm` role declares, and z.ai's error codes: for the launcher, its proxy and the board (SYRD-1081).

* The endpoint is the role's own `endpoint` in the workflow document; nothing is assumed when it is missing.
* The key's file is named for the endpoint's host, so a key is only ever sent to the seller it was made for.
  `read_key` applies the API-credits key's own checks (`api_credits`).
* What z.ai's errors mean. Every one is an HTTP 429, so only `error.code` tells an exhausted plan from a busy service
  (docs.z.ai, read 2026-12-23). The proxy writes the code in front of the message as `z.ai <code>: `; `classify` reads it.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib import parse as urllib_parse

from . import api_credits

RUNTIME = "claude-glm"
#: The runtimes whose pane runs Claude Code itself: the same screen, keys, commands, hooks and transcripts.
CLAUDE_CODE_RUNTIMES = frozenset({"claude", RUNTIME})
#: Set in a `claude-glm` pane, so the pane hook files Claude Code's hooks under this runtime.
PANE_ENV = "SWITCHYARD_CLAUDE_GLM_PANE"

KEY_DIR = Path(".config/switchyard")
#: The role's declared endpoint, as its launch environment carries it.
ENDPOINT_ENV = "SWITCHYARD_GLM_ENDPOINT"
#: The same form as SQL `validate_role_fallbacks` takes: https, a host, a plain path; no credentials, query or fragment.
ENDPOINT_RE = re.compile(r"https://[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]{0,200})?")
_LOOPBACK_RE = re.compile(r"http://127\.0\.0\.1:[0-9]{1,5}(/[A-Za-z0-9._~/-]{0,200})?")

#: Error code -> which allowance is spent.
QUOTA_LIMITS = {
    "1308": "five_hour", "1310": "weekly", "1316": "five_hour", "1317": "weekly",
    "1318": "five_hour", "1319": "weekly", "1320": "five_hour", "1321": "weekly",
}
#: The plan has expired, or the account has no balance or package: a person has to act, and no reset ends it.
BILLING_CODES = frozenset({"1113", "1309"})
WINDOW_SECONDS = {"five_hour": 5 * 3600, "weekly": 7 * 86400}
#: How far past its own window a stated reset may still lie (clock differences).
WINDOW_SLACK_SECONDS = 600
MESSAGE_CHARS = 240

_CODED = re.compile(r"\bz\.ai (?P<code>\d{3,5}): (?P<text>.*)", re.DOTALL)
_RESET = re.compile(r"(?P<at>\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)")
#: z.ai does not name the zone its reset is in: the ones it can be, earliest first.
_RESET_ZONES = (timezone(timedelta(hours=8)), timezone.utc)


def _host(url: str) -> str:
    return urllib_parse.urlparse(url).hostname or ""


def endpoint_refusal(url: Any) -> str:
    """Why `url` may not be a GLM role's endpoint, or ""."""
    if not isinstance(url, str) or ENDPOINT_RE.fullmatch(url) is None:
        return "must be an https URL with no credentials, query or fragment"
    host = _host(url)
    if host == "anthropic.com" or host.endswith(".anthropic.com"):
        return "a GLM role never sends its key to Anthropic"
    return ""


def validate_role_endpoint(role: Mapping[str, Any], name: str, need: Callable[[bool, str], None]) -> None:
    """A role's `endpoint`, identically to SQL `validate_role_fallbacks`: the `claude-glm` runtime needs one."""
    refusal = endpoint_refusal(role["endpoint"]) if "endpoint" in role else ""
    need(not refusal, f"invalid endpoint: {refusal}: {name}")
    need(role.get("runtime") != RUNTIME or "endpoint" in role,
         f"invalid endpoint: the claude-glm runtime needs the endpoint its key is for: {name}")


def endpoint(environ: Mapping[str, str] | None = None) -> str:
    """Where this role's requests go: its declared endpoint, or loopback for an offline test; ValueError without one."""
    url = str((os.environ if environ is None else environ).get(ENDPOINT_ENV) or "").strip()
    if not url:
        raise ValueError(f"the role declares no endpoint in the workflow document ({ENDPOINT_ENV} is not set)")
    refusal = "" if _LOOPBACK_RE.fullmatch(url) else endpoint_refusal(url)
    if refusal:
        raise ValueError(f"the role's endpoint {url!r}: {refusal}")
    return url.rstrip("/")


def key_path(url: str, home: Path | None = None) -> Path:
    """The file of the key for `url`'s host."""
    return (home if home is not None else Path.home()) / KEY_DIR / f"glm-{_host(url)}.key"


def read_key(path: Path) -> str:
    """The key, or `api_credits.CredentialError` naming what is wrong with its file, never its content."""
    return api_credits.read_api_credits_key(path, label="GLM key")


def speaks_zai(url: str) -> bool:
    """Whether the endpoint answers with z.ai's error codes (loopback: the offline stand-in does)."""
    return points_at_zai(url) or _host(url) == "127.0.0.1"


def is_glm_model(model: Any) -> bool:
    """A GLM model's id, with or without a seller's prefix: `glm-5.4`, `z-ai/glm-5.4`."""
    return isinstance(model, str) and model.strip().lower().rsplit("/", 1)[-1].startswith("glm-")


def points_at_zai(url: Any) -> bool:
    host = urllib_parse.urlparse(str(url or "").strip()).hostname or ""
    return host == "z.ai" or host.endswith((".z.ai", ".bigmodel.cn"))


def coded_message(code: Any, message: Any) -> str:
    return f"z.ai {str(code or '0').strip()}: {' '.join(str(message or '').split())}"


def parse_reset(text: str, limit: str, observed: float) -> float | None:
    """When the stated reset is: the earliest reading of it still ahead, and inside the limit's own window."""
    match = _RESET.search(text or "")
    if match is None:
        return None
    stated = match["at"] if match["at"].count(":") == 2 else match["at"] + ":00"
    try:
        wall = datetime.strptime(stated, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    latest = observed + WINDOW_SECONDS[limit] + WINDOW_SLACK_SECONDS
    for zone in _RESET_ZONES:
        at = wall.replace(tzinfo=zone).timestamp()
        if observed < at <= latest:
            return at
    return None


def classify(message: str, *, observed: float) -> dict[str, Any]:
    """What ended a GLM turn, from the error line the proxy marked: `quota` only for a spent allowance."""
    text = api_credits.redact_secrets(" ".join(str(message or "").split()))[:MESSAGE_CHARS]
    match = _CODED.search(text)
    code = match["code"] if match else ""
    if code in QUOTA_LIMITS:
        limit = QUOTA_LIMITS[code]
        return {"kind": "quota", "reset_at": parse_reset(text, limit, observed), "limit": limit, "message": text}
    kind = "billing" if code in BILLING_CODES else "rate_limit" if code else "other"
    return {"kind": kind, "reset_at": None, "limit": "", "message": text}
