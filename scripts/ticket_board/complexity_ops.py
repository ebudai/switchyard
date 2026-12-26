"""Board service operations and read route for per-ticket complexity (SYRD-1036)."""

from __future__ import annotations

import json
from typing import Any

from . import model_policy, review_answers, ticket_complexity as tc

PATH = tc.PATH
CATALOG_PATH = tc.CATALOG_PATH
OPERATIONS = frozenset({"set_complexity", "set_complexity_config"})
AUDIT_ACTIONS = frozenset({"audit_sign_off", "audit_kick_back"})
_CATALOG_KINDS = frozenset({"all", "surprises", "too_low", "too_high", "fit", "unrated"})


def _has_fn(conn: Any, signature: str) -> bool:
    row = conn.execute("SELECT to_regprocedure(%s) IS NOT NULL AS present", (signature,)).fetchone()
    return bool(row and (row["present"] if isinstance(row, dict) else row[0]))


def _json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = value.decode("utf-8", errors="replace")
    return json.loads(value) if isinstance(value, str) else value


def perform(
    app: Any,
    operation: str,
    payload: dict[str, Any],
    *,
    caller_role: str,
    ticket_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"{operation} payload must be a JSON object")
    if operation == "set_complexity":
        if not ticket_id:
            raise ValueError("set_complexity acts on one ticket, named in the path")
        clear = bool(payload.get("clear", False))
        raw_level = payload.get("complexity")
        level = None if clear or raw_level is None else tc.validate_level(raw_level)
        raw_fable = payload.get("allow_fable")
        if raw_fable is not None and not isinstance(raw_fable, bool):
            raise ValueError("allow_fable must be a boolean")
        reason = tc.validate_reason(str(payload.get("reason", "")), required=(level is not None and not clear))
        if not clear and level is None and raw_fable is None:
            raise ValueError("set_complexity requires complexity (1-3) with a reason, clear=true, or allow_fable")
        if not clear and level is None and raw_fable is not None and not reason:
            raise ValueError("changing Fable permission requires a one-line reason")
        with app._pg_connect() as conn:
            with conn.transaction():
                app._pg_set_caller_role(conn, caller_role)
                conn.execute(
                    "SELECT ticket_board.set_ticket_complexity(%s, %s, %s, %s, %s)",
                    (ticket_id, level, reason, raw_fable, clear),
                )
        return {"ticket": app.get_ticket(ticket_id)}

    if operation == "set_complexity_config":
        if ticket_id is not None:
            raise ValueError("set_complexity_config is a project-wide setting, not a ticket's")
        raw_mappings = payload.get("mappings")
        raw_fable = payload.get("fable_enabled")
        raw_past_cases = payload.get("past_cases_enabled")
        if raw_fable is not None and not isinstance(raw_fable, bool):
            raise ValueError("fable_enabled must be a boolean")
        if raw_past_cases is not None and not isinstance(raw_past_cases, bool):
            raise ValueError("past_cases_enabled must be a boolean")
        reason = tc.validate_reason(str(payload.get("reason", "")), required=False, label="complexity config reason")
        if raw_mappings is None and raw_fable is None and raw_past_cases is None:
            raise ValueError("set_complexity_config requires mappings, fable_enabled, and/or past_cases_enabled")
        if raw_mappings is not None:
            # Fable check is enforced again by Postgres with role identity; pre-validate structure here.
            tc.validate_mappings(raw_mappings, allow_fable=bool(raw_fable))
            # SYRD-1092, SYRD-1180: a level's model/host the project may not use is refused; one already stored is carried along.
            endpoints: dict[str, str] = {}
            if hasattr(app, "workflow_configuration"):
                try:
                    wf_doc = app.workflow_configuration()
                except Exception:  # noqa: BLE001
                    wf_doc = None
                for role in (wf_doc or {}).get("roles") or [] if isinstance(wf_doc, dict) else []:
                    if isinstance(role, dict) and role.get("runtime") == "claude-glm" and role.get("endpoint"):
                        endpoints.setdefault("claude-glm", str(role["endpoint"]).strip())
            model_policy.refuse_introduced(
                app.project, model_policy.mapping_choices(raw_mappings, endpoints=endpoints),
                model_policy.mapping_choices(report(app)["config"].get("mappings"), endpoints=endpoints))
        with app._pg_connect() as conn:
            with conn.transaction():
                app._pg_set_caller_role(conn, caller_role)
                if _has_fn(conn, "ticket_board.set_project_complexity_config(jsonb,boolean,text,boolean)"):
                    row = conn.execute(
                        "SELECT ticket_board.set_project_complexity_config(%s::jsonb, %s, %s, %s) AS cfg",
                        (
                            json.dumps(raw_mappings) if raw_mappings is not None else None,
                            raw_fable,
                            reason,
                            raw_past_cases,
                        ),
                    ).fetchone()
                else:
                    if raw_past_cases is not None and raw_mappings is None and raw_fable is None:
                        raise ValueError("past_cases_enabled requires migration pgu1091")
                    row = conn.execute(
                        "SELECT ticket_board.set_project_complexity_config(%s::jsonb, %s, %s) AS cfg",
                        (json.dumps(raw_mappings) if raw_mappings is not None else None, raw_fable, reason),
                    ).fetchone()
        raw = row["cfg"] if isinstance(row, dict) else (row[0] if row else None)
        return {"config": _json(raw) or {}}

    raise ValueError(f"unknown complexity operation: {operation}")


