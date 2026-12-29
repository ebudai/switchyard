"""The listener's lease pass: watch long commands under each role's pane against a wall-clock deadline (SYRD-616).

Once per listener iteration, with one read of the process table for every
role, this looks under each registered role's pane (never the Director's) for
sessions of their own -- the unit a provider's tool starts a command in --
leaving out what the provider started while it was still starting up, before
any notice could start a turn (SYRD-589).

* **Leases.** A session is recorded once it has run `MIN_AGE_SECONDS`, or at
  once when `switchyard-bounded` declared it. Its ticket is the one of the
  role's it was started for, as `role_ticket` can tell when it is first
  recorded, and its turn the pane hook's `turn_started_at`.
  Each look adds a little evidence (CPU ticks, bytes read and written, member
  count): evidence for a person, never proof of progress.
* **Expiry.** Past its deadline -- the default observation threshold from its
  start, a declaration, or the Director's extension -- the Director is told
  once for that deadline, with the commands to inspect, extend or interrupt
  it. Nothing is stopped: only `switchyard-bounded` enforces a hard deadline,
  on its own group.
* **Stale.** When the lease's ticket is no longer the role's, or has ended, the
  lease is stale at the next look, never at the one that first records it
  (SYRD-1120), and the Director is told once, through SYRD-583's
  per-child record. SYRD-583's lease reads the lease's ticket first
  (`background_child.origins`), so a stale command holds no later delivery.
* **Clearing.** A new turn clears an alert; an exit ends the lease and clears
  its alert; an extension or an interrupt request clears it in the database.
* **Interrupt.** The Director's request is carried out by `carry_out_interrupts`,
  in steps, never waiting inside one: SIGINT, then SIGTERM, then SIGKILL
  `INTERRUPT_GRACE_SECONDS` apart, to the process groups of the lease's
  session only. It works from the lease's own record, not from what is under a
  pane. `interrupt_watch` runs it on a thread of its own, on its own
  connection, every `INTERRUPT_LOOK_EVERY_SECONDS` for as long as the listener
  listens, whichever pass the listener is in; the listener also runs it before
  every delivery. A role pass runs once an iteration, and a busy iteration took
  minutes, so the first signal went out a pass after a request, and each step
  one more pass after that. A command no longer found under its pane was never
  signalled at all: MEFP's lease 33 was closed "no signal; it ended" once the
  Director had stopped it by hand (SYRD-740). The session is the recorded
  leader's while the leader still has its recorded start tick, or, once the
  leader is gone, the members still carrying its number as their session. That
  number cannot be reused while they live. Otherwise there is nothing left to
  signal, and the lease ends, saying what it was sent. The role is told once,
  after, with the reason.
* **What ended.** A lease ends as exited only when its process is gone, by the
  same identity. One that has left its pane's tree but still runs stays open,
  so it can still be interrupted. A session whose every member has exited and
  only waits to be reaped runs nothing: it is never leased, and its lease ends.
* **One command, one lease.** A session started from inside another leased
  session -- a test stage's `start_new_session`, git's detached maintenance, an
  orphan `switchyard-bounded` adopted -- is that command's, not a command of
  its own: it is folded into the outer lease, whose evidence counts it and
  whose interrupt reaches its process groups. One bounded run of `scripts/check`
  on SAPI-128 opened 200 leases, each on the default threshold, and the first
  alerts named exited git children of the wrapper (SYRD-840). Each look records
  the folded sessions on the outer lease by identity (`folded` in its evidence),
  and keeps those still running. So when the outer command dies and a folded
  session runs on, reparented out of the pane's tree, the lease stays open and
  its interrupt still reaches that session, until nothing it holds is left.

The pane's text is never read. Never fatal: a failure is logged, and the pass
goes on.
"""

from __future__ import annotations

import contextlib
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from psycopg.types.json import Jsonb

from . import background_child, claude_background_session as cbs, execution_lease as lease, notice_limits, ticket_test_time

#: How long a session runs before it is recorded at all: a short command can reach no deadline.
MIN_AGE_SECONDS = 60.0
#: How often a recorded lease's evidence is refreshed.
OBSERVE_EVERY_SECONDS = 30.0
#: The wait between the steps of the Director's interrupt.
INTERRUPT_GRACE_SECONDS = 10.0
INTERRUPT_STEPS = (("requested", "int", signal.SIGINT), ("int", "term", signal.SIGTERM), ("term", "kill", signal.SIGKILL))
#: How often the interrupt watch looks, whatever the listener is doing; before a delivery it looks at most this often too.
INTERRUPT_LOOK_EVERY_SECONDS = 1.0
#: How long the end of a listen waits for the interrupt watch to finish the step it is in.
INTERRUPT_WATCH_JOIN_SECONDS = 30.0
PRUNE_EVERY_SECONDS = 3600.0
#: A hard deadline is the wrapper's to enforce; only a command still running this long after it means the wrapper failed.
HARD_SLACK_SECONDS = 60.0
#: SYRD-1274: wait up to this long for a sibling lease on the same (role, ticket) whose deadline is also within it,
#: so commands started seconds apart emit one combined notice. Isolated commands have zero delay.
COALESCE_WINDOW_SECONDS = 120.0


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else ("" if value is None else str(value))


