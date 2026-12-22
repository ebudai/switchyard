"""Unattended dismissal and recovery for `agy`'s quota-limit menu (SYRD-1061).

Invariants:
1. Whenever `agy`'s "Quota limit reached" menu (both title and `"esc Close"` footer)
   is open on an `agy` pane -- when a hold begins, during it, when it ends, or
   before any delivery with no hold recorded -- close it with `Escape` ONLY
   (never Enter, because the first option is "Upgrade your plan"), then re-read
   the screen to confirm it closed. Up to 2 Esc tries per attempt.
2. If still open after 2 Esc tries AND quota is back AND no background command
   or execution lease is running under the pane, restart that role once with its
   conversation resumed (`scripts/agy_menu_recover.py`, using `restart-role`'s
   path and refusals). A restart is never the first step.
3. An unrecognised menu (`provider_prompt:menu`) in an `agy` pane whose allowance
   ran out while it was open or just before gets NO key, but gets the same
   restart and retries once quota is back. Any other menu (no outage) gets no
   key and no restart.
4. Recovery never waits for a person: if a background command is running, retry
   when it ends; if restart is refused/fails or a menu remains, retry the whole
   sequence after 5, 15, 30 minutes, then every hour, until the menu clears.
   Never two attempts at once. Tell the Director once for information.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from . import demand_start, provider_prompt, provider_refusal
from .tmux_target import exact_tmux_target

RECOVER_SCRIPT = Path(__file__).resolve().parents[1] / "agy_menu_recover.py"
MAX_ESC_TRIES = 2
DEFAULT_RETRY_DELAYS = (300.0, 900.0, 1800.0, 3600.0)
RETRY_DELAYS_ENV = "TICKET_BOARD_AGY_MENU_RETRY_DELAYS"
OUTAGE_MEMORY_SECONDS = 1800.0


@dataclass
class MenuEpisode:
    episode_id: str
    kind: str  # "agy_quota_limit" or "menu"
    first_seen_at: float
    esc_tries: int = 0
    next_attempt_at: float = 0.0
    retry_index: int = 0
    director_notified: bool = False
    waiting_for_background: bool = False
    child: Any = None
    child_outputs: tuple[Any, Any] | None = None


class AgyMenuRecoveryState:
    def __init__(self) -> None:
        self.episodes: dict[str, MenuEpisode] = {}
        self.last_outage_at: dict[str, float] = {}
        self._seq: int = 0

    def next_episode_id(self, role: str, now: float) -> str:
        self._seq += 1
        return f"{role}-{int(now * 1000)}-{self._seq}"


def state_for(gate: Any) -> AgyMenuRecoveryState:
    st = gate.__dict__.get("_agy_menu_recovery")
    if not isinstance(st, AgyMenuRecoveryState):
        st = AgyMenuRecoveryState()
        gate.__dict__["_agy_menu_recovery"] = st
    return st


def note_outage(gate: Any, role: str, now: float) -> None:
    """Record that `role`'s agy allowance was out at `now`."""
    st = state_for(gate)
    prev = st.last_outage_at.get(role, 0.0)
    if now > prev:
        st.last_outage_at[role] = now


def retry_delays(gate: Any, environ: Mapping[str, str] | None = None) -> tuple[float, ...]:
    custom = getattr(gate, "agy_menu_retry_delays", None)
    if isinstance(custom, (tuple, list)) and custom:
        return tuple(float(x) for x in custom)
    env = os.environ if environ is None else environ
    raw = str(env.get(RETRY_DELAYS_ENV, "") or "").strip()
    if raw:
        try:
            vals = tuple(float(part.strip()) for part in raw.split(",") if part.strip())
            if vals:
                return vals
        except ValueError:
            pass
    return DEFAULT_RETRY_DELAYS


