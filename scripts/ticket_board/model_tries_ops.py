"""The Director's command for the tries of other models (SYRD-1102): `model-tries`, to read and to set. Nobody else's.

Like the trials (review_trials.py): reads are a request over the pane's socket too, every other caller is refused the same
way, the commands are offered only to the Director, and nothing here goes through the board's change events.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

try:
    from . import model_choice, model_outcomes, review_trials, write_client
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import model_choice  # type: ignore[no-redef]
    import model_outcomes  # type: ignore[no-redef]
    import review_trials  # type: ignore[no-redef]
    import write_client  # type: ignore[no-redef]

OPERATION = "model_tries"
OPERATIONS = frozenset({OPERATION})
COMMAND = "model_tries"
_FIELDS = ("enabled", "one_in", "pin", "unpin")


def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str,
            ticket_id: str | None = None) -> dict[str, Any]:
    if ticket_id is not None or set(payload) - set(_FIELDS):
        raise ValueError(f"{operation} takes no ticket, and only {', '.join(_FIELDS)}")
    values = [payload.get(field) for field in _FIELDS]
    if values[0] is not None and not isinstance(values[0], bool) or any(
            value is not None and (isinstance(value, bool) or not isinstance(value, int)) for value in values[1:]):
        raise ValueError(f"{operation}: enabled is true or false, and the others are whole numbers")
    if values[1] is not None and not 2 <= values[1] <= 100:
        raise ValueError("one_in is from 2 to 100")
    if any(value is not None and value not in (1, 2, 3) for value in values[2:]):
        raise ValueError("a level is 1, 2 or 3")
    sql, parameters = ("set_model_tries(%s, %s, %s, %s)", tuple(values)) if payload else ("model_try_facts()", ())
    with app._pg_connect() as conn:
        with conn.transaction():
            # Not app._pg_set_caller_role: a Director's write there also ends autonomous mode, which everybody sees.
            conn.execute("SELECT set_config('ticket_board.caller_role', %s, true)", (caller_role,))
            row = conn.execute(f"SELECT ticket_board.{sql}::text AS result", parameters).fetchone()
    result = row["result"] if isinstance(row, dict) else row[0]
    if isinstance(result, (bytes, bytearray, memoryview)):
        result = bytes(result).decode("utf-8", errors="replace")
    result = json.loads(result)
    return {"settings": result} if payload else {"report": model_outcomes.report(result)}


def add_write_parser(subparsers: Any) -> None:
    if not review_trials.offered():
        return
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "model-tries", help="let the board find the cheapest model and effort of each complexity level by trying: on or off, "
                            "the share, and levels to leave as they are")
    switch = parser.add_mutually_exclusive_group()
    switch.add_argument("--on", dest="enabled", action="store_const", const=True, default=None, help="try, and use what is found")
    switch.add_argument("--off", dest="enabled", action="store_const", const=False, help="start every ticket with the level table again")
    parser.add_argument("--one-in", type=int, metavar="N", help=f"at most one rated ticket in N is a try, until a setting has earned "
                             f"more by doing well (default {model_choice.ONE_IN})")
    parser.add_argument("--pin", type=int, choices=(1, 2, 3), metavar="LEVEL", help="keep this level's setting, and try nothing there")
    parser.add_argument("--unpin", type=int, choices=(1, 2, 3), metavar="LEVEL", help="let this level be tried again")


def run_write(client: Any, args: argparse.Namespace, _command: str) -> dict[str, Any]:
    asked = {field: getattr(args, field) for field in _FIELDS if getattr(args, field) is not None}
    if not asked:
        raise write_client.TicketBoardWriteError("model-tries: give --on, --off, --one-in N, --pin LEVEL or --unpin LEVEL; "
                                                 "ticket-board-read model-tries shows what is known")
    return client._post(f"/actions/{OPERATION}", asked)


def add_read_parser(subparsers: Any) -> None:
    if not review_trials.offered():
        return
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "model-tries", help="which model and effort each complexity level starts with, what each used and cost, and which tickets were tries")
    parser.add_argument("--json", action="store_true", help="print JSON")


def run_read(board_url: str | None, as_json: bool) -> int:
    url, socket_path = write_client.resolve_endpoint(board_url, None)
    client = write_client.TicketBoardWriteClient(url, "director", socket_path=socket_path, socket_disabled=socket_path is None,
                                                 write_token=write_client.DEFAULT_WRITE_TOKEN)
    try:
        result = client._post(f"/actions/{OPERATION}", {})["report"]
    except write_client.TicketBoardWriteError as exc:
        print(f"ticket-board-read: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2) if as_json else model_outcomes.describe(result))
    return 0
