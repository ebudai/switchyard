"""Project-level limits for long-command Director notices, in the declared workflow (SYRD-1274).

Three notices watch long commands: execution leases (`lease_observe_seconds`),
background holds (`background_hold_seconds`), and per-ticket test time
(`test_time_seconds`, or `"off"`). Like `board_stall` (SYRD-724), each lives in
the board's declared workflow under `"notice_limits"`, overrides the listener's
environment variable and built-in default immediately on the next pass with no
restart, and is preserved across re-provisioning (`provisioned_workflow`).

The Director sets or resets them with:

    ticket-board-write set-notice-limits [--lease DUR|default] [--hold DUR|default] [--test-time DUR|off|default] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
from typing import Any

try:
    from . import execution_lease as lease, review_trials, workflow_relays, write_client
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import execution_lease as lease  # type: ignore[no-redef]
    import review_trials  # type: ignore[no-redef]
    import workflow_relays  # type: ignore[no-redef]
    import write_client  # type: ignore[no-redef]


def _import_sibling(name: str) -> Any:
    import importlib

    try:
        return importlib.import_module(f".{name}", __package__) if __package__ else importlib.import_module(name)
    except ImportError:  # pragma: no cover
        return importlib.import_module(name)

DECLARED_KEY = "notice_limits"
COMMAND = "set_notice_limits"
#: Whole seconds allowed in the workflow document: 1 minute to 24 hours.
DECLARED_RANGE = (60, 86400)
KEYS = ("lease_observe_seconds", "background_hold_seconds", "test_time_seconds")
_FLAG_TO_KEY = (("lease", "lease_observe_seconds"), ("hold", "background_hold_seconds"), ("test_time", "test_time_seconds"))


def _valid_seconds(value: Any) -> bool:
    return type(value) is int and DECLARED_RANGE[0] <= value <= DECLARED_RANGE[1]


def validate_declared(cfg: dict[str, Any], need: Any) -> None:
    """`notice_limits`, when declared: non-empty dict of known limits within DECLARED_RANGE (or 'off' for test_time)."""
    if DECLARED_KEY not in cfg:
        return
    policy = cfg[DECLARED_KEY]
    need(isinstance(policy, dict) and bool(policy) and set(policy) <= set(KEYS),
         f"{DECLARED_KEY} must be a non-empty object using only {', '.join(KEYS)}")
    for key in ("lease_observe_seconds", "background_hold_seconds"):
        if key in policy:
            value = policy[key]
            need(_valid_seconds(value),
                 f"{DECLARED_KEY}.{key} must be a whole number of seconds from {DECLARED_RANGE[0]} (1 minute) to "
                 f"{DECLARED_RANGE[1]} (24 hours), not {value!r}")
    if "test_time_seconds" in policy:
        value = policy["test_time_seconds"]
        need(value == "off" or _valid_seconds(value),
             f"{DECLARED_KEY}.test_time_seconds must be 'off' or a whole number of seconds from {DECLARED_RANGE[0]} "
             f"(1 minute) to {DECLARED_RANGE[1]} (24 hours), not {value!r}")


def read_declared(conn: Any) -> dict[str, Any]:
    """The board's declared `notice_limits` object, or {} when absent or unreadable."""
    if conn is None:
        return {}
    try:
        row = conn.execute(
            "SELECT document->'notice_limits' AS limits FROM ticket_board.workflow_configuration WHERE singleton"
        ).fetchone()
    except Exception:
        return {}
    if not row:
        return {}
    value = row["limits"] if isinstance(row, dict) else row[0]
    if isinstance(value, (str, bytes, bytearray)):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def lease_observe_seconds(conn: Any = None, environ: dict[str, str] | None = None) -> float:
    """Effective execution-lease observation threshold: workflow > env > default."""
    declared = read_declared(conn).get("lease_observe_seconds")
    if _valid_seconds(declared):
        return float(declared)
    return lease.configured_seconds(lease.OBSERVE_ENV, lease.DEFAULT_OBSERVE_SECONDS, environ)


def background_hold_seconds(conn: Any = None, environ: dict[str, str] | None = None) -> float:
    """Effective background-hold alert threshold: workflow > env > default."""
    declared = read_declared(conn).get("background_hold_seconds")
    if _valid_seconds(declared):
        return float(declared)
    return _import_sibling("background_hold").alert_after_seconds(environ)


