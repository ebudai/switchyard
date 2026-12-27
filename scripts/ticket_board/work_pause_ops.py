"""The Director's pause switch, the board service's half (SYRD-756).

* `pause_work` sets the pause -- `drain` or `stop` -- or changes its mode, with a reason; `resume_work` ends it,
  with a reason only if one is given (SYRD-768). Either is the Director's or the User's: the database decides (`ticket_board.work_pause_actor`),
  as the server's role policy asks first (`OPERATOR_OR_CONTROL_OPERATIONS`). The User reaches them from the board
  page's switches.
* `status` is what `GET /api/work-pause` and `ticket-board-read pause` show: mode, who set it, why, since when, every
  change, what is held for whom, and what a stop did to each role; while a drain stands, whether it is still draining
  or drained and who is working, as the listener last saw it (`drain_watch`, SYRD-1179). Read-only.

The listener does the rest (`work_pause`).
"""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

LOGGER = logging.getLogger(__name__)

OPERATIONS = frozenset({"pause_work", "resume_work"})
MODES = ("drain", "stop")
PATH = "/api/work-pause"
#: Non-Director operations that hand a ticket in (submission, sign-off or kick-back): recorded for the 2-minute drain
#: check and answered with a pause notice while work is paused (SYRD-1225).
HANDIN_OPERATIONS = frozenset({
    "submit_to_audit", "submit_to_audit_without_commit", "submit_to_inspection", "implementer_kick_back",
    "audit_sign_off", "audit_kick_back", "audit_documentation_kick_back", "inspector_sign_off", "inspector_kick_back",
    "documentation_sign_off", "documentation_no_change", "documentation_kick_back", "research_sign_off",
    "research_kick_back", "research_hand_back", "submit_finding", "submit_finding_without_commit",
    "router_assign", "router_return", "complete_task",
})
NON_HANDIN_TRANSITIONS = frozenset({"start_work", "start_task", "release_draft"})
#: Director operations that route, assign or unblock work: told in the answer when work is paused, never refused.
DIRECTOR_WORK_OPERATIONS = frozenset({
    "route", "reassign", "force_move", "override_move", "release_draft", "start_research", "return_finding",
    "director_dat_kick_back", "finding_publication_kick_back", "recover_stalled_ticket", "restore_reopened",
    "release_external_blocker", "clear_awaiting_role",
})
DIRECTOR_NON_WORK_TRANSITIONS = frozenset({"defer", "cancel", "mark_done", "close_on_finding", "publish_finding"})


def _is_role_handin(operation: str, caller_role: str, cfg: dict[str, Any] | None) -> bool:
    if not caller_role or caller_role in ("director", "user"):
        return False
    if operation in HANDIN_OPERATIONS:
        return True
    if cfg and operation not in NON_HANDIN_TRANSITIONS:
        return any(tr.get("action") == operation and tr.get("primitive") in ("move", "approve", "return")
                   for tr in (cfg.get("transitions") or ()))
    return False


def _is_director_work_move(operation: str, payload: dict[str, Any], response: dict[str, Any], caller_role: str,
                           cfg: dict[str, Any] | None) -> bool:
    if caller_role != "director":
        return False
    if operation in DIRECTOR_WORK_OPERATIONS:
        return True
    if operation == "set_blockers":
        listed = payload.get("blocked_by", payload.get("ids", []))
        items = listed if isinstance(listed, list) else [listed]
        return not any(str(item or "").strip() for item in items)
    if operation == "set_manually_controlled":
        return not bool(payload.get("manually_controlled", payload.get("value", False)))
    if operation == "director_edit":
        patch = payload.get("patch") if isinstance(payload.get("patch"), dict) else {}
        return bool(set(patch) & {"state", "assignee", "blocked_by", "manually_controlled"})
    if operation == "create_ticket":
        ticket = response.get("ticket") if isinstance(response.get("ticket"), dict) else {}
        state, assignee = str(ticket.get("state") or ""), str(ticket.get("assignee") or "")
        return (state not in ("", "draft", "backlog", "analysis")) or (assignee not in ("", "unassigned", "director"))
    if cfg and operation not in DIRECTOR_NON_WORK_TRANSITIONS:
        return any(tr.get("action") == operation and tr.get("primitive") in ("move", "return")
                   for tr in (cfg.get("transitions") or ()))
    return False


