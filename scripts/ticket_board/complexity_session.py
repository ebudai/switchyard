"""Listener-side complexity model/effort switching and per-ticket token usage capture (SYRD-1036).

Two bounded responsibilities run under the tenant owner (never from boardsvc):

1. **Session model/effort switching at every ephemeral implementer hand-off**:
   - Applies ONLY to active ephemeral implementers (fresh session per ticket).
   - Non-ephemeral implementers record why complexity was ignored (never half-applies).
   - Reviewers (`audit`, `inspector`, `librarian`, `router`, `director`, `research`) are never driven by complexity.
   - At every hand-off (first hand-off, package sibling continuation check, returning/deferred ticket,
     and rework after Audit raise), compares the pane's live `(model, effort)` with the target resolved
     from the ticket's current complexity, project mapping, and active provider fallback.
   - Launches `scripts/provider_fallback_switch.py apply-model` asynchronously (non-blocking `Popen`
     with a 150 s deadline, or an injected test switcher), records `pane_relaunched` + `switch_started_at`
     so pull-board `session_context.bind_pass` binds the new process's `startup` SessionStart, refreshes
     workflow registrations immediately, and alerts the Director once via `note_provider_fallback_failure`
     if a relaunch fails or leaves the pane dead (never falling through to `/clear` on a killed pane).

2. **Token usage capture (`parse_claude_usage`, `parse_codex_usage`, `on_delivered`, `run_usage`)**:
   - Notes sessions for Router, implementers (ephemeral & persistent), and Audit (ephemeral & persistent),
     populates `effort` and `complexity` on `ticket_role_sessions`, discovers missing `session_id`s from
     live pane hook state even without a pull policy, windows persistent shared sessions by round, and
     upserts into `ticket_token_usage` keyed by `(ticket_id, role, round)` so agy allowance rows never
     duplicate across listener restarts.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from . import api_credits, attempt_restart, complexity_recovery as _rec, demand_start, listener_health, model_policy, model_tries, provider_fallback, role_kinds, role_session_loss, session_context, switch_outcome, ticket_complexity as tc, training_policy

SWITCH_SCRIPT = Path(__file__).resolve().parents[1] / "provider_fallback_switch.py"
USAGE_INTERVAL_SECONDS = 15.0
SWITCH_TIMEOUT_SECONDS = 150.0
SWITCH_POLL_REQUEUE_SECONDS = 2.0
SESSION_BIND_WINDOW_SECONDS = 30.0
NON_EPHEMERAL_REASON = "implementer is not ephemeral; complexity applies only to ephemeral implementers"


def _has_fn(conn: Any, signature: str) -> bool:
    try:
        row = conn.execute("SELECT to_regprocedure(%s) IS NOT NULL AS present", (signature,)).fetchone()
        return bool(row and (row["present"] if isinstance(row, dict) else row[0]))
    except Exception:
        return False


def _json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = value.decode("utf-8", errors="replace")
    return json.loads(value) if isinstance(value, str) else value


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray, memoryview)) else str(value)


def _role_definition(conn: Any, role: str) -> dict[str, Any] | None:
    try:
        row = conn.execute("SELECT definition FROM ticket_board.workflow_roles WHERE name = %s", (role,)).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    raw = row["definition"] if isinstance(row, dict) else row[0]
    doc = _json(raw)
    return doc if isinstance(doc, dict) else None


def _is_implementer_role(role_def: Mapping[str, Any] | None) -> bool:
    if not isinstance(role_def, Mapping):
        return False
    if role_def.get("kind") in {"router", "reviewer", "director", "user", "research"}:
        return False
    return role_kinds.has_kind(role_def, role_kinds.IMPLEMENTER)


def _is_pull_board(conn: Any) -> bool:
    try:
        row = conn.execute("SELECT ticket_board.declared_scheduling() IS NOT NULL AS pulled").fetchone()
        return bool(row and (row["pulled"] if isinstance(row, dict) else row[0]))
    except Exception:
        return False


def _ticket_complexity_row(conn: Any, ticket_id: str) -> tuple[int | None, bool]:
    try:
        row = conn.execute(
            "SELECT complexity, allow_fable FROM ticket_board.ticket_complexity WHERE ticket_id = %s",
            (ticket_id,),
        ).fetchone()
    except Exception:
        return None, False
    if row is None:
        return None, False
    if isinstance(row, dict):
        return row.get("complexity"), bool(row.get("allow_fable"))
    return row[0], bool(row[1])


def _project_complexity_config(conn: Any) -> tuple[dict[str, Any], bool]:
    try:
        row = conn.execute(
            "SELECT mappings, fable_enabled FROM ticket_board.project_complexity_config WHERE singleton"
        ).fetchone()
    except Exception:
        return {}, False
    if row is None:
        return {}, False
    raw_map = row["mappings"] if isinstance(row, dict) else row[0]
    fable = bool(row["fable_enabled"] if isinstance(row, dict) else row[1])
    parsed = _json(raw_map)
    return (parsed if isinstance(parsed, dict) else {}), fable


def _active_fallback_for(conn: Any, role: str) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT fallback_runtime, fallback_model, fallback_effort, primary_runtime, primary_model, fallback_level "
            "FROM ticket_board.role_provider_fallbacks "
            "WHERE role = %s AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
            (role,),
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    keys = ("fallback_runtime", "fallback_model", "fallback_effort", "primary_runtime", "primary_model")
    level = row.get("fallback_level") if isinstance(row, dict) else (row[5] if len(row) > 5 else None)
    values = [row[k] for k in keys] if isinstance(row, dict) else row
    return {**{k: _text(v or "") for k, v in zip(keys, values)}, "fallback_level": level}


def _project_config_path(project: str, environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return demand_start._config_path(project, env)


def _configured_primary_model_effort_with_reason(
    role_name: str,
    *,
    session_clear: Any = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[tuple[str, str] | None, str]:
    project = _rec.project_name(session_clear, environ)
    if not project:
        return None, "TICKET_BOARD_PROJECT is unset"
    try:
        cfg_path = _project_config_path(project, environ)
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"cannot read project config for {project}: {exc}"
    roles = raw.get("roles") if isinstance(raw, Mapping) else None
    if not isinstance(roles, list):
        return None, f"project config {cfg_path} has no roles list"
    for role in roles:
        if isinstance(role, Mapping) and str(role.get("role") or "").strip() == role_name:
            return (str(role.get("model") or "").strip(), str(role.get("effort") or "").strip()), ""
    return None, f"role {role_name!r} not found in {cfg_path}"


def _configured_primary_model_effort(
    role_name: str,
    environ: Mapping[str, str] | None = None,
    *,
    session_clear: Any = None,
) -> tuple[str, str] | None:
    configured, _reason = _configured_primary_model_effort_with_reason(
        role_name, session_clear=session_clear, environ=environ,
    )
    return configured


def _health_model_for(conn: Any, role: str) -> str | None:
    try:
        row = conn.execute("SELECT panes -> %s ->> 'model' AS m FROM ticket_board.listener_health WHERE singleton", (role,)).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    val = row["m"] if isinstance(row, dict) else row[0]
    return _text(val).strip() or None if val is not None else None


def _running_model_effort(
    gate: Any,
    role: str,
    *,
    conn: Any = None,
    proc: Path | None = None,
    runtime: str = "",
) -> tuple[str | None, str | None]:
    model: str | None = None
    effort: str | None = None
    proc_root = proc if proc is not None else Path(getattr(gate, "proc_root", None) or "/proc")
    if gate is not None:
        role_models = getattr(gate, "role_models", None)
        role_efforts = getattr(gate, "role_efforts", None)
        if isinstance(role_models, Mapping) and role in role_models:
            model = str(role_models.get(role) or "").strip() or None
        if isinstance(role_efforts, Mapping) and role in role_efforts:
            effort = str(role_efforts.get(role) or "").strip() or None
        identity = getattr(gate, "role_identities", {}).get(role)
        if identity is not None:
            pid = int(identity.pid)
            if model is None:
                model = listener_health.model_of(pid, proc=proc_root)
            if effort is None:
                effort = listener_health.effort_of(pid, proc=proc_root)
            if effort is None and runtime == "hermes":
                effort = listener_health.hermes_effort_of(pid, proc=proc_root)
    if model is None and conn is not None:
        model = _health_model_for(conn, role)
    return model, effort


def _note_applied(
    conn: Any,
    *,
    ticket_id: str,
    role: str,
    runtime: str,
    model: str,
    effort: str,
    complexity: int | None,
    applied: bool,
    ignored_reason: str = "",
    pane_relaunched: bool = False,
    switch_started_at: datetime | None = None,
    primary_family: str = "",
) -> dict[str, Any] | None:
    sig11 = "ticket_board.note_ticket_complexity_applied(text,text,text,text,text,integer,boolean,text,boolean,timestamptz,text)"
    sig8 = "ticket_board.note_ticket_complexity_applied(text,text,text,text,text,integer,boolean,text)"
    try:
        if _has_fn(conn, sig11):
            row = conn.execute(
                "SELECT ticket_board.note_ticket_complexity_applied(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) AS res",
                (ticket_id, role, runtime or "", model or "", effort or "", complexity, applied,
                 ignored_reason or "", bool(pane_relaunched), switch_started_at, primary_family or ""),
            ).fetchone()
        elif _has_fn(conn, sig8):
            row = conn.execute(
                "SELECT ticket_board.note_ticket_complexity_applied(%s, %s, %s, %s, %s, %s, %s, %s) AS res",
                (ticket_id, role, runtime or "", model or "", effort or "", complexity, applied, ignored_reason or ""),
            ).fetchone()
        else:
            return None
        raw = row["res"] if isinstance(row, dict) else (row[0] if row else None)
        return _json(raw) if raw is not None else None
    except Exception:
        return None


def _has_applied_fn(conn: Any) -> bool:
    return (
        _has_fn(conn, "ticket_board.note_ticket_complexity_applied(text,text,text,text,text,integer,boolean,text,boolean,timestamptz,text)")
        or _has_fn(conn, "ticket_board.note_ticket_complexity_applied(text,text,text,text,text,integer,boolean,text)")
    )


def _baseline_for_role(
    session_clear: Any,
    role_name: str,
    role_def: Mapping[str, Any] | None,
    active_fb: Mapping[str, Any] | None,
    configured_lookup: Callable[[str], tuple[str, str] | None] | None,
    tried_on: Any = (),
) -> tuple[str, str, str, str, str]:
    """Return `(base_rt, base_model, base_effort, primary_family, read_error)` for an ephemeral implementer.

    When no active fallback is in effect and the role's saved `(model, effort)` cannot be read,
    returns a non-empty `read_error` instead of substituting a remembered or running model. `tried_on` are the CLIs this
    role's tickets were started with by choice (SYRD-1102): a pane still on one of those goes back to the role's own.
    """
    custom_lookup = configured_lookup or getattr(session_clear, "complexity_configured_lookup", None)
    primary_rt = str((role_def or {}).get("runtime") or "")
    if active_fb is not None:
        base_rt = str(active_fb["fallback_runtime"] or "")
        base_model = str(active_fb["fallback_model"] or "")
        base_effort = str(active_fb["fallback_effort"] or "")
        prim_rt = str(active_fb.get("primary_runtime") or primary_rt or base_rt)
        prim_model = str(active_fb.get("primary_model") or "")
        if not prim_model:
            if callable(custom_lookup):
                cfg = custom_lookup(role_name)
            else:
                cfg, _ = _configured_primary_model_effort_with_reason(role_name, session_clear=session_clear)
            if cfg is not None:
                prim_model = cfg[0]
        return base_rt, base_model, base_effort, provider_fallback.model_family(prim_rt, prim_model), ""

    base_rt = session_clear.role_runtimes().get(role_name, "") or primary_rt
    if primary_rt and base_rt in tried_on:
        base_rt = primary_rt
    if callable(custom_lookup):
        configured = custom_lookup(role_name)
        read_error = "" if configured is not None else f"saved model for {role_name} could not be read"
    else:
        configured, read_error = _configured_primary_model_effort_with_reason(role_name, session_clear=session_clear)
    if configured is None:
        return base_rt, "", "", provider_fallback.model_family(primary_rt or base_rt, ""), (
            read_error or f"saved model for {role_name} could not be read"
        )
    base_model, base_effort = configured
    primary_family = provider_fallback.model_family(primary_rt or base_rt, base_model)
    return base_rt, base_model, base_effort, primary_family, ""


def _pass_over_refused_level(
    session_clear: Any, res: tc.ComplexityResolution, *, runtime: str, base_model: str, base_effort: str,
    endpoint: str = "",
) -> tc.ComplexityResolution:
    """A level naming a model or host the project may not use is passed over (SYRD-1092, SYRD-1180): the ticket goes
    to the role on its own model. A level that names that model itself chooses nothing."""
    if not res.model or res.model == base_model:
        return res
    env = {"SWITCHYARD_GLM_ENDPOINT": endpoint} if endpoint else None
    refused = model_policy.refusal(
        model_policy.read_policy(_rec.project_name(session_clear)), runtime, res.model,
        local=runtime == "hermes" and res.model == model_policy.served_local_model(),
        where=f"complexity level {res.complexity}",
        accounts=training_policy.own_accounts(runtime, env=env), held=True, endpoint=endpoint,
    )
    if not refused:
        return res
    return dataclasses.replace(res, applied=False, keep_configured=True, model=base_model, effort=base_effort,
                               reason=refused, ignored_reason=refused)


def _chosen_with_fallback(
    active_fb: Mapping[str, Any] | None, level: int | None, allow_fable: bool,
) -> tc.ComplexityResolution | None:
    """The model a ranked fallback was started on, when it was chosen for this very level (SYRD-1155): the one decision
    for the ticket, not made a second time from a table that may answer otherwise by now."""
    if active_fb is None or level is None or allow_fable or active_fb.get("fallback_level") != level:
        return None
    runtime, model = str(active_fb["fallback_runtime"]), str(active_fb["fallback_model"])
    return tc.ComplexityResolution(
        applied=True, keep_configured=False, runtime=runtime, model=model, effort=str(active_fb["fallback_effort"] or ""),
        complexity=level, mapping_key=tc.mapping_key_for(runtime, model),
        reason=f"chosen for level {level} when the role moved to its fallback")


def _out_of_quota(conn: Any, runtime: str, model: str, billing: str) -> str:
    """Why nothing is started on this model now, or "": its provider is held (SYRD-1155)."""
    try:
        hold = provider_fallback._target_hold(conn, runtime, model, billing=billing)
    except Exception:
        return ""
    if not hold.get("held"):
        return ""
    return f"{runtime} / {model or 'default'} is held" + (f" until {hold['until']}" if hold.get("until") else "")


def _resolve_plan(
    session_clear: Any,
    conn: Any,
    ticket_id: str,
    target_role: str,
    *,
    available_models: list[str] | None = None,
    configured_lookup: Callable[[str], tuple[str, str] | None] | None = None,
    running_lookup: Callable[[Any, str], tuple[str | None, str | None]] | None = None,
) -> dict[str, Any] | None:
    if not _has_applied_fn(conn):
        return None
    role_def = _role_definition(conn, target_role)
    if not _is_implementer_role(role_def):
        return None
    level, ticket_allow_fable = _ticket_complexity_row(conn, ticket_id)
    gate = session_clear.gate()
    cur_rt = session_clear.role_runtimes().get(target_role, "") or str((role_def or {}).get("runtime") or "")
    rlookup = running_lookup or getattr(session_clear, "complexity_running_lookup", None)
    if rlookup is not None:
        running_model, running_effort = rlookup(gate, target_role)
    else:
        running_model, running_effort = _running_model_effort(gate, target_role, conn=conn, runtime=cur_rt)

    if (role_def or {}).get("ephemeral") is not True:
        return {
            "non_ephemeral": True,
            "role_def": role_def,
            "level": level,
            "runtime": cur_rt,
            "cur_model": (running_model or "").strip(),
            "cur_effort": (running_effort or "").strip(),
        }

    active_fb = _active_fallback_for(conn, target_role)
    started = model_tries.start_info(conn, ticket_id, target_role)
    base_rt, base_model, base_effort, primary_family, read_error = _baseline_for_role(
        session_clear, target_role, role_def, active_fb, configured_lookup, started.get("runtimes") or (),
    )
    if not base_rt:
        return None
    restart, new_model = attempt_restart.status(conn, ticket_id), True
    if read_error:
        return {
            "error": f"cannot read saved model for {target_role}: {read_error}",
            "config_read_error": True,
            "level": level,
            "base_rt": base_rt,
            "base_model": "",
            "cur_model": (running_model or "").strip(),
            "cur_effort": (running_effort or "").strip(),
            "primary_family": primary_family,
            "restart": restart,
        }
    mappings, proj_fable = _project_complexity_config(conn)
    pool = available_models if available_models is not None else getattr(session_clear, "complexity_available_models", None)
    try:
        kept = None if restart else _chosen_with_fallback(active_fb, level, ticket_allow_fable)

        def normal_of(one: int | None) -> tc.ComplexityResolution:
            found = kept or tc.resolve_for_role(
                base_rt,
                base_model,
                one,
                configured_effort=base_effort,
                project_mappings=mappings,
                allow_fable=bool(ticket_allow_fable),
                project_fable_enabled=bool(proj_fable),
                available_models=pool,
            )
            return _pass_over_refused_level(
                session_clear, found, runtime=base_rt, base_model=base_model, base_effort=base_effort,
                endpoint=str((role_def or {}).get("endpoint") or "") if base_rt == "claude-glm" else "",
            )

        if restart:  # SYRD-1262: a stronger model than those that had it, whatever the tries would give it
            res, new_model = attempt_restart.stronger(restart, level, normal_of)
        else:
            res = normal_of(level)
        normal = res
        if started.get("enabled") and not restart:
            res = model_tries.choose(
                session_clear, conn, started, res, ticket_id=ticket_id, role=target_role, role_def=role_def or {},
                allow_fable=bool(ticket_allow_fable), on_fallback=active_fb is not None, pulled=_is_pull_board(conn),
                mappings=mappings, available_models=pool)
            base_rt = res.runtime
    except (ValueError, PermissionError) as exc:
        return {
            "error": str(exc),
            "level": level,
            "base_rt": base_rt,
            "base_model": base_model,
            "cur_model": (running_model or base_model or "").strip(),
            "cur_effort": (running_effort or "").strip(),
            "primary_family": primary_family,
            "restart": restart,
        }

    # G1: Never relaunch the exact registered process again for the same target after `applied`,
    # and compare only what is observable for runtimes whose flags live outside argv (Hermes/Copilot).
    applied_map: dict[str, tuple[Any, ...]] = session_clear.__dict__.get("_complexity_applied_process") or {}
    cur_proc = _rec.registered_proc_key(gate, target_role)
    if rlookup is None and cur_proc is not None and target_role in applied_map:
        stored_proc, stored_rt, stored_model, stored_effort, obs_model, obs_effort = applied_map[target_role]
        if stored_proc == cur_proc and stored_rt == base_rt and (running_model, running_effort) == (obs_model, obs_effort):
            running_model, running_effort = stored_model, stored_effort
    elif rlookup is None:
        if base_rt == "hermes" and running_effort is None:
            running_effort = base_effort
        elif base_rt == "copilot" and res.keep_configured:
            if running_model is None:
                running_model = base_model
            if running_effort is None:
                running_effort = base_effort

    if kept is not None and running_model is None:  # not to be seen in its process: what it was started on stands
        running_model, running_effort = kept.model, kept.effort
    takes_effort = tc.runtime_takes_effort(base_rt)
    target_model = (res.model or "").strip()
    target_effort = (res.effort or "").strip() if takes_effort else ""
    cur_model = (running_model or "").strip()
    cur_effort = (running_effort or "").strip() if takes_effort else ""
    model_matches = (target_model == cur_model) if target_model else (cur_model == "")
    crosses = active_fb is None and base_rt != cur_rt
    effort_matches = (not takes_effort) or (target_effort == cur_effort) or (target_effort == "" and cur_effort == "")
    matches = bool(model_matches and effort_matches and not crosses)
    billing = str((role_def or {}).get("billing") or "") if active_fb is None else ""
    moves = (base_rt, provider_fallback.provider_allowance(base_rt, target_model, billing)) != (
        cur_rt, provider_fallback.provider_allowance(cur_rt, cur_model, billing))
    held = _out_of_quota(conn, base_rt, target_model, billing) if moves and not matches else ""
    wait = held if attempt_restart.unfit(restart, cur_model) else ""
    if held and not wait:  # the pane goes on with what it runs
        res = dataclasses.replace(res, applied=False, keep_configured=True, reason=held, ignored_reason=held)
        matches, base_rt, crosses, target_model, target_effort = True, cur_rt, False, cur_model, (running_effort or "").strip()
    return {
        "non_ephemeral": False,
        "level": level,
        "ticket_allow_fable": ticket_allow_fable,
        "base_rt": base_rt,
        "base_model": base_model,
        "target_model": target_model,
        "target_effort": target_effort,
        "cur_model": cur_model,
        "cur_effort": cur_effort,
        "primary_family": primary_family,
        "res": res,
        "matches": matches,
        "from_runtime": cur_rt if crosses else "",
        "chosen": res != normal,
        "restart": restart,
        "new_model": new_model,
        "wait": wait,
    }


def _fresh_startup_session_id(gate: Any, role: str, started_epoch: float) -> str:
    start = session_context.last_session_start(gate, role)
    if not start or session_context._other_process(gate, role, start):
        return ""
    if float(start.get("at", 0)) >= started_epoch - session_context.CLEAR_SKEW_SECONDS:
        return str(start.get("session_id") or "")
    return ""


def _finalize_switch(
    session_clear: Any,
    conn: Any,
    meta: Mapping[str, Any],
    answer: Mapping[str, Any],
    *,
    from_background: bool = False,
) -> bool | None:
    ticket_id = str(meta["ticket_id"])
    target_role = str(meta["target_role"])
    notification_id = meta.get("notification_id")
    kind = str(meta.get("kind") or "transition")
    target = str(meta.get("target") or "")
    attempts = int(meta.get("attempts") or 1)
    first_handoff = bool(meta.get("first_handoff", True))
    base_rt = str(meta["base_rt"])
    target_model = str(meta["target_model"])
    target_effort = str(meta["target_effort"])
    cur_model = str(meta["cur_model"])
    cur_effort = str(meta["cur_effort"])
    level = meta["level"]
    res = meta["res"]
    primary_family = str(meta.get("primary_family") or "")
    started_at: datetime = meta["started_at"]
    started_epoch: float = float(meta["started_epoch"])
    status = str(answer.get("status") or "")

    refresh = getattr(session_clear, "refresh_workflow", None)
    if status == "applied":
        if callable(refresh):
            try:
                refresh(conn)
            except Exception as exc:
                session_clear.logger.warning("refresh_workflow after complexity switch failed: %s", exc)
        new_proc = _rec.registered_proc_key(session_clear.gate(), target_role)
        if new_proc is None and answer.get("new_pid"):
            new_proc = (int(answer["new_pid"]), 0)
        if new_proc is not None:
            obs_model, obs_effort = _running_model_effort(session_clear.gate(), target_role, conn=conn, runtime=base_rt)
            session_clear.__dict__.setdefault("_complexity_applied_process", {})[target_role] = (
                new_proc, base_rt, target_model, target_effort, obs_model, obs_effort,
            )
        session_clear.__dict__.get("_complexity_transient_retries", {}).pop((ticket_id, target_role), None)
        session_clear.__dict__.get("_complexity_retry_after", {}).pop((ticket_id, target_role), None)
        session_clear.__dict__.get("_complexity_failed_switches", {}).pop((ticket_id, target_role), None)
        # The relaunched pane is this ticket's conversation: also on a further round after another ticket, which is then
        # not cleared on top (SYRD-1188).
        recorded = session_clear._record_session_clear(conn, ticket_id, target_role) if (
            first_handoff or session_clear.back_after_another(conn, ticket_id, target_role)) else False
        _note_applied(
            conn,
            ticket_id=ticket_id,
            role=target_role,
            runtime=base_rt,
            model=target_model,
            effort=target_effort,
            complexity=level,
            applied=res.applied,
            ignored_reason="" if res.applied else res.reason,
            pane_relaunched=True,
            switch_started_at=started_at,
            primary_family=primary_family,
        )
        sid = _fresh_startup_session_id(session_clear.gate(), target_role, started_epoch)
        provider_fallback.note_session(
            conn, ticket_id=ticket_id, role=target_role, runtime=base_rt, model=target_model,
            effort=target_effort, complexity=level, session_id=sid, new_round=not first_handoff or bool(meta.get("restart")),
        )
        if first_handoff:
            session_clear.cleared.add((ticket_id, target_role))
        if notification_id is not None:
            session_clear.ledger.trace(
                conn,
                notification_id=notification_id,
                ticket_id=ticket_id,
                target_role=target_role,
                kind=kind,
                event="session_clear",
                detail={
                    "target": target,
                    "runtime": base_rt,
                    "model": target_model,
                    "effort": target_effort,
                    "complexity": level,
                    "complexity_switched": True,
                    "first_handoff": first_handoff,
                    "recorded": recorded,
                    "attempts": attempts,
                },
            )
        if from_background and notification_id is not None:
            try:
                session_clear.ledger.requeue(
                    conn, notification_id, attempts, "complexity_switch_applied", delay_seconds=0.0,
                )
            except Exception:
                pass
        if not from_background and session_clear.settle_seconds() > 0:
            session_clear.sleeper(session_clear.settle_seconds())
        return True

    detail = str(answer.get("detail") or f"complexity switch returned {status or 'unknown'}")
    if status == "refused" and (answer.get("transient") is True or provider_fallback._is_transient_refusal(answer)):
        retry_map: dict[tuple[str, str], int] = session_clear.__dict__.setdefault("_complexity_transient_retries", {})
        retry_count = retry_map.get((ticket_id, target_role), 0) + 1
        retry_map[(ticket_id, target_role)] = retry_count
        delay = _rec.backoff_seconds(session_clear.ledger, retry_count)
        session_clear.__dict__.setdefault("_complexity_retry_after", {})[(ticket_id, target_role)] = time.monotonic() + delay
        if notification_id is not None:
            session_clear.ledger.requeue(
                conn, notification_id, retry_count, f"complexity_switch_busy: {detail}", delay_seconds=delay,
            )
        return False

    pane_killed = answer.get("pane_killed") if isinstance(answer.get("pane_killed"), bool) else None
    if meta.get("chosen") and model_tries.end(conn, ticket_id, detail) and status == "refused":
        # Nothing was touched, and the level's normal setting is there to go on with: no reason to bother anybody, or to
        # write on the ticket that it was to start with something else (SYRD-1102).
        session_clear.logger.info("%s (%s) starts with its normal model: %s", ticket_id, target_role, detail)
        if notification_id is not None:
            session_clear.ledger.requeue(conn, notification_id, attempts, "complexity_switch_retry", delay_seconds=0.0)
        return False
    configured_model = str(meta.get("base_model") or cur_model)
    session_clear.logger.warning(
        "Complexity model switch for %s (%s -> %s/%s) did not apply (status=%s, pane_killed=%s): %s",
        ticket_id, target_role, base_rt, target_model, status or "unknown", pane_killed, detail,
    )
    if level is not None or status == "failed" or pane_killed is not False:
        _note_applied(
            conn,
            ticket_id=ticket_id,
            role=target_role,
            runtime=str(meta.get("from_runtime") or base_rt),
            model=cur_model,
            effort=cur_effort,
            complexity=level,
            applied=False,
            ignored_reason=f"could not switch to {target_model}: {detail}",
            primary_family=primary_family,
        )

    failed_map: dict[tuple[str, str], dict[str, Any]] = session_clear.__dict__.setdefault("_complexity_failed_switches", {})
    # F7/G2/G3: A failed relaunch (or any non-applied result where the old pane was/may have been killed)
    # MUST NOT fall through to `/clear` or deliver to a dead pane, MUST stop retrying until the Director
    # recovers the pane, and MUST alert the Director once with a working `--while-holding` command.
    if status != "refused" or pane_killed is not False:
        if callable(refresh):
            try:
                refresh(conn)
            except Exception:
                pass
        failed_map[(ticket_id, target_role)] = {
            "runtime": base_rt, "model": target_model, "effort": target_effort,
            "failed_proc": meta.get("pre_proc_key"), "pane_killed": pane_killed,
            "recovered": False, "detail": detail, "notification_id": notification_id, "wait_count": 1,
        }
        _rec.alert_relaunch_failure(
            session_clear, conn,
            ticket_id=ticket_id, role=target_role, runtime=base_rt,
            from_model=cur_model, configured_model=configured_model,
            target_model=target_model, target_effort=target_effort,
            status_val=status or "failed", detail=detail, pane_killed=pane_killed,
            replacement=switch_outcome.replacement_of(answer), from_runtime=str(meta.get("from_runtime") or ""),
            starts_again=role_session_loss.note(session_clear, conn, target_role, answer, action="apply-model",
                                                ticket_id=ticket_id),
        )
        if notification_id is not None:
            delay = _rec.backoff_seconds(session_clear.ledger, 1)
            session_clear.ledger.requeue(
                conn, notification_id, 1, f"complexity_switch_failed: {detail[:200]}", delay_seconds=delay,
            )
        return False

    # Clean non-transient refusal with pane explicitly untouched (pane_killed is False).
    failed_map[(ticket_id, target_role)] = {
        "runtime": base_rt, "model": target_model, "effort": target_effort,
        "failed_proc": meta.get("pre_proc_key"), "pane_killed": False,
        "recovered": True, "detail": detail, "notification_id": notification_id, "wait_count": 0,
    }
    ends = bool(meta.get("ends"))  # SYRD-1262: the Director is given the ticket, and told why
    if not ends and "process authority is not enabled" not in detail.lower():
        _rec.alert_relaunch_failure(
            session_clear, conn,
            ticket_id=ticket_id, role=target_role, runtime=base_rt,
            from_model=cur_model, configured_model=configured_model,
            target_model=target_model, target_effort=target_effort,
            status_val="refused", detail=detail, pane_killed=False,
        )
    if from_background and notification_id is not None:
        try:
            session_clear.ledger.requeue(
                conn, notification_id, attempts, "complexity_switch_refused_untouched", delay_seconds=0.0,
            )
        except Exception:
            pass
    return None if first_handoff or ends else True


def _reap_child(session_clear: Any, conn: Any, role: str, *, from_background: bool) -> tuple[bool, bool | None]:
    """Check a role's background `apply-model` child. Returns `(still_running, finalize_result)`."""
    children: dict[str, Any] = session_clear.__dict__.setdefault("_complexity_switch_children", {})
    child = children.get(role)
    if child is None:
        return False, None
    now_mono = time.monotonic()
    rc = child.poll()
    timed_out = False
    if rc is None:
        if now_mono < float(getattr(child, "deadline", now_mono + 1.0)):
            return True, None
        timed_out = True
        try:
            child.terminate()
            child.wait(timeout=5)
        except Exception:
            try:
                child.kill()
                child.wait(timeout=2)
            except Exception:
                pass
    else:
        child.wait()
    children.pop(role, None)
    out = err = ""
    for handle, name in zip(getattr(child, "outputs", None) or (), ("out", "err")):
        try:
            handle.seek(0)
            if name == "out":
                out = handle.read()
            else:
                err = handle.read()
        finally:
            handle.close()
    answer: dict[str, Any] = {}
    lines = [line for line in str(out or "").strip().splitlines() if line.strip()]
    if lines:
        try:
            parsed = json.loads(lines[-1])
            if isinstance(parsed, dict):
                answer = parsed
        except ValueError:
            pass
    if timed_out and "status" not in answer:
        answer = {"status": "failed", "pane_killed": None,
                  "detail": f"complexity switch helper timed out after {int(SWITCH_TIMEOUT_SECONDS)}s"}
    elif "status" not in answer:
        answer["status"] = "failed"
        answer.setdefault("pane_killed", None)
        answer.setdefault("detail", (err or "").strip() or f"helper exited {getattr(child, 'returncode', 1)}")
    result = _finalize_switch(session_clear, conn, getattr(child, "meta", {}), answer, from_background=from_background)
    return False, result


