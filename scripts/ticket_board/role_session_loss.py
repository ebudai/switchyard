"""A role that a failed switch left without a session is started again by the board (SYRD-1155).

A switch of provider or model ends the role's old pane, then starts the new one. When that start failed the role stayed
down: its notices were requeued for want of a runtime, and nothing started it. On 2026-12-24 three implementers waited
up to 53 minutes for a person.

Both switches report such an end here (`note`), and it is kept in the database (`role_session_losses`, pgu1111), since the
second start can be days and a listener restart away. Then, on each listener pass (`run`):

1. **At once**, on what the failed switch leaves as the role's setting: the fallback it was moving to or is recorded on,
   else its primary. A setting whose provider is held is passed over.
2. **When the hold ends**: on the primary once its provider is free, or on the fallback the failed switch was leaving, if
   that one is free first.

After the second the Director is told and the board stops trying. The first failure is the switch's own notice; a failed
first start is told too, with the launcher's words.

A refusal made no start, so the last try is never used up by one. What passes by itself (a board that does not answer, a
restart in flight, a session somebody just started) is asked again shortly, and nobody is told. What a person has to
settle (a CLI not trusted yet, the model policy) is told once: the first try is then passed over, as for a held provider,
and the last is asked again until it can be made.

Nothing is started while work is paused or drained, in a project that is stopped, or for a role somebody stopped or
switched off; the helper asks that again under the lock a stop takes. A role with a live registered process has its
session back, whoever started it, and its loss is closed. While a role is lost, nothing else switches it.

`switching` is the other half: while a role's fallback switch is under way its new pane is registered and the board still
records the old setting, so nothing may be delivered or decided from that record. That is how two of the three second
switches were started, one of them to the provider that was held.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from . import api_credits, demand_start, peer_identity, switch_outcome

SWITCH_SCRIPT = Path(__file__).resolve().parents[1] / "provider_fallback_switch.py"
#: Between two asks for one role when the first could not be made: a stopped project, or another restart in flight.
RETRY_SECONDS = 30.0
#: The same where a person has to settle something first.
REFUSED_RETRY_SECONDS = 300.0
#: A start waits up to 90 seconds for the board to register its pane.
START_TIMEOUT_SECONDS = 180.0


def _one(conn: Any, sql: str, params: tuple = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    value = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else None
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", "replace")
    return value


def _present(cache: Any, conn: Any) -> bool:
    present = cache.__dict__.get("_role_session_losses_present")
    if present is None:
        value = _one(conn, "SELECT to_regprocedure('ticket_board.open_role_session_losses()') IS NOT NULL")
        present = cache.__dict__["_role_session_losses_present"] = value is True or value in ("t", 1)
    return present


def _plain(facts: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in facts.items()
            if v is None or isinstance(v, (str, int, float, bool, datetime))}


def note(cache: Any, conn: Any, role: str, answer: Mapping[str, Any], *, action: str, ticket_id: str = "",
         switch: Mapping[str, Any] | None = None) -> bool:
    """Record that `answer`, a switch's result, left `role` without a session. False when it did not, or cannot say so."""
    if str(answer.get("status") or "") == "refused" or switch_outcome.replacement_of(answer) == "running":
        return False
    try:
        if not _present(cache, conn):
            return False
        loss = {"action": action, "ticket": ticket_id, "detail": switch_outcome.short(str(answer.get("detail") or "")),
                "switch": _plain(switch or {})}
        return _one(conn, "SELECT ticket_board.note_role_session_lost(%s, %s::jsonb)",
                    (role, json.dumps(loss, sort_keys=True))) is not None
    except Exception as exc:  # the switch's own notice still goes out, without the promise
        cache.logger.warning("Could not record that %s has no session: %s", role, exc)
        return False