def report(app: Any, _query: Any = None) -> dict[str, Any]:
    """GET /api/complexity-report, read-only; empty structure on boards older than pgu1086."""
    empty = {
        "config": {"mappings": {}, "fable_enabled": False, "updated_by": "", "updated_reason": "", "updated_at": None},
        "recent_pattern": {"recent": [], "streak_level": None, "streak_count": 0, "anchoring_warning": ""},
        "by_level": {},
        "totals": {"tickets": 0, "rated_tickets": 0, "unrated_tickets": 0, "total_tokens": 0,
                   "audit_verdicts": 0, "audit_raises": 0, "director_corrections": 0},
    }
    with app._pg_connect() as conn:
        if not _has_fn(conn, "ticket_board.complexity_report()"):
            return empty
        row = conn.execute("SELECT ticket_board.complexity_report() AS report").fetchone()
    raw = row["report"] if isinstance(row, dict) else (row[0] if row else None)
    return _json(raw) or empty


def catalog(app: Any, query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """GET /api/complexity-catalog[?q=...&kind=all|surprises|too_low|too_high|fit|unrated&limit=50], read-only."""
    q_map = query or {}
    search = str((q_map.get("q") or q_map.get("query") or [""])[0] or "").strip()
    kind = str((q_map.get("kind") or ["all"])[0] or "all").strip().lower()
    if kind not in _CATALOG_KINDS:
        raise ValueError(f"invalid complexity catalog kind: {kind!r}")
    raw_limit = str((q_map.get("limit") or ["50"])[0] or "50").strip()
    try:
        limit = max(1, min(int(raw_limit), 200))
    except ValueError as exc:
        raise ValueError(f"invalid complexity catalog limit: {raw_limit!r}") from exc
    empty = {
        "query": search,
        "kind": kind,
        "total": 0,
        "surprises": 0,
        "too_low": 0,
        "too_high": 0,
        "fit": 0,
        "unrated": 0,
        "cases": [],
    }
    with app._pg_connect() as conn:
        if not _has_fn(conn, "ticket_board.complexity_catalog(text,text,integer)"):
            return empty
        row = conn.execute(
            "SELECT ticket_board.complexity_catalog(%s, %s, %s) AS catalog",
            (search, kind, limit),
        ).fetchone()
    raw = row["catalog"] if isinstance(row, dict) else (row[0] if row else None)
    return _json(raw) or empty


def before_create(payload: dict[str, Any], *, caller_role: str | None) -> None:
    """Validate optional complexity + complexity_reason on create_ticket before inserting."""
    raw_level = payload.get("complexity")
    raw_reason = str(payload.get("complexity_reason", "") or "").strip()
    if raw_level is None:
        if raw_reason:
            raise ValueError("complexity_reason requires complexity (1, 2, or 3)")
        return
    if caller_role not in {"director", "user"}:
        raise PermissionError("complexity on create_ticket can only be set by director or user")
    tc.validate_level(raw_level)
    tc.validate_reason(raw_reason, required=True)


def after_create(app: Any, payload: dict[str, Any], created: dict[str, Any], *, caller_role: str | None) -> dict[str, Any]:
    """Record optional complexity passed to create_ticket."""
    raw_level = payload.get("complexity")
    if raw_level is None:
        return created
    ticket_id = str(created.get("id") or "")
    reason = tc.validate_reason(str(payload.get("complexity_reason", "")), required=True)
    level = tc.validate_level(raw_level)
    with app._pg_connect() as conn:
        if not _has_fn(conn, "ticket_board.set_ticket_complexity(text,integer,text,boolean,boolean)"):
            return created
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role or "director")
            conn.execute(
                "SELECT ticket_board.set_ticket_complexity(%s, %s, %s, %s, %s)",
                (ticket_id, level, reason, None, False),
            )
    return app.get_ticket(ticket_id)


