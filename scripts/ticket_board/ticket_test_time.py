"""The clock time a ticket spends testing, and the Director's one notice of it (SYRD-1127).

A test run is a command under an implementer's or Audit's pane that declared
itself to the board: `switchyard-bounded`, or `tests/sweep.py`. The listener's
lease pass already reads those declarations (`execution_lease`), and records
each one it sees here (`ticket_board.ticket_test_runs`); a command that
declared nothing is not counted. A run lasts from its declaration to the last
look that found it declared, so it can fall short by one listener round, and
never includes time after the command ended. One session's declarations are
separate runs, so the time between them is not counted.

A sweep's wait for the host's turn is declared too, so that it is not taken for
a stuck command; it is not recorded as test time. A sweep started inside an
outer `switchyard-bounded` declares nothing of its own, so there the wait does
count, as part of the outer command.

A ticket's test time is the union of its runs, over all its rounds: overlapping
runs count once. When it first passes the limit the Director is told once, with
the ticket, the total and the longest runs. Nothing is stopped, and the
implementer is not told. The Director's own runs, a batch run among them, count
for no ticket.

The limit is in the declared workflow under `notice_limits.test_time_seconds`
(set with `ticket-board-write set-notice-limits --test-time <duration|off>`),
falling back to `TICKET_BOARD_TEST_TIME_NOTICE` in the listener env file, or
the built-in default of 60m.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import execution_lease as lease

NOTICE_ENV = "TICKET_BOARD_TEST_TIME_NOTICE"
DEFAULT_NOTICE_SECONDS = 60 * 60.0


def limit_seconds(environ: dict[str, str] | None = None) -> float | None:
    """The project's limit, or None when its notice is off."""
    environ = os.environ if environ is None else environ
    if environ.get(NOTICE_ENV, "").strip().lower() == "off":
        return None
    return lease.configured_seconds(NOTICE_ENV, DEFAULT_NOTICE_SECONDS, environ)


def minutes(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60} min" if seconds >= 60 else f"{seconds} s"


def describe(ticket: str, found: dict[str, Any], limit: float) -> str:
    """The Director's notice, from `ticket_board.ticket_test_time`."""
    longest = "; ".join(
        f"{run['role']} {minutes(run['seconds'])} `{run['command']}`" + (f" ({run['label']})" if run.get("label") else "")
        for run in found.get("longest") or [])
    return (f"{ticket} has spent {minutes(found['seconds'])} testing, over the {minutes(limit)} limit "
            f"(`ticket-board-write set-notice-limits --test-time <dur|off>`), in {found['runs']} run(s). "
            f"Longest: {longest}. Nothing was stopped, and you are told once for this ticket. "
            f"If testing is what is slow, file a ticket on the slow suites; `ticket-board-read ticket {ticket}` shows "
            f"the time as it grows.")


def _plain(value: Any, chars: int) -> str:
    """The role's own words as one bounded line of ASCII: a board in SQL_ASCII counts bytes."""
    text = str(value or "").encode("ascii", errors="replace").decode("ascii")
    return "".join(c if c.isprintable() else " " for c in text)[:chars]


def _value(conn: Any, sql: str, params: tuple) -> Any:
    row = conn.execute(sql, params).fetchone()
    return None if row is None else (next(iter(row.values())) if isinstance(row, dict) else row[0])


def _present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_test_time_present", None)
    if present is None:
        value = _value(conn, "SELECT to_regprocedure('ticket_board.record_ticket_test_run(bigint, timestamptz, text, text)') "
                             "IS NOT NULL", ())
        present = listener._test_time_present = value is True or value in ("t", b"t", 1)
    return present


def _declared_alive(declared: dict[str, Any], proc_root: Path) -> bool:
    """Whether the process that declared this run is still alive (not gone, zombie, or a reused pid)."""
    pid = declared.get("wrapper_pid")
    if pid is None:
        return True
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        stat = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        state = stat[stat.rfind(")") + 2:stat.rfind(")") + 3]
    except OSError:
        return False
    if state in ("Z", "X"):
        return False
    ticks = declared.get("wrapper_ticks")
    return not (isinstance(ticks, int) and not isinstance(ticks, bool) and ticks > 0) or (
        lease.start_ticks(pid, proc_root) == ticks)


def record(listener: Any, conn: Any, lease_id: int, declared: dict[str, Any], *,
           proc_root: Path = Path("/proc")) -> bool:
    """Record one look at a declared run; tell the Director the first time its ticket passes the limit. Never fatal:
    the lease watch goes on."""
    try:
        if (declared.get("wait") or declared.get("label") == lease.TURN_WAIT_LABEL
                or not _declared_alive(declared, proc_root) or not _present(listener, conn)):
            return False
        seen = _value(conn, "SELECT ticket_board.record_ticket_test_run(%s, to_timestamp(%s), %s, %s)",
                      (lease_id, declared.get("declared_at"), _plain(declared.get("command"), lease.COMMAND_CHARS),
                       _plain(declared.get("label"), 120)))
        from . import notice_limits

        limit = notice_limits.test_time_seconds(conn)
        if not isinstance(seen, dict) or limit is None or seen.get("told") or float(seen.get("seconds") or 0) <= limit:
            return False
        found = _value(conn, "SELECT ticket_board.ticket_test_time(%s)", (seen["ticket"],))
        return bool(_value(conn, "SELECT ticket_board.note_ticket_test_time(%s, %s, %s)",
                           (seen["ticket"], int(found["seconds"]), describe(seen["ticket"], found, limit))))
    except Exception as exc:
        listener.logger.warning("Test time record failed: %s", exc)
        return False
