"""Read-only HTTP client for the ticket-board API."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Iterable
from urllib import error as urllib_error
from urllib import parse, request

DEFAULT_BOARD_URL = (
    os.environ.get("TICKET_BOARD_URL", "").strip()
    or os.environ.get("PGU_TICKET_BOARD_URL", "").strip()
    or "http://127.0.0.1:8770"
)
TERMINAL_STATES = {"done", "cancelled"}
ACTIVE_STATES = {"in_progress", "inspection", "audit", "dat", "director_review", "user_review"}
REVIEW_STATES = {"inspection", "audit", "dat", "director_review", "user_review"}


class TicketBoardReadError(RuntimeError):
    """Raised when the board rejects a read request."""


def normalize_api_url(board_url: str) -> str:
    normalized = board_url.rstrip("/")
    if normalized.endswith("/api/tickets"):
        return normalized
    if normalized.endswith("/api"):
        return f"{normalized}/tickets"
    return f"{normalized}/api/tickets"


def root_url(board_url: str) -> str:
    normalized = board_url.rstrip("/")
    if normalized.endswith("/api/tickets"):
        return normalized.removesuffix("/api/tickets")
    if normalized.endswith("/api"):
        return normalized.removesuffix("/api")
    return normalized


def ticket_number(ticket_id: str) -> int:
    match = re.search(r"(\d+)$", str(ticket_id))
    return int(match.group(1)) if match else -1


def sort_tickets(tickets: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(tickets, key=lambda ticket: ticket_number(str(ticket.get("id", ""))))


def ticket_ref(ticket: dict[str, Any]) -> str:
    title = str(ticket.get("title", "")).strip()
    return f"{ticket.get('id', '')} [{ticket.get('state', '')}/{ticket.get('assignee', '')}] {title}".rstrip()


def wrap_text(text: str, prefix: str = "  ") -> list[str]:
    lines = str(text or "").splitlines() or [""]
    return [f"{prefix}{line}" if line else prefix.rstrip() for line in lines]


def sorted_comments(ticket: dict[str, Any]) -> list[dict[str, Any]]:
    comments = ticket.get("comments", [])
    if not isinstance(comments, list):
        return []
    return sorted((comment for comment in comments if isinstance(comment, dict)), key=lambda item: str(item.get("ts", "")))


@dataclass(frozen=True)
class TicketBoardReadClient:
    board_url: str = DEFAULT_BOARD_URL
    timeout: float = 10.0

    @property
    def api_url(self) -> str:
        return normalize_api_url(self.board_url)

    @property
    def root_url(self) -> str:
        return root_url(self.board_url)

    def get_ticket(self, ticket_id: str) -> dict[str, Any]:
        encoded_ticket = parse.quote(ticket_id.strip().upper(), safe="")
        if not encoded_ticket:
            raise ValueError("ticket_id must be non-empty")
        return self._get_json(f"{self.api_url}/{encoded_ticket}")

    def get_board(self) -> dict[str, Any]:
        return self._get_json(f"{self.root_url}/api/board")

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            with request.urlopen(url, timeout=self.timeout) as response:
                response_body = response.read().decode("utf-8", errors="replace")
        except urllib_error.HTTPError as exc:
            try:
                response_body = exc.read().decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException):
                response_body = ""
            message = response_body or f"HTTP {exc.code}"
            if exc.code == 404 and "not found" in message.lower():
                raise TicketBoardReadError("ticket not found") from exc
            raise TicketBoardReadError(message) from exc
        except (urllib_error.URLError, OSError, http.client.HTTPException) as exc:
            raise TicketBoardReadError(f"board unavailable: {getattr(exc, 'reason', exc)}") from exc
        try:
            parsed = json.loads(response_body)
        except json.JSONDecodeError as exc:
            raise TicketBoardReadError("ticket board response was not JSON") from exc
        if not isinstance(parsed, dict):
            raise TicketBoardReadError("ticket board response was not an object")
        return parsed


def comments_payload(ticket: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted_comments(ticket)


def blockers_payload(ticket: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": ticket.get("id", ""),
        "blocked_by": ticket.get("blocked_by", []),
        "blockers": ticket.get("blockers", []),
        "blocked_reason": ticket.get("blocked_reason", ""),
    }


def queue_payload(board: dict[str, Any], role: str | None) -> dict[str, list[dict[str, Any]]]:
    workflow = board.get("workflow") if isinstance(board.get("workflow"), dict) else None
    tickets = [ticket for ticket in board_tickets(board) if queue_ticket_matches(ticket, workflow)]
    owners = {id(ticket): queue_owner(ticket, workflow) for ticket in tickets}
    roles = [role] if role else sorted({owners[id(ticket)] for ticket in tickets})
    return {
        current_role: sort_queue_tickets(
            (ticket for ticket in tickets if owners[id(ticket)] == current_role),
            role=current_role,
            workflow=workflow,
        )
        for current_role in roles
    }


def queue_owner(ticket: dict[str, Any], workflow: dict[str, Any] | None) -> str:
    """Whose queue this ticket is in.

    The assignee, until there is not one. A ticket nobody has been given, in a
    stage exactly one role owns, is that role's to triage -- and saying
    otherwise is how three live tickets came to be drawn in the Director's
    column while `queue director` reported an empty queue (SYRD-120).
    """
    assignee = str(ticket.get("assignee", "unassigned")) or "unassigned"
    if workflow:
        from .workflow_config import unassigned_stage_owner

        owner = unassigned_stage_owner(workflow, str(ticket.get("state", "")), assignee)
        if owner:
            return owner
    return assignee


def board_payload(board: dict[str, Any], *, include_all: bool) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for ticket in board_tickets(board):
        state = str(ticket.get("state", ""))
        if not include_all and state in TERMINAL_STATES:
            continue
        grouped.setdefault(state, []).append(ticket)
    return {state: sort_tickets(tickets) for state, tickets in grouped.items()}


def director_payload(board: dict[str, Any]) -> list[dict[str, Any]]:
    workflow = board.get("workflow") if isinstance(board.get("workflow"), dict) else None
    return sort_tickets(ticket for ticket in board_tickets(board) if needs_director(ticket, workflow))


def board_tickets(board: dict[str, Any]) -> list[dict[str, Any]]:
    tickets = board.get("tickets", [])
    if not isinstance(tickets, list):
        return []
    return [ticket for ticket in tickets if isinstance(ticket, dict)]


def queue_ticket_matches(ticket: dict[str, Any], workflow: dict[str, Any] | None = None) -> bool:
    state = str(ticket.get("state", ""))
    if state in ACTIVE_STATES or state == "backlog":
        return True
    # Work in a stage one role owns that has been handed to nobody. Without
    # this the three live tickets were cards on the board and an empty answer
    # to `queue director`, which is the disagreement SYRD-120 is about; the
    # ticket is real work waiting for a real role, so it belongs in that role's
    # queue rather than in an argument about which stages count as active.
    if workflow is None:
        return False
    assignee = str(ticket.get("assignee", "unassigned")) or "unassigned"
    return queue_owner(ticket, workflow) != assignee


def _implementation_stages(workflow: dict[str, Any] | None) -> set[str]:
    if isinstance(workflow, dict) and isinstance(workflow.get("stages"), list):
        stages = {
            str(stage.get("name", ""))
            for stage in workflow["stages"]
            if isinstance(stage, dict) and stage.get("kind") == "implementation" and stage.get("name")
        }
        if stages:
            return stages
    return {"in_progress"}


def _serial_queue_order(ticket: dict[str, Any], role: str | None, impl_stages: set[str]) -> tuple[int, int]:
    """Order an implementer's implementation queue by active ticket first, then queue position (SYRD-1279)."""
    if str(ticket.get("state", "")) not in impl_stages:
        return (2, 0)
    queue = ticket.get("serial_queue")
    if not isinstance(queue, dict):
        return (2, 0)
    if role is not None and str(queue.get("implementer", "")) != role:
        return (2, 0)
    if queue.get("active"):
        return (0, 0)
    position = queue.get("position")
    return (1, int(position) if isinstance(position, int) else 999999)