def _one(conn: Any, sql: str, params: tuple = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return next(iter(row.values())) if isinstance(row, dict) else row[0]


def _rows(conn: Any, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    result = conn.execute(sql, params)
    names = [column.name for column in result.description] if result.description else []
    return [dict(row) if isinstance(row, dict) else dict(zip(names, row)) for row in result.fetchall()]


def _present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_execution_leases_present", None)
    if present is None:
        value = _one(conn, "SELECT to_regprocedure('ticket_board.observe_execution_lease(text, text, integer, integer, "
                           "bigint, timestamptz, text, text, timestamptz, timestamptz, text, boolean, jsonb)') IS NOT NULL")
        present = listener._execution_leases_present = value is True or value in ("t", b"t", 1)
    return present


def _declared_role_ticket(conn: Any, role: str, terminal: set[str], declared_ticket: str) -> str:
    """`declared_ticket` normalized if it is an open ticket currently assigned to `role`; "" otherwise."""
    declared = declared_ticket.strip().upper()
    if not declared:
        return ""
    found = _one(conn, "SELECT id FROM ticket_board.tickets WHERE id = %s AND assignee = %s "
                       "AND NOT (state = ANY(%s::text[]))", (declared, role, sorted(terminal)))
    return _text(found)


def role_ticket(conn: Any, role: str, terminal: set[str], holder: background_child.Holder | None = None,
                *, declared_ticket: str = "") -> str:
    """The ticket of the role's that a command under its pane is for, or, with no command given, the role's active work;
    "" when that is not known.

    The role's open ticket declared by `switchyard-bounded --ticket`, or whose worktree the command runs in or names;
    else the role's active ticket. A ticket the role submitted keeps its serial slot while it is in review, and is not
    the role's work any more (SYRD-1120): only a command that was already running when it left is that ticket's. A later
    one, or a command under a role with no serial slot (SYRD-1234), is for the one open ticket the role had by then;
    with several, nothing says which.
    """
    own = [(_text(row["id"]), _epoch(row["assigned_at"]) if row["assigned_at"] is not None else 0.0) for row in _rows(
        conn, "SELECT t.id, ns.current_assignment_at AS assigned_at FROM ticket_board.tickets t LEFT JOIN "
              "ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id WHERE t.assignee = %s "
              "AND NOT (t.state = ANY(%s::text[])) ORDER BY t.updated_at DESC", (role, sorted(terminal)))]
    mine = {ticket for ticket, _ in own}
    declared = declared_ticket.strip().upper()
    if declared and declared in mine:
        return declared
    named = next((ticket for ticket in holder.candidate_tickets() if ticket in mine), "") if holder else ""
    if named:
        return named
    active = _text(_one(conn, "SELECT active_ticket FROM ticket_board.serial_queue() WHERE implementer = %s "
                              "AND active_ticket <> '' LIMIT 1", (role,)))
    if active and (active in mine or (holder and holder.started_at < _left_at(conn, role, active))):
        return active
    had = [ticket for ticket, assigned in own if holder is None or assigned <= holder.started_at]
    return had[0] if len(had) == 1 else ""


def leased_tickets(conn: Any, role: str, holders: list[background_child.Holder], table: list, proc_root: Path,
                   pane_pid: int) -> dict[str, str]:
    """The ticket of the lease each of `role`'s commands is under, by holder key: "" where that lease names none, and
    absent for a command under no lease. A session folded into a lease is under it (SYRD-840), whether the lease's last
    look recorded it or it was started from inside one since."""
    rows = _rows(conn, "SELECT child, ticket_id, pid, start_ticks, evidence, ended_at FROM ticket_board.execution_leases "
                       "WHERE role = %s AND (ended_at IS NULL OR child = ANY(%s::text[]))",
                 (role, [holder.key for holder in holders]))
    own = {_text(row["child"]): _text(row["ticket_id"]) for row in rows}
    held = {session: _text(row["ticket_id"]) for row in rows if row["ended_at"] is None
            for session in lease_sessions(row, table, proc_root)}
    parent_of, session_of = {int(row[0]): int(row[1]) for row in table}, {int(row[0]): int(row[3]) for row in table
                                                                           if len(row) > 3}
    found = {}
    for holder in holders:
        session = holder.session if holder.session in held else _outer(holder, set(held), parent_of, session_of, pane_pid)
        if holder.key in own:
            found[holder.key] = own[holder.key]
        elif session in held:
            found[holder.key] = held[session]
    return found


def _left_at(conn: Any, role: str, ticket: str) -> float:
    """When the ticket left the role: the first notice traced for it after the last one that found it with the role. Its
    present assignment, which can only be later, when the trace does not say."""
    left = _one(conn, "SELECT coalesce((SELECT min(gone.ts) FROM ticket_board.notification_trace gone "
                      "WHERE gone.ticket_id = ns.ticket_id AND gone.ts > (SELECT max(had.ts) FROM ticket_board.notification_trace had "
                      "WHERE had.ticket_id = ns.ticket_id AND had.ticket_assignee_at_event = %s)), ns.current_assignment_at) "
                      "FROM ticket_board.ticket_notification_state ns WHERE ns.ticket_id = %s", (role, ticket))
    return _epoch(left) if left is not None else 0.0


def still_role_work(conn: Any, role: str, ticket: str, terminal: set[str]) -> tuple[bool, dict[str, str]]:
    """Whether `ticket` is still `role`'s, and the ticket as the board has it. As `background_child.lapsed` reads it: a
    ticket the role still has is its work, also while another one is active (SYRD-1120)."""
    rows = _rows(conn, "SELECT id, state, assignee FROM ticket_board.tickets WHERE id = %s", (ticket,))
    if not rows:
        return False, {"id": ticket, "state": "gone", "assignee": ""}
    found = {key: _text(rows[0][key]) for key in ("id", "state", "assignee")}
    return not background_child.lapsed(found, role, terminal), found


def _anchor(conn: Any, role: str, ticket: str, terminal: set[str]) -> str:
    """The ticket a notice about this lease hangs on: its own, else the role's work, else its last hand-over."""
    return ticket or role_ticket(conn, role, terminal) or _text(_one(
        conn, "SELECT ticket_id FROM ticket_board.notification_trace WHERE target_role = %s AND kind = 'transition' "
              "AND event = 'send' AND ticket_id IS NOT NULL ORDER BY id DESC LIMIT 1", (role,)))


def _io(proc_root: Path, pid: int) -> tuple[int, int]:
    read = write = 0
    try:
        for line in (proc_root / str(pid) / "io").read_text().splitlines():
            name, _, value = line.partition(":")
            if name == "rchar":
                read = int(value)
            elif name == "wchar":
                write = int(value)
    except (OSError, ValueError):
        pass
    return read, write


def family(table: list, session: int) -> set[int]:
    """A session's members and every descendant they started, whatever session it went on to start (SYRD-840)."""
    found = {int(row[0]) for row in table if len(row) > 3 and int(row[3]) == session}
    children: dict[int, list[int]] = {}
    for row in table:
        children.setdefault(int(row[1]), []).append(int(row[0]))
    frontier = list(found)
    while frontier:
        for child in children.get(frontier.pop(), ()):
            if child not in found:
                found.add(child)
                frontier.append(child)
    return found


def _outer(holder: background_child.Holder, sessions: set[int], parent_of: dict[int, int], session_of: dict[int, int],
           pane_pid: int) -> int:
    """The outermost other leased session under the pane the holder was started from inside, whose command it is; 0
    when it was started from none."""
    pid, seen, outer = parent_of.get(holder.pid, 0), set(), 0
    while pid > 1 and pid != pane_pid and pid not in seen:
        seen.add(pid)
        if session_of.get(pid, holder.session) != holder.session and session_of.get(pid) in sessions:
            outer = session_of[pid]
        pid = parent_of.get(pid, 0)
    return outer


def folded(row: dict[str, Any] | None) -> list[tuple[int, int]]:
    """The sessions folded into a lease, by identity (number, leader's start tick or 0), as its last look recorded.

    A folded session is remembered, not worked out again from the ppid chain: one whose outer command dies is
    reparented out of the pane's tree, and would otherwise leave the lease system altogether (SYRD-840).
    """
    points = [point for point in (row or {}).get("evidence") or [] if isinstance(point, dict)]
    found = []
    for item in (points[-1].get("folded") or []) if points else []:
        try:
            found.append((int(item[0]), int(item[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return found


def _identity(session: int, table: list, proc_root: Path) -> tuple[int, int]:
    """A session to remember: its number, and its leader's start tick while the leader still leads it (else 0)."""
    leader = next((row for row in table if int(row[0]) == session), None)
    leads = leader is not None and len(leader) > 3 and int(leader[3]) == session and not _exited(proc_root, session)
    return session, (lease.start_ticks(session, proc_root) if leads else 0)


def lease_sessions(row: dict[str, Any], table: list, proc_root: Path) -> list[int]:
    """Every session still running of what a lease holds: its own, then each folded into it (SYRD-840)."""
    own = lease_session(row, table, proc_root)
    kept = [session for number, ticks in folded(row)
            if (session := lease_session({"pid": number, "start_ticks": ticks}, table, proc_root)) is not None]
    return ([own] if own is not None else []) + [session for session in kept if session != own]


def _ended(holder: background_child.Holder, table: list, proc_root: Path) -> bool:
    """Whether every member of the holder's session has exited and only waits to be reaped (SYRD-840)."""
    return all(_exited(proc_root, int(row[0])) for row in table if len(row) > 3 and int(row[3]) == holder.session)


def evidence(table: list, session: int, proc_root: Path, now: float) -> dict[str, Any]:
    """One look at a session: its members and what they started, their CPU ticks, bytes read and written."""
    kin = family(table, session)
    members = [row for row in table if int(row[0]) in kin]
    io = [_io(proc_root, int(row[0])) for row in members]
    return {"at": round(now, 1), "members": len(members), "cpu_ticks": sum(int(row[2]) for row in members),
            "read_bytes": sum(r for r, _ in io), "written_bytes": sum(w for _, w in io)}


def describe_evidence(points: list) -> str:
    points = [point for point in points if isinstance(point, dict)][-3:]
    if len(points) < 2:
        return "one look only"
    first, last = points[0], points[-1]
    span = max(1, int(float(last["at"]) - float(first["at"])))
    return (f"over the last {span} s: {int(last['cpu_ticks']) - int(first['cpu_ticks'])} CPU ticks, "
            f"{int(last['read_bytes']) - int(first['read_bytes'])} bytes read, "
            f"{int(last['written_bytes']) - int(first['written_bytes'])} bytes written, "
            f"{last['members']} processes (evidence only: silence is not a hang, output is not progress)")


def _when(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(epoch))


def _batch_alert_present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_execution_lease_batch_alert_present", None)
    if present is None:
        try:
            value = _one(
                conn,
                "SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'ticket_board' AND p.proname = %s)",
                ("note_execution_lease_alerts",),
            )
        except Exception:
            value = False
        present = listener._execution_lease_batch_alert_present = value is True or value in ("t", b"t", 1)
    return present


def _actions(lease_id: int, role: str) -> str:
    return (f"Nothing was stopped. Inspect it: `ticket-board-read leases --role {role}`; extend it: "
            f"`ticket-board-write extend-lease {lease_id} --minutes 30 --reason-file PATH`; interrupt only it: "
            f"`ticket-board-write interrupt-lease {lease_id} --reason-file PATH`; or leave it running")


def _epoch(value: Any) -> float:
    if hasattr(value, "timestamp"):
        return float(value.timestamp())
    from datetime import datetime

    return datetime.fromisoformat(_text(value)).timestamp()


def run(listener: Any, conn: Any) -> int:
    """One pass; returns how many alerts the Director was newly sent."""
    gate = getattr(listener.activity_gate, "__self__", None)
    if gate is None or not hasattr(gate, "_child_work_sample") or not getattr(gate, "role_targets", None):
        return 0
    told = 0
    try:
        if not _present(listener, conn):
            return 0
        from . import notify_listener as nl

        now = time.time()
        terminal = listener.activity_hold._terminal_states()
        # Pass-scoped process table (SYRD-1263): once-per-pass lease observation; a process starting or ending
        # mid-pass is seen on the next pass. `carry_out_interrupts` / `interrupt_watch` keeps a fresh read.
        table_fn = getattr(gate, "pass_process_table", gate.process_table_reader)
        table = list(table_fn())
        proc_root = Path(gate.proc_root)
        directory = lease.lease_dir(Path(gate.state_store.state_dir))
        observe_seconds = notice_limits.lease_observe_seconds(conn)
        seen_at: dict[str, float] = listener.__dict__.setdefault("_execution_lease_seen", {})
        for role, target in sorted(gate.role_targets.items()):
            if role == "director":
                continue
            pane_pid = gate._pane_pid(target)
            if pane_pid is None:
                continue  # cannot tell what is gone from a pane we cannot see
            told += _role_pass(listener, conn, gate, nl, role, target, pane_pid, table, proc_root, directory, terminal,
                               observe_seconds, seen_at, now)
        if now - getattr(listener, "_execution_leases_pruned", 0.0) > PRUNE_EVERY_SECONDS:
            _one(conn, "SELECT ticket_board.prune_execution_leases()")
            listener._execution_leases_pruned = now
    except Exception as exc:  # The watch is never worth a pass.
        listener.logger.warning("Execution lease pass failed: %s", exc)
    return told


def commands_under(gate: Any, table: list, pane_pid: int,
                   proc_root: Path) -> tuple[dict[str, background_child.Holder], dict[int, set[int]]]:
    """The commands running under a pane, by holder key: sessions of their own, less what the provider started as it
    started up, what has exited, and Claude's background-session daemon. With them, the sessions started from inside
    each, by its session: they are that command's (SYRD-840)."""
    from . import notify_listener as nl

    sample = nl.descendant_work_sample(pane_pid, table)
    provider_started = next((float(row[4]) for row in table if int(row[0]) == pane_pid and len(row) > 4), 0.0)
    furniture_until = provider_started + gate.LAUNCHER_SEED_SETTLE_SECONDS
    holders = {holder.key: holder for holder in background_child.describe(sample, sample.detached, (), proc_root=proc_root)
               if holder.detached and holder.pgid > 0 and holder.started_at > furniture_until}
    daemon_roots, _ = cbs.partition_detached(sample, table=table, proc_root=proc_root)
    daemon_root_set = set(daemon_roots)
    holders = {key: holder for key, holder in holders.items()
               if not _ended(holder, table, proc_root) and holder.pid not in daemon_root_set
               and not cbs.is_daemon_or_helper_argv(holder.argv)}
    sessions = {holder.session for holder in holders.values()}
    parent_of, session_of = {int(row[0]): int(row[1]) for row in table}, {int(row[0]): int(row[3]) for row in table
                                                                           if len(row) > 3}
    outer_of = {key: _outer(holder, sessions, parent_of, session_of, pane_pid) for key, holder in holders.items()}
    nested: dict[int, set[int]] = {}
    for key, outer in outer_of.items():
        if outer:
            nested.setdefault(outer, set()).add(holders[key].session)
    return {key: holder for key, holder in holders.items() if not outer_of[key]}, nested


def _role_pass(listener: Any, conn: Any, gate: Any, nl: Any, role: str, target: str, pane_pid: int, table: list,
               proc_root: Path, directory: Path, terminal: set[str], observe_seconds: float,
               seen_at: dict[str, float], now: float) -> int:
    holders, nested = commands_under(gate, table, pane_pid, proc_root)
    state = gate.state_store.read(target)
    turn = getattr(state, "turn_started_at", None) if state is not None else None
    open_leases = {_text(row["child"]): row for row in _rows(
        conn, "SELECT * FROM ticket_board.execution_leases WHERE role = %s AND ended_at IS NULL", (role,))}
    told = 0
    expired_groups: dict[str, list[tuple[dict[str, Any], background_child.Holder, float]]] = {}
    upcoming_by_anchor: dict[str, list[float]] = {}
    for key, holder in holders.items():
        ticks = lease.start_ticks(holder.pid, proc_root)
        declared = lease.declaration(directory, holder.session, ticks, now=now) if ticks else None
        if declared and declared.get("wait") and not declared.get("hard"):
            wait_alive = (float(declared.get("deadline") or 0.0) > now
                          and ticket_test_time._declared_alive(declared, proc_root))
            is_waiting = wait_alive
            if not wait_alive:
                # SYRD-1274: a dead or expired wait declaration must not silence the lease.
                declared = None
        else:
            is_waiting = False
        row = open_leases.get(key)
        if row is None and declared is None and now - holder.started_at < MIN_AGE_SECONDS:
            continue
        first_look = row is None
        recorded = folded(row)
        fold = [(number, ticks) for number, ticks in recorded
                if lease_session({"pid": number, "start_ticks": ticks}, table, proc_root) is not None]
        fold += [_identity(number, table, proc_root)
                 for number in sorted(nested.get(holder.session, set()) - {number for number, _ in fold})]
        wait_changed = row is not None and (is_waiting != (row.get("waiting_since") is not None))
        if (row is None or now - seen_at.get(f"{role}:{key}", 0.0) >= OBSERVE_EVERY_SECONDS or declared is not None
                or fold != recorded or wait_changed):
            declared_ticket = declared["ticket"] if declared else ""
            if first_look:
                ticket = role_ticket(conn, role, terminal, holder, declared_ticket=declared_ticket)
            elif not _text(row.get("ticket_id")) and declared_ticket:
                # SYRD-1234: a late --ticket declaration fills in a lease that had no ticket; once set, it stays.
                ticket = _declared_role_ticket(conn, role, terminal, declared_ticket)
            else:
                ticket = ""  # the board keeps the one it has
            soft_wait = is_waiting and not bool(declared and declared["hard"])
            deadline = (holder.started_at + observe_seconds if (declared is None or soft_wait) else declared["deadline"])
            source = "default" if (declared is None or soft_wait) else declared["source"]
            ev = evidence(table, holder.session, proc_root, now)
            if fold:
                ev["folded"] = [list(item) for item in fold]
            if is_waiting:
                ev["waiting"] = True
            observed = _one(conn, "SELECT ticket_board.observe_execution_lease(%s, %s, %s, %s, %s, to_timestamp(%s), %s, "
                                  "%s, to_timestamp(%s), to_timestamp(%s), %s, %s, %s)",
                            (role, key, holder.pid, holder.pgid, ticks, holder.started_at, holder.summary,
                             ticket or None, turn, deadline, source,
                             bool(declared and declared["hard"]), Jsonb(ev)))
            row = observed if isinstance(observed, dict) else row
            seen_at[f"{role}:{key}"] = now
            if declared is not None and row is not None:
                ticket_test_time.record(listener, conn, int(row["id"]), declared, proc_root=proc_root)  # SYRD-1127
        if row is None:
            continue
        outcome = _decide(conn, row, holder, role, turn, terminal, directory, table, proc_root, now,
                          first_look=first_look, waiting=is_waiting)
        if outcome is None:
            continue
        kind, payload = outcome
        if kind == "stale_sent":
            told += 1
        elif kind == "expired":
            anchor, eff_deadline = payload
            expired_groups.setdefault(anchor, []).append((row, holder, eff_deadline))
        elif kind == "upcoming":
            anchor, eff_deadline = payload
            upcoming_by_anchor.setdefault(anchor, []).append(eff_deadline)
    window = min(COALESCE_WINDOW_SECONDS, observe_seconds / 10.0)
    for anchor, items in expired_groups.items():
        earliest = min(eff for _, _, eff in items)
        siblings_soon = [eff for eff in upcoming_by_anchor.get(anchor, ()) if eff <= now + window]
        if siblings_soon and now - earliest < window:
            continue  # hold off briefly so sibling commands on this (role, ticket) coalesce into one notice
        told += _emit_expired(listener, conn, role, anchor, items, observe_seconds, now)
    for key, row in open_leases.items():
        # SYRD-1024: a legacy open lease on Claude's own background-session daemon is not ticket work; end it cleanly
        # so it neither invites interrupt-lease nor blocks restart-role.
        if key not in holders and not row.get("interrupt") and _is_runtime_daemon_lease(row, table, proc_root):
            _one(conn, "SELECT ticket_board.end_execution_lease(%s, 'exited', %s)",
                 (row["id"], "runtime's own background-session daemon (not ticket work)"))
            seen_at.pop(f"{role}:{key}", None)
            continue
        # Not under the pane is not gone: an interrupt is carried out, and a lease ended, by its own identity (SYRD-740).
        if key not in holders and not row.get("interrupt") and not lease_sessions(row, table, proc_root):
            _one(conn, "SELECT ticket_board.end_execution_lease(%s, 'exited', %s)", (row["id"], "the process exited"))
            seen_at.pop(f"{role}:{key}", None)
    return told


def _decide(conn: Any, row: dict[str, Any], holder: background_child.Holder, role: str, turn: float | None,
            terminal: set[str], directory: Path, table: list, proc_root: Path, now: float, *,
            first_look: bool = False, waiting: bool = False) -> tuple[str, Any] | None:
    lease_id = int(row["id"])
    if row.get("interrupt"):
        return None  # carry_out_interrupts' (SYRD-740)
    ticket = _text(row.get("ticket_id"))
    if ticket and not first_look and _text(row.get("state")) != "stale":
        current, found = still_role_work(conn, role, ticket, terminal)
        if not current:
            owner = found["assignee"] or "unassigned"
            what = (f"lease {lease_id}: pid {holder.pid} (process group {holder.pgid}), started "
                    f"{_when(holder.started_at)} for {ticket}, which is now {found['state']} "
                    f"({'unassigned' if owner == 'unassigned' else 'assigned to ' + owner}): `{_text(row['command'])}`"
                    f"{' in ' + holder.cwd if holder.cwd else ''}. It no longer holds {role}'s later work. "
                    f"Nothing was stopped. To end only it: `ticket-board-write interrupt-lease {lease_id} --reason-file PATH`")
            if _one(conn, "SELECT ticket_board.note_execution_lease_alert(%s, 'stale', %s, %s)", (lease_id, ticket, what)):
                return ("stale_sent", None)
            return None
    if turn is not None and row.get("turn_started_at") is not None and abs(_epoch(row["turn_started_at"]) - turn) > 0.001:
        _one(conn, "SELECT ticket_board.note_execution_lease_turn(%s, to_timestamp(%s))", (lease_id, turn))
    if _text(row.get("state")) == "stale":
        return None
    if (waiting or row.get("waiting_since") is not None) and not row.get("hard"):
        return None  # SYRD-1274: waiting in a project queue does not count as running
    if row.get("alerted_deadline") is not None and abs(_epoch(row["alerted_deadline"]) - _epoch(row["deadline"])) < 0.001:
        return None  # already told for this deadline
    deadline = _epoch(row["deadline"])
    if not row.get("hard"):  # SYRD-756: an observation deadline does not run while work is paused; a hard one is the wrapper's
        from . import work_pause

        deadline += work_pause.paused_seconds(conn, holder.started_at)
    anchor = _anchor(conn, role, ticket, terminal)
    if not anchor:
        return None
    threshold = deadline + (HARD_SLACK_SECONDS if row.get("hard") else 0.0)
    if now < threshold:
        return ("upcoming", (anchor, threshold))
    return ("expired", (anchor, deadline))


def _single_what(row: dict[str, Any], holder: background_child.Holder, role: str, deadline: float,
                 observe_seconds: float, now: float) -> str:
    lease_id = int(row["id"])
    ticket = _text(row.get("ticket_id"))
    waited = float(row.get("waited_seconds") or 0)
    wait_part = f" (excluding {background_child._elapsed(waited)} waited)" if waited >= 1 else ""
    src_key = _text(row["deadline_source"])
    limit_prefix = (f"limit {notice_limits.format_duration(observe_seconds)} "
                    f"(`ticket-board-write set-notice-limits --lease <dur>`). "
                    if src_key == "default" else "")
    source = {
        "default": "the default observation threshold",
        "declared": "a budget it declared",
        "hard": "its own hard deadline",
        "extended": "the Director's extension",
    }.get(src_key, "")
    return (f"{limit_prefix}lease {lease_id}{' on ' + ticket if ticket else ''}: pid {holder.pid} (process group {holder.pgid}), running "
            f"{background_child._elapsed(max(0.0, now - holder.started_at - waited))}{wait_part} since "
            f"{_when(holder.started_at)}, past {source} at {_when(deadline)}: `{_text(row['command'])}`"
            f"{' in ' + holder.cwd if holder.cwd else ''}. Activity {describe_evidence(list(row.get('evidence') or []))}. "
            f"{_actions(lease_id, role)}")


def _emit_expired(listener: Any, conn: Any, role: str, anchor: str,
                  items: list[tuple[dict[str, Any], background_child.Holder, float]],
                  observe_seconds: float, now: float) -> int:
    if len(items) == 1 or not _batch_alert_present(listener, conn):
        sent = 0
        for row, holder, deadline in items:
            what = _single_what(row, holder, role, deadline, observe_seconds, now)
            sent += int(bool(_one(conn, "SELECT ticket_board.note_execution_lease_alert(%s, 'expired', %s, %s)",
                                  (int(row["id"]), anchor, what))))
        return sent
    items = sorted(items, key=lambda entry: int(entry[0]["id"]))
    ids = [int(row["id"]) for row, _, _ in items]
    parts = [
        f"lease {int(row['id'])} (pid {holder.pid} (process group {holder.pgid}), "
        f"{background_child._elapsed(max(0.0, now - holder.started_at - float(row.get('waited_seconds') or 0)))}, "
        f"`{_text(row['command'])}`)"
        for row, holder, _ in items
    ]
    ticket_label = f" on {anchor}" if anchor else ""
    has_default = any(_text(row["deadline_source"]) == "default" for row, _, _ in items)
    all_default = all(_text(row["deadline_source"]) == "default" for row, _, _ in items)
    if all_default:
        limit_part = (f" (limit: {notice_limits.format_duration(observe_seconds)}; "
                      f"`ticket-board-write set-notice-limits --lease <dur>`)")
    elif has_default:
        limit_part = (f" (default limit: {notice_limits.format_duration(observe_seconds)}; "
                      f"`ticket-board-write set-notice-limits --lease <dur>`)")
    else:
        limit_part = ""
    notice = (f"{role}'s {len(items)} commands{ticket_label} have run past their lease{limit_part}: "
              f"{'; '.join(parts)}. Nothing was stopped. Inspect them: `ticket-board-read leases --role {role}`; "
              f"extend one: `ticket-board-write extend-lease <id> --minutes 30 --reason-file PATH`; interrupt one: "
              f"`ticket-board-write interrupt-lease <id> --reason-file PATH`; or leave them running.")
    return int(bool(_one(conn, "SELECT ticket_board.note_execution_lease_alerts(%s::bigint[], %s, %s)",
                         (ids, anchor, notice))))


def lease_session(row: dict[str, Any], table: list, proc_root: Path) -> int | None:
    """The session a lease's process still runs in, by the lease's own record, or None when nothing of it is left.

    Its leader, while it is still the process recorded (the same start tick). Once the leader is gone, the members
    that still carry its number as their session: the kernel does not reuse the number while they live. A process
    that now has the leader's number with another start tick is another process, and nothing is left of the lease's.
    One that has exited and waits to be reaped counts as gone: its parent, not the lease, has to answer for it.
    """
    pid = int(row["pid"])
    leader = next((entry for entry in table if int(entry[0]) == pid), None)
    if leader is not None and not _exited(proc_root, pid):
        if len(leader) > 3 and lease.start_ticks(pid, proc_root) == int(row["start_ticks"]):
            return int(leader[3])
        return None
    return pid if any(len(entry) > 3 and int(entry[3]) == pid and not _exited(proc_root, int(entry[0]))
                      for entry in table) else None


def _exited(proc_root: Path, pid: int) -> bool:
    """Whether `pid` has exited and is only waiting to be reaped: a zombie runs nothing, and can be sent nothing."""
    try:
        stat = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return stat[stat.rfind(")") + 2:stat.rfind(")") + 3] in ("Z", "X")


def carry_out_interrupts(listener: Any, conn: Any) -> int:
    """Carry each requested interrupt one step further, from the lease's own record; returns how many moved on.

    Called every second by `interrupt_watch`, whatever pass the listener is in, and before every delivery, at most
    once a second and by one thread at a time, so a request is acted on within moments however long a pass takes,
    and whether or not the command is still found under its role's pane (SYRD-740). Never fatal.
    """
    gate = getattr(listener.activity_gate, "__self__", None)
    if gate is None or not hasattr(gate, "process_table_reader"):
        return 0
    one_at_a_time = listener.__dict__.setdefault("_execution_interrupts_lock", threading.Lock())
    if not one_at_a_time.acquire(blocking=False):
        return 0  # the other thread is carrying them out now
    now = time.time()
    moved = 0
    try:
        if now - listener.__dict__.get("_execution_interrupts_looked", 0.0) < INTERRUPT_LOOK_EVERY_SECONDS:
            return 0
        listener._execution_interrupts_looked = now
        if not _present(listener, conn):
            return 0
        rows = _rows(conn, "SELECT * FROM ticket_board.execution_leases WHERE ended_at IS NULL AND interrupt IS NOT NULL "
                           "ORDER BY id")
        if not rows:
            return 0
        terminal = listener.activity_hold._terminal_states()
        table = list(gate.process_table_reader())
        proc_root = Path(gate.proc_root)
        directory = lease.lease_dir(Path(gate.state_store.state_dir))
        for row in rows:
            moved += _step_interrupt(conn, row, _text(row["role"]), terminal, directory, table, proc_root, now)
    except Exception as exc:  # The watch is never worth a pass.
        listener.logger.warning("Execution lease interrupt failed: %s", exc)
    finally:
        one_at_a_time.release()
    return moved


@contextlib.contextmanager
def interrupt_watch(listener: Any) -> Iterator[threading.Thread | None]:
    """While the listener listens, carry out requested interrupts every second, on a thread and connection of their own.

    An interrupt carried out only between the listener's passes waits for every producer pass, and on MEFP an iteration
    took 90 to 120 seconds (SYRD-740). This watch does not wait for any of them. It needs the listener's real activity
    gate, as `carry_out_interrupts` does; without one there is nothing to watch, and no thread is started.
    """
    gate = getattr(listener.activity_gate, "__self__", None)
    if gate is None or not hasattr(gate, "process_table_reader"):
        yield None
        return
    done = threading.Event()

    def close(conn: Any) -> None:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def watch() -> None:
        conn = None
        try:
            while not done.is_set() and not listener.stop_event.is_set():
                try:
                    if conn is None or getattr(conn, "closed", False) or getattr(conn, "broken", False):
                        close(conn)
                        conn = None
                        conn = listener.connector(listener.conninfo, **listener._connector_kwargs())
                    carry_out_interrupts(listener, conn)
                except Exception as exc:  # A lost connection is opened again at the next look.
                    listener.logger.warning("Execution lease interrupt watch failed: %s", exc)
                    close(conn)
                    conn = None
                done.wait(INTERRUPT_LOOK_EVERY_SECONDS)
        finally:
            close(conn)

    thread = threading.Thread(target=watch, name="ticket-board-execution-interrupts", daemon=True)
    thread.start()
    try:
        yield thread
    finally:
        done.set()
        thread.join(INTERRUPT_WATCH_JOIN_SECONDS)


def _session_groups(table: list, session: int, proc_root: Path) -> set[int]:
    """The process groups of the session and of what it started: a folded session is the command's too (SYRD-840)."""
    return {background_child._process_group(proc_root, pid) for pid in family(table, session)} - {0}


def _is_runtime_daemon_lease(row: dict[str, Any], table: list, proc_root: Path) -> bool:
    """Whether `row` names or points to Claude Code's own background-session daemon (SYRD-1024)."""
    if cbs.is_daemon_command(_text(row.get("command"))):
        return True
    for sid in lease_sessions(row, table, proc_root):
        for pid in family(table, sid):
            if cbs.is_live_daemon_or_helper_pid(pid, proc_root=proc_root):
                return True
    return False


def _step_interrupt(conn: Any, row: dict[str, Any], role: str, terminal: set[str], directory: Path, table: list,
                    proc_root: Path, now: float) -> int:
    interrupt = dict(row["interrupt"])
    stage = _text(interrupt.get("stage"))
    if _is_runtime_daemon_lease(row, table, proc_root):
        # SYRD-1024 defense in depth: never signal Claude Code's own background-session daemon, even if an interrupt
        # was queued before the SQL guard or via a redacted command string.
        _one(conn, "SELECT ticket_board.record_execution_lease_interrupt(%s, 'done', %s, NULL, NULL)",
             (row["id"], "refused: process is Claude Code's own background-session daemon (use switchyard restart-role)"))
        return 1
    session = lease_session(row, table, proc_root)
    groups = {group for each in lease_sessions(row, table, proc_root) for group in _session_groups(table, each, proc_root)}
    if not groups:
        _finish_interrupt(conn, row, role, terminal,
                          "its leader was gone before any signal" if stage == "requested" else "it ended")
        return 1
    if stage != "requested" and now - _epoch(interrupt.get("stage_at")) < INTERRUPT_GRACE_SECONDS:
        return 0
    step = next(((after, sig) for before, after, sig in INTERRUPT_STEPS if before == stage), None)
    if step is None:
        return 0  # SIGKILL was sent; the lease ends when the session is gone
    if stage == "requested" and session is not None:
        lease.mark_interrupt(directory, session, int(row["start_ticks"]),
                             actor=_text(interrupt.get("requested_by")) or "Director", reason=_text(interrupt.get("reason")))
    after, sig = step
    for pgid in groups:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    _one(conn, "SELECT ticket_board.record_execution_lease_interrupt(%s, %s, %s, NULL, NULL)",
         (row["id"], after, signal.Signals(sig).name))
    return 1


def _finish_interrupt(conn: Any, row: dict[str, Any], role: str, terminal: set[str], how: str) -> None:
    interrupt = dict(row.get("interrupt") or {})
    sent = {"requested": "no signal", "int": "SIGINT", "term": "SIGINT, then SIGTERM",
            "kill": "SIGINT, SIGTERM, then SIGKILL"}.get(_text(interrupt.get("stage")), "")
    by = _text(interrupt.get("requested_by")) or "Director"
    notice = (f"Your command `{_text(row['command'])}` (pid {row['pid']}, process group {row['pgid']}) was interrupted by "
              f"the {by}: {_text(interrupt.get('reason'))}. It was sent {sent}, and {how}. Nothing else was touched.")
    _one(conn, "SELECT ticket_board.record_execution_lease_interrupt(%s, 'done', %s, %s, %s)",
         (row["id"], f"{sent}; {how}", _anchor(conn, role, _text(row.get("ticket_id")), terminal) or None, notice))
