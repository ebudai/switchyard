"""What a red suite failed with: its last line, and whether only the live boundary's drift report made it red.

Part of `tests/sweep.py`.
"""

from __future__ import annotations

from pathlib import Path
import re
import typing

if typing.TYPE_CHECKING:
    from sweep import Result

_ABS_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s'\"(\[{=:,]))/[^\s'\"()\[\]{},:;]+")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{7,}\b")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


def _log_without_drift(result: Result) -> tuple[list[str], bool]:
    """Meaningful log lines excluding any `test boundary: LIVE DRIFT` block, and whether drift occurred."""
    try:
        raw_lines = result.log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [], False
    kept: list[str] = []
    had_drift = False
    in_drift = False
    for raw in raw_lines:
        stripped = raw.strip()
        if stripped.startswith("test boundary: LIVE DRIFT"):
            had_drift = True
            in_drift = True
            continue
        if in_drift:
            if raw.startswith("  namespace command:"):
                break  # the guard prints these last, on its way out, and one command may be many lines
            if raw.startswith("  ") or not stripped:
                continue
            in_drift = False
        if not stripped or stripped.startswith(f"# {result.plan.suite}:") or stripped.startswith("# retried alone"):
            continue
        kept.append(stripped)
    return kept, had_drift


def _is_drift_only(result: Result) -> bool:
    """True when the suite's own checks printed an ok line and only `LIVE DRIFT` made it exit non-zero."""
    if result.status != "FAIL":
        return False
    lines, had_drift = _log_without_drift(result)
    if not had_drift or not lines:
        return False
    stem = Path(result.plan.suite).stem
    return bool(re.match(rf"^{re.escape(stem)}:\s+(?:ok\b|\d+\s+(?:checks?|tests?)\s+ok\b)", lines[-1]))


def _failure_line(result: Result) -> str:
    """Last meaningful output line excluding any `LIVE DRIFT` block, or 'TIMEOUT'."""
    if result.status == "TIMEOUT":
        return "TIMEOUT"
    lines, _had_drift = _log_without_drift(result)
    return lines[-1] if lines else ""


def _normalize_failure_line(line: str) -> str:
    """Normalize a failure line by stripping absolute paths, hex hashes and numbers."""
    text = _ABS_PATH_RE.sub("<path>", line)
    text = _HEX_RE.sub("<hex>", text)
    text = _NUM_RE.sub("<num>", text)
    return " ".join(text.split())


def _same_failure(one: Result, other: Result) -> bool:
    return (one.status == "TIMEOUT") == (other.status == "TIMEOUT") \
        and _normalize_failure_line(_failure_line(one)) == _normalize_failure_line(_failure_line(other))
