#!/usr/bin/env python3
"""Regression test: creating a ticket should not auto-open detail."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board.frontend_script_app import SCRIPT_APP


def main() -> int:
    assert "async function createTicket()" in SCRIPT_APP
    # createTicket()'s own body: other code may open a ticket (SYRD-714's phone link does, once, on arrival).
    body = SCRIPT_APP.split("async function createTicket()", 1)[1].split("\n    }\n", 1)[0]
    assert "setCreateStatus(`Created ${result.ticket.id}.`);" in body and "await requestBoardReload();" in body, body
    for opens in ("openDetail(", "state.selectedId", "state.detailOpen"):
        assert opens not in body, f"creating a ticket opens its detail: {opens}"
    print("create_ticket_stays_on_board_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