def reap_switches(listener: Any, conn: Any) -> int:
    """Poll and finalize any in-flight background complexity switches without blocking the listener."""
    sc = getattr(listener, "session_clear", None)
    if sc is None:
        return 0
    children: dict[str, Any] = sc.__dict__.get("_complexity_switch_children") or {}
    reaped = 0
    for role in list(children):
        still_running, _ = _reap_child(sc, conn, role, from_background=True)
        if not still_running:
            reaped += 1
    _rec.check_recovered_panes(sc, conn)
    return reaped


def _launch_switch(
    session_clear: Any,
    conn: Any,
    meta: dict[str, Any],
    *,
    switcher: Callable[..., dict[str, Any]] | None = None,
    resume_session_id: str = "",
    environ: Mapping[str, str] | None = None,
    spawn: Callable[..., Any] = subprocess.Popen,
) -> bool | None:
    ticket_id = str(meta["ticket_id"])
    target_role = str(meta["target_role"])
    still_running, reaped_res = _reap_child(session_clear, conn, target_role, from_background=False)
    if still_running:
        session_clear.ledger.requeue(
            conn, meta["notification_id"], meta["attempts"],
            "complexity_switch_in_flight", delay_seconds=SWITCH_POLL_REQUEUE_SECONDS,
        )
        return False
    if reaped_res is not None:
        return reaped_res
    retry_after = (session_clear.__dict__.get("_complexity_retry_after") or {}).get((ticket_id, target_role))
    if retry_after is not None:
        remaining = retry_after - time.monotonic()
        if remaining > 0.05:
            session_clear.ledger.requeue(
                conn, meta["notification_id"], meta["attempts"],
                "complexity_switch_backoff", delay_seconds=max(0.5, remaining),
            )
            return False

    fn = switcher or getattr(session_clear, "complexity_switcher", None)
    if callable(fn):
        call_kwargs: dict[str, Any] = {
            "role": target_role,
            "runtime": meta["base_rt"],
            "model": meta["target_model"],
            "effort": meta["target_effort"],
        }
        if resume_session_id:
            try:
                answer = fn(**call_kwargs, resume_session_id=resume_session_id)
            except TypeError:
                answer = fn(**call_kwargs)
        else:
            answer = fn(**call_kwargs)
        return _finalize_switch(session_clear, conn, meta, answer if isinstance(answer, dict) else {})

    env = os.environ if environ is None else environ
    if str(env.get("TICKET_BOARD_PROCESS_AUTHORITY") or "").strip() != "1":
        return _finalize_switch(
            session_clear, conn, meta,
            {"status": "refused", "transient": False, "pane_killed": False, "detail": "process authority is not enabled"},
        )
    project = _rec.project_name(session_clear, env)
    if not project:
        return _finalize_switch(
            session_clear, conn, meta,
            {"status": "refused", "transient": False, "pane_killed": False, "detail": "TICKET_BOARD_PROJECT is unset"},
        )
    try:
        cfg_path = _project_config_path(project, env)
    except Exception as exc:
        return _finalize_switch(
            session_clear, conn, meta,
            {"status": "refused", "transient": False, "pane_killed": False,
             "detail": f"cannot resolve project config: {exc}"},
        )

    cmd = [
        sys.executable, str(SWITCH_SCRIPT), "apply-model", project,
        "--config", str(cfg_path),
        "--role", target_role,
        "--runtime", meta["base_rt"],
        "--model", meta["target_model"],
        "--effort", meta["target_effort"],
    ]
    if meta.get("from_runtime") and meta["base_rt"] in api_credits.API_CREDITS_RUNTIMES:
        cmd.extend(["--billing", api_credits.API_CREDITS_BILLING])
    if resume_session_id:
        cmd.extend(["--resume-session", resume_session_id])
    out, err = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
    try:
        proc = spawn(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, text=True, start_new_session=True)
    except Exception as exc:
        out.close()
        err.close()
        return _finalize_switch(
            session_clear, conn, meta,
            {"status": "refused", "transient": False, "pane_killed": False,
             "detail": f"could not start complexity switch helper: {exc}"},
        )
    proc.outputs = (out, err)
    proc.meta = meta
    proc.deadline = time.monotonic() + SWITCH_TIMEOUT_SECONDS
    session_clear.__dict__.setdefault("_complexity_switch_children", {})[target_role] = proc
    session_clear.ledger.requeue(
        conn, meta["notification_id"], meta["attempts"],
        "complexity_switch_in_flight", delay_seconds=SWITCH_POLL_REQUEUE_SECONDS,
    )
    return False


