"""Failure-hold, recovery wake-up, and Director alert helpers for complexity model switches (SYRD-1036).

Separated from `complexity_session` so both modules stay concise and easy to audit:
* Formats Director alerts with `--while-holding <ticket>` so `switchyard restart-role` succeeds
  in the exact held-ticket failure state (G3).
* Tracks failed switches per `(ticket_id, role)` so the listener stops retrying after a failed
  relaunch instead of hammering the lifecycle lock every 2 s (G2).
* Detects when Director recovery (`switchyard restart-role`) registers a new live process, wakes
  the held notification immediately, and lets the ticket run on the restarted configured model
  without re-triggering the exact failing switch (G3).
"""

from __future__ import annotations

import os
from typing import Any, Callable, Mapping

from . import provider_fallback, switch_outcome


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray, memoryview)) else str(value)


def project_name(session_clear: Any = None, environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    listener_obj = getattr(getattr(session_clear, "refresh_workflow", None), "__self__", None)
    return str(
        getattr(session_clear, "project", "")
        or getattr(listener_obj, "project", "")
        or env.get("TICKET_BOARD_PROJECT")
        or ""
    ).strip()


def backoff_seconds(ledger: Any, attempts: int) -> float:
    fn = getattr(ledger, "backoff_seconds", None)
    if callable(fn):
        return float(fn(attempts))
    return float(min(60.0, 5.0 * (2 ** max(int(attempts) - 1, 0))))


def registered_proc_key(gate: Any, role: str) -> tuple[int, int] | None:
    identity = getattr(gate, "role_identities", {}).get(role) if gate is not None else None
    if identity is None:
        return None
    return int(identity.pid), int(getattr(identity, "start_time", 0) or 0)


def db_registered_proc_key(conn: Any, role: str) -> tuple[int, int] | None:
    try:
        row = conn.execute(
            "SELECT process_pid, process_start_time FROM ticket_board.role_runtime_assignments "
            "WHERE role = %s AND process_pid IS NOT NULL",
            (role,),
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    pid = row["process_pid"] if isinstance(row, dict) else row[0]
    started = row["process_start_time"] if isinstance(row, dict) else row[1]
    return (int(pid), int(started or 0)) if pid else None


def alert_relaunch_failure(
    session_clear: Any,
    conn: Any,
    *,
    ticket_id: str,
    role: str,
    runtime: str,
    from_model: str,
    configured_model: str,
    target_model: str,
    target_effort: str,
    status_val: str,
    detail: str,
    pane_killed: bool | None,
    replacement: str = "",
    from_runtime: str = "",
    starts_again: bool = False,
) -> None:
    project = project_name(session_clear)
    base_cmd = f"switchyard restart-role {project} {role}" if project else f"switchyard restart-role <project> {role}"
    held_ticket = "" if (status_val == "refused" and pane_killed is False) else (
        provider_fallback._reserved_ticket(conn, role) or ticket_id
    )
    cmd = f"{base_cmd} --while-holding {held_ticket}" if held_ticket else base_cmd
    if pane_killed is False and not replacement:
        stopped = f"The existing pane for {role} was left untouched."
    else:
        stopped = switch_outcome.describe(role, pane_killed, replacement)
    if starts_again:
        stopped = f"{stopped} {switch_outcome.starts_again(role)}"
    clean_detail = switch_outcome.short(detail) or f"status={status_val or 'unknown'}"
    eff = f" ({target_effort})" if target_effort else ""
    was = from_runtime or runtime
    cfg_desc = f"{was} / {configured_model or from_model or 'default'}"
    recovery = (
        f"Recover with `{cmd}`, which starts {role} on its configured model ({cfg_desc}) "
        f"and lets {ticket_id} run there without retrying this switch."
        if pane_killed is not False or replacement
        else f"The existing pane will run {ticket_id} on {was} / {from_model or 'default'}."
    )
    msg = (
        f"Complexity model switch {status_val or 'failed'} for {role} on {ticket_id} "
        f"(from {was} / {from_model or 'default'} to {runtime} / {target_model}{eff}): "
        f"{clean_detail}. {stopped} {recovery}"
    )
    episode = f"complexity:apply-model:{ticket_id}:{role}:{runtime}:{target_model}:{target_effort}:{status_val or 'failed'}"
    provider_fallback._alert_director_failure(session_clear, conn, role, episode, msg)


def check_recovered_panes(session_clear: Any, conn: Any) -> int:
    """Wake held notifications once Director recovery (`switchyard restart-role`) registers a new pane process (G3)."""
    failed_map: dict[tuple[str, str], dict[str, Any]] = session_clear.__dict__.get("_complexity_failed_switches") or {}
    woken = 0
    for (_ticket_id, role), hold in list(failed_map.items()):
        if hold.get("pane_killed") is False or hold.get("recovered"):
            continue
        db_proc = db_registered_proc_key(conn, role)
        if db_proc is not None and db_proc != hold.get("failed_proc"):
            refresh = getattr(session_clear, "refresh_workflow", None)
            if callable(refresh):
                try:
                    refresh(conn)
                except Exception:
                    pass
            hold["recovered"] = True
            nid = hold.get("notification_id")
            if nid is not None:
                try:
                    session_clear.ledger.requeue(conn, nid, 1, "complexity_pane_recovered", delay_seconds=0.0)
                except Exception:
                    pass
            woken += 1
    return woken


def _db_failed_same_target(conn: Any, ticket_id: str, role: str, target_model: str, level: int | None) -> bool:
    try:
        row = conn.execute(
            "SELECT applied, complexity, ignored_reason FROM ticket_board.ticket_complexity_applications "
            "WHERE ticket_id = %s AND role = %s ORDER BY id DESC LIMIT 1",
            (ticket_id, role),
        ).fetchone()
    except Exception:
        return False
    if row is None:
        return False
    applied = row["applied"] if isinstance(row, dict) else row[0]
    row_level = row["complexity"] if isinstance(row, dict) else row[1]
    reason = _text((row["ignored_reason"] if isinstance(row, dict) else row[2]) or "")
    return (not applied) and row_level == level and reason.startswith(f"could not switch to {target_model}")


def failure_hold_decision(
    session_clear: Any,
    conn: Any,
    ticket_id: str,
    target_role: str,
    plan: Mapping[str, Any],
    *,
    note_applied_fn: Callable[..., Any],
    notification_id: int | None = None,
) -> str | None:
    """Return `'wait'` (pane still dead), `'bypass'` (recovered/untouched: run without retrying switch), or `None`."""
    failed_map: dict[tuple[str, str], dict[str, Any]] = session_clear.__dict__.get("_complexity_failed_switches") or {}
    target_key = (plan["base_rt"], plan["target_model"], plan["target_effort"])
    hold = failed_map.get((ticket_id, target_role))
    if hold is not None:
        if (hold["runtime"], hold["model"], hold["effort"]) != target_key:
            failed_map.pop((ticket_id, target_role), None)
            return None
        if hold.get("pane_killed") is not False and not hold.get("recovered"):
            db_proc = db_registered_proc_key(conn, target_role)
            cur_proc = db_proc if db_proc is not None else registered_proc_key(session_clear.gate(), target_role)
            if cur_proc is not None and cur_proc != hold.get("failed_proc"):
                refresh = getattr(session_clear, "refresh_workflow", None)
                if callable(refresh):
                    try:
                        refresh(conn)
                    except Exception:
                        pass
                hold["recovered"] = True
                if notification_id is not None:
                    note_applied_fn(
                        conn, ticket_id=ticket_id, role=target_role, runtime=plan["base_rt"],
                        model=plan["cur_model"] or plan.get("base_model") or "", effort=plan["cur_effort"],
                        complexity=plan["level"], applied=False,
                        ignored_reason=(
                            f"could not switch to {plan['target_model']}; "
                            f"running on restarted configured model ({hold['detail']})"
                        ),
                        primary_family=plan["primary_family"],
                    )
                return "bypass"
            if notification_id is not None:
                hold["notification_id"] = notification_id
                hold["wait_count"] = int(hold.get("wait_count") or 1) + 1
                delay = backoff_seconds(session_clear.ledger, hold["wait_count"])
                session_clear.ledger.requeue(
                    conn, notification_id, hold["wait_count"],
                    f"complexity_switch_failed_waiting_recovery: {hold['detail'][:200]}", delay_seconds=delay,
                )
            return "wait"
        return "bypass"
    if registered_proc_key(session_clear.gate(), target_role) is not None and _db_failed_same_target(
        conn, ticket_id, target_role, plan["target_model"], plan["level"],
    ):
        return "bypass"
    return None
