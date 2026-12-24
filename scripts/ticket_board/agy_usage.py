"""Read an Antigravity (`agy`) account's quota from `agy usage --output-format json` (SYRD-1061).

Runs as the project's account in a bounded, non-blocking subprocess so the
notify listener is never stalled by a slow or hung CLI. One reading serves
every `agy` role on the account.

Semantics:
* Under `command.data.groups[].buckets[]`, each group/bucket maps to an
  allowance (`gemini`, `claude`, ...).
* Disabled buckets (`disabled: true`) are ignored.
* An allowance is out (`out=True`) when ANY non-disabled bucket of it has
  numeric `remaining_fraction <= 0`. Its `reset_at` is the latest valid
  `reset_time` among those exhausted buckets (or None if none has one).
* A missing or non-numeric `remaining_fraction` means unknown, NOT zero:
  if no non-disabled bucket is <= 0 and any non-disabled bucket is missing a
  numeric fraction (or there are no non-disabled buckets), `out` is `None`
  (unknown).
* When all non-disabled buckets have numeric `remaining_fraction > 0`, `out`
  is `False` (quota is available).
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from . import provider_quota

CMD_ENV = "TICKET_BOARD_AGY_USAGE_CMD"
FRESH_ENV = "TICKET_BOARD_AGY_USAGE_FRESH_SECONDS"
RECHECK_ENV = "TICKET_BOARD_AGY_USAGE_RECHECK_SECONDS"
TIMEOUT_ENV = "TICKET_BOARD_AGY_USAGE_TIMEOUT_SECONDS"
FAILURE_BACKOFF_ENV = "TICKET_BOARD_AGY_USAGE_FAILURE_BACKOFF_SECONDS"

DEFAULT_FRESH_SECONDS = 300.0
DEFAULT_RECHECK_SECONDS = 900.0
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_FAILURE_BACKOFF_SECONDS = 60.0
DEFAULT_CMD = ("agy", "usage", "--output-format", "json")


@dataclass(frozen=True)
class AllowanceStatus:
    allowance: str
    out: bool | None  # True = exhausted, False = available, None = unknown
    reset_at: float | None  # latest reset epoch among exhausted buckets (or next reset if available)
    #: What is left of the week, and when the next one begins: what a ticket's use is measured by (SYRD-1102).
    week_left: float | None = None
    week_reset_at: float | None = None


@dataclass(frozen=True)
class UsageReading:
    read_at: float
    allowances: dict[str, AllowanceStatus]
    ok: bool = True
    error: str = ""

    def allowance(self, name: str) -> AllowanceStatus | None:
        return self.allowances.get((name or "").strip().lower())


def _float_env(environ: Mapping[str, str], name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = str(environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if val >= minimum else default


def fresh_seconds(environ: Mapping[str, str] | None = None) -> float:
    return _float_env(os.environ if environ is None else environ, FRESH_ENV, DEFAULT_FRESH_SECONDS)


def recheck_seconds(environ: Mapping[str, str] | None = None) -> float:
    return _float_env(os.environ if environ is None else environ, RECHECK_ENV, DEFAULT_RECHECK_SECONDS)


def timeout_seconds(environ: Mapping[str, str] | None = None) -> float:
    return _float_env(os.environ if environ is None else environ, TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS, minimum=0.5)


def failure_backoff_seconds(environ: Mapping[str, str] | None = None) -> float:
    return _float_env(os.environ if environ is None else environ, FAILURE_BACKOFF_ENV, DEFAULT_FAILURE_BACKOFF_SECONDS)


def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _bucket_allowance(group_name: str, group_desc: str, bucket_id: str) -> str:
    bid = (bucket_id or "").strip().lower()
    if bid.startswith("gemini"):
        return "gemini"
    if bid.startswith("3p") or "claude" in bid:
        return "claude"
    for text in (group_name, group_desc, bid):
        found = provider_quota._allowance_from_text(text)
        if found:
            return found
    return ""


def parse_usage_json(raw: str | bytes | Mapping[str, Any], *, read_at: float) -> UsageReading | None:
    """Parse `agy usage --output-format json` output into a UsageReading, or None if unreadable."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            doc = json.loads(text)
        except ValueError:
            return None
    elif isinstance(raw, Mapping):
        doc = raw
    else:
        return None
    if not isinstance(doc, Mapping):
        return None
    status = str(doc.get("status") or "").upper()
    if status and status != "SUCCESS":
        return None
    command = doc.get("command")
    data = command.get("data") if isinstance(command, Mapping) else None
    groups = data.get("groups") if isinstance(data, Mapping) else None
    if not isinstance(groups, list):
        return None

    # Accumulate non-disabled buckets per allowance.
    per_allowance: dict[str, list[Mapping[str, Any]]] = {}
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        g_name = str(group.get("name") or "")
        g_desc = str(group.get("description") or "")
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, Mapping):
                continue
            allowance = _bucket_allowance(g_name, g_desc, str(bucket.get("id") or ""))
            if not allowance:
                continue
            per_allowance.setdefault(allowance, [])
            if bucket.get("disabled") is True:
                continue
            per_allowance[allowance].append(bucket)

    if not per_allowance:
        return None

    allowances: dict[str, AllowanceStatus] = {}
    for name, buckets in per_allowance.items():
        if not buckets:
            allowances[name] = AllowanceStatus(name, None, None)
            continue
        exhausted_resets: list[float] = []
        any_exhausted = False
        any_unknown = False
        for bucket in buckets:
            frac = bucket.get("remaining_fraction")
            if not isinstance(frac, (int, float)) or isinstance(frac, bool):
                any_unknown = True
                continue
            if float(frac) <= 0.0:
                any_exhausted = True
                reset = _parse_iso_epoch(bucket.get("reset_time"))
                if reset is not None:
                    exhausted_resets.append(reset)
        if any_exhausted:
            latest_reset = max(exhausted_resets) if exhausted_resets else None
            allowances[name] = AllowanceStatus(name, True, latest_reset)
        elif any_unknown:
            allowances[name] = AllowanceStatus(name, None, None)
        else:
            allowances[name] = AllowanceStatus(name, False, None)
        weekly = [bucket for bucket in buckets if str(bucket.get("window") or "").strip().lower() == "weekly"]
        left = weekly[0].get("remaining_fraction") if len(weekly) == 1 else None
        if isinstance(left, (int, float)) and not isinstance(left, bool) and 0 <= left <= 1:
            allowances[name] = replace(allowances[name], week_left=float(left),
                                       week_reset_at=_parse_iso_epoch(weekly[0].get("reset_time")))
    return UsageReading(read_at=read_at, allowances=allowances, ok=True)