def note_non_ephemeral_if_rated(
    conn: Any,
    ticket_id: str,
    target_role: str,
    *,
    runtime: str = "",
    gate: Any = None,
) -> bool:
    """When a rated ticket reaches a non-ephemeral implementer, record why complexity was ignored (never half-applies)."""
    if not _has_applied_fn(conn):
        return False
    role_def = _role_definition(conn, target_role)
    if not _is_implementer_role(role_def) or (role_def or {}).get("ephemeral") is True:
        return False
    level, _ = _ticket_complexity_row(conn, ticket_id)
    if level is None:
        return False
    running_model, running_effort = _running_model_effort(gate, target_role, conn=conn)
    rt = runtime or str((role_def or {}).get("runtime") or "")
    _note_applied(
        conn,
        ticket_id=ticket_id,
        role=target_role,
        runtime=rt,
        model=running_model or "",
        effort=running_effort or "",
        complexity=level,
        applied=False,
        ignored_reason=NON_EPHEMERAL_REASON,
        primary_family=provider_fallback.model_family(rt, running_model or ""),
    )
    return True


def switch_needed(session_clear: Any, conn: Any, ticket_id: str, target_role: str) -> bool:
    """Whether a subsequent hand-off needs complexity model enforcement or recording (F3)."""
    children: dict[str, Any] = session_clear.__dict__.get("_complexity_switch_children") or {}
    if target_role in children:
        return True
    plan = _resolve_plan(session_clear, conn, ticket_id, target_role)
    if plan and attempt_restart.waits(plan):
        return True
    if not plan or plan.get("non_ephemeral") or plan.get("error"):
        return False
    if plan["matches"]:
        return False
    hold = _rec.failure_hold_decision(session_clear, conn, ticket_id, target_role, plan, note_applied_fn=_note_applied)
    return hold != "bypass" or attempt_restart.ends(plan)