def open_losses(listener: Any, conn: Any) -> dict[str, dict[str, Any]]:
    """Each role with no session, by name."""
    if not _present(listener, conn):
        return {}
    raw = _one(conn, "SELECT ticket_board.open_role_session_losses()")
    rows = json.loads(raw) if isinstance(raw, str) else raw
    return {str(row["role"]): row for row in rows or []}


def switching(listener: Any, role: str) -> bool:
    """Whether a switch of `role` to or from a fallback, or its start, is under way or not yet recorded."""
    children = (getattr(listener, "_provider_fallback_child", None), getattr(listener, "_role_start_child", None))
    return any(isinstance(meta := getattr(child, "meta", None), Mapping) and meta.get("role") == role for child in children)


def _live(row: Mapping[str, Any], proc_root: Path) -> bool:
    if not row.get("pid"):
        return False
    process = peer_identity.read_process(int(row["pid"]), proc_root=proc_root)
    return process is not None and process.start_time == int(row.get("start_time") or 0)


def _setting(runtime: Any, model: Any, effort: Any = "", billing: Any = "") -> dict[str, str]:
    return {"runtime": str(runtime or ""), "model": str(model or ""), "effort": str(effort or ""),
            "billing": str(billing or "")}


def _held(conn: Any, setting: Mapping[str, str], *, allowance: str = "") -> bool:
    from . import provider_fallback

    return bool(provider_fallback._target_hold(conn, setting["runtime"], setting["model"], billing=setting["billing"],
                                               allowance=allowance).get("held"))


def _primary(role_def: Mapping[str, Any], environ: Mapping[str, str]) -> dict[str, str]:
    from . import complexity_session

    configured = complexity_session._configured_primary_model_effort(str(role_def.get("name") or ""), environ) or ("", "")
    return _setting(role_def.get("runtime"), configured[0], configured[1], role_def.get("billing"))


def _choose(conn: Any, row: Mapping[str, Any], role_def: Mapping[str, Any], active: Mapping[str, Any] | None,
            environ: Mapping[str, str]) -> tuple[dict[str, str] | None, dict[str, Any] | None, bool]:
    """`(setting to start on, switch to record, whether it is the primary)`; no setting: its provider is held."""
    switch = dict((row.get("loss") or {}).get("switch") or {})
    primary = _primary(role_def, environ)
    primary_allowance = str((active or {}).get("primary_allowance") or "")
    free = not _held(conn, primary, allowance=primary_allowance) and not (
        active is not None and api_credits.lapsed_unchecked_hold(conn, active))
    moving = switch if switch.get("action") == "switch" else None
    if not row["attempts"]:
        if moving:
            to = _setting(moving["fallback_runtime"], moving["fallback_model"], moving.get("fallback_effort"),
                          moving.get("fallback_billing"))
            return (None if _held(conn, to) else to), moving, False
        if active is not None and switch.get("action") != "restore":
            to = _setting(active["fallback_runtime"], active["fallback_model"], active["fallback_effort"])
            return (None if _held(conn, to, allowance=str(active.get("fallback_allowance") or "")) else to), None, False
        return (primary if free else None), None, True
    if free:
        return primary, None, True
    if moving and active is not None:  # the failed switch was leaving this fallback, which the board still records
        to = _setting(active["fallback_runtime"], active["fallback_model"], active["fallback_effort"])
        if not _held(conn, to, allowance=str(active.get("fallback_allowance") or "")):
            return to, None, False
    return None, None, True


def _command(listener: Any, role: str) -> str:
    return f"switchyard restart-role {getattr(listener, 'project', '') or '<project>'} {role}"


def _tell(listener: Any, conn: Any, row: Mapping[str, Any], episode: str, message: str) -> None:
    from . import provider_fallback

    held = provider_fallback._reserved_ticket(conn, str(row["role"]))
    provider_fallback._alert_director_failure(
        listener, conn, str(row["role"]), f"lost-session:{row['id']}:{episode}",
        message.replace("{command}", _command(listener, str(row["role"])) + (f" --while-holding {held}" if held else "")))