def _command_for(environ: Mapping[str, str]) -> list[str]:
    custom = str(environ.get(CMD_ENV, "") or "").strip()
    if custom:
        return shlex.split(custom)
    return list(DEFAULT_CMD)


def is_enabled(listener: Any, gate: Any, environ: Mapping[str, str] | None = None) -> bool:
    """True when `agy usage` may be probed: injected stand-in, explicit CMD_ENV, or live listener service.

    Never invokes the real `agy` binary in unit/listener tests that run without
    an injected stand-in (even when a test inherits `TICKET_BOARD_PROCESS_AUTHORITY=1`
    from an agent pane, tests pop `TICKET_BOARD_PROJECT` or run against a synthetic project).
    """
    env = os.environ if environ is None else environ
    if getattr(listener, "agy_usage_reader", None) is not None or getattr(gate, "agy_usage_reader", None) is not None:
        return True
    if getattr(listener, "agy_usage_spawn", None) is not None or getattr(gate, "agy_usage_spawn", None) is not None:
        return True
    if str(env.get(CMD_ENV, "") or "").strip():
        return True
    if str(env.get("TICKET_BOARD_PROCESS_AUTHORITY", "") or "").strip() != "1":
        return False
    env_project = str(env.get("TICKET_BOARD_PROJECT", "") or "").strip()
    listener_project = str(getattr(listener, "project", "") or "").strip()
    return bool(env_project and listener_project and env_project == listener_project)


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


