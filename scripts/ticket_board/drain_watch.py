"""Draining or drained: whether anyone is still working while a drain stands (SYRD-1179).

The User drains before a reboot and needs to know when it is safe. The board service cannot see a pane (SYRD-872), so
the listener looks and records what it sees (`ticket_board.note_work_pause_drain`); `/api/work-pause` shows it. Only
shown: nothing here types into a pane, writes a pane's state, or stops anything.

While a drain stands, a thread of its own looks every `LOOK_SECONDS`, so a long listener pass does not leave the answer
old. Every role with a pane, the Director included, is idle only when:

* **its turn has ended**, by the pane-state record the listener reads: written by a turn's end, or the pane has begun no
  turn since its provider started, or -- any other idle record, a SessionStart or the launcher's seed -- its screen is
  also still. A busy or blocked record is never overruled by the screen. A turn that ended on background sub-agents
  (SYRD-538) is still working.
* **no command for a ticket it holds runs under its pane**, found as the lease pass finds them (SYRD-616). One whose
  lease's ticket left the role -- or, with no lease, one already running when its worktree's finished ticket did -- is
  left over: it is named, and holds nothing back.

And no publication is running or due. A role with no pane is idle; one whose state cannot be known is not, and is named.
`drained` needs all of that to have held for `HOLD_SECONDS`, with no turn started meanwhile.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from . import background_child, background_work, claude_background_session, execution_lease_pass, listener_health, work_pause
from .pane_activity_gate import TRUSTED_IDLE_SOURCES
from .publisher_stage import publication_stage

LOOK_SECONDS = 2.0
#: How long everyone must have been idle before it says so, so the moment between two turns does not.
HOLD_SECONDS = 5.0
#: A longer gap between two looks and nothing is known about what happened meanwhile: the hold starts again.
GAP_SECONDS = 10.0
JOIN_SECONDS = 30.0
#: Background tasks that do not hold a drain back (SYRD-1229): process tasks (`local_bash`, `shell`) are judged by
#: the process walk in `_commands`; watches (`monitor`, `monitor_mcp`, `monitor_ws`) and housekeeping (`dream`,
#: `post_turn_memory`, `auto_mode_scan`) are idle. Any other task type -- including `subagent`, `workflow`, `MCP task`,
#: `agy_not_fully_idle`, or an unknown type -- holds the drain and is named in the reason.
NON_HOLDING_TASKS = frozenset({
    "local_bash",
    "shell",
    "monitor",
    "monitor_mcp",
    "monitor_ws",
    "dream",
    "post_turn_memory",
    "auto_mode_scan",
})


def observe(listener: Any, conn: Any, gate: Any) -> dict[str, Any]:
    """One look at every role's pane and the Publisher: who is working, unknown, or left a command behind."""
    found: dict[str, Any] = {"working": [], "unknown": [], "leftovers": [], "turn_started": 0.0}
    targets: dict[str, str] = {}
    for row in conn.execute(listener_health.ROLES_SQL).fetchall():
        get = row.get if isinstance(row, dict) else dict(zip(("name", "declared_target", "actual_target"), row)).get
        target = listener._decode_text(get("actual_target") or get("declared_target") or "")
        if target:
            targets[listener._decode_text(get("name"))] = target
    targets.update(dict(gate.role_targets))
    targets.setdefault("director", gate.director_target)
    terminal = listener.activity_hold._terminal_states()
    table = list(gate.process_table_reader())
    seen_pane = False
    for role, target in sorted(targets.items()):
        try:
            up = listener.target_exists(target)
            if up is False:
                continue  # no session: idle
            seen_pane = True
            pane_pid = gate._pane_pid(target) if up else None
            if pane_pid is None:
                found["unknown"].append({"role": role, "why": "its pane could not be checked"})
                continue
            _turn(conn, gate, role, target, pane_pid, table, terminal, found)
            _commands(conn, gate, role, pane_pid, table, terminal, found)
        except Exception as exc:  # one pane that cannot be looked at is unknown, never idle
            listener.logger.warning("Drain: could not look at %s: %s", role, exc)
            seen_pane = True
            found["unknown"].append({"role": role, "why": "its pane could not be checked"})
    if not seen_pane:
        found["unknown"].append({"role": "", "why": "no role pane could be seen"})
    _publisher(listener, conn, found)
    return found


