"""A ticket's size: how many model calls it needs (SYRD-1090).

Some providers allow only so many requests a day. A ticket's complexity says how much reasoning it needs, not how much
of such an allowance it takes, so Router also estimates a size, and a role or a fallback may take tickets only up to
one (`max_size`). The two are judged separately and neither is derived from the other.

* The boundaries are measured. Twenty-one finished tickets of 2026-12-22 to 24, their implementers' calls counted in
  the transcripts over every round, took 22 to 301 calls; 50 and 120 lie in the two widest gaps near the thirds
  (49 to 55 and 119 to 146) and split them 8, 8 and 5. An allowance of 1,000 requests a day is about 20 small tickets,
  or 8 medium ones.
* The database decides (`ticket_size_excess`, `fallback_size_excess`, `router_assign`, `set_ticket_size` and
  `ticket_ready_for_pull` in schema.sql). This module checks a request first, keeps a limited fallback from being
  chosen or from being handed a ticket above its limit, and says all of it in the command line's words.
"""

from __future__ import annotations

import argparse
import re
from typing import Any, Callable, Mapping

SIZES = ("small", "medium", "large")
#: The most model calls of each size but the last: ticket_board.size_for_calls.
SIZE_MAX_CALLS = {"small": 50, "medium": 120}
CLI_COMMANDS = frozenset({"set_size"})
OPERATIONS = frozenset({"set_size"})
#: The commands that put a ticket with a role, or change its size there: they warn when the role takes only smaller ones.
ASSIGNING_COMMANDS = frozenset({"create_ticket", "file_bug", "route", "reassign", "force_move", "override_move", "director_edit",
                               "workflow_action", "set_size"})
HOLD_ERROR = "ticket_too_large"
HOLD_SECONDS = 30.0
MAX_REASON = 300
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def size_for_calls(calls: int) -> str:
    return next((size for size, most in SIZE_MAX_CALLS.items() if calls <= most), SIZES[-1])


def exceeds(size: str | None, limit: str) -> bool:
    """Whether a ticket of `size` is above `limit`; one with no size always is."""
    return size not in SIZES or SIZES.index(size) > SIZES.index(limit)


def validate_size(size: Any) -> str | None:
    if size is not None and size not in SIZES:
        raise ValueError(f"size must be small, medium, or large, not {size!r}")
    return size


def validate_reason(reason: Any, *, required: bool) -> str:
    if not isinstance(reason, str):
        raise ValueError("size reason must be text")
    cleaned = reason.strip()
    if required and not cleaned:
        raise ValueError("setting a size requires a non-empty one-line reason about the ticket")
    if len(cleaned) > MAX_REASON or _CONTROL.search(cleaned):
        raise ValueError(f"size reason must be one line of at most {MAX_REASON} characters")
    return cleaned


# -- the workflow document ---------------------------------------------------------------------------------------

def validate_role(role: Mapping[str, Any], name: str, need: Callable[[bool, str], None]) -> None:
    """`max_size` on a role, and that only a role that implements has one anywhere: SQL `validate_role_fallbacks`."""
    from .role_kinds import IMPLEMENTER, has_kind

    if "max_size" in role:
        need(role["max_size"] in SIZES, f"invalid max_size: must be small, medium, or large: {name}")
    fallbacks = role.get("fallbacks")
    entries = fallbacks.get("entries") if isinstance(fallbacks, Mapping) else fallbacks
    limited = ("max_size" in role or (isinstance(fallbacks, Mapping) and "max_size" in fallbacks)
               or any(isinstance(e, Mapping) and "max_size" in e for e in (entries if isinstance(entries, list) else [])))
    need(not limited or has_kind(role, IMPLEMENTER),
         f"invalid max_size: a ticket's size is its implementer's model calls, so only a role that implements may set it: {name}")


def validate_entry(entry: Mapping[str, Any], name: str, need: Callable[[bool, str], None]) -> None:
    """`max_size` on one fallback entry."""
    need("max_size" not in entry or entry["max_size"] in SIZES,
         f"invalid fallbacks: max_size must be small, medium, or large: {name}")