class AgyUsageTracker:
    """Per-listener/gate bounded, non-blocking `agy usage` probe state."""

    def __init__(self) -> None:
        self.reading: UsageReading | None = None
        self.last_failed_at: float | None = None
        self.last_error: str = ""
        self._child: Any = None
        self._child_started_at: float = 0.0
        self._child_outputs: tuple[Any, Any] | None = None
        self.warning_seen_at: dict[str, tuple[str, float]] = {}
        self.probed_warning_key: dict[str, str] = {}

    def note_warning(self, role: str, fingerprint: str, now: float) -> tuple[bool, float]:
        """Track a pane warning/menu fingerprint; returns (is_unprobed_new_warning, first_seen_at)."""
        if not fingerprint:
            self.warning_seen_at.pop(role, None)
            self.probed_warning_key.pop(role, None)
            return False, 0.0
        prev = self.warning_seen_at.get(role)
        if prev is not None and prev[0] == fingerprint:
            seen_at = prev[1]
        else:
            seen_at = now
            self.warning_seen_at[role] = (fingerprint, seen_at)
        return self.probed_warning_key.get(role) != fingerprint, seen_at

    def mark_warning_probed(self, role: str, fingerprint: str) -> None:
        if fingerprint:
            self.probed_warning_key[role] = fingerprint

    def is_fresh(self, now: float, *, environ: Mapping[str, str] | None = None) -> bool:
        return self.reading is not None and (now - self.reading.read_at) < fresh_seconds(environ)

    def in_failure_backoff(self, now: float, *, environ: Mapping[str, str] | None = None) -> bool:
        return self.last_failed_at is not None and (now - self.last_failed_at) < failure_backoff_seconds(environ)

    def in_flight(self) -> bool:
        return self._child is not None

    def reap(self, now: float, *, environ: Mapping[str, str] | None = None, logger: Any = None) -> UsageReading | None:
        """Non-blocking reap of an in-flight probe; enforces hard timeout."""
        if self._child is None:
            return None
        rc = self._child.poll()
        if rc is None:
            if (now - self._child_started_at) >= timeout_seconds(environ):
                _kill_process_group(self._child)
                self._close_outputs()
                self._child = None
                self.last_failed_at = now
                self.last_error = "agy usage timed out"
                if logger is not None:
                    logger.warning("agy usage probe timed out after %.1fs", timeout_seconds(environ))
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
        if rc != 0:
            self.last_failed_at = now
            self.last_error = (err or f"exit {rc}").strip()[:200]
            if logger is not None:
                logger.warning("agy usage probe failed (rc=%s): %s", rc, self.last_error)
            return None
        parsed = parse_usage_json(out, read_at=self._child_started_at)
        if parsed is None:
            self.last_failed_at = now
            self.last_error = "unreadable agy usage output"
            if logger is not None:
                logger.warning("agy usage probe returned unreadable JSON")
            return None
        self.reading = parsed
        self.last_failed_at = None
        self.last_error = ""
        return parsed

    def _close_outputs(self) -> None:
        if self._child_outputs is not None:
            for handle in self._child_outputs:
                try:
                    handle.close()
                except OSError:
                    pass
            self._child_outputs = None

    def trigger(
        self,
        listener: Any,
        gate: Any,
        now: float,
        *,
        environ: Mapping[str, str] | None = None,
        logger: Any = None,
    ) -> UsageReading | None:
        """Start a non-blocking `agy usage` probe (or run injected synchronous reader).

        Returns a freshly completed `UsageReading` if available immediately, else None.
        """
        env = os.environ if environ is None else environ
        if not is_enabled(listener, gate, env):
            return None
        reaped = self.reap(now, environ=env, logger=logger)
        if reaped is not None:
            return reaped
        if self._child is not None:
            return None

        # Injectable synchronous reader for fast deterministic unit/listener tests.
        reader = getattr(listener, "agy_usage_reader", None) or getattr(gate, "agy_usage_reader", None)
        if callable(reader):
            try:
                raw = reader()
            except Exception as exc:
                self.last_failed_at = now
                self.last_error = str(exc)[:200]
                if logger is not None:
                    logger.warning("agy usage reader failed: %s", self.last_error)
                return None
            parsed = raw if isinstance(raw, UsageReading) else parse_usage_json(raw, read_at=now)
            if parsed is None:
                self.last_failed_at = now
                self.last_error = "unreadable agy usage output"
                return None
            self.reading = parsed
            self.last_failed_at = None
            self.last_error = ""
            return parsed

        spawn: Callable[..., Any] = (
            getattr(listener, "agy_usage_spawn", None)
            or getattr(gate, "agy_usage_spawn", None)
            or subprocess.Popen
        )
        cmd = _command_for(env)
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
            self.last_failed_at = now
            self.last_error = str(exc)[:200]
            if logger is not None:
                logger.warning("could not start agy usage probe: %s", self.last_error)
            return None
        self._child = proc
        self._child_started_at = now
        self._child_outputs = (out_f, err_f)
        # If a fast stand-in already finished before we returned, reap immediately.
        return self.reap(now, environ=env, logger=logger)


def tracker_for(gate: Any) -> AgyUsageTracker:
    tracker = gate.__dict__.get("_agy_usage_tracker")
    if not isinstance(tracker, AgyUsageTracker):
        tracker = AgyUsageTracker()
        gate.__dict__["_agy_usage_tracker"] = tracker
    return tracker