def _turn(conn: Any, gate: Any, role: str, target: str, pane_pid: int, table: list, terminal: set[str],
          found: dict[str, Any]) -> None:
    """Whether the role's latest turn has ended."""
    def say(kind: str, why: str) -> None:
        # The Director's turns are not one ticket's.
        ticket = "" if role == "director" else execution_lease_pass.role_ticket(conn, role, terminal)
        found[kind].append({"role": role, "ticket": ticket, "why": why})

    state = gate.state_store.read(target)
    if state is None:
        say("unknown", "there is no record of its turns")
        return
    found["turn_started"] = max(found["turn_started"], state.turn_started_at or 0.0)
    started = next((float(row[4]) for row in table if int(row[0]) == pane_pid and len(row) > 4), 0.0)
    if started and state.updated_at < started:
        say("unknown", f"its record says {state.state}, from before its session started")
        return
    if state.state != "idle":
        since = time.strftime("%H:%M", time.localtime(state.turn_started_at or state.updated_at))
        if state.state == "blocked":
            say("working", f"waiting for an answer in its pane, in a turn since {since}")
        else:
            say("working", f"in a turn since {since}")
        return
    work = background_work.BackgroundWork.parse(state.background_work)
    if work is not None and work.pane_pid == pane_pid:
        active = sorted({str(task.get("type") or "") or "unknown" for task in state.background_work["tasks"]
                         if isinstance(task, dict) and str(task.get("type") or "") not in NON_HOLDING_TASKS})
        if active:
            say("working", f"its turn ended with background work still running ({', '.join(active)})")
            return
    if gate.turnless_since(target, state) is not None:
        return  # it has begun no turn since it started
    if state.source in TRUSTED_IDLE_SOURCES or state.source.startswith("listener."):
        wrote, runs = gate._runtime_for_source(state.source), (gate.role_runtimes or {}).get(role, "")
        if wrote and runs and wrote != runs and wrote != "listener":
            say("unknown", f"its last record was written by {wrote}, and it runs {runs}")
        elif runs in ("claude", "claude-glm") and claude_background_session.screen_shows_backgrounded(
                work_pause._screen(gate, target) or []):
            say("working", "its session was moved to the background")
        return
    # An idle record no turn's end wrote: a SessionStart can also be a compaction in the middle of a turn.
    if gate._working_timer_idle_probe_trace(target).busy:
        say("unknown", "no turn has ended since its session started or was restored, and its screen is moving")


def _commands(conn: Any, gate: Any, role: str, pane_pid: int, table: list, terminal: set[str],
              found: dict[str, Any]) -> None:
    """The commands running under the role's pane, each as work or as left over by a ticket that is no longer its."""
    proc_root = Path(gate.proc_root)
    held, _ = execution_lease_pass.commands_under(gate, table, pane_pid, proc_root)
    holders = list(held.values())
    if not holders:
        return
    leased = execution_lease_pass.leased_tickets(conn, role, holders, table, proc_root, pane_pid)
    origins = background_child.origins(conn, holders)
    for holder in holders:
        ticket = leased.get(holder.key)
        if ticket is None:
            # No lease yet (the Director's commands never have one). A worktree's name alone does not make it left
            # over: its ticket must be finished, and it must have been running when that ticket left the role.
            origin = origins.get(holder.key)
            left = (origin is not None and origin["state"] in terminal
                    and holder.started_at < execution_lease_pass._left_at(conn, role, origin["id"]))
            ticket = origin["id"] if left else execution_lease_pass.role_ticket(conn, role, terminal, holder)
        else:
            left = bool(ticket) and not execution_lease_pass.still_role_work(conn, role, ticket, terminal)[0]
        found["leftovers" if left else "working"].append(
            {"role": role, "ticket": ticket, "why": f"running `{holder.summary[:80]}`"})


