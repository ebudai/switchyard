"""Testing in batches: whether a project does, and the Director's one notice when a batch is due (SYRD-1221).

Each ticket is tested narrowly, and main is tested whole once for several tickets. A project works this way when its
declared workflow says so, `"batch_testing": {"every": 5}`: a batch is due when that many tickets are finished, with a
commit, since the last one was started. One is due with fewer, but at least one, when for ten minutes no ticket was left
that somebody could work on (`ticket_board.test_batch_due_reason`, SYRD-1244). Absent is off, and `every` is 5 when it is not
given.

The board keeps the record (`ticket_board.test_batches` and its tables, pgu1138): which tickets count, what each batch
covers, its failures and how they were judged, and which batch passed last. The Director writes it and everybody reads
it (`batch_testing_ops`). The listener does what is here: on every pass `run` asks the board, which decides, and tells
the Director once for each batch that is due. While work is paused nothing is told; a notice that was already queued
waits for the resume (`work_pause.hold_delivery`), and one for a batch started meanwhile is dropped.

A project that also declares its test command (`run`) is not told that a batch is due: the listener runs it, and the
Director is told what came of it (`batch_runs`, SYRD-1230).

A project that does not declare it is offered it once, in the same pass (`ticket_board.offer_batch_testing`, SYRD-1223).
`ticket-board-write batch-testing` turns it on, changes it or turns it off (`batch_testing_switch`), and where it is on
every hand-off says how to test the ticket (`batch_rule`).
"""

from __future__ import annotations

import json
from typing import Any

from . import batch_detective, batch_rule, batch_runs

DECLARED_KEY = "batch_testing"
DEFAULT_EVERY = 5
EVERY_RANGE = (1, 99)
NOTICE_KIND = "test_batch_due"
#: The same, what came of a batch the program ran, that one asked for cannot start, that one runs long (SYRD-1248), and the
#: one offer of batch testing to a project without it (SYRD-1223): whether one is still current is asked of the board.
NOTICE_KINDS = frozenset({NOTICE_KIND, "test_batch_result", "test_batch_cannot", "test_batch_long", "test_batch_offer"})
#: The one notice that is the Detective's, where a project has one (`batch_detective`, SYRD-1231).
JUDGE_KIND = batch_detective.NOTICE_KIND
#: The immediate notice to roles holding active work when batch testing turns on, off, or changes its rule (SYRD-1281).
RULE_KIND = batch_rule.RULE_KIND


def validate_declared(cfg: dict[str, Any], need: Any) -> None:
    """`batch_testing`, when declared: `every`, a whole number in EVERY_RANGE, and the test commands, each optional."""
    if DECLARED_KEY not in cfg:
        return
    declared = cfg[DECLARED_KEY]
    need(isinstance(declared, dict) and set(declared) <= {"every", batch_runs.PICK_KEY} | batch_runs.COMMAND_KEYS,
         'batch_testing must be {"every": <tickets>}, with run, rerun and checks for a program to run the batches and pick '
         "for the command that picks a ticket's suites; leave it out to turn batch testing off")
    every = declared.get("every", DEFAULT_EVERY)
    need(type(every) is int and EVERY_RANGE[0] <= every <= EVERY_RANGE[1],
         f"batch_testing every must be a whole number of tickets from {EVERY_RANGE[0]} to {EVERY_RANGE[1]}, not {every!r}")
    batch_runs.declared_commands(declared, need)


def _value(row: Any) -> Any:
    return None if row is None else (next(iter(row.values())) if isinstance(row, dict) else row[0])


def run(listener: Any, conn: Any) -> int | None:
    """One pass: the board tells the Director when a batch is due, or offers batch testing once where it is off. Returns
    the notice's number, or None."""
    try:
        if batch_runs.run(listener, conn):
            return None
        present = getattr(listener, "_test_batches_present", None)
        if present is None:
            present = listener._test_batches_present = bool(_value(conn.execute(
                "SELECT to_regprocedure('ticket_board.note_test_batch_due()') IS NOT NULL").fetchone()))
        queued = _value(conn.execute("SELECT ticket_board.note_test_batch_due()").fetchone()) if present else None
    except Exception as exc:  # one pass's failure is logged; the next pass asks again from the board's own state
        listener.logger.warning("test batch evaluation failed: %s", str(exc).splitlines()[0] if str(exc) else exc)
        return None
    if queued is not None:
        listener.logger.info("test batches: Director told (notification %s)", queued)
    return queued


def notice_is_current(conn: Any, payload: Any) -> bool:
    """One that is due: no batch was started since, and batch testing is on. A result: it still stands."""
    return bool(_value(conn.execute("SELECT ticket_board.test_batch_notice_is_current(%s::jsonb)", (
        payload if isinstance(payload, str) else json.dumps(payload),)).fetchone()))