def should_skip_continuation(session_clear: Any, conn: Any, ticket_id: str, target_role: str) -> bool:
    """If a package sibling continuation would run a ticket on the wrong complexity model, start fresh instead (F3)."""
    plan = _resolve_plan(session_clear, conn, ticket_id, target_role)
    if not plan or plan.get("non_ephemeral"):
        return False
    if plan.get("restart"):  # SYRD-1262: a new session is what was asked for
        return True
    return not plan.get("error") and not plan["matches"]


def note_continued(session_clear: Any, conn: Any, ticket_id: str, target_role: str) -> None:
    """Record complexity application when a sibling continuation runs on a matching model."""
    plan = _resolve_plan(session_clear, conn, ticket_id, target_role)
    if not plan or plan.get("non_ephemeral") or plan.get("error"):
        return
    res = plan["res"]
    if plan["level"] is not None:
        _note_applied(
            conn,
            ticket_id=ticket_id,
            role=target_role,
            runtime=plan["base_rt"],
            model=plan["cur_model"] or plan["target_model"],
            effort=plan["cur_effort"] or plan["target_effort"],
            complexity=plan["level"],
            applied=res.applied,
            ignored_reason=res.ignored_reason or ("" if res.applied else res.reason),
            primary_family=plan["primary_family"],
        )