def _publisher(listener: Any, conn: Any, found: dict[str, Any]) -> None:
    worker = getattr(listener, "publisher_worker", None)
    if worker is not None and worker.is_alive():
        found["working"].append({"role": "Publisher", "ticket": getattr(listener, "publishing", ""), "why": "publishing"})
        return
    if publication_stage(getattr(listener, "workflow", None)) is None:
        return
    from .publisher import Journal

    held = dict(getattr(listener, "publisher_held", {}))
    due = [ticket for ticket in Journal(conn).pending() if held.get(ticket, 0.0) <= time.monotonic()]
    if due:
        found["working"].append({"role": "Publisher", "ticket": due[0], "why": "about to publish"})


def look(listener: Any, conn: Any, pause_id: int, *, now: float | None = None) -> dict[str, Any]:
    """Look once, record it on the pause, and return what was recorded."""
    found = observe(listener, conn, listener.activity_gate.__self__)
    now = time.time() if now is None else now
    quiet = listener.__dict__.setdefault("_drain_quiet", {})
    since = quiet.get("since")
    if found["working"] or found["unknown"]:
        since = None
    elif (since is None or quiet.get("pause") != pause_id or found["turn_started"] > since
          or now - quiet["looked"] > GAP_SECONDS):
        since = now
    quiet.update(pause=pause_id, since=since, looked=now)
    state = {"state": "drained" if since is not None and now - since >= HOLD_SECONDS else "draining",
             "working": found["working"], "unknown": found["unknown"], "leftovers": found["leftovers"]}
    conn.execute("SELECT ticket_board.note_work_pause_drain(%s, %s::jsonb)", (pause_id, json.dumps(state)))
    return state


@contextlib.contextmanager
def watch(listener: Any) -> Iterator[None]:
    """While the listener listens, `run` may start the look's thread; it ends with the listen."""
    slot = listener._drain_watch = {"done": threading.Event(), "thread": None}
    try:
        yield
    finally:
        slot["done"].set()
        if slot["thread"] is not None:
            slot["thread"].join(JOIN_SECONDS)


def _draining(conn: Any) -> int | None:
    pause = work_pause.current(conn)
    return int(pause["id"]) if pause is not None and pause.get("mode") == "drain" else None


def run(listener: Any, conn: Any) -> None:
    """In each pass: start looking when a drain stands and nothing looks yet. Never fatal to the pass."""
    slot = getattr(listener, "_drain_watch", None)
    gate = getattr(listener.activity_gate, "__self__", None)
    if slot is None or gate is None or not hasattr(gate, "process_table_reader"):
        return
    if slot["thread"] is not None and slot["thread"].is_alive():
        return
    try:
        present = getattr(listener, "_drain_watch_present", None)
        if present is None:
            value = work_pause._one(conn, "SELECT to_regprocedure('ticket_board.note_work_pause_drain(bigint, jsonb)') "
                                          "IS NOT NULL")
            present = listener._drain_watch_present = value is True or value in ("t", b"t", 1)
        if not present or _draining(conn) is None:
            return
    except Exception as exc:
        listener.logger.warning("Drain: could not check for a drain: %s", exc)
        return
    done = slot["done"]

    def looking() -> None:
        try:
            with listener.connector(listener.conninfo, **listener._connector_kwargs()) as own:
                while not done.is_set() and not listener.stop_event.is_set():
                    pause_id = _draining(own)
                    if pause_id is None:
                        return
                    look(listener, own, pause_id)
                    done.wait(LOOK_SECONDS)
        except Exception as exc:  # the next pass starts it again; meanwhile the record grows old and says so
            listener.logger.warning("Drain: the look failed: %s", exc)

    slot["thread"] = threading.Thread(target=looking, name="ticket-board-drain-watch", daemon=True)
    slot["thread"].start()
