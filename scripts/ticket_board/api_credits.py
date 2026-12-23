#!/usr/bin/env python3
"""Anthropic monthly API credits: credential isolation, redaction, and bounded refill probe (SYRD-1032).

* **Allowance & billing constants**: `API_CREDITS_ALLOWANCE` (`anthropic_api_credits`),
  `API_CREDITS_BILLING` (`api_credits`), `API_CREDITS_RUNTIMES` (`claude-sdk`), and
  `CLAUDE_FORBIDDEN_API_ENV_KEYS` (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
  and `ANTHROPIC_BASE_URL`, which would send a plan session elsewhere: SYRD-1081).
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
import signal
import stat
import subprocess
import sys

sys.dont_write_bytecode = True
import tempfile
from datetime import datetime, timedelta, timezone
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
#: The endpoint too (SYRD-1081): a `claude` pane goes to the account's own plan, never to another provider's address.
CLAUDE_FORBIDDEN_API_ENV_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")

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
    label: str = "API credits key",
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
        raise CredentialError(f"{label} directory {parent} is not accessible: {exc.strerror or exc}") from None
    if stat.S_ISLNK(pstat.st_mode) or not stat.S_ISDIR(pstat.st_mode):
        raise CredentialError(f"{label} directory {parent} must be a real directory")
    if pstat.st_mode & 0o022:
        raise CredentialError(
            f"{label} directory {parent} has unsafe mode {stat.S_IMODE(pstat.st_mode):04o} "
            "(must not be group/world-writable)"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CredentialError(f"{label} file {target} must not be a symlink") from None
        raise CredentialError(f"{label} file {target} is not readable: {exc.strerror or exc}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise CredentialError(f"{label} file {target} must be a regular file")
        if info.st_uid != uid:
            raise CredentialError(
                f"{label} file {target} is owned by uid {info.st_uid}, expected tenant uid {uid}"
            )
        if info.st_mode & 0o077:
            raise CredentialError(
                f"{label} file {target} has unsafe mode {stat.S_IMODE(info.st_mode):04o} "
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
        raise CredentialError(f"{label} file {target} must contain a single non-empty key line")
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
    try:
        from . import provider_quota
    except ImportError:
        import provider_quota  # type: ignore[no-redef]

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


def _kill_process_group(proc: Any) -> None:
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 1:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
    except Exception:
        pass


class ApiCreditsProbeTracker:
    """Non-blocking child-process runner for the bounded Anthropic API credits refill probe."""

    def __init__(self) -> None:
        self._child: Any = None
        self._child_started_at: float = 0.0
        self._child_outputs: tuple[Any, Any] | None = None

    def in_flight(self) -> bool:
        return self._child is not None

    def _close_outputs(self) -> None:
        if self._child_outputs is not None:
            for handle in self._child_outputs:
                try:
                    handle.close()
                except OSError:
                    pass
            self._child_outputs = None

    def reap(
        self,
        now: float,
        *,
        timeout: float = PROBE_TIMEOUT_SECONDS + 5.0,
        logger: Any = None,
    ) -> dict[str, Any] | None:
        """Non-blocking reap of an in-flight probe child; enforces a hard timeout."""
        if self._child is None:
            return None
        rc = self._child.poll()
        if rc is None:
            if (now - self._child_started_at) >= timeout:
                _kill_process_group(self._child)
                self._close_outputs()
                self._child = None
                if logger is not None:
                    logger.warning("Anthropic API credits refill probe timed out after %.1fs", timeout)
                return {"status": "error", "message": "api credits probe timed out"}
            return None
        out = err = ""
        if self._child_outputs is not None:
            out_f, err_f = self._child_outputs
            try:
                out_f.seek(0)
                out = out_f.read()
                err_f.seek(0)
                err = err_f.read()
            finally:
                self._close_outputs()
        self._child = None
        lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
        if lines:
            try:
                parsed = json.loads(lines[-1])
                if isinstance(parsed, dict) and parsed.get("status"):
                    return parsed
            except ValueError:
                pass
        detail = redact_secrets((err or f"probe exited {rc}").strip()[:240])
        return {"status": "error", "message": detail}

    def start(
        self,
        listener: Any,
        now: float,
        *,
        environ: Mapping[str, str] | None = None,
        logger: Any = None,
        timeout: float = PROBE_TIMEOUT_SECONDS + 5.0,
    ) -> dict[str, Any] | None:
        """Start a non-blocking child-process probe (returns result immediately only if already done)."""
        reaped = self.reap(now, timeout=timeout, logger=logger)
        if reaped is not None:
            return reaped
        if self._child is not None:
            return None
        env = os.environ if environ is None else environ
        cmd = [sys.executable, str(Path(__file__).resolve()), "probe"]
        key_override = str(env.get(KEY_FILE_ENV) or "").strip()
        if key_override:
            cmd.extend(["--key-file", key_override])
        spawn: Callable[..., Any] = getattr(listener, "api_credits_probe_spawn", None) or subprocess.Popen
        out_f, err_f = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
        try:
            proc = spawn(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                text=True,
                start_new_session=True,
            )
        except Exception as exc:
            out_f.close()
            err_f.close()
            return {"status": "error", "message": redact_secrets(str(exc)[:240])}
        self._child = proc
        self._child_started_at = now
        self._child_outputs = (out_f, err_f)
        return self.reap(now, timeout=timeout, logger=logger)


def tracker_for(listener: Any) -> ApiCreditsProbeTracker:
    tracker = listener.__dict__.get("_api_credits_probe_tracker")
    if not isinstance(tracker, ApiCreditsProbeTracker):
        tracker = ApiCreditsProbeTracker()
        listener.__dict__["_api_credits_probe_tracker"] = tracker
    return tracker


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _json_val(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except ValueError:
            return None
    return None


def apply_probe_result(
    conn: Any,
    result: Mapping[str, Any] | None,
    *,
    db_now: datetime,
    interval: float,
    lead: float,
    logger: Any = None,
) -> bool:
    """Apply one completed API-credits refill probe result to Postgres holds.

    Returns True iff credits were confirmed available and the hold was resolved.
    """
    status_val = str((result or {}).get("status") or "")
    if status_val == "available":
        conn.execute("SELECT ticket_board.resolve_api_credits_hold(%s)", ("credits_refilled",))
        if logger is not None:
            logger.info("Anthropic API credits refill probe succeeded; cleared credits hold for primary restore")
        return True
    detail = redact_secrets(str((result or {}).get("message") or ""))
    if status_val == "exhausted":
        next_check = db_now + timedelta(seconds=interval + lead)
        conn.execute("SELECT ticket_board.defer_api_credits_hold(%s, %s)", (next_check, detail or "credit balance too low"))
        if logger is not None:
            logger.info("Anthropic API credits refill probe confirmed credits still exhausted; next check in %.0fs", interval)
        return False
    retry_wait = interval if status_val == "auth_error" else min(interval, PROBE_ERROR_RETRY_SECONDS)
    next_check = db_now + timedelta(seconds=retry_wait + lead)
    conn.execute(
        "SELECT ticket_board.defer_api_credits_hold(%s, %s)",
        (next_check, f"probe {status_val or 'error'}: {detail}"[:240]),
    )
    if logger is not None:
        logger.warning(
            "Anthropic API credits refill probe inconclusive (status=%s); keeping hold and retrying in %.0fs: %s",
            status_val or "unknown",
            retry_wait,
            detail[:200],
        )
    return False


def lapsed_unchecked_hold(conn: Any, active_fb: Mapping[str, Any]) -> bool:
    """True when an `anthropic_api_credits` fallback's hold lapsed without refill confirmation.

    If the listener was down during the lead window before the hold's stored deadline,
    `provider_target_hold_until` reports `held=False` even though `resolve_api_credits_hold`
    never confirmed a refill (the hold is still `state='ended', end_reason='fallback_switched'`).
    Returns False when the hold was explicitly resolved (`credits_refilled`, manual clear, etc.).
    """
    if str(active_fb.get("primary_allowance") or "") != API_CREDITS_ALLOWANCE:
        return False
    hold_id = active_fb.get("hold_id")
    if hold_id is not None:
        row = conn.execute(
            "SELECT state, end_reason FROM ticket_board.provider_quota_holds WHERE id = %s",
            (int(hold_id),),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT state, end_reason FROM ticket_board.provider_quota_holds "
            "WHERE lower(coalesce(evidence->>'limit', '')) = %s ORDER BY id DESC LIMIT 1",
            (API_CREDITS_ALLOWANCE,),
        ).fetchone()
    if not row:
        return False
    state = _text(row["state"] if isinstance(row, dict) else row[0]).strip().lower()
    end_reason = _text(row["end_reason"] if isinstance(row, dict) else row[1]).strip().lower()
    return state == "ended" and end_reason == "fallback_switched"


def maybe_probe_credits(
    listener: Any,
    conn: Any,
    *,
    environ: Mapping[str, str],
    clock: Callable[[], float],
    ops_present: bool,
    force_lapsed: bool = False,
) -> bool:
    """Non-blocking bounded refill probe while an `anthropic_api_credits` hold is active or lapsed unchecked."""
    if not ops_present:
        return False
    prober = getattr(listener, "api_credits_prober", None)
    interval = probe_interval_seconds(environ, enforce_floor=not callable(prober))
    lead = probe_lead_seconds(interval)
    tracker = tracker_for(listener)

    # 1. Reap any already in-flight child probe first so we never block listener notices.
    if tracker.in_flight():
        reaped = tracker.reap(clock(), logger=getattr(listener, "logger", None))
        if reaped is None:
            return False
        now_row = conn.execute("SELECT clock_timestamp() AS now").fetchone()
        db_now = _parse_ts((now_row["now"] if isinstance(now_row, dict) else now_row[0]) if now_row else None) or datetime.now(timezone.utc)
        return apply_probe_result(conn, reaped, db_now=db_now, interval=interval, lead=lead, logger=getattr(listener, "logger", None))

    row = conn.execute(
        "SELECT ticket_board.provider_target_hold_until('', %s, clock_timestamp()) AS h, clock_timestamp() AS now",
        (API_CREDITS_ALLOWANCE,),
    ).fetchone()
    if not row:
        return False
    raw_h = row["h"] if isinstance(row, dict) else row[0]
    db_now = _parse_ts(row["now"] if isinstance(row, dict) else row[1]) or datetime.now(timezone.utc)
    hold = _json_val(raw_h) or {"held": False}
    if hold.get("held"):
        deadline_dt = _parse_ts(hold.get("until"))
        if deadline_dt is None:
            return False
        remaining = (deadline_dt - db_now).total_seconds()
        if remaining > lead:
            return False
    elif not force_lapsed:
        return False

    if callable(prober):
        result = prober()
        return apply_probe_result(conn, result, db_now=db_now, interval=interval, lead=lead, logger=getattr(listener, "logger", None))

    result = tracker.start(listener, clock(), environ=environ, logger=getattr(listener, "logger", None))
    if result is None:
        return False
    return apply_probe_result(conn, result, db_now=db_now, interval=interval, lead=lead, logger=getattr(listener, "logger", None))


def _probe_main(argv: list[str]) -> int:
    key_file: Path | None = None
    api_url = ANTHROPIC_MESSAGES_URL
    model = PROBE_MODEL
    timeout = PROBE_TIMEOUT_SECONDS
    idx = 0
    while idx < len(argv):
        if argv[idx] == "--key-file" and idx + 1 < len(argv):
            key_file = Path(argv[idx + 1])
            idx += 2
            continue
        if argv[idx] == "--api-url" and idx + 1 < len(argv):
            api_url = argv[idx + 1]
            idx += 2
            continue
        if argv[idx] == "--model" and idx + 1 < len(argv):
            model = argv[idx + 1]
            idx += 2
            continue
        if argv[idx] == "--timeout" and idx + 1 < len(argv):
            try:
                timeout = max(0.5, float(argv[idx + 1]))
            except ValueError:
                print(json.dumps({"status": "error", "message": "invalid --timeout"}))
                return 2
            idx += 2
            continue
        print(json.dumps({"status": "error", "message": f"unexpected argument {argv[idx]!r}"}))
        return 2
    result = probe_api_credits(key_path=key_file, api_url=api_url, model=model, timeout=timeout)
    print(json.dumps(result))
    return 0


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
    if len(sys.argv) >= 2 and sys.argv[1] == "probe":
        raise SystemExit(_probe_main(sys.argv[2:]))
    raise SystemExit("usage: api_credits.py {exec [--key-file PATH] -- <command> [args...] | probe [--key-file PATH]}")