def _restart_waits(session_clear: Any, conn: Any, notification_id: int, attempts: int, why: str) -> bool:
    session_clear.ledger.requeue(conn, notification_id, attempts, f"restart_waits: {why}", delay_seconds=attempt_restart.WAIT_SECONDS)
    return False


def _restart_ends(session_clear: Any, conn: Any, notification_id: int, restart: Mapping[str, Any], why: str) -> bool:
    """No stronger model does it: the Director decides, and this hand-over is over."""
    session_clear.logger.warning("%s is not done again: %s", restart["ticket_id"], why)
    attempt_restart.to_director(conn, restart, why)
    session_clear.ledger.discard(conn, notification_id, "restart_to_director")
    return False


def before_clear(
    session_clear: Any,
    conn: Any,
    *,
    notification_id: int,
    ticket_id: str,
    target_role: str,
    kind: str,
    target: str,
    attempts: int,
    keep_model_reason: str = "",
    switcher: Callable[..., dict[str, Any]] | None = None,
    available_models: list[str] | None = None,
    configured_lookup: Callable[[str], tuple[str, str] | None] | None = None,
    running_lookup: Callable[[Any, str], tuple[str | None, str | None]] | None = None,
) -> bool | None:
    """Resolve and apply per-ticket complexity before an ephemeral implementer's first fresh session clear."""
    plan = _resolve_plan(
        session_clear, conn, ticket_id, target_role,
        available_models=available_models,
        configured_lookup=configured_lookup,
        running_lookup=running_lookup,
    )
    if not plan:
        return None
    if plan.get("non_ephemeral"):
        if plan["level"] is not None:
            _note_applied(
                conn, ticket_id=ticket_id, role=target_role, runtime=plan["runtime"],
                model=plan["cur_model"], effort=plan["cur_effort"], complexity=plan["level"],
                applied=False, ignored_reason=NON_EPHEMERAL_REASON,
                primary_family=provider_fallback.model_family(plan["runtime"], plan["cur_model"]),
            )
        return None
    restart = plan.get("restart")
    # Once the Director gave the ticket out again, it runs on the strongest there is, even one that was had.
    again = bool(restart) and restart["outcome"] == "again" and not restart["submitted"]
    if restart:
        attempt_restart.keep(session_clear, conn, restart)
    if again and not plan.get("config_read_error") and (plan.get("error") or not plan["new_model"]):
        return _restart_ends(session_clear, conn, notification_id, restart, (
            f"no stronger model could be chosen: {plan['error']}" if plan.get("error") else
            "there is no stronger model for it than the one that failed"))
    if why := attempt_restart.waits(plan, keep_model_reason):
        return _restart_waits(session_clear, conn, notification_id, attempts, why)
    if plan.get("error"):
        if plan.get("config_read_error"):
            session_clear.logger.warning(
                "Complexity check for %s (%s) left pane as it is: %s",
                ticket_id, target_role, plan["error"],
            )
        if plan["level"] is not None or not plan.get("config_read_error"):
            _note_applied(
                conn, ticket_id=ticket_id, role=target_role, runtime=plan["base_rt"],
                model=plan["cur_model"], effort=plan["cur_effort"], complexity=plan["level"],
                applied=False, ignored_reason=plan["error"], primary_family=plan["primary_family"],
            )
        return None

    res = plan["res"]
    if plan["matches"]:
        if plan["level"] is not None or plan.get("ticket_allow_fable"):
            _note_applied(
                conn, ticket_id=ticket_id, role=target_role, runtime=plan["base_rt"],
                model=plan["target_model"] or plan["cur_model"],
                effort=plan["target_effort"] or plan["cur_effort"],
                complexity=plan["level"], applied=res.applied,
                ignored_reason=res.ignored_reason or ("" if res.applied else res.reason),
                primary_family=plan["primary_family"],
            )
        return None

    if keep_model_reason:
        _note_applied(
            conn, ticket_id=ticket_id, role=target_role,
            runtime=str(plan.get("from_runtime") or plan["base_rt"]),
            model=plan["cur_model"], effort=plan["cur_effort"], complexity=plan["level"],
            applied=False, ignored_reason=keep_model_reason, primary_family=plan["primary_family"],
        )
        return None

    hold = _rec.failure_hold_decision(
        session_clear, conn, ticket_id, target_role, plan, note_applied_fn=_note_applied, notification_id=notification_id,
    )
    if hold == "wait":
        return False
    cannot = f"{plan['target_model']} could not be started for it"
    if hold == "bypass":
        return _restart_ends(session_clear, conn, notification_id, restart, cannot) if attempt_restart.ends(plan) else None

    meta = {
        "ticket_id": ticket_id, "target_role": target_role, "notification_id": notification_id,
        "kind": kind, "target": target, "attempts": attempts, "first_handoff": True, "from_runtime": plan["from_runtime"], "chosen": plan["chosen"],
        "restart": bool(restart), "ends": attempt_restart.ends(plan),
        "base_rt": plan["base_rt"], "base_model": plan.get("base_model", ""),
        "target_model": plan["target_model"], "target_effort": plan["target_effort"],
        "cur_model": plan["cur_model"], "cur_effort": plan["cur_effort"], "level": plan["level"],
        "res": res, "primary_family": plan["primary_family"],
        "pre_proc_key": _rec.registered_proc_key(session_clear.gate(), target_role),
        "started_at": datetime.now(timezone.utc), "started_epoch": time.time(),
    }
    switched = _launch_switch(session_clear, conn, meta, switcher=switcher)
    return _restart_ends(session_clear, conn, notification_id, restart, cannot) if switched is None and attempt_restart.ends(plan) else switched