def _capture_lines(gate: Any, target: str) -> list[str] | None:
    try:
        capture = gate.capture_pane_runner(
            ["tmux", "capture-pane", "-p", "-t", exact_tmux_target(target)],
            check=True,
            text=True,
            capture_output=True,
            timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return capture.stdout.splitlines()


def _send_escape(gate: Any, target: str) -> bool:
    press = getattr(gate, "key_runner", None) or subprocess.run
    try:
        press(
            ["tmux", "send-keys", "-t", exact_tmux_target(target), "Escape"],
            check=True,
            text=True,
            capture_output=True,
            timeout=2.0,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _clear_open_prompt_cache(gate: Any, target: str) -> None:
    cache = getattr(gate, "_open_prompt_by_target", None)
    if isinstance(cache, dict):
        cache.pop(target, None)


def _has_background_work(conn: Any, gate: Any, role: str, registration: Mapping[str, Any]) -> bool:
    """True if a background command or open execution lease is running under the role's pane."""
    try:
        row = conn.execute(
            "SELECT 1 FROM ticket_board.execution_leases WHERE role = %s AND ended_at IS NULL LIMIT 1",
            (role,),
        ).fetchone()
        if row:
            return True
    except Exception:
        pass
    target = getattr(gate, "role_targets", {}).get(role)
    if target and hasattr(gate, "state_store"):
        try:
            st = gate.state_store.read(target)
            if st is not None and getattr(st, "background_tasks", None):
                return True
        except OSError:
            pass
    table_reader = getattr(gate, "process_table_reader", None)
    pid = registration.get("pid")
    if callable(table_reader) and pid:
        try:
            from . import notify_listener as nl

            table = list(table_reader())
            sample = nl.descendant_work_sample(int(pid), table)
            if getattr(sample, "observed", False) and (
                getattr(sample, "detached", None) or getattr(sample, "descendants", None)
            ):
                return True
        except Exception:
            pass
    return False


def _alert_director_once(listener: Any, conn: Any, role: str, ep: MenuEpisode, message: str) -> None:
    if ep.director_notified:
        return
    ep.director_notified = True
    try:
        present = getattr(listener, "_agy_menu_recovery_notice_present", None)
        if present is None:
            row = conn.execute(
                "SELECT to_regprocedure('ticket_board.note_agy_menu_recovery(text, text, text)') IS NOT NULL"
            ).fetchone()
            val = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else False
            present = listener._agy_menu_recovery_notice_present = val is True or val in ("t", b"t", 1)
        if present:
            conn.execute(
                "SELECT ticket_board.note_agy_menu_recovery(%s, %s, %s)",
                (role, ep.episode_id, message),
            )
    except Exception as exc:
        listener.logger.warning("Failed to send agy menu recovery notice for %s: %s", role, exc)


def _schedule_retry(gate: Any, ep: MenuEpisode, now: float, *, environ: Mapping[str, str] | None = None) -> float:
    delays = retry_delays(gate, environ)
    delay = delays[min(ep.retry_index, len(delays) - 1)]
    ep.retry_index += 1
    ep.esc_tries = 0  # Retry the whole sequence (including Esc tries for recognised menu).
    ep.next_attempt_at = now + delay
    return delay


def _close_child_outputs(ep: MenuEpisode) -> None:
    if ep.child_outputs is not None:
        for handle in ep.child_outputs:
            try:
                handle.close()
            except OSError:
                pass
        ep.child_outputs = None


def _handle_restart_answer(
    listener: Any,
    conn: Any,
    gate: Any,
    st: AgyMenuRecoveryState,
    role: str,
    target: str,
    ep: MenuEpisode,
    answer: Mapping[str, Any],
    *,
    now: float,
    environ: Mapping[str, str] | None = None,
) -> None:
    status = str(answer.get("status") or "")
    detail = str(answer.get("detail") or "").strip()[:300]
    if status == "restarted":
        listener.refresh_workflow(conn)
        _clear_open_prompt_cache(gate, target)
        after = _capture_lines(gate, target)
        after_prompt = provider_prompt.open_prompt(after) if after is not None else None
        if after_prompt is None or after_prompt.kind not in ("agy_quota_limit", "menu"):
            listener.logger.info("agy menu recovery: restarted %s and cleared menu", role)
            st.episodes.pop(role, None)
            return
        delay = _schedule_retry(gate, ep, now, environ=environ)
        listener.logger.warning(
            "agy menu recovery: %s restarted but menu still present; retrying in %.0fs", role, delay
        )
        return
    delay = _schedule_retry(gate, ep, now, environ=environ)
    listener.logger.warning(
        "agy menu recovery: restart for %s %s (%s); retrying in %.0fs",
        role, status or "failed", detail, delay,
    )


def _reap_restart_child(
    listener: Any,
    conn: Any,
    gate: Any,
    st: AgyMenuRecoveryState,
    role: str,
    target: str,
    ep: MenuEpisode,
    *,
    now: float,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Returns True if a restart child is still running (caller must not start another)."""
    if ep.child is None:
        return False
    rc = ep.child.poll()
    if rc is None:
        return True
    out = err = ""
    if ep.child_outputs is not None:
        out_f, err_f = ep.child_outputs
        try:
            out_f.seek(0)
            out = out_f.read()
            err_f.seek(0)
            err = err_f.read()
        finally:
            _close_child_outputs(ep)
    ep.child = None
    answer: dict[str, Any] = {}
    lines = [line for line in str(out or "").strip().splitlines() if line.strip()]
    if lines:
        try:
            parsed = json.loads(lines[-1])
            if isinstance(parsed, dict):
                answer = parsed
        except ValueError:
            pass
    if "status" not in answer:
        answer["status"] = "failed"
    if "detail" not in answer:
        answer["detail"] = (err or "").strip() or f"helper exited {rc}"
    _handle_restart_answer(listener, conn, gate, st, role, target, ep, answer, now=now, environ=environ)
    return False


def _launch_restart(
    listener: Any,
    conn: Any,
    gate: Any,
    st: AgyMenuRecoveryState,
    role: str,
    target: str,
    ep: MenuEpisode,
    *,
    now: float,
    environ: Mapping[str, str] | None = None,
) -> None:
    env = os.environ if environ is None else environ
    # Injectable restarter for deterministic tests (never calls real agy).
    restarter = getattr(listener, "agy_menu_restarter", None) or getattr(gate, "agy_menu_restarter", None)
    if callable(restarter):
        try:
            answer = restarter(role)
        except Exception as exc:
            answer = {"status": "failed", "detail": str(exc)}
        _handle_restart_answer(
            listener, conn, gate, st, role, target, ep,
            answer if isinstance(answer, Mapping) else {"status": "failed"},
            now=now, environ=env,
        )
        return
    if str(env.get("TICKET_BOARD_PROCESS_AUTHORITY") or "").strip() != "1":
        return
    project = str(getattr(listener, "project", "") or "")
    if not project:
        return
    config_path = demand_start._config_path(project, env)
    cmd = [sys.executable, str(RECOVER_SCRIPT), project, "--config", str(config_path), "--role", role]
    spawn: Callable[..., Any] = (
        getattr(listener, "agy_menu_spawn", None)
        or getattr(gate, "agy_menu_spawn", None)
        or subprocess.Popen
    )
    out_f, err_f = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
    try:
        proc = spawn(cmd, stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f, text=True, start_new_session=True)
    except Exception as exc:
        out_f.close()
        err_f.close()
        _handle_restart_answer(
            listener, conn, gate, st, role, target, ep,
            {"status": "failed", "detail": f"could not start recovery helper: {exc}"},
            now=now, environ=env,
        )
        return
    ep.child = proc
    ep.child_outputs = (out_f, err_f)


def dismiss_before_delivery(
    listener: Any, conn: Any, gate: Any, role: str, target: str, *, now: float
) -> bool:
    """Close `agy`'s quota-limit menu with Esc before delivering a notice (even when no hold exists).

    Returns True when the quota-limit menu is STILL open after trying Esc (caller MUST NOT type
    into the pane and should requeue); False when no quota-limit menu is open or Esc closed it.
    """
    lines = _capture_lines(gate, target)
    if lines is None:
        return False
    prompt = provider_prompt.open_prompt(lines)
    if prompt is None or prompt.kind != "agy_quota_limit":
        return False
    if provider_refusal.typing_held(listener, conn, role):
        return True
    st = state_for(gate)
    ep = st.episodes.get(role)
    if ep is None or ep.kind != "agy_quota_limit":
        ep = MenuEpisode(episode_id=st.next_episode_id(role, now), kind="agy_quota_limit", first_seen_at=now)
        st.episodes[role] = ep
    while ep.esc_tries < MAX_ESC_TRIES:
        ep.esc_tries += 1
        listener.logger.info("Pressing Esc on %s's agy quota menu (try %s/%s)", role, ep.esc_tries, MAX_ESC_TRIES)
        if not _send_escape(gate, target):
            return True
        after = _capture_lines(gate, target)
        if after is None:
            return True
        after_prompt = provider_prompt.open_prompt(after)
        if after_prompt is None or after_prompt.kind != "agy_quota_limit":
            st.episodes.pop(role, None)
            _clear_open_prompt_cache(gate, target)
            return False
    return True


def run_role(
    listener: Any,
    conn: Any,
    gate: Any,
    role: str,
    target: str,
    registration: Mapping[str, Any],
    lines: list[str] | None,
    *,
    now: float,
    quota_available: bool | None,
    held: bool,
    environ: Mapping[str, str] | None = None,
) -> list[str] | None:
    """Run one pass of agy quota-menu dismissal and unattended restart recovery for `role`.

    Returns the latest captured screen lines (updated if Esc closed the menu).
    """
    st = state_for(gate)
    ep = st.episodes.get(role)
    if ep is not None and ep.child is not None:
        if _reap_restart_child(listener, conn, gate, st, role, target, ep, now=now, environ=environ):
            return lines
        ep = st.episodes.get(role)
        # Re-read lines after reap if needed.
        refreshed = _capture_lines(gate, target)
        if refreshed is not None:
            lines = refreshed

    if provider_refusal.typing_held(listener, conn, role):
        return lines

    if lines is None:
        # Pane may be gone after a failed restart attempt: keep retrying an open episode that already tried restarting.
        if ep is None or ep.retry_index <= 0:
            return lines
        if role == "director" or now < ep.next_attempt_at:
            return lines
        if held or quota_available is False:
            return lines
        if _has_background_work(conn, gate, role, registration):
            ep.waiting_for_background = True
            return lines
        ep.waiting_for_background = False
        _alert_director_once(
            listener,
            conn,
            role,
            ep,
            f"{role}'s agy pane is missing after a menu-recovery restart attempt. Quota is back, so the listener "
            f"is retrying the restart with its conversation resumed (no action required).",
        )
        _launch_restart(listener, conn, gate, st, role, target, ep, now=now, environ=environ)
        return lines

    prompt = provider_prompt.open_prompt(lines)
    if prompt is None or prompt.kind not in ("agy_quota_limit", "menu"):
        if ep is not None and ep.child is None:
            st.episodes.pop(role, None)
        return lines

    if prompt.kind == "menu":
        last_outage = st.last_outage_at.get(role)
        had_outage = held or (
            last_outage is not None
            and (
                (now - last_outage) <= OUTAGE_MEMORY_SECONDS
                or (ep is not None and last_outage >= ep.first_seen_at - OUTAGE_MEMORY_SECONDS)
            )
        )
        if not had_outage:
            # Unrecognised menu with no quota outage: send no key and do not restart (handled as today).
            return lines

    if ep is None or ep.kind != prompt.kind:
        ep = MenuEpisode(episode_id=st.next_episode_id(role, now), kind=prompt.kind, first_seen_at=now)
        st.episodes[role] = ep

    if now < ep.next_attempt_at:
        return lines

    # Step 1: For recognised agy quota menu, try Esc up to 2 times (never Enter; restart is never first).
    if prompt.kind == "agy_quota_limit":
        while ep.esc_tries < MAX_ESC_TRIES:
            ep.esc_tries += 1
            listener.logger.info(
                "Pressing Esc on %s's agy quota menu (try %s/%s)", role, ep.esc_tries, MAX_ESC_TRIES
            )
            if not _send_escape(gate, target):
                return lines
            after = _capture_lines(gate, target)
            if after is None:
                return lines
            lines = after
            after_prompt = provider_prompt.open_prompt(lines)
            if after_prompt is None or after_prompt.kind != "agy_quota_limit":
                st.episodes.pop(role, None)
                _clear_open_prompt_cache(gate, target)
                return lines

    # Step 2: Menu is still open after 2 Esc tries (or unrecognised post-outage menu with no key sent).
    # Never restart the Director automatically.
    if role == "director":
        return lines
    # Restart ONLY when quota is back and no background command / lease is running under the pane.
    if held or quota_available is False:
        return lines
    if _has_background_work(conn, gate, role, registration):
        ep.waiting_for_background = True
        return lines
    ep.waiting_for_background = False

    why = (
        f"{role}'s agy pane is stuck at the quota-limit menu after {MAX_ESC_TRIES} Esc attempts"
        if prompt.kind == "agy_quota_limit"
        else f"{role}'s agy pane is stuck at an unrecognised menu after a quota outage (no key sent)"
    )
    _alert_director_once(
        listener,
        conn,
        role,
        ep,
        f"{why}. Quota is back, so the listener is restarting {role} with its conversation resumed "
        f"(and will retry automatically if needed; no action required).",
    )
    _launch_restart(listener, conn, gate, st, role, target, ep, now=now, environ=environ)
    return lines
