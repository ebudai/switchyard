"""What caused a ticket (SYRD-1232): the Director's command, the ticket's lines, and the cost that follows the cause.

A repair of a break is a ticket of its own, and it names the ticket that broke and the commit (`caused by`). In the
figures per level and model the repair's cost counts with the first ticket of that chain, for the model that built
that one, so a model that breaks things does not look cheap because the repair is listed under whoever made it.

* The database keeps the cause and refuses a circle (`set_ticket_cause`), and lists every repair with its first ticket
  and state (`repair_causes`); `repairs` reads that list. A test batch records the cause of each repair it files
  (`file_test_batch_ticket`), and its record of that repair keeps a copy that `set_ticket_cause` changes with it.
* The modules that work out figures (model_results.py, model_outcomes.py, review_comparison.py) keep each repair's own
  record, leave it out of the cost figures of whoever built it (`counted_with`) and add it to the first ticket's. A
  cancelled repair adds nothing, as cancelled tickets count nowhere. An open one's cost is not known yet, and an unknown
  part leaves the whole unknown (`total`), never zero.
* Using none of something is not the same as not knowing: a round on a plan used no API credits, and a ticket nobody
  reviewed none of Audit's tokens. Such a ticket's figure says nothing; what a repair used there is still added to it.
"""

from __future__ import annotations

import argparse
import re
from typing import Any, Collection, Iterable, Mapping, NamedTuple

OPERATION = "set_caused_by"
OPERATIONS = frozenset({OPERATION})
CLI_COMMANDS = frozenset({OPERATION})
_TICKET = re.compile(r"[A-Z][A-Z0-9]*-[0-9]+\Z", re.ASCII)
#: What a report says of a cost where every ticket it would be over is a repair: nothing there is unknown.
NONE_HERE = "none counted here: these are repairs"


class Repairs(NamedTuple):
    counted_with: dict[str, str]  # a repair -> the first ticket of its chain
    of: dict[str, list[tuple[str, str]]]  # a first ticket -> its (repair, state), cancelled ones left out


def repairs(causes: Iterable[Mapping[str, Any]] | None) -> Repairs:
    counted: dict[str, str] = {}
    of: dict[str, list[tuple[str, str]]] = {}
    for one in causes or ():
        counted[one["id"]] = one["first"]
        if one["state"] != "cancelled":
            of.setdefault(one["first"], []).append((one["id"], one["state"]))
    return Repairs(counted, of)


def outside(repaired: Repairs, shown: Collection[str]) -> dict[str, str]:
    """The done repairs whose first ticket is not among `shown`, each with that ticket: a report that shows only those
    has their cost in no figure, and says so."""
    return {repair: first for first, its in repaired.of.items() if first not in shown for repair, state in its if state == "done"}


def total(values: Iterable[float | None]) -> float | None:
    """A part of a cost is not the cost."""
    values = list(values)
    return None if any(value is None for value in values) else sum(values)


# -- the board service -------------------------------------------------------------------------------------------

def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str, ticket_id: str | None = None) -> dict[str, Any]:
    """`set_caused_by`: the ticket that caused this one, and the commit; or clear=true. The database checks the rest."""
    if not ticket_id:
        raise ValueError(f"{operation} acts on one ticket, named in the path")
    clear, cause, commit = payload.get("clear", False), payload.get("cause"), payload.get("commit")
    if set(payload) - {"cause", "commit", "clear"} or not isinstance(clear, bool) or clear == (cause is not None):
        raise ValueError(f"{operation} takes either cause (a ticket, with commit where the cause records none) or clear=true")
    if clear and commit is not None:
        raise ValueError(f"{operation}: clear takes no commit")
    if cause is not None:
        if not isinstance(cause, str) or not _TICKET.fullmatch(cause.strip().upper()):
            raise ValueError(f"{cause} is no ticket id")
        commit = app._validate_commit_hash(commit).lower()  # before the transaction: it may ask the listener
    with app._pg_connect() as conn:
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            conn.execute("SELECT ticket_board.set_ticket_cause(%s, %s, %s)", (ticket_id, cause, commit or None))
    return {"ticket": app.get_ticket(ticket_id)}


# -- the command line --------------------------------------------------------------------------------------------

def add_parsers(subparsers: Any) -> None:
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "set-caused-by", help="Director: say which ticket and commit caused this one, or clear it. The repair's cost then "
                              "counts with that ticket in the figures per model")
    parser.add_argument("ticket_id")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--by", dest="cause", metavar="TICKET", help="the ticket that caused it")
    which.add_argument("--clear", action="store_true", help="nothing caused it after all")
    parser.add_argument("--commit", help="the commit that broke it; by default the one the causing ticket records")


def run_cli_command(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    if args.clear and args.commit is not None:
        from .write_client import TicketBoardWriteError  # imported here: write_client imports the parsers' module

        raise TicketBoardWriteError("set-caused-by: --clear takes no --commit")
    return client.set_caused_by(args.ticket_id, cause=None if args.clear else args.cause, commit=args.commit)


def format_ticket_cause(found: Any) -> list[str]:
    """The `Cause:` lines of `ticket-board-read ticket`: what caused it, and what it caused."""
    if not isinstance(found, Mapping):
        return []
    lines = ["Cause:"]
    by = found.get("caused_by")
    if by:
        at = f" at {by['commit'][:12]}" if by.get("commit") else ""  # none known where a test batch filed it so
        lines.append(f"  caused_by: {by['ticket']}{at} (set by {by['set_by']})")
        if by.get("first") not in (None, by["ticket"]):
            lines.append(f"  first of that chain: {by['first']}")
    if found.get("caused"):
        lines.append("  caused: " + ", ".join(f"{one['id']} ({one['state']})" for one in found["caused"]))
    return [*lines, ""]
