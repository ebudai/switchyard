#!/usr/bin/env python3
"""Anthropic monthly API credits: credential isolation, redaction, and bounded refill probe (SYRD-1032).

* **Allowance & billing constants**: `API_CREDITS_ALLOWANCE` (`anthropic_api_credits`),
  `API_CREDITS_BILLING` (`api_credits`), `API_CREDITS_RUNTIMES` (`claude-sdk`), and
  `CLAUDE_FORBIDDEN_API_ENV_KEYS` (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`).
* **Credential handling**: reads the User's API key from a tenant-uid-only file outside
  the repo and workflow document (`~/.config/switchyard/anthropic-api-credits.key`, or
  `SWITCHYARD_ANTHROPIC_API_CREDITS_KEY_FILE`), refusing symlinks, wrong ownership, or
  group/world permissions. Never embeds the key value in exceptions, logs, argv, or the board.
* **Process-scoped injection (`exec` subcommand)**: for an API-billed non-`claude` role,
  reads the key file at process start, sets `ANTHROPIC_API_KEY` only in that process's
  environment, and `exec`s the CLI. Refuses to exec `claude` (Claude Code CLI never uses
  monthly API credits; exporting `ANTHROPIC_API_KEY` to `claude` causes billing errors).
* **Bounded refill probe**: while an `anthropic_api_credits` hold is active, sends at most
  one minimal `claude-haiku-5-5` (`max_tokens=1`) request every `DEFAULT_PROBE_INTERVAL_SECONDS`
  (4 hours) to detect monthly billing-cycle refill without manual date configuration or
  wasteful polling. Costs $0 while credits are exhausted and <$0.0001 on the single call
  that detects refill.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib import error as urllib_error
from urllib import request as urllib_request

API_CREDITS_BILLING = "api_credits"
PLAN_BILLING = "plan"
BILLING_MODES = frozenset({PLAN_BILLING, API_CREDITS_BILLING})
API_CREDITS_ALLOWANCE = "anthropic_api_credits"
API_CREDITS_RUNTIMES = frozenset({"claude-sdk"})

DEFAULT_KEY_REL_PATH = Path(".config/switchyard/anthropic-api-credits.key")
KEY_FILE_ENV = "SWITCHYARD_ANTHROPIC_API_CREDITS_KEY_FILE"
ROLE_BILLING_ENV = "SWITCHYARD_ROLE_BILLING"
CLAUDE_FORBIDDEN_API_ENV_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
PROBE_MODEL = "claude-haiku-5-5"
PROBE_INTERVAL_ENV = "TICKET_BOARD_API_CREDITS_PROBE_INTERVAL_SECONDS"
DEFAULT_PROBE_INTERVAL_SECONDS = 14400.0  # 4 hours
MIN_PROBE_INTERVAL_SECONDS = 60.0
#: Lead margin before the stored hold deadline so the bounded probe always runs
#: BEFORE the hold can lapse (preventing 4h flapping and surviving listener restarts).
PROBE_LEAD_SECONDS = 300.0
#: Bounded retry interval when a probe is inconclusive (network error, 5xx, missing key);
#: auth errors (401/403) wait a full probe interval. Neither ever clears the hold.
PROBE_ERROR_RETRY_SECONDS = 1800.0
PROBE_TIMEOUT_SECONDS = 15.0

_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)([^\s\"',;]+)"),
    re.compile(r"(?i)(ANTHROPIC_API_KEY\s*=\s*)([^\s\"',;]+)"),
)


class CredentialError(RuntimeError):
    """Raised when the API credits key file is missing, unsafe, or invalid. Never holds the key value."""


def is_api_credits_role(runtime: str, billing: str = "") -> bool:
    """True when `(runtime, billing)` bills against Anthropic monthly API credits."""
    low_r = (runtime or "").strip().lower()
    if low_r == "claude":
        return False
    return (billing or "").strip().lower() == API_CREDITS_BILLING or low_r in API_CREDITS_RUNTIMES


def redact_secrets(text: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    """Scrub Anthropic API key patterns and any explicit secret values from text."""
    out = str(text or "")
    for secret in extra_secrets:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    out = _SECRET_PATTERNS[0].sub("[REDACTED]", out)
    out = _SECRET_PATTERNS[1].sub(r"\1[REDACTED]", out)
    out = _SECRET_PATTERNS[2].sub(r"\1[REDACTED]", out)
    return out


def default_key_path(
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Tenant-scoped API credits key path outside the repo and workflow document."""
    env = os.environ if environ is None else environ
    override = str(env.get(KEY_FILE_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    base = home if home is not None else Path.home()
    return base / DEFAULT_KEY_REL_PATH


def probe_interval_seconds(environ: Mapping[str, str] | None = None, *, enforce_floor: bool = True) -> float:
    """Configured interval between refill probes while an API-credits hold stands."""
    env = os.environ if environ is None else environ
    raw = str(env.get(PROBE_INTERVAL_ENV) or "").strip()
    if not raw:
        return DEFAULT_PROBE_INTERVAL_SECONDS
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_PROBE_INTERVAL_SECONDS
    if enforce_floor:
        return max(MIN_PROBE_INTERVAL_SECONDS, val)
    return max(0.0, val)


def probe_lead_seconds(interval: float) -> float:
    """Margin before the stored hold deadline during which the refill probe is due."""
    if interval <= 0:
        return 0.0
    return min(PROBE_LEAD_SECONDS, max(5.0, interval / 4.0))


def hold_recheck_seconds(environ: Mapping[str, str] | None = None, *, enforce_floor: bool = True) -> float:
    """Initial hold window (`interval + lead`) so the probe fires before the hold can lapse."""
    interval = probe_interval_seconds(environ, enforce_floor=enforce_floor)
    return interval + probe_lead_seconds(interval)


def read_api_credits_key(
    path: Path | None = None,
    *,
    expected_uid: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Read the Anthropic API key from a tenant-uid-only regular file (never a symlink).

    Refuses any file not owned by `expected_uid` (default: current euid), any file with
    group or world permissions (`mode & 0o077 != 0`), or any file under a group/world-writable
    parent directory. Error messages never contain key material.
    """
    target = default_key_path(environ=environ) if path is None else Path(path).expanduser()
    uid = os.geteuid() if expected_uid is None else int(expected_uid)
    parent = target.parent
    try:
        pstat = os.lstat(parent)
    except OSError as exc:
        raise CredentialError(f"API credits key directory {parent} is not accessible: {exc.strerror or exc}") from None
    if stat.S_ISLNK(pstat.st_mode) or not stat.S_ISDIR(pstat.st_mode):
        raise CredentialError(f"API credits key directory {parent} must be a real directory")
    if pstat.st_mode & 0o022:
        raise CredentialError(
            f"API credits key directory {parent} has unsafe mode {stat.S_IMODE(pstat.st_mode):04o} "
            "(must not be group/world-writable)"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CredentialError(f"API credits key file {target} must not be a symlink") from None
        raise CredentialError(f"API credits key file {target} is not readable: {exc.strerror or exc}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise CredentialError(f"API credits key file {target} must be a regular file")
        if info.st_uid != uid:
            raise CredentialError(
                f"API credits key file {target} is owned by uid {info.st_uid}, expected tenant uid {uid}"
            )
        if info.st_mode & 0o077:
            raise CredentialError(
                f"API credits key file {target} has unsafe mode {stat.S_IMODE(info.st_mode):04o} "
                "(must be readable only by the tenant uid, e.g. 0600)"
            )
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            raw = handle.read(4096)
    finally:
        if fd >= 0:
            os.close(fd)
    key = raw.strip()
    if not key or "\n" in key or "\r" in key or any(ch.isspace() for ch in key):
        raise CredentialError(f"API credits key file {target} must contain a single non-empty key line")
    return key


def _command_name(cmd0: str) -> str:
    return Path(cmd0).name if cmd0 else ""


def api_credits_exec_command(
    command: list[str],
    *,
    key_path: Path | None = None,
    python_executable: str | None = None,
) -> list[str]:
    """Wrap `command` so `ANTHROPIC_API_KEY` is loaded at process start without ever entering argv.

    Refuses to wrap `claude` (Claude Code CLI must never receive `ANTHROPIC_API_KEY`).
    """
    if not command:
        raise ValueError("api_credits_exec_command requires a non-empty command")
    if _command_name(command[0]) == "claude":
        raise ValueError("refusing to inject ANTHROPIC_API_KEY into a claude CLI pane")
    wrapper = [python_executable or sys.executable, str(Path(__file__).resolve()), "exec"]
    if key_path is not None:
        wrapper.extend(["--key-file", str(key_path)])
    wrapper.append("--")
    wrapper.extend(command)
    return wrapper


def probe_api_credits(
    *,
    key_path: Path | None = None,
    expected_uid: int | None = None,
    environ: Mapping[str, str] | None = None,
    api_url: str = ANTHROPIC_MESSAGES_URL,
    model: str = PROBE_MODEL,
    opener: Callable[..., Any] = urllib_request.urlopen,
    timeout: float = PROBE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Send one minimal Haiku 5.5 request to check whether monthly API credits have refilled.

    Returns one of:
    - `{"status": "available"}` (HTTP 200: credits refilled)
    - `{"status": "exhausted", "message": ...}` (credit-balance-too-low refusal)
    - `{"status": "auth_error", "code": int, "message": ...}` (401/403)
    - `{"status": "error", "message": ...}` (missing key, network, 5xx, 429 throttle, etc.)
    Never returns or leaks the API key value.
    """
    from . import provider_quota

    try:
        api_key = read_api_credits_key(key_path, expected_uid=expected_uid, environ=environ)
    except CredentialError as exc:
        return {"status": "error", "message": redact_secrets(str(exc))}

    body = json.dumps({
        "model": model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "ok"}],
    }).encode("utf-8")
    req = urllib_request.Request(
        api_url,
        data=body,
        method="POST",
        headers={
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        },
    )
    try:
        with opener(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or getattr(resp, "code", 200)
            if 200 <= int(code) < 300:
                return {"status": "available"}
            return {"status": "error", "code": int(code), "message": f"unexpected HTTP {code}"}
    except urllib_error.HTTPError as exc:
        raw_err = ""
        try:
            raw_err = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw_err = str(exc)
        classified = provider_quota.classify_anthropic_api_credits(raw_err)
        if classified is not None:
            return {
                "status": "exhausted",
                "code": int(exc.code),
                "message": redact_secrets(classified["message"], extra_secrets=(api_key,)),
            }
        safe_msg = redact_secrets(" ".join(raw_err.split())[:240], extra_secrets=(api_key,))
        if int(exc.code) in (401, 403):
            return {"status": "auth_error", "code": int(exc.code), "message": safe_msg}
        return {"status": "error", "code": int(exc.code), "message": safe_msg}
    except Exception as exc:
        return {"status": "error", "message": redact_secrets(str(exc), extra_secrets=(api_key,))}


def _exec_main(argv: list[str]) -> int:
    key_file: Path | None = None
    idx = 0
    while idx < len(argv):
        if argv[idx] == "--":
            idx += 1
            break
        if argv[idx] == "--key-file" and idx + 1 < len(argv):
            key_file = Path(argv[idx + 1])
            idx += 2
            continue
        print(f"api_credits exec: unexpected argument {argv[idx]!r}", file=sys.stderr)
        return 2
    cmd = argv[idx:]
    if not cmd:
        print("api_credits exec: missing command after --", file=sys.stderr)
        return 2
    if _command_name(cmd[0]) == "claude":
        print("api_credits exec: refusing to pass ANTHROPIC_API_KEY to claude CLI", file=sys.stderr)
        return 2
    try:
        key = read_api_credits_key(key_file)
    except CredentialError as exc:
        print(f"api_credits exec: {exc}", file=sys.stderr)
        return 1
    env = dict(os.environ)
    env["ANTHROPIC_API_KEY"] = key
    os.execvpe(cmd[0], cmd, env)
    return 127  # pragma: no cover


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "exec":
        raise SystemExit(_exec_main(sys.argv[2:]))
    raise SystemExit("usage: api_credits.py exec [--key-file PATH] -- <command> [args...]")