def validate_ranked(fallbacks: Mapping[str, Any], providers: frozenset[str], name: str,
                    need: Callable[[bool, str], None]) -> None:
    """`max_size` on a ranked object: a size for each provider that has a limit."""
    if "max_size" in fallbacks:
        limits = fallbacks["max_size"]
        need(isinstance(limits, Mapping) and all(p in providers and s in SIZES for p, s in limits.items()),
             f"invalid fallbacks: max_size must map known providers to small, medium, or large: {name}")


# -- the listener: fallbacks -------------------------------------------------------------------------------------

def _value(row: Any) -> Any:
    value = None if row is None else next(iter(row.values())) if isinstance(row, dict) else row[0]
    return value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray, memoryview)) else value


def _excess(conn: Any, ticket: str, role: str) -> str | None:
    """Why the fallback `role` runs on does not take `ticket`, or None; None on a board older than sizes."""
    if not _value(conn.execute("SELECT to_regprocedure('ticket_board.fallback_size_excess(text,text,text)') IS NOT NULL").fetchone()):
        return None
    return _value(conn.execute(
        "SELECT ticket_board.fallback_size_excess(%s, %s, (SELECT size FROM ticket_board.ticket_sizes WHERE ticket_id = %s))",
        (ticket, role, ticket)).fetchone())


class FallbackLimits:
    """Which fallbacks are too small for the tickets a role is working on. One with none is refused nothing: a larger
    ticket that reaches it there moves it on (`outgrown_hold`)."""

    def __init__(self, listener: Any, conn: Any, role_def: Mapping[str, Any], role: str) -> None:
        from . import provider_fallback

        self.listener, self.role = listener, role
        fallbacks = role_def.get("fallbacks")
        self.by_provider = fallbacks.get("max_size") or {} if isinstance(fallbacks, Mapping) else {}
        self.sizes: dict[str, str | None] = {}
        entries = fallbacks.get("entries") if isinstance(fallbacks, Mapping) else fallbacks
        if self.by_provider or any("max_size" in e for e in (entries if isinstance(entries, list) else [])):
            self.sizes = {t: _value(conn.execute("SELECT size FROM ticket_board.ticket_sizes WHERE ticket_id = %s", (t,)).fetchone())
                          for t in provider_fallback._in_flight_tickets_for_role(conn, role)}

    def refuse(self, limit: str | None, provider: str) -> bool:
        """Whether to pass a provider over, said once in the listener's log for each ticket and size."""
        if not limit:
            return False
        for ticket, size in self.sizes.items():
            if exceeds(size, limit):
                said = self.listener.__dict__.setdefault("_fallback_too_small_said", set())
                key = (self.role, provider, ticket, size)
                if key not in said:
                    said.add(key)
                    self.listener.logger.info(
                        "Provider fallback for %s passes over %s: it takes tickets up to %s, and %s %s",
                        self.role, provider, limit, ticket, f"is {size}" if size else "has no size")
                return True
        return False