def pop_audit_complexity(operation: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Validate and pop Audit calibration/raise fields from an audit transition payload before the move runs."""
    keys = ("needed_complexity", "needed_complexity_reason", "raise_complexity", "raise_complexity_reason")
    if not any(k in payload for k in keys):
        return None
    if operation not in AUDIT_ACTIONS:
        raise ValueError(f"{operation} does not accept complexity calibration fields")
    needed = payload.pop("needed_complexity", None)
    verdict_reason = str(payload.pop("needed_complexity_reason", "") or "").strip()
    do_raise = bool(payload.pop("raise_complexity", False))
    raise_reason = str(payload.pop("raise_complexity_reason", "") or "").strip()
    if needed is not None:
        needed = tc.validate_level(needed)
    if verdict_reason:
        verdict_reason = tc.validate_reason(verdict_reason, required=False, label="needed complexity reason")
    if do_raise:
        if operation != "audit_kick_back":
            raise ValueError("Audit may raise complexity only on audit_kick_back")
        raise_reason = tc.validate_reason(raise_reason, required=True, label="complexity raise reason")
    elif raise_reason:
        raise ValueError("raise_complexity_reason requires raise_complexity=true")
    if needed is None and not do_raise:
        if verdict_reason:
            raise ValueError("needed_complexity_reason requires needed_complexity or raise_complexity=true")
        return None
    if not verdict_reason and do_raise:
        verdict_reason = raise_reason
    return {
        "needed_complexity": needed,
        "needed_complexity_reason": verdict_reason,
        "raise_complexity": do_raise,
        "raise_complexity_reason": raise_reason,
    }


def check_audit_complexity(
    app: Any,
    ticket_id: str,
    operation: str,
    audit_cx: dict[str, Any] | None,
    *,
    caller_role: str,
) -> None:
    """Validate Audit complexity verdict/raise against current DB state BEFORE a move runs (F6)."""
    if not audit_cx:
        return
    if audit_cx.get("raise_complexity"):
        with app._pg_connect() as conn:
            if not _has_fn(conn, "ticket_board.record_audit_complexity(text,text,integer,boolean,text)"):
                return
            row = conn.execute(
                "SELECT complexity FROM ticket_board.ticket_complexity WHERE ticket_id = %s",
                (ticket_id,),
            ).fetchone()
            cur = (row["complexity"] if isinstance(row, dict) else row[0]) if row is not None else None
            if cur == 3:
                raise ValueError("complexity is already at maximum level 3; cannot raise further")


def run_workflow_transition(
    app: Any,
    ticket_id: str,
    operation: str,
    payload: dict[str, Any],
    audit_cx: dict[str, Any] | None,
    answers: dict[str, Any] | None = None,
    *,
    caller_role: str,
) -> dict[str, Any]:
    """Run declared workflow transition, Audit complexity verdict and review measurements atomically in ONE transaction (F6)."""
    if not audit_cx and not answers:
        return app.perform_workflow_action(ticket_id, operation, payload, caller_role=caller_role)
    from . import audit_return

    clean = dict(payload)
    if "recommendations" in clean and not str(clean.get("reason") or clean.get("text") or "").strip():
        clean["reason"] = clean["recommendations"]
    clean.pop("recommendations", None)
    target = str(clean.pop("target_assignee", "") or "").strip().lower()
    if target:
        cfg = app.workflow_configuration()
        ticket = app.get_ticket(ticket_id)
        transition = next((t for t in (cfg or {}).get("transitions", [])
                           if t["from"] == ticket["state"] and t["action"] == operation), None)
        if transition is None or transition.get("primitive") != "return":
            raise ValueError(f"{operation} takes no target assignee; the ticket goes where the workflow sends it")
        owners = next((s.get("owners") or [] for s in cfg["stages"] if s["name"] == transition["to"]), [])
        audit_return.confirm_target(app, ticket, transition, owners, target)
    if set(clean) - {"target", "assignee", "commit_hash", "text", "reason"}:
        raise ValueError("unknown workflow action payload field")
    if "commit_hash" in clean:
        clean["commit_hash"] = app._validate_commit_hash(clean["commit_hash"])
        if not clean["commit_hash"] and operation == "mark_done":
            del clean["commit_hash"]

    with app._pg_connect() as conn:
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            app._pg_call(conn, "SELECT ticket_board.perform_workflow_action(%s,%s,%s::jsonb)",
                         (ticket_id, operation, json.dumps(clean)))
            review_answers.record(conn, ticket_id, answers)  # SYRD-1082
            if audit_cx and _has_fn(conn, "ticket_board.record_audit_complexity(text,text,integer,boolean,text,text)"):
                app._pg_call(
                    conn,
                    "SELECT ticket_board.record_audit_complexity(%s, %s, %s, %s, %s, %s)",
                    (
                        ticket_id,
                        operation,
                        audit_cx["needed_complexity"],
                        audit_cx["raise_complexity"],
                        audit_cx["raise_complexity_reason"],
                        audit_cx.get("needed_complexity_reason", ""),
                    ),
                )
            elif audit_cx and _has_fn(conn, "ticket_board.record_audit_complexity(text,text,integer,boolean,text)"):
                app._pg_call(
                    conn,
                    "SELECT ticket_board.record_audit_complexity(%s, %s, %s, %s, %s)",
                    (
                        ticket_id,
                        operation,
                        audit_cx["needed_complexity"],
                        audit_cx["raise_complexity"],
                        audit_cx["raise_complexity_reason"],
                    ),
                )
            return app._pg_get_ticket(ticket_id, conn)


def after_audit_transition(
    app: Any,
    ticket_id: str,
    operation: str,
    audit_cx: dict[str, Any] | None,
    answers: dict[str, Any] | None,
    ticket: dict[str, Any],
    *,
    caller_role: str,
) -> dict[str, Any]:
    if answers:  # SYRD-1082
        with app._pg_connect() as conn:
            with conn.transaction():
                app._pg_set_caller_role(conn, caller_role)
                review_answers.record(conn, ticket_id, answers)
    if not audit_cx:
        return ticket
    with app._pg_connect() as conn:
        has_6 = _has_fn(conn, "ticket_board.record_audit_complexity(text,text,integer,boolean,text,text)")
        has_5 = has_6 or _has_fn(conn, "ticket_board.record_audit_complexity(text,text,integer,boolean,text)")
        if not has_5:
            return ticket
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            if has_6:
                app._pg_call(
                    conn,
                    "SELECT ticket_board.record_audit_complexity(%s, %s, %s, %s, %s, %s)",
                    (
                        ticket_id,
                        operation,
                        audit_cx["needed_complexity"],
                        audit_cx["raise_complexity"],
                        audit_cx["raise_complexity_reason"],
                        audit_cx.get("needed_complexity_reason", ""),
                    ),
                )
            else:
                app._pg_call(
                    conn,
                    "SELECT ticket_board.record_audit_complexity(%s, %s, %s, %s, %s)",
                    (
                        ticket_id,
                        operation,
                        audit_cx["needed_complexity"],
                        audit_cx["raise_complexity"],
                        audit_cx["raise_complexity_reason"],
                    ),
                )
    return app.get_ticket(ticket_id)
