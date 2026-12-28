"""The Director's trials (SYRD-1082): the flag on a role or a ticket, and the comparison. Nobody else's.

Set and read only from the Director's command line. Reads are a request over the pane's socket too, because the board's
plain reads do not know who asks. Every refusal is the same whether or not a trial exists, and the commands are offered
only to the Director. Nothing here goes through the board's change events, and the ticket itself is never written.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

try:
    from . import review_comparison, write_client
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import review_comparison  # type: ignore[no-redef]
    import write_client  # type: ignore[no-redef]

OPERATION = "review_trial"
OPERATIONS = frozenset({OPERATION})
#: The write command each action of the operation has.
COMMANDS = {"trial_start": "start", "trial_stop": "stop", "trial_mark": "mark", "trial_unmark": "unmark"}
_FIELDS = {"start": {"name", "role", "runtime", "model", "by_hand"}, "stop": {"name"}, "mark": {"name", "ticket"},
           "unmark": {"name", "ticket"}, "report": {"name"}}


def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str,
            ticket_id: str | None = None) -> dict[str, Any]:
    if ticket_id is not None:
        raise ValueError(f"{operation} names its ticket in the request, not the path")
    action = str(payload.get("do", ""))
    if set(payload) - {"do"} - _FIELDS.get(action, set()) or action not in _FIELDS:
        raise ValueError(f"{operation}: do is one of {', '.join(_FIELDS)}, with that action's own fields")
    name = str(payload.get("name", ""))
    if action == "start":
        sql, values = "start_review_trial(%s, %s, %s, %s, %s)", (
            name, str(payload.get("role", "")), str(payload.get("runtime", "")), str(payload.get("model", "")),
            payload.get("by_hand") is True)
    elif action == "stop":
        sql, values = "stop_review_trial(%s)", (name,)
    elif action == "report":
        sql, values = "review_trial_facts()", ()
    else:
        sql, values = "mark_review_trial_ticket(%s, %s, %s)", (
            str(payload.get("ticket", "")).strip().upper(), name, action == "mark")
    with app._pg_connect() as conn:
        with conn.transaction():
            # Not app._pg_set_caller_role: a Director's write there also ends autonomous mode, which everybody sees.
            conn.execute("SELECT set_config('ticket_board.caller_role', %s, true)", (caller_role,))
            row = conn.execute(f"SELECT ticket_board.{sql} AS result", values).fetchone()
            causes = conn.execute("SELECT ticket_board.repair_causes() AS result").fetchone() if action == "report" else None
    result = _json(row)
    if action == "report":
        result = {**result, "causes": _json(causes)}
        return {"report": review_comparison.compare(result, name) if name else review_comparison.baseline(result)}
    return {"trial": result}


def _json(row: Any) -> Any:
    value = row["result"] if isinstance(row, dict) else row[0]
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    return json.loads(value) if isinstance(value, str) else value


def offered() -> bool:
    """Whether to show the commands at all. The board decides who may use them; this keeps them out of others' help."""
    return os.environ.get("TICKET_BOARD_CALLER_ROLE", "").strip().lower() == "director"


def add_write_parsers(subparsers: Any) -> None:
    if not offered():
        return
    start = subparsers.add_parser("trial-start", help="put a role on trial: every ticket it is given from now is marked, unseen")
    start.add_argument("role")
    start.add_argument("--name", required=True, help="the trial's short name; the same name again turns it back on")
    start.add_argument("--runtime", default="", help="what the trial is of; default: the role's runtime now")
    start.add_argument("--model", default="", help="the one model it is of; a ticket another model worked on is counted "
                                                   "apart. Default: any model of the runtime's family")
    start.add_argument("--by-hand", action="store_true", help="mark no ticket by itself; only trial-mark does")
    stop = subparsers.add_parser("trial-stop", help="turn a trial's flag off; its tickets stay marked")
    stop.add_argument("name")
    for command, what in (("trial-mark", "mark one ticket for a trial"), ("trial-unmark", "take one ticket's mark off")):
        parser = subparsers.add_parser(command, help=what)
        parser.add_argument("ticket")
        parser.add_argument("--name", required=True, help="the trial")


def run_write(client: Any, args: argparse.Namespace, command: str) -> dict[str, Any]:
    action = COMMANDS[command]
    return client._post(f"/actions/{OPERATION}", {"do": action, **{f: getattr(args, f) for f in _FIELDS[action]}})


def add_read_parser(subparsers: Any) -> None:
    if not offered():
        return
    trial = subparsers.add_parser("trial", help="compare a trial's tickets with the rest; with no name, every trial and "
                                                "what the other tickets measure")
    trial.add_argument("name", nargs="?", default="")
    trial.add_argument("--json", action="store_true", help="print JSON")


def run_read(board_url: str | None, name: str, as_json: bool) -> int:
    url, socket_path = write_client.resolve_endpoint(board_url, None)
    client = write_client.TicketBoardWriteClient(url, "director", socket_path=socket_path, socket_disabled=socket_path is None,
                                                 write_token=write_client.DEFAULT_WRITE_TOKEN)
    try:
        report = client._post(f"/actions/{OPERATION}", {"do": "report", "name": name})["report"]
    except write_client.TicketBoardWriteError as exc:
        print(f"ticket-board-read: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2) if as_json
          else review_comparison.describe(report) if name else review_comparison.describe_baseline(report))
    return 0