def outgrown_hold(conn: Any, role_def: Mapping[str, Any], role: str, active_fb: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """A hold standing in for a quota hold, when a new ticket is above the limit of the fallback its role runs on and
    the role's own provider is still held: the next fallback that takes the ticket is looked for."""
    from . import provider_fallback

    if active_fb is None:
        return None
    tickets = provider_fallback._in_flight_tickets_for_role(conn, role)
    if not any(_excess(conn, ticket, role) for ticket in tickets) or not provider_fallback._all_clears_pending(conn, tickets, role):
        return None
    primary = provider_fallback._target_hold(conn, active_fb["primary_runtime"], active_fb["primary_model"],
                                             billing=str(role_def.get("billing") or ""),
                                             allowance=str(active_fb.get("primary_allowance") or ""))
    if not primary.get("held"):
        return None  # the pass puts the role back on its own provider
    return {"id": active_fb["hold_id"], "limit": "", "deadline": active_fb["primary_hold_until"], "outgrown": True}


def hold_delivery(listener: Any, conn: Any, notification_id: int, attempts: int, kind: str, target_role: str,
                  ticket_id: str, phase: str) -> bool:
    """True when a new ticket waits because its role runs on a fallback that does not take one this large.

    Only a ticket the role has not started: one it is already working on stays in its conversation, whatever its size
    becomes. The fallback pass moves the role to its own provider, or to another that takes the ticket.
    """
    if kind != "transition" or not ticket_id:
        return False
    why = _excess(conn, ticket_id, target_role)
    if not why or not _value(conn.execute("SELECT ticket_board.role_session_clear_pending(%s::text, %s::text)",
                                          (ticket_id, target_role)).fetchone()):
        return False
    listener.logger.info("Holding %s notification %s for %s at %s: %s", kind, notification_id, target_role, phase, why)
    listener.ledger.requeue(conn, notification_id, attempts, f"{HOLD_ERROR}: {why}", delay_seconds=HOLD_SECONDS)
    return True


# -- the board service -------------------------------------------------------------------------------------------

def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str, ticket_id: str | None = None) -> dict[str, Any]:
    """`set_size`: the Director's or the User's size for a ticket, or none, with why."""
    if not ticket_id:
        raise ValueError(f"{operation} acts on one ticket, named in the path")
    clear = payload.get("clear", False)
    if set(payload) - {"size", "reason", "clear"} or not isinstance(clear, bool) or clear == (payload.get("size") is not None):
        raise ValueError("set_size takes a reason and either size (small, medium, or large) or clear=true")
    size = validate_size(payload.get("size"))
    reason = validate_reason(payload.get("reason", ""), required=True)
    with app._pg_connect() as conn:
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            conn.execute("SELECT ticket_board.set_ticket_size(%s, %s, %s)", (ticket_id, size, reason))
    return {"ticket": app.get_ticket(ticket_id)}


# -- the command line --------------------------------------------------------------------------------------------

def add_parsers(subparsers: Any, free_text: Callable[..., Any]) -> None:
    p = subparsers.add_parser(
        "set-size", help="Director or User: set a ticket's size (small, medium or large: how many model calls it needs), or clear it")
    p.add_argument("ticket_id")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--size", choices=SIZES, help=_meaning())
    which.add_argument("--clear", action="store_true", help="the ticket has no size; a role with a size limit is not given it")
    free_text(p, "--reason", required=True, help="one line about how much work the ticket is")


def add_router_arguments(router_assign: argparse.ArgumentParser, free_text: Callable[..., Any]) -> None:
    router_assign.add_argument("--size", choices=SIZES, default=None, help=f"{_meaning()}; omit it when the ticket does not say enough")
    free_text(router_assign, "--size-reason", default="",
              help="one-line reason for the size (required with --size; optional note when leaving it out)")


def _meaning() -> str:
    return (f"how many model calls the ticket needs: small is up to {SIZE_MAX_CALLS['small']}, medium up to "
            f"{SIZE_MAX_CALLS['medium']}, large more")


def run_cli_command(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    return client.set_size(args.ticket_id, size=None if args.clear else args.size, reason=args.reason)


def warning(ticket: Any) -> str:
    """What to say when a ticket is with a role, or on a provider, that takes only smaller ones."""
    size = ticket.get("size") if isinstance(ticket, Mapping) else None
    text = str(size.get("warning") or "") if isinstance(size, Mapping) else ""
    return f"warning: {text}" if text else ""


def format_ticket_size(size: Any) -> list[str]:
    """The size lines of `ticket-board-read ticket`."""
    if not isinstance(size, Mapping):
        return []
    lines = []
    if size.get("size"):
        lines.append(f"Size: {size['size']} (set by {size.get('set_by')}): {size.get('reason', '')}")
    elif size.get("unsized_reason"):
        lines.append(f"Size: none ({size['unsized_reason']})")
    if size.get("warning"):
        lines.append(f"WARNING (size limit): {size['warning']}")
    rounds = size.get("rounds") or []
    if rounds:
        lines.append("Model calls: " + ", ".join(f"{r['role']} round {r['round']}: {r['model_calls']}" for r in rounds))
    if size.get("measured_size"):
        estimate = size.get("estimated_size")
        judged = f"; estimated {estimate}: {size.get('outcome')}" if estimate else "; it had no estimate"
        lines.append(f"Measured size: {size['measured_size']} ({size['measured_calls']} implementer calls{judged})")
    return lines