def _own_session_id_if_held(conn: Any, gate: Any, ticket_id: str, role: str) -> str:
    """Return `session_id` if the pane currently holds `ticket_id`'s own recorded session (safe to resume on upgrade)."""
    start = session_context.last_session_start(gate, role)
    if not start or session_context._other_process(gate, role, start):
        return ""
    live_sid = str(start.get("session_id") or "").strip()
    if not live_sid:
        return ""
    try:
        row = conn.execute(
            "SELECT 1 FROM ticket_board.ticket_role_sessions "
            "WHERE ticket_id = %s AND role = %s AND session_id = %s LIMIT 1",
            (ticket_id, role, live_sid),
        ).fetchone()
    except Exception:
        return ""
    return live_sid if row is not None else ""


def before_subsequent_handoff(
    session_clear: Any,
    conn: Any,
    *,
    notification_id: int,
    ticket_id: str,
    target_role: str,
    kind: str,
    target: str,
    attempts: int,
    keep_model_reason: str = "",
    switcher: Callable[..., dict[str, Any]] | None = None,
) -> bool | None:
    """Ensure the pane runs the right model on subsequent hand-offs (Audit raise, returning ticket, rework; F3).

    Returns:
      * False -- switch in flight / busy / failed (notification already requeued); caller must defer.
      * True  -- switch completed; caller may proceed (on pull board, `session_context` still restores if needed).
      * None  -- no switch needed (already matches, parked, or non-resumable pull conversation kept and recorded).
    """
    plan = _resolve_plan(session_clear, conn, ticket_id, target_role)
    if plan and (why := attempt_restart.waits(plan, keep_model_reason)):
        return _restart_waits(session_clear, conn, notification_id, attempts, why)
    if not plan or plan.get("non_ephemeral") or plan.get("error"):
        if plan and plan.get("config_read_error"):
            session_clear.logger.warning(
                "Complexity check for %s (%s) left pane as it is: %s",
                ticket_id, target_role, plan["error"],
            )
        return None

    res = plan["res"]
    if plan["matches"]:
        if plan["level"] is not None or plan.get("ticket_allow_fable"):
            _note_applied(
                conn, ticket_id=ticket_id, role=target_role, runtime=plan["base_rt"],
                model=plan["target_model"] or plan["cur_model"],
                effort=plan["target_effort"] or plan["cur_effort"],
                complexity=plan["level"], applied=res.applied,
                ignored_reason=res.ignored_reason or ("" if res.applied else res.reason),
                primary_family=plan["primary_family"],
            )
        return None

    if keep_model_reason:
        _note_applied(
            conn, ticket_id=ticket_id, role=target_role,
            runtime=str(plan.get("from_runtime") or plan["base_rt"]),
            model=plan["cur_model"], effort=plan["cur_effort"], complexity=plan["level"],
            applied=False, ignored_reason=keep_model_reason, primary_family=plan["primary_family"],
        )
        return None

    pulled = _is_pull_board(conn)
    resume_sid = ""
    if pulled:
        status = session_context._status(conn, ticket_id, target_role)
        if status.get("parked"):
            return None
        ctx = status.get("context") or {}
        if plan["base_rt"] not in session_context.RESUME_COMMANDS:
            if not session_context.needs_action(status, session_clear.gate(), target_role):
                _note_applied(
                    conn, ticket_id=ticket_id, role=target_role, runtime=plan["base_rt"],
                    model=plan["cur_model"], effort=plan["cur_effort"], complexity=plan["level"],
                    applied=False,
                    ignored_reason=(
                        f"kept bound conversation on {plan['cur_model']}; "
                        f"{plan['base_rt']} cannot switch model while preserving a pulled conversation"
                    ),
                    primary_family=plan["primary_family"],
                )
            return None
        if ctx.get("state") == "bound" and ctx.get("session_id"):
            resume_sid = str(ctx["session_id"])
    elif plan["base_rt"] in session_context.RESUME_COMMANDS:
        resume_sid = _own_session_id_if_held(conn, session_clear.gate(), ticket_id, target_role)
    if plan["from_runtime"]:
        resume_sid = ""  # one CLI cannot take up another's conversation

    hold = _rec.failure_hold_decision(
        session_clear, conn, ticket_id, target_role, plan, note_applied_fn=_note_applied, notification_id=notification_id,
    )
    if hold == "wait":
        return False
    ends = (session_clear, conn, notification_id, plan["restart"], f"{plan['target_model']} could not be started for it")
    if hold == "bypass":
        return _restart_ends(*ends) if attempt_restart.ends(plan) else None

    meta = {
        "ticket_id": ticket_id, "target_role": target_role, "notification_id": notification_id,
        "kind": kind, "target": target, "attempts": attempts, "first_handoff": False, "from_runtime": plan["from_runtime"], "chosen": plan["chosen"],
        "ends": attempt_restart.ends(plan),
        "base_rt": plan["base_rt"], "base_model": plan.get("base_model", ""),
        "target_model": plan["target_model"], "target_effort": plan["target_effort"],
        "cur_model": plan["cur_model"], "cur_effort": plan["cur_effort"], "level": plan["level"],
        "res": res, "primary_family": plan["primary_family"],
        "pre_proc_key": _rec.registered_proc_key(session_clear.gate(), target_role),
        "started_at": datetime.now(timezone.utc), "started_epoch": time.time(),
    }
    switched = _launch_switch(session_clear, conn, meta, switcher=switcher, resume_session_id=resume_sid)
    return _restart_ends(*ends) if switched is None and attempt_restart.ends(plan) else switched


# Re-export token usage helpers from complexity_usage so complexity_session stays concise.
from . import complexity_usage as _usage

parse_claude_usage = _usage.parse_claude_usage
parse_codex_usage = _usage.parse_codex_usage
find_session_transcript = _usage.find_session_transcript
usage_for_session = _usage.usage_for_session


def on_delivered(listener: Any, conn: Any, *, ticket_id: str, target_role: str, kind: str, payload: str = "") -> None:
    return _usage.on_delivered(
        listener, conn, ticket_id=ticket_id, target_role=target_role, kind=kind, payload=payload, running_lookup=_running_model_effort,
    )


def run_usage(listener: Any, conn: Any, *, now: float | None = None, home: Path | None = None) -> int:
    recorded = _usage.run_usage(listener, conn, now=now, home=home, reap_fn=reap_switches, running_lookup=_running_model_effort)
    model_tries.run_pass(listener, conn, now=now, home=home)
    return recorded
