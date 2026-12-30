"""SYRD-1322 (after SYRD-1306): a suite that applies migrations with psql beside its board server.

A migration that psql applies gets no retry, so no change scan may run beside it. The scan reads tickets and then
ticket_notification_state; pgu1012 takes ticket_notification_state and then tickets, and with the scan running the two
are refused as deadlocked now and then. A suite hands its server the hub from quiet_event_hub, whose first scan is a
day off. The server closes only a hub it made itself, so the suite closes this one too.
"""

from __future__ import annotations

import ticket_board_write_api_test as t
from scripts.ticket_board.app import TicketBoardApp
from scripts.ticket_board.server import TicketBoardEventHub

PGU1012 = t.ROOT / "scripts" / "ticket_board" / "migrations" / "pgu1012_syrd662_user_waits.sql"
#: pgu1012's first table, held past a scan interval, so a scan that is running is always caught between the two tables.
#: With the scan off it changes nothing; with the scan on, a suite that applies pgu1012 fails every run.
HOLD_PAST_A_SCAN = ("BEGIN;\nLOCK TABLE ticket_board.ticket_notification_state IN ACCESS EXCLUSIVE MODE;\n"
                    "SELECT pg_sleep(2.5);\n")


def quiet_event_hub(app: TicketBoardApp) -> TicketBoardEventHub:
    return TicketBoardEventHub(app, scan_interval_seconds=86400.0)


def apply_migration(conn: str, sql: str) -> str:
    """Apply one migration with psql beside a board whose scan is off; pgu1012 is held first."""
    held = HOLD_PAST_A_SCAN if PGU1012.read_text() in sql else ""
    return t.psql(conn, held + sql)
