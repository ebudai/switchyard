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
* **held_by_pane** -- each role whose notice waits for its pane, how long, and why in words (SYRD-1089);
* **work_pause** -- the drain or stop that stands, if any;
* **release** -- this board's build and when it started, and the newest migration its database ran.

**What the board service reads to answer: the database, nothing else.** The listener, which runs as the tenant's
owner, writes what only it can see -- the panes, its own process -- into the board (`listener_health.py`,
`ticket_board.note_listener_health`), and `ticket_board.board_diagnostics()` assembles the answer. This module's
request path opens no file and starts no process: the build is the one the server resolved as it started, the same
`/api/build` answers (the server hands it to the app), and importing this module runs nothing (SYRD-916). The shared `boardsvc` account never reads an owner's
file (SYRD-872's boundary), and the answer reads the same on a board in a VM.

**Nothing secret.** No token, no notice message or payload, no path into the owner's home, no transcript: every value
is a role name, a runtime, a tmux target, a model name, a time, a count or a short reason.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from . import pane_hold_words

PATH = "/api/diagnostics"

#: When this board process loaded its code: the server imports this module as it starts.
STARTED_AT = datetime.fromtimestamp(time.time(), tz=timezone.utc)


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value.isoformat() if isinstance(value, datetime) else value


def serve(app: Any, _query: Any = None) -> dict[str, Any]:
    """The board's diagnostics, from its database; a board whose database predates pgu1065 says so."""
    # The server's own build, which it gives the app as it starts; an app no server owns has none to tell.
    release = {"build_id": str(getattr(app, "build_id", "") or "unknown"), "started_at": STARTED_AT.isoformat()}
    with app._pg_connect() as conn:
        present = conn.execute("SELECT to_regprocedure('ticket_board.board_diagnostics()') IS NOT NULL AS present").fetchone()
        if not (present["present"] if isinstance(present, dict) else present[0]):
            return {"available": False, "reason": "this board's database predates pgu1065", "release": release}
        row = conn.execute("SELECT ticket_board.board_diagnostics() AS diagnostics").fetchone()
        held = pane_hold_words.waiting(conn)
    answer = _plain(row["diagnostics"] if isinstance(row, dict) else row[0])
    answer["release"] = {**release, "schema": answer.pop("schema", None)}
    # The prefix too, so a host that finds a project VM's board by its runner's record can name its tickets (SYRD-907).
    return {"available": True, "project": str(getattr(app, "project", "")),
            "ticket_prefix": str(getattr(app, "ticket_prefix", "")), **answer, "held_by_pane": held}