def test_time_seconds(conn: Any = None, environ: dict[str, str] | None = None) -> float | None:
    """Effective per-ticket test-time notice threshold, or None when off: workflow > env > default."""
    declared = read_declared(conn).get("test_time_seconds")
    if declared == "off":
        return None
    if _valid_seconds(declared):
        return float(declared)
    return _import_sibling("ticket_test_time").limit_seconds(environ)


def format_duration(seconds: float) -> str:
    """Short human duration for notices: e.g. '60 min', '2 h', '90 s'."""
    whole = int(round(seconds))
    if whole >= 3600 and whole % 3600 == 0:
        return f"{whole // 3600} h"
    if whole >= 60 and whole % 60 == 0:
        return f"{whole // 60} min"
    return f"{whole} s"


def _parse_limit(raw: str, *, allow_off: bool = False) -> int | str | None:
    text = raw.strip().lower()
    if text == "default":
        return None
    if allow_off and text == "off":
        return "off"
    try:
        seconds = lease.parse_duration(text)
    except ValueError as exc:
        raise write_client.TicketBoardWriteError(str(exc)) from exc
    whole = int(round(seconds))
    if abs(seconds - whole) > 1e-6 or not (DECLARED_RANGE[0] <= whole <= DECLARED_RANGE[1]):
        raise write_client.TicketBoardWriteError(
            f"limit must be a whole number of seconds from {DECLARED_RANGE[0]}s (1m) to {DECLARED_RANGE[1]}s (24h), "
            f"not {raw!r}")
    return whole


def add_write_parser(subparsers: Any) -> None:
    if not review_trials.offered():
        return
    parser = subparsers.add_parser(
        "set-notice-limits",
        help="Director: set or show this project's long-command notice limits in the workflow (--lease, --hold, --test-time)")
    parser.add_argument("--lease", default=None, metavar="DUR|default",
                        help="execution-lease observation threshold (e.g. 90m, 2h, or default)")
    parser.add_argument("--hold", default=None, metavar="DUR|default",
                        help="background-hold alert threshold (e.g. 2h, or default)")
    parser.add_argument("--test-time", dest="test_time", default=None, metavar="DUR|off|default",
                        help="per-ticket test-time notice threshold (e.g. 4h, off, or default)")
    parser.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")


def run_write(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    client = client.pinned_to_resolved_endpoint()
    current = client.read_workflow()
    document, revision = current.get("document"), current.get("revision")
    if not isinstance(document, dict) or type(revision) is not int:
        raise write_client.TicketBoardWriteError(
            "this board runs no declared workflow, so it has no notice limits to set; the listener's settings apply")
    before = dict(document[DECLARED_KEY]) if isinstance(document.get(DECLARED_KEY), dict) else {}
    after = dict(before)
    for flag, key in _FLAG_TO_KEY:
        raw = getattr(args, flag, None)
        if raw is None:
            continue
        parsed = _parse_limit(raw, allow_off=(key == "test_time_seconds"))
        if parsed is None:
            after.pop(key, None)
        else:
            after[key] = parsed
    updated = {k: v for k, v in document.items() if k != DECLARED_KEY}
    if after:
        updated[DECLARED_KEY] = after
    defaults = {
        "lease_observe_seconds": int(lease.DEFAULT_OBSERVE_SECONDS),
        "background_hold_seconds": int(_import_sibling("background_hold").DEFAULT_ALERT_AFTER_SECONDS),
        "test_time_seconds": int(_import_sibling("ticket_test_time").DEFAULT_NOTICE_SECONDS),
    }
    answer: dict[str, Any] = {
        "before": before or "default",
        "after": after or "default",
        "defaults": defaults,
        "env_fallback_note": (
            "Limits not declared in the workflow fall back to the listener's environment file "
            "(TICKET_BOARD_LEASE_OBSERVE_SECONDS, TICKET_BOARD_BACKGROUND_HOLD_ALERT_SECONDS, "
            "TICKET_BOARD_TEST_TIME_NOTICE) before the built-in defaults."
        ),
        "revision": revision,
        "before_digest": workflow_relays.document_digest(document),
        "applied": False,
    }
    if after == before:
        return {**answer, "unchanged": True}
    answer["after_digest"] = workflow_relays.document_digest(updated)
    client.configure_workflow(updated, expected_revision=revision, dry_run=True, same_endpoint=True)
    if args.dry_run:
        return answer
    applied = client.configure_workflow(updated, expected_revision=revision, dry_run=False, same_endpoint=True)
    return {**answer, "applied": True, "revision_after": applied.get("revision")}