def after_write(app: Any, operation: str, payload: dict[str, Any], response: dict[str, Any], *, caller_role: str,
                ticket_id: str | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record a non-Director role's hand-in, and attach a pause notice to the answer when work is paused (SYRD-1225)."""
    if not isinstance(response, dict) or not hasattr(app, "_pg_connect"):
        return response
    role = (caller_role or "").strip().lower()
    handin = _is_role_handin(operation, role, cfg)
    director_move = not handin and _is_director_work_move(operation, payload, response, role, cfg)
    if not handin and not director_move:
        return response
    ticket = response.get("ticket") if isinstance(response.get("ticket"), dict) else {}
    tid = str(ticket_id or ticket.get("id") or "").strip()
    pause = None
    try:
        with app._pg_connect() as conn:
            with conn.transaction():
                if handin and tid:
                    row = conn.execute(
                        "SELECT to_regprocedure('ticket_board.note_role_handin(text, text, text)') IS NOT NULL AS ok"
                    ).fetchone()
                    if row["ok"] if isinstance(row, dict) else row[0]:
                        conn.execute("SELECT ticket_board.note_role_handin(%s, %s, %s)", (role, tid, operation))
                has_pause = conn.execute(
                    "SELECT to_regprocedure('ticket_board.current_work_pause()') IS NOT NULL AS ok"
                ).fetchone()
                if has_pause["ok"] if isinstance(has_pause, dict) else has_pause[0]:
                    prow = conn.execute(
                        "SELECT to_jsonb(p) AS pause FROM ticket_board.work_pauses p WHERE p.ended_at IS NULL"
                    ).fetchone()
                    if prow is not None:
                        pause = prow["pause"] if isinstance(prow, dict) else prow[0]
    except Exception as exc:
        LOGGER.warning("work_pause_ops.after_write failed for %s (%s): %s", operation, role, exc)
        return response
    if not isinstance(pause, dict):
        return response
    mode, pid = pause.get("mode"), pause.get("id")
    if handin and mode in MODES:
        notice = f"WORK PAUSED ({mode}, pause {pid}): work is paused -- end this turn and start nothing new."
        return {**response, "work_pause_notice": notice}
    if director_move and mode in MODES:
        notice = (f"WORK PAUSED ({mode}, pause {pid}): work is paused -- notifications are held until resume "
                  "(ticket-board-read pause).")
        return {**response, "work_pause_notice": notice}
    return response


def run_action(handler: Any, operation: str, payload: dict[str, Any], ticket_id: str | None = None) -> None:
    """Wrap TicketBoardHandler.handle_ticket_action so send_json knows which write succeeded."""
    handler._active_action = (operation, payload, handler.caller_role(), ticket_id)
    try:
        handler.handle_ticket_action(operation, payload, ticket_id=ticket_id)
    finally:
        handler._active_action = None


def decorate_response(handler: Any, payload: dict[str, object], status: int) -> dict[str, object]:
    active = getattr(handler, "_active_action", None)
    if active is None or int(status) >= 400 or not isinstance(payload, dict):
        return payload
    operation, req_payload, caller, ticket_id = active
    cfg = getattr(handler.app, "workflow_configuration", lambda: None)()
    return after_write(handler.app, operation, req_payload, payload, caller_role=caller, ticket_id=ticket_id, cfg=cfg)


def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str,
            ticket_id: str | None = None) -> dict[str, Any]:
    if ticket_id is not None:
        raise ValueError(f"{operation} is the project's, not a ticket's")
    allowed = {"mode", "reason"} if operation == "pause_work" else {"reason"}
    if set(payload) - allowed:
        raise ValueError(f"{operation} takes {' and '.join(sorted(allowed))}")
    reason = payload.get("reason")
    if operation == "resume_work" and reason is None:
        reason = ""  # SYRD-768: a resume only puts things back; its reason is optional
    if not isinstance(reason, str) or (operation == "pause_work" and not reason.strip()):
        raise ValueError(f"{operation} needs a reason" if operation == "pause_work" else "a resume's reason is text")
    mode = payload.get("mode")
    if operation == "pause_work" and mode not in MODES:
        raise ValueError("pause_work needs a mode: drain (no notifications) or stop (interrupt running turns too)")
    with app._pg_connect() as conn:
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            if operation == "pause_work":
                row = conn.execute("SELECT ticket_board.pause_work(%s, %s) AS result", (mode, reason.strip())).fetchone()
            else:
                row = conn.execute("SELECT ticket_board.resume_work(%s) AS result", (reason.strip(),)).fetchone()
    return {"pause": _plain(row["result"] if isinstance(row, dict) else row[0])}


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value.isoformat() if isinstance(value, datetime) else value


def status(app: Any, _query: Any = None) -> dict[str, Any]:
    """The pause, read-only; "not paused" on a board older than it."""
    with app._pg_connect() as conn:
        present = conn.execute("SELECT to_regprocedure('ticket_board.work_pause_status()') IS NOT NULL AS present").fetchone()
        if not (present["present"] if isinstance(present, dict) else present[0]):
            return {"paused": False, "pause": None, "recent": []}
        row = conn.execute("SELECT ticket_board.work_pause_status() AS status").fetchone()
        answer = _plain(row["status"] if isinstance(row, dict) else row[0])
        if (answer.get("pause") or {}).get("mode") == "drain":
            answer["drain"] = drain(conn)
    return answer


def drain(conn: Any) -> dict[str, Any]:
    """Draining or drained, who is working, and the same in words. With no look recent enough, draining: never drained
    on a guess."""
    seen = None
    present = conn.execute("SELECT to_regprocedure('ticket_board.work_pause_drain_status()') IS NOT NULL AS present").fetchone()
    if present["present"] if isinstance(present, dict) else present[0]:
        row = conn.execute("SELECT ticket_board.work_pause_drain_status() AS drain").fetchone()
        seen = row["drain"] if isinstance(row, dict) else row[0]
    if not seen or not seen.get("fresh"):
        seen = {"state": "draining", "seen_at": (seen or {}).get("seen_at"), "working": [], "leftovers": [],
                "unknown": [{"role": "", "why": "the listener has not looked at the panes in the last 15 seconds"}]}
    answer = {key: seen.get(key) for key in ("state", "seen_at", "working", "unknown", "leftovers")}
    return {**answer, "detail": drain_lines(answer)}


def drain_lines(drain: dict[str, Any]) -> list[str]:
    def line(entry: dict[str, Any]) -> str:
        who = entry.get("role") or ""
        if entry.get("ticket"):
            who += f" on {entry['ticket']}"
        return f"{who}: {entry['why']}" if who else str(entry["why"])

    working, unknown = drain.get("working") or [], drain.get("unknown") or []
    if drain.get("state") == "drained":
        lines = ["Drained: everyone is idle."]
    elif working or unknown:
        lines = ["Draining."] + [f"Working: {line(e)}" for e in working] + [f"Unknown: {line(e)}" for e in unknown]
    else:
        lines = ["Draining: everyone is idle; waiting a few seconds to be sure."]
    return lines + [f"Left over, not waited for: {line(e)}" for e in drain.get("leftovers") or []]
