"""GET /api/diagnostics: how this board's tenant is doing, read-only, for anyone who can reach the board (SYRD-904).

It answers what syrd could not see on 2026-11-28, when no ocstab role was told anything for five minutes after a reboot
and the board said only `pending, role_runtime_unassigned`:

* **roles** -- every role the board declares, its runtime and tmux target, whether its pane is up and its process
  alive (as the listener last saw them), its runtime registration (registered or not, since when, and whether it
  matches the declaration), the `--model` its process was started with (null: the runtime's default), and one
  `state` that says it in words, such as `pane up, not registered`;
* **listener** -- running or not (it publishes itself every few seconds; a minute's silence reads as not running),
  its pid, when it started and connected, and its last delivery;
* **deliveries** -- pending notices by why they wait (`notification_wait_reason`), each with its count, the oldest
  one's age, the next attempt and the roles; notices in flight; dead letters in the last day;
* **work_pause** -- the drain or stop that stands, if any;
* **release** -- this board's build and when it started, and the newest migration its database ran.

**What the board service reads to answer: the database, nothing else.** The listener, which runs as the tenant's
owner, writes what only it can see -- the panes, its own process -- into the board (`listener_health.py`,
`ticket_board.note_listener_health`), and `ticket_board.board_diagnostics()` assembles the answer. This module's
request path opens no file and starts no process: the build and start time are taken once, when the board starts,
by the same `board_build_id` the server's `/api/build` uses. The shared `boardsvc` account never reads an owner's
file (SYRD-872's boundary), and the answer reads the same on a board in a VM.

**Nothing secret.** No token, no notice message or payload, no path into the owner's home, no transcript: every value
is a role name, a runtime, a tmux target, a model name, a time, a count or a short reason.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from .build_identity import board_build_id

PATH = "/api/diagnostics"

#: When this board process loaded its code: the server imports this module as it starts.
STARTED_AT = datetime.fromtimestamp(time.time(), tz=timezone.utc)
#: The board's build, as `/api/build` answers it, resolved once here at start, so no request runs git.
BUILD_ID = board_build_id()


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value.isoformat() if isinstance(value, datetime) else value


def serve(app: Any, _query: Any = None) -> dict[str, Any]:
    """The board's diagnostics, from its database; a board whose database predates pgu1065 says so."""
    release = {"build_id": BUILD_ID, "started_at": STARTED_AT.isoformat()}
    with app._pg_connect() as conn:
        present = conn.execute("SELECT to_regprocedure('ticket_board.board_diagnostics()') IS NOT NULL AS present").fetchone()
        if not (present["present"] if isinstance(present, dict) else present[0]):
            return {"available": False, "reason": "this board's database predates pgu1065", "release": release}
        row = conn.execute("SELECT ticket_board.board_diagnostics() AS diagnostics").fetchone()
    answer = _plain(row["diagnostics"] if isinstance(row, dict) else row[0])
    answer["release"] = {**release, "schema": answer.pop("schema", None)}
    return {"available": True, "project": str(getattr(app, "project", "")), **answer}