def sort_queue_tickets(
    tickets: Iterable[dict[str, Any]],
    *,
    role: str | None = None,
    workflow: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    state_order = {"in_progress": 0, "inspection": 1, "audit": 2, "dat": 3, "user_review": 4, "director_review": 5, "backlog": 6}
    impl_stages = _implementation_stages(workflow)
    return sorted(
        tickets,
        key=lambda ticket: (
            state_order.get(str(ticket.get("state", "")), 99),
            _serial_queue_order(ticket, role, impl_stages),
            ticket_number(str(ticket.get("id", ""))),
        ),
    )


def needs_director(ticket: dict[str, Any], workflow: dict[str, Any] | None = None) -> bool:
    """Whether the director is the one who has to act on this ticket.

    The awaiting_role term is the escalation path a non-director pane uses when
    the next action is the director's and there is no ticket to point blocked_by
    at. It only works because app.py serves awaiting_role on the ticket payload;
    before PGU-906 it did not, so this branch was dead and await-role made a
    ticket invisible here while ALSO suppressing its nudges for four hours. The
    flag has those two independent consumers -- do not treat either as the only
    one.

    The last term is the same lesson a second time. Every other term asks who
    the ticket was GIVEN to; on 2026-09-13 three tickets sat in the stage the
    workflow gives the director to own, with no assignee, and so matched none of
    them -- visible as cards on the board, absent from this list, and announced
    to nobody. Work in a stage the director owns that has not been handed to
    anyone is the director's: that is what triage is.

    A wait on the User the board does not admit is the director's to repair
    (SYRD-662): it hides the work from User Review and mutes its owner. So is
    a ticket in Audit whose kick-back the board would refuse (SYRD-673).
    """
    state = str(ticket.get("state", ""))
    assignee = str(ticket.get("assignee", ""))
    awaiting = str(ticket.get("awaiting_role", ""))
    if state == "director_review" or awaiting == "director":
        return True
    if (ticket.get("user_wait") or {}).get("valid") is False or (ticket.get("audit_return") or {}).get("valid") is False:
        return True
    if assignee == "director" and state in ACTIVE_STATES | {"backlog"}:
        return True
    return workflow is not None and queue_owner(ticket, workflow) == "director" and assignee != "director"


def format_ticket(ticket: dict[str, Any]) -> str:
    lines = [
        ticket_ref(ticket),
        "",
        "Flags:",
        f"  needs_inspection: {bool(ticket.get('needs_inspection', False))}",
        f"  inspector_signoff: {bool(ticket.get('inspector_signoff', False))}",
        f"  needs_audit: {bool(ticket.get('needs_audit', True))}",
        f"  needs_user_signoff: {bool(ticket.get('needs_user_signoff', False))}",
        f"  user_signoff: {bool(ticket.get('user_signoff', False))}",
        f"  audit_signoff: {bool(ticket.get('audit_signoff', False))}",
        f"  manually_controlled: {bool(ticket.get('manually_controlled', False))}",
        f"  regression: {bool(ticket.get('regression', False))}",
        *format_test_tier(ticket),
        *format_complexity(ticket),
        *format_test_time(ticket),
        f"  commit_hash: {ticket.get('commit_hash', '') or '(none)'}",
        "",
        "Blockers:",
        f"  blocked_by: {format_list(ticket.get('blocked_by', []))}",
        f"  blockers: {format_blocker_records(ticket.get('blockers', []))}",
        f"  blocked_reason: {ticket.get('blocked_reason', '') or '(none)'}",
        "",
        *format_queue_hold(ticket),
        *format_user_wait(ticket),
        *format_audit_return(ticket),
        *format_cause(ticket),
        "Origin:",
        f"  origin_project: {ticket.get('origin_project', '') or '(none)'}",
        f"  external_source_ref: {ticket.get('external_source_ref', '') or '(none)'}",
        "",
        "Body:",
        *wrap_text(str(ticket.get("body", "") or "(empty)")),
        "",
        "Implementation:",
        *wrap_text(str(ticket.get("implementation", "") or "(empty)")),
        "",
        "Comments:",
        *format_comments(ticket),
    ]
    return "\n".join(lines)


def format_test_tier(ticket: dict[str, Any]) -> list[str]:
    """The Director's test tier for this ticket (SYRD-836), under Flags. A board older than the field reads as not set."""
    flags = ticket.get("workflow_flags") if isinstance(ticket.get("workflow_flags"), dict) else {}
    tier = ticket.get("test_tier", flags.get("test_tier")) or ""
    reason = ticket.get("test_tier_reason", flags.get("test_tier_reason")) or "" if tier else ""
    return [f"  test_tier: {tier or '(not set)'}", f"  test_tier_reason: {reason or '(none)'}"]


def format_test_time(ticket: dict[str, Any]) -> list[str]:
    """Clock time spent testing (SYRD-1127), when the board recorded a run."""
    found = ticket.get("test_time")
    if not isinstance(found, dict):
        return []
    from .ticket_test_time import minutes

    return [f"  test_time: {minutes(found.get('seconds') or 0)} in {found.get('runs')} run(s)"]


def format_cause(ticket: dict[str, Any]) -> list[str]:
    """What caused the ticket and what it caused (SYRD-1232)."""
    from .ticket_causes import format_ticket_cause

    return format_ticket_cause(ticket.get("cause"))


def format_complexity(ticket: dict[str, Any]) -> list[str]:
    """Per-ticket complexity, resolved model/effort, Audit verdict, and token usage (SYRD-1036), and its size (SYRD-1090)."""
    from . import ticket_complexity as tc, ticket_size

    lines = tc.format_ticket_complexity(ticket.get("complexity")) + ticket_size.format_ticket_size(ticket.get("size"))
    return [f"  {line}" for line in lines]


def format_user_wait(ticket: dict[str, Any]) -> list[str]:
    """Its wait on the User (SYRD-662): the Director's request, or why it is not valid and the repair."""
    wait = ticket.get("user_wait")
    if not isinstance(wait, dict):
        return []
    if wait.get("valid"):
        return ["Waiting on the User:", f"  asked: {wait.get('request')}", f"  why: {wait.get('reason')}",
                f"  by {wait.get('requested_by')} since {wait.get('since')}", ""]
    return ["Waiting on the User (not valid):", f"  problem: {wait.get('problem')}", f"  repair: {wait.get('repair')}", ""]


def format_audit_return(ticket: dict[str, Any]) -> list[str]:
    """Where Audit's kick-back returns it (SYRD-673): its revision's producer, or why it would be refused and the repair."""
    status = ticket.get("audit_return")
    if not isinstance(status, dict):
        return []
    entered = status.get("entered_from") or {}
    came = f"  entered from: {entered.get('stage')}/{entered.get('assignee')} by {entered.get('action')}" if entered else None
    if status.get("valid"):
        by = f"recorded by {status['recorded_by']}: {status.get('reason')}" if status.get("recorded_by") else f"by {status.get('action')}"
        lines = ["Kick-back returns to:", f"  {status.get('stage')}/{status.get('assignee')} ({by})", *filter(None, [came])]
    else:
        lines = ["Kick-back refused:", f"  problem: {status.get('problem')}", f"  repair: {status.get('repair')}", *filter(None, [came])]
    return [*lines, *format_documentation_return(status.get("documentation")), ""]


def format_documentation_return(docs: Any) -> list[str]:
    """Where Audit's documentation-only return goes (SYRD-719): the Documentation owner it passed, or why not."""
    if not isinstance(docs, dict):
        return []
    if not docs.get("valid"):
        return ["Documentation return refused:", f"  problem: {docs.get('problem')}", f"  instead: {docs.get('otherwise')}"]
    layer = "no change" if docs.get("commit") == docs.get("base") else f"commit {docs.get('commit')} on {docs.get('base')}"
    return ["Documentation return (audit-documentation-kick-back) goes to:",
            f"  {docs.get('stage')}/{docs.get('assignee')} (by {docs.get('by')}: {layer})"]


def format_queue_hold(ticket: dict[str, Any]) -> list[str]:
    """Why an owner change left the ticket parked instead of with its new owner.

    Only rendered when serial focus actually held it, so an ordinary ticket
    reads exactly as before. Without this the redirect is only legible in the
    comment thread, which is where it was missed.
    """
    queue = ticket.get("serial_queue")
    if isinstance(queue, dict):  # SYRD-568: waiting in place in an implementer's queue
        if queue.get("active"):
            place = f"{queue.get('implementer')}'s active ticket"
        else:
            blocked = ", ".join(queue.get("waiting_on") or [])
            place = (f"#{queue.get('position')} in {queue.get('implementer')}'s queue, behind "
                     f"{queue.get('active_ticket') or 'nothing active'}" + (f", blocked by {blocked}" if blocked else ""))
        return ["Queue:", f"  {place}", ""]
    queued_for = str(ticket.get("queued_for_assignee", "") or "")
    if not queued_for:
        return []
    return [
        "Queue:",
        f"  queued_for_assignee: {queued_for}",
        f"  queued_behind_ticket: {ticket.get('queued_behind_ticket', '') or '(unknown)'}",
        "",
    ]


def format_comments(ticket: dict[str, Any]) -> list[str]:
    comments = sorted_comments(ticket)
    if not comments:
        return ["  (none)"]
    lines: list[str] = []
    for comment in comments:
        who = comment.get("who", "?")
        ts = comment.get("ts", "?")
        text = str(comment.get("text", ""))
        # SYRD-677: a reporting tenant's follow-up on its own report, not one of this board's roles.
        origin = " (external reporter)" if str(who).startswith("reporter:") else ""
        lines.append(f"  [{ts}] {who}{origin}:")
        lines.extend(wrap_text(text or "(empty)", "    "))
    return lines


def format_comments_only(ticket: dict[str, Any]) -> str:
    return "\n".join(format_comments(ticket))


def format_queue(payload: dict[str, list[dict[str, Any]]]) -> str:
    lines: list[str] = []
    for role, tickets in payload.items():
        lines.append(f"{role}:")
        if tickets:
            lines.extend(f"  {ticket_ref(ticket)}" for ticket in tickets)
        else:
            lines.append("  (empty)")
    return "\n".join(lines)


def format_board(payload: dict[str, list[dict[str, Any]]]) -> str:
    lines: list[str] = []
    for state in sorted(payload):
        lines.append(f"{state}:")
        tickets = payload[state]
        if tickets:
            lines.extend(f"  {ticket_ref(ticket)}" for ticket in tickets)
        else:
            lines.append("  (empty)")
    return "\n".join(lines)


def format_blockers(payload: dict[str, Any]) -> str:
    lines = [
        str(payload.get("id", "")),
        f"  blocked_by: {format_list(payload.get('blocked_by', []))}",
        f"  blockers: {format_blocker_records(payload.get('blockers', []))}",
        f"  blocked_reason: {payload.get('blocked_reason', '') or '(none)'}",
    ]
    return "\n".join(lines)


def _work_pause(client: Any) -> dict[str, Any]:
    """The pause, or "not paused" from a board older than it or one that cannot say (SYRD-756)."""
    try:
        payload = client._get_json(client.root_url + "/api/work-pause")
    except Exception:  # an older board has no such route; the queue is still worth showing
        return {}
    return payload if isinstance(payload, dict) else {}


def _test_batch_line(client: Any) -> str:
    """A due, running, unjudged or failed test batch in one line; "" for none, or from an older board (SYRD-1221)."""
    from . import batch_testing_ops

    try:
        return batch_testing_ops.line(client._get_json(client.root_url + batch_testing_ops.PATH))
    except Exception:  # an older board has no such route; the queue is still worth showing
        return ""


def _autonomous_mode(client: Any) -> dict[str, Any]:
    """Autonomous mode state, or empty from an older board (SYRD-1038)."""
    try:
        payload = client._get_json(client.root_url + "/api/autonomous-mode")
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def format_director(tickets: list[dict[str, Any]]) -> str:
    if not tickets:
        return "(none)"
    return "\n".join(ticket_ref(ticket) for ticket in tickets)


def format_list(value: Any) -> str:
    if not isinstance(value, list) or not value:
        return "(none)"
    return ", ".join(str(item) for item in value)


def format_blocker_records(value: Any) -> str:
    if not isinstance(value, list) or not value:
        return "(none)"
    pieces = []
    for item in value:
        if isinstance(item, dict):
            suffix = " resolved" if item.get("resolved") else " unresolved"
            pieces.append(f"{item.get('id', '')}{suffix}")
        else:
            pieces.append(str(item))
    return ", ".join(pieces)


def print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read tickets from the board API.")
    parser.add_argument("--board-url", default=DEFAULT_BOARD_URL, help=f"Board root or /api/tickets URL (default: {DEFAULT_BOARD_URL})")
    parser.add_argument("--json", action="store_true", help="print raw JSON for the selected read")
    subparsers = parser.add_subparsers(dest="command")

    ticket = subparsers.add_parser("ticket", help="read one full ticket")
    ticket.add_argument("ticket_id")
    ticket.add_argument("--json", action="store_true", help="print raw ticket JSON")

    comments = subparsers.add_parser("comments", help="read one ticket's comment thread")
    comments.add_argument("ticket_id")
    comments.add_argument("--json", action="store_true", help="print raw comments JSON")

    queue = subparsers.add_parser("queue", help="show active/backlog queue by role")
    queue.add_argument("role", nargs="?")
    queue.add_argument("--json", action="store_true", help="print queue JSON")

    board = subparsers.add_parser("board", help="show board tickets grouped by state")
    board.add_argument("--all", action="store_true", help="include done/cancelled tickets")
    board.add_argument("--json", action="store_true", help="print grouped board JSON")

    blockers = subparsers.add_parser("blockers", help="show blocker fields for one ticket")
    blockers.add_argument("ticket_id")
    blockers.add_argument("--json", action="store_true", help="print blocker JSON")

    director = subparsers.add_parser("director", help="show work needing director attention")
    director.add_argument("--json", action="store_true", help="print director queue JSON")
    mine = subparsers.add_parser("mine", help="alias for director")
    mine.add_argument("--json", action="store_true", help="print director queue JSON")
    leases = subparsers.add_parser("leases", help="show long commands under roles' panes and their deadlines (SYRD-616)")
    leases.add_argument("--role", default="", help="only this role's")
    leases.add_argument("--all", action="store_true", help="include ended leases the board still keeps")
    leases.add_argument("--json", action="store_true", help="print JSON")
    pause = subparsers.add_parser("pause", help="show the Director's pause switch: mode, set by, reason, since, what is held (SYRD-756)")
    pause.add_argument("--json", action="store_true", help="print JSON")
    autonomous = subparsers.add_parser("autonomous", help="show autonomous mode: on/off, released tickets, and audit (SYRD-1038)")
    autonomous.add_argument("--json", action="store_true", help="print JSON")
    holds = subparsers.add_parser("holds", help="show provider quota holds: who, until when, and how to clear (SYRD-644)")
    holds.add_argument("--json", action="store_true", help="print JSON")
    packet = subparsers.add_parser("recovery-packet", help="show a provider safety hold's recovery packet, built by the "
                                   "board from its own records; --check FILE verifies a saved one (SYRD-737)")
    packet.add_argument("--hold", type=int, default=None, help="the hold's number; default: the one current hold")
    packet.add_argument("--check", default="", metavar="FILE", help="verify this saved packet against the board now")
    packet.add_argument("--json", action="store_true", help="print the packet, or the verdict, as JSON")
    cohorts = subparsers.add_parser("cohorts", help="show provider cohorts: ceilings, quota, holders, changes (SYRD-628)")
    cohorts.add_argument("--json", action="store_true", help="print JSON")
    stall = subparsers.add_parser("stall", help="show why the board stall alert has or has not fired (SYRD-637)")
    stall.add_argument("--json", action="store_true", help="print the stall state JSON")
    batches = subparsers.add_parser("batches", help="show the test batches: the open one, the last that passed, what is Done since, "
                                    "earlier ones, and suites known to fail now and then (SYRD-1221)")
    batches.add_argument("--json", action="store_true", help="print JSON")
    notices = subparsers.add_parser("user-notices", help="show recorded Director notify-user notices and their Pushover delivery status (SYRD-1018)")
    notices.add_argument("--limit", type=int, default=20, help="maximum notices to show (1-50; default 20)")
    notices.add_argument("--json", action="store_true", help="print JSON")
    cx = subparsers.add_parser("complexity", help="show per-level complexity calibration, anti-anchoring pattern, and token usage report (SYRD-1036)")
    cx.add_argument("--json", action="store_true", help="print JSON")
    cx_cat = subparsers.add_parser("complexity-catalog", help="search the catalog of past complexity decisions and surprises (SYRD-1037)")
    cx_cat.add_argument("--query", "-q", default="", help="full-text search query over ticket title and body")
    cx_cat.add_argument("--kind", choices=("all", "surprises", "too_low", "too_high", "fit", "unrated"), default="all",
                        help="filter by outcome kind (default: all)")
    cx_cat.add_argument("--limit", type=int, default=50, help="maximum cases to return (1-200; default 50)")
    cx_cat.add_argument("--json", action="store_true", help="print JSON")
    from . import review_trials

    review_trials.add_read_parser(subparsers)  # SYRD-1082
    from . import model_results

    model_results.add_read_parser(subparsers)  # SYRD-1101
    from . import model_tries_ops

    model_tries_ops.add_read_parser(subparsers)  # SYRD-1102
    ancestors = subparsers.add_parser(
        "report-ancestors", help="list where this project can file reports: its report parent and every ancestor, "
                                 "nearest first, with identity, reachability and credential (SYRD-721)")
    ancestors.add_argument("--project", default="", help="default: TICKET_BOARD_REPORT_ORIGIN_PROJECT")
    ancestors.add_argument("--json", action="store_true", help="print JSON")

    return parser


def normalize_argv(argv: list[str] | None) -> list[str]:
    raw = list(sys.argv[1:] if argv is None else argv)
    skip_next = False
    for index, item in enumerate(raw):
        if skip_next:
            skip_next = False
            continue
        if item == "--":
            return raw
        if item == "--board-url":
            skip_next = True
            continue
        if item.startswith("-"):
            continue
        if re.fullmatch(r"(?i)pgu-\d+", item):
            return [*raw[:index], "ticket", *raw[index:]]
        return raw
    return raw


def command_wants_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def _recovery_packet(client: TicketBoardReadClient, args: argparse.Namespace) -> int:
    """SYRD-737: print the board's recovery packet, or verify a saved one against the board now."""
    from . import recovery_packet as rp

    get = lambda path: client._get_json(client.root_url + path)  # noqa: E731 - the one transport
    if not args.check:
        payload = get(rp.PATH + (f"?hold={args.hold}" if args.hold is not None else ""))
        print_json(payload) if command_wants_json(args) else print(rp.render(payload))
        return 0
    with open(args.check, encoding="utf-8") as handle:
        saved = json.load(handle)
    project = os.environ.get("TICKET_BOARD_PROJECT", "").strip() or str(saved.get("provenance", {}).get("project", ""))
    try:
        verdict = rp.fetch_verified(get, project=project, packet=saved)
    except rp.PacketError as exc:
        print(f"ticket-board-read: {exc}", file=sys.stderr)
        return 1
    verdict.pop("packet")
    if command_wants_json(args):
        print_json(verdict)
    else:
        print(f"valid: hold {verdict['hold']} ({verdict['runtime']}), built {verdict['generated_at']}; "
              + ("the board still reads as it did" if verdict["current"]
                 else "the board has changed since: " + ", ".join(verdict["changed"] or ["provenance only"])))
    return 0 if verdict["current"] else 1


def main(argv: list[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(normalize_argv(argv))
        if args.command == "report-ancestors":  # root's registry and each ancestor's public answer; not this board
            from . import report_ancestry as ra

            project = args.project.strip() or os.environ.get("TICKET_BOARD_REPORT_ORIGIN_PROJECT", "").strip() \
                or os.environ.get("TICKET_BOARD_PROJECT", "").strip()
            if not project:
                raise TicketBoardReadError("report-ancestors needs --project or TICKET_BOARD_REPORT_ORIGIN_PROJECT")
            payload = ra.describe(project, directory=ra.registry_dir(),
                                  token_file=os.environ.get("TICKET_BOARD_TENANT_REPORT_TOKEN_FILE", ""),
                                  environment_url=os.environ.get("TICKET_BOARD_REPORT_URL", ""))
            print_json(payload) if command_wants_json(args) else print(ra.describe_text(payload))
            return 0
        client = TicketBoardReadClient(args.board_url)
        command = args.command
        if command is None:
            raise TicketBoardReadError("subcommand required; use ticket, comments, queue, board, blockers, director, or stall")

        if command == "trial":  # SYRD-1082: asked over the pane's socket, which knows who asks
            from . import review_trials

            return review_trials.run_read(None if args.board_url == DEFAULT_BOARD_URL else args.board_url, args.name,
                                          command_wants_json(args))
        if command == "model-results":  # SYRD-1101: the same way
            from . import model_results

            return model_results.run_read(None if args.board_url == DEFAULT_BOARD_URL else args.board_url,
                                          command_wants_json(args))
        if command == "model-tries":  # SYRD-1102: the same way
            from . import model_tries_ops

            return model_tries_ops.run_read(None if args.board_url == DEFAULT_BOARD_URL else args.board_url,
                                            command_wants_json(args))
        if command == "ticket":
            ticket = client.get_ticket(args.ticket_id)
            print_json(ticket) if command_wants_json(args) else print(format_ticket(ticket))
        elif command == "comments":
            ticket = client.get_ticket(args.ticket_id)
            print_json(comments_payload(ticket)) if command_wants_json(args) else print(format_comments_only(ticket))
        elif command == "queue":
            payload = queue_payload(client.get_board(), getattr(args, "role", None))
            if not command_wants_json(args):  # SYRD-1225: a pause first, where a role reads its queue
                pause = _work_pause(client)
                if pause.get("paused"):
                    from .work_pause import describe as describe_pause

                    print(describe_pause(pause) + "\n")
            print_json(payload) if command_wants_json(args) else print(format_queue(payload))
        elif command == "board":
            payload = board_payload(client.get_board(), include_all=bool(getattr(args, "all", False)))
            print_json(payload) if command_wants_json(args) else print(format_board(payload))
        elif command == "blockers":
            payload = blockers_payload(client.get_ticket(args.ticket_id))
            print_json(payload) if command_wants_json(args) else print(format_blockers(payload))
        elif command in {"director", "mine"}:
            payload = director_payload(client.get_board())
            if not command_wants_json(args):  # SYRD-756: a pause first, where the Director looks
                pause = _work_pause(client)
                if pause.get("paused"):
                    from .work_pause import describe as describe_pause

                    print(describe_pause(pause) + "\n")
                autonomous = _autonomous_mode(client)
                if autonomous.get("enabled"):
                    from .autonomous_mode_ops import describe as describe_autonomous

                    print(describe_autonomous(autonomous) + "\n")
                batch_line = _test_batch_line(client)
                if batch_line:
                    print(batch_line + "\n")
                try:  # SYRD-1036: recent complexity pattern & anti-anchoring warning
                    from . import ticket_complexity as tc

                    cx_lines = tc.format_anchoring_lines(client._get_json(client.root_url + tc.PATH))
                    if cx_lines:
                        print("\n".join(cx_lines) + "\n")
                except (OSError, TicketBoardReadError, ValueError):
                    pass
            print_json(payload) if command_wants_json(args) else print(format_director(payload))
        elif command == "pause":
            from .work_pause import describe as describe_pause

            payload = client._get_json(client.root_url + "/api/work-pause")
            print_json(payload) if command_wants_json(args) else print(describe_pause(payload))
        elif command == "autonomous":
            from .autonomous_mode_ops import describe as describe_autonomous

            payload = client._get_json(client.root_url + "/api/autonomous-mode")
            print_json(payload) if command_wants_json(args) else print(describe_autonomous(payload))
        elif command == "leases":
            import urllib.parse

            from .execution_lease_ops import describe as describe_leases

            query = urllib.parse.urlencode({key: value for key, value in (("role", args.role), ("all", "1" if args.all else ""))
                                            if value})
            payload = client._get_json(client.root_url + "/api/execution-leases" + (f"?{query}" if query else ""))
            print_json(payload) if command_wants_json(args) else print(describe_leases(payload))
        elif command == "holds":
            from .provider_hold_ops import describe as describe_holds

            payload = client._get_json(client.root_url + "/api/provider-holds")
            print_json(payload) if command_wants_json(args) else print(describe_holds(payload))
        elif command == "recovery-packet":
            return _recovery_packet(client, args)
        elif command == "cohorts":
            from .cohort_ops import describe as describe_cohorts

            payload = client._get_json(client.root_url + "/api/cohorts")
            print_json(payload) if command_wants_json(args) else print(describe_cohorts(payload))
        elif command == "stall":
            from .board_stall import describe

            payload = client._get_json(client.root_url + "/api/board-stall")
            print_json(payload) if command_wants_json(args) else print(describe(payload))
        elif command == "batches":
            from . import batch_testing_ops as bt

            payload = client._get_json(client.root_url + bt.PATH)
            print_json(payload) if command_wants_json(args) else print(bt.describe(payload))
        elif command == "user-notices":
            from . import user_events as ue

            payload = client._get_json(f"{client.root_url}{ue.NOTICES_PATH}?limit={args.limit}")
            print_json(payload) if command_wants_json(args) else print(ue.describe_notices(payload))
        elif command == "complexity":
            from . import ticket_complexity as tc

            payload = client._get_json(client.root_url + tc.PATH)
            print_json(payload) if command_wants_json(args) else print(tc.format_complexity_report(payload))
        elif command == "complexity-catalog":
            import urllib.parse

            from . import ticket_complexity as tc

            params = {k: v for k, v in (("q", args.query.strip()), ("kind", args.kind), ("limit", str(args.limit))) if v}
            qs = urllib.parse.urlencode(params)
            payload = client._get_json(client.root_url + tc.CATALOG_PATH + (f"?{qs}" if qs else ""))
            print_json(payload) if command_wants_json(args) else print(tc.format_complexity_catalog(payload))
        else:
            raise TicketBoardReadError(f"unknown command: {command}")
        return 0
    except (OSError, TicketBoardReadError, ValueError) as exc:
        print(f"ticket-board-read: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