def _failed(listener: Any, conn: Any, row: dict[str, Any], detail: str) -> None:
    """One start is used up. The first leaves the one at the hold's end; after the second a person must look."""
    role, last = str(row["role"]), row["attempts"] >= 1
    detail = switch_outcome.short(detail)
    _one(conn, "SELECT ticket_board.note_role_session_start(%s, %s)", (row["id"], detail))
    listener.logger.warning("Role %s has no session, and starting it again failed: %s", role, detail)
    row["attempts"] += 1
    if last:
        _one(conn, "SELECT ticket_board.end_role_session_loss(%s, 'gave_up')", (row["id"],))
        after = "The board does not try again. Start it with `{command}`."
    else:
        after = ("The board starts it once more when its provider's hold ends, or now if none stands. "
                 "To do it by hand: `{command}`.")
    _tell(listener, conn, row, f"start:{row['attempts']}", f"{role} has no session, and the board could not start it again: {detail}. {after}")


def _refused(listener: Any, conn: Any, row: dict[str, Any], detail: str, clock: Callable[[], float]) -> None:
    """Nothing was started, and a person has to settle why."""
    if not row["attempts"]:  # passed over: the next is on the primary, which may not have the same trouble
        return _failed(listener, conn, row, detail)
    role, detail = str(row["role"]), switch_outcome.short(detail)
    _say(listener, role, f"Role {role} has no session, and cannot be started: {detail}")
    listener._role_start_next_ask[row["id"]] = clock() + REFUSED_RETRY_SECONDS
    _tell(listener, conn, row, f"refused:{zlib.crc32(detail.encode()):08x}",
          f"{role} has no session, and the board cannot start it: {detail}. The board asks again every "
          f"{REFUSED_RETRY_SECONDS / 60:g} minutes and starts it once this is settled. To do it by hand: `{{command}}`.")


def _say(listener: Any, role: str, line: str) -> None:
    """Logged when it changes, not on every ask."""
    said = listener.__dict__.setdefault("_role_start_said", {})
    if said.get(role) != line:
        said[role] = line
        listener.logger.info("%s", line)


def _finish(listener: Any, conn: Any, child: Any, clock: Callable[[], float]) -> None:
    from . import provider_fallback

    meta = child.meta
    row, role = meta["row"], meta["role"]
    answer = _answer(child)
    status = str(answer.get("status") or "failed")
    if status == "started":
        _one(conn, "SELECT ticket_board.end_role_session_loss(%s, 'started')", (row["id"],))
        listener.logger.info("Started %s again after it was left without a session: %s / %s", role,
                             answer.get("runtime"), answer.get("model"))
        if meta["switch"]:
            provider_fallback._apply_switch_result(listener, conn, meta["switch"], {"status": "switched"})
        elif meta["primary"]:
            provider_fallback._apply_switch_result(
                listener, conn, {"action": "restore", "role": role, "handover": True, "reason": "primary_hold_cleared",
                                 "primary_runtime": answer.get("runtime"), "primary_model": answer.get("model")},
                {"status": "restored"})
        else:
            listener.refresh_workflow(conn)
        return
    if status == "refused" and answer.get("stopped") == "role":
        _one(conn, "SELECT ticket_board.end_role_session_loss(%s, 'stopped')", (row["id"],))
        listener.logger.info("Not starting %s again: %s", role, answer.get("detail"))
        return
    if status == "refused" and (answer.get("stopped") or provider_fallback._is_transient_refusal(answer)):
        _say(listener, role, f"Not starting {role} again yet: {answer.get('detail')}")
        return
    detail = str(answer.get("detail") or f"the start answered {status}")
    if status == "refused":
        _refused(listener, conn, row, detail, clock)
    else:
        _failed(listener, conn, row, detail)


def _answer(child: Any) -> dict[str, Any]:
    child.wait()
    texts = []
    for handle in child.outputs:
        handle.seek(0)
        texts.append(handle.read())
        handle.close()
    lines = [line for line in texts[0].splitlines() if line.strip()]
    try:
        parsed = json.loads(lines[-1]) if lines else {}
    except ValueError:
        parsed = {}
    if isinstance(parsed, dict) and parsed.get("status"):
        return parsed
    return {"status": "failed", "detail": switch_outcome.launcher_words(texts[1]) or f"the start helper exited {child.returncode}"}


def run(listener: Any, conn: Any, *, environ: Mapping[str, str] | None = None, spawn: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None) -> int:
    """One listener pass; returns how many starts were asked for. Never stops the listener."""
    environ, spawn, clock = os.environ if environ is None else environ, spawn or subprocess.Popen, clock or time.monotonic
    try:
        child = getattr(listener, "_role_start_child", None)
        if child is not None:
            if child.poll() is None:
                if clock() < child.deadline:
                    return 0
                child.kill()
            listener._role_start_child = None
            _finish(listener, conn, child, clock)
        if str(environ.get("TICKET_BOARD_PROCESS_AUTHORITY") or "").strip() != "1":
            return 0
        losses = open_losses(listener, conn)
        if not losses:
            return 0
        return _start_next(listener, conn, losses, environ=environ, spawn=spawn, clock=clock)
    except Exception as exc:  # logged; the pass matters more
        listener.logger.warning("Starting roles without a session failed: %s", exc)
        return 0


def _start_next(listener: Any, conn: Any, losses: Mapping[str, dict[str, Any]], *, environ: Mapping[str, str],
                spawn: Callable[..., Any], clock: Callable[[], float]) -> int:
    from . import provider_fallback

    gate = getattr(listener.activity_gate, "__self__", None)
    proc_root = Path(getattr(gate, "proc_root", None) or peer_identity.PROC_ROOT)
    declared = {str(r.get("name")): r for r in (getattr(listener, "workflow", None) or {}).get("roles") or []}
    next_ask: dict[int, float] = listener.__dict__.setdefault("_role_start_next_ask", {})
    for role, row in losses.items():
        role_def = declared.get(role) or {}
        if _live(row, proc_root):
            _one(conn, "SELECT ticket_board.end_role_session_loss(%s, 'running')", (row["id"],))
            continue
        if not role_def.get("active") or role_def.get("ephemeral") is not True:
            _one(conn, "SELECT ticket_board.end_role_session_loss(%s, 'stopped')", (row["id"],))
            continue
        if row["paused"] or switching(listener, role) or clock() < next_ask.get(row["id"], float("-inf")):
            continue
        active = provider_fallback._active_fallback_map(conn).get(role)
        setting, switch, primary = _choose(conn, row, role_def, active, environ)
        if setting is None:
            if not row["attempts"]:  # nothing to start at once: its provider is held
                _one(conn, "SELECT ticket_board.note_role_session_start(%s, 'its provider is held')", (row["id"],))
            continue
        config_path = demand_start._config_path(listener.project, environ)
        cmd = [sys.executable, str(SWITCH_SCRIPT), "start", listener.project, "--config", str(config_path), "--role", role]
        if not primary:
            for name, value in setting.items():
                if value:
                    cmd.extend([f"--{name}", value])
        out, err = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
        next_ask[row["id"]] = clock() + RETRY_SECONDS
        try:
            child = spawn(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, text=True, start_new_session=True)
        except OSError as exc:
            out.close()
            err.close()
            _refused(listener, conn, row, f"the start helper could not run: {exc}", clock)
            continue
        child.outputs, child.deadline = (out, err), clock() + START_TIMEOUT_SECONDS
        child.meta = {"role": role, "row": row, "switch": switch, "primary": primary}
        listener._role_start_child = child
        listener.logger.info("Role %s was left without a session; starting it again on %s", role,
                             "its primary" if primary else f"{setting['runtime']} / {setting['model']}")
        return 1
    return 0
