"""A role's provider out of quota: one bounded hold, from fresh evidence only (SYRD-644).

Each listener pass, for every role with a registered provider process:

* **Evidence.** What the provider itself said, tied to the turn it answered
  and to the registered process -- its pid and start time, as the hook recorded
  them -- never re-read from an old screen (provider_quota recognises the words):
  - Claude Code: the pane hook's record of its StopFailure (provider_error),
    a `rate_limit` whose transcript record shows a rejected quota. Its time is
    the hook's own: the failure came after the turn it ended.
  - Codex: the quota line ending the screen above its empty prompt, while the
    hook says the turn that started it, which that process took, has not ended
    normally. Its time is that turn's start, so the same old line under the
    same turn is never new.

  - Hermes on a free OpenRouter model: what the pane's own proxy recorded of
    the refusal (openrouter_free, SYRD-1091). Its time is the refusal's.

  `note_provider_quota` begins, repeats or renews the role's hold from it, and
  refuses evidence that is not from the registered process or not newer than
  the hold's last release.
* **Facts.** Each role's provider session and its latest normal turn end:
  `reconcile_provider_quota_holds` ends a hold the role's registration,
  process, session or a normal turn has overtaken, and releases a hold whose
  deadline has come -- after which exactly one fresh attempt goes. A role the
  board itself is moving to or from a fallback is not overtaken: its hold
  stands until the move is recorded (SYRD-1148).

The suppression itself is the board's (`ticket_turn_is_resolved`, asking
`role_provider_hold_is_current`) and the delivery check's (`hold_delivery`,
asking `role_provider_hold_until` and `provider_held_ticket_owner`).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from typing import Any

from . import agy_menu_recovery, agy_usage, api_credits, openrouter_free, provider_prompt, provider_quota, provider_refusal, role_session_loss, role_tickets, shared_allowance, ticket_size, zai_plan
from .tmux_target import exact_tmux_target

GRACE_ENV = "TICKET_BOARD_QUOTA_HOLD_GRACE_SECONDS"
RECHECK_ENV = "TICKET_BOARD_QUOTA_HOLD_RECHECK_SECONDS"
DEFAULT_GRACE_SECONDS = 120.0
DEFAULT_RECHECK_SECONDS = 1800.0
#: A Codex pane whose last turn did not end normally: its own turn start, or the
#: listener's rewrite of a stale one, which keeps that turn (pane_activity_gate).
CODEX_UNENDED = {("busy", "codex.UserPromptSubmit"), ("idle", "listener.stale_codex_busy_recovery")}
#: SYRD-1022: agy fires its turn-end hook immediately after printing a 429 quota error on screen.
AGY_ENDED = {("idle", "gemini.PostInvocation"), ("idle", "gemini.Stop"), ("idle", "gemini.AfterAgent")}
#: SYRD-735: how many times one hold presses Esc on Claude's usage-limit menu before leaving it to a person.
MENU_PRESSES = 2
SHARED_SOURCE = "claude.shared_account"


#: The provider's own punctuation, said in ASCII: a board in SQL_ASCII counts bytes and would cut a character in half.
_ASCII = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "·": "-", "■": "*", "⚠": "!", "…": "...", "—": "-", "–": "-"})


def plain(text: str) -> str:
    return text.translate(_ASCII).encode("ascii", errors="replace").decode("ascii")


def _seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if value >= 0 else default


def _codex_screen(gate: Any, target: str) -> dict[str, Any] | None:
    try:
        cursor = gate.cursor_position_runner(
            ["tmux", "display-message", "-p", "-t", exact_tmux_target(target), "#{cursor_x} #{cursor_y} #{pane_height}"],
            check=True, text=True, capture_output=True, timeout=2.0)
        capture = gate.capture_pane_runner(["tmux", "capture-pane", "-p", "-t", exact_tmux_target(target)],
                                           check=True, text=True, capture_output=True, timeout=2.0)
        cursor_y = int(cursor.stdout.split()[1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    return provider_quota.codex_quota(capture.stdout.splitlines(), cursor_y, zone=provider_quota.local_zone())


def _capture_agy_pane(gate: Any, target: str) -> tuple[list[str] | None, int | None]:
    """Capture an agy pane's lines and cursor_y; returns (None, None) on failure."""
    try:
        cursor = gate.cursor_position_runner(
            ["tmux", "display-message", "-p", "-t", exact_tmux_target(target), "#{cursor_x} #{cursor_y} #{pane_height}"],
            check=True, text=True, capture_output=True, timeout=2.0)
        capture = gate.capture_pane_runner(["tmux", "capture-pane", "-p", "-t", exact_tmux_target(target)],
                                           check=True, text=True, capture_output=True, timeout=2.0)
        cursor_y = int(cursor.stdout.split()[1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None, None
    return capture.stdout.splitlines(), cursor_y


def _agy_screen(gate: Any, target: str, *, observed: float, model: str = "",
                captured: tuple[list[str] | None, int | None] | None = None) -> tuple[dict[str, Any] | None, bool]:
    """Read an agy pane for a quota notice; returns (found, screen_readable) (SYRD-1022/1061)."""
    lines, cursor_y = captured if captured is not None else _capture_agy_pane(gate, target)
    if lines is None or cursor_y is None:
        return None, False
    return provider_quota.agy_quota(lines, cursor_y, observed=observed, model=model), True


def _wall_clock(gate: Any) -> float:
    fn = getattr(gate, "wall_clock", None)
    return float(fn()) if callable(fn) else time.time()


def _fmt_utc(epoch: float | None) -> str:
    if epoch is None:
        return "unknown"
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _role_declared_model(listener: Any, role: str) -> str:
    workflow = getattr(listener, "workflow", None)
    if not isinstance(workflow, dict):
        return ""
    for entry in workflow.get("roles") or []:
        if isinstance(entry, dict) and entry.get("name") == role:
            return str(entry.get("model") or "")
    return ""


def _agy_role_allowance(listener: Any, role: str, lines: list[str] | None, live_model: str) -> str:
    model = live_model or _role_declared_model(listener, role)
    if lines is not None:
        found = provider_quota.agy_allowance(lines, model=model)
        if found:
            return found
    found = provider_quota._allowance_from_text(model)
    return found or "gemini"


def _agy_usage_message(listener: Any, role: str, allowance: str, reading: agy_usage.UsageReading) -> str:
    primary = reading.allowance(allowance)
    base = f"agy usage: {allowance} quota out (resets {_fmt_utc(primary.reset_at if primary else None)})"
    workflow = getattr(listener, "workflow", None)
    if not isinstance(workflow, dict):
        return base
    role_def = next(
        (r for r in (workflow.get("roles") or []) if isinstance(r, dict) and r.get("name") == role),
        None,
    )
    if not isinstance(role_def, dict):
        return base
    from . import provider_fallback_ranked as ranked

    is_ranked, exclude_providers, model_entries = ranked.parse_role_fallbacks(role_def)
    if not is_ranked and not model_entries:
        return base
    blocked_fb_notes: list[str] = []
    any_usable = False
    if is_ranked:
        ranking = workflow.get("provider_ranking") or list(ranked.DEFAULT_PROVIDER_RANKING)
        cur_provider = "agy-claude" if allowance == "claude" else "agy-gemini"
        for prov in ranked.order_ranked_providers(ranking, cur_provider=cur_provider, exclude=exclude_providers):
            spec = ranked.RANKED_PROVIDER_SPEC[prov]
            if spec["runtime"] != "agy":
                any_usable = True
                break
            fb_allow = spec["allowance"] or "gemini"
            if fb_allow == allowance:
                continue
            fb_st = reading.allowance(fb_allow)
            if fb_st is not None and fb_st.out is True:
                note = f"fallback {fb_allow} on agy also out (resets {_fmt_utc(fb_st.reset_at)})"
                if note not in blocked_fb_notes:
                    blocked_fb_notes.append(note)
            else:
                any_usable = True
                break
    if not any_usable:
        for fb in model_entries:
            if not isinstance(fb, dict):
                continue
            fb_rt = str(fb.get("runtime") or "")
            fb_model = str(fb.get("model") or "")
            if fb_rt != "agy":
                any_usable = True
                break
            fb_allow = provider_quota._allowance_from_text(fb_model) or "gemini"
            if fb_allow == allowance:
                continue
            fb_st = reading.allowance(fb_allow)
            if fb_st is not None and fb_st.out is True:
                note = f"fallback {fb_allow} on agy also out (resets {_fmt_utc(fb_st.reset_at)})"
                if note not in blocked_fb_notes:
                    blocked_fb_notes.append(note)
            else:
                any_usable = True
                break
    if not any_usable and blocked_fb_notes:
        return plain(f"{base}; {'; '.join(blocked_fb_notes)}")[:provider_quota.MESSAGE_CHARS]
    return plain(base)[:provider_quota.MESSAGE_CHARS]


def _agy_usage_evidence(
    listener: Any,
    role: str,
    target: str,
    state: Any,
    registration: dict[str, Any],
    *,
    allowance: str,
    reading: agy_usage.UsageReading,
) -> dict[str, Any]:
    st = reading.allowance(allowance)
    session = state.last_session_start.get("session_id") if state is not None and isinstance(state.last_session_start, dict) else ""
    return {
        "runtime": "agy",
        "generation": registration["generation"],
        "pid": registration["pid"],
        "start_time": registration["start_time"],
        "session": str(session or ""),
        "target": target,
        "source": "agy.usage",
        "observed_at": provider_quota.iso(reading.read_at),
        "turn": f"agy_usage:{int(reading.read_at)}",
        "message": _agy_usage_message(listener, role, allowance, reading),
        "limit": allowance,
        "reset_at": provider_quota.iso(st.reset_at if st else None),
        "grace_seconds": _seconds(GRACE_ENV, DEFAULT_GRACE_SECONDS),
        "recheck_seconds": _seconds(RECHECK_ENV, DEFAULT_RECHECK_SECONDS),
    }


def _registered_process(record: Any, registration: dict[str, Any]) -> bool:
    """Whether a hook's record names the registered provider process: its pid AND its start time, since a reused
    pid, or a replacement in the same pane, is another process."""
    try:
        return (int(record["pane_pid"]), int(record["pane_start_time"])) == (registration["pid"], registration["start_time"])
    except (KeyError, TypeError, ValueError):
        return False


def _openrouter_record(gate: Any, target: str, registration: dict[str, Any]) -> dict[str, Any] | None:
    """What the registered Hermes process's own OpenRouter proxy recorded; None for every other pane (SYRD-1091)."""
    folder = getattr(getattr(gate, "state_store", None), "state_dir", None) if registration["runtime"] == openrouter_free.RUNTIME else None
    return openrouter_free.of_process(openrouter_free.read_record(folder, target), registration) if folder else None


def evidence_for(gate: Any, role: str, target: str, state: Any, registration: dict[str, Any],
                 *, model: str = "", status: dict[str, bool] | None = None,
                 captured: tuple[list[str] | None, int | None] | None = None,
                 role_billing: str = "") -> dict[str, Any] | None:
    """The quota evidence this pane offers now, as the board takes it; None when there is none."""
    runtime = registration["runtime"]
    if (record := _openrouter_record(gate, target, registration)) is not None:
        return openrouter_free.evidence(
            record, registration, target=target, session=pane_session(state)[0],
            grace=_seconds(GRACE_ENV, DEFAULT_GRACE_SECONDS), recheck=_seconds(RECHECK_ENV, DEFAULT_RECHECK_SECONDS))
    found: dict[str, Any] | None = None
    observed: float | None = None
    turn = ""
    source = ""
    recheck_default = DEFAULT_RECHECK_SECONDS
    error = state.provider_error if isinstance(state.provider_error, dict) else None
    if api_credits.is_api_credits_role(runtime, role_billing) and error:
        if _registered_process(error, registration):
            try:
                obs = float(error["observed_at"])
            except (KeyError, TypeError, ValueError):
                obs = None
            if obs is not None:
                found = provider_quota.classify_anthropic_api_credits(str(error.get("message") or ""))
                if found is not None:
                    observed = obs
                    turn = f"api_credits:{obs}"
                    source = "anthropic.api_credits"
                    recheck_default = api_credits.hold_recheck_seconds()
    if found is None and runtime == "claude" and error and error.get("source") == "claude.StopFailure":
        if not _registered_process(error, registration):
            return None  # another process's record, or one that names none
        try:
            observed = float(error["observed_at"])
        except (KeyError, TypeError, ValueError):
            return None
        found = provider_quota.classify_claude(str(error.get("error") or ""), error.get("quota"),
                                               str(error.get("message") or ""), observed=observed)
        turn, source = f"stopfailure:{observed}", "claude.StopFailure"
    elif found is None and runtime == zai_plan.RUNTIME and error and error.get("source") == "claude-glm.StopFailure":
        if not _registered_process(error, registration):
            return None
        try:
            observed = float(error["observed_at"])
        except (KeyError, TypeError, ValueError):
            return None
        found = zai_plan.classify(str(error.get("message") or ""), observed=observed)
        turn, source = f"stopfailure:{observed}", "claude-glm.StopFailure"
    elif (found is None and runtime == "codex" and (state.state, state.source) in CODEX_UNENDED and state.turn_started_at is not None
          and _registered_process(getattr(state, "turn_process", None), registration)):
        found = _codex_screen(gate, target)
        observed, turn, source = state.turn_started_at, f"turn:{state.turn_started_at}", "codex.screen"
    elif (found is None and runtime == "agy" and (state.state, state.source) in AGY_ENDED and state.turn_started_at is not None
          and _registered_process(getattr(state, "turn_process", None), registration)):
        found, readable = _agy_screen(gate, target, observed=state.updated_at, model=model, captured=captured)
        if status is not None:
            status["unreadable"] = not readable
        observed, turn, source = state.turn_started_at, f"turn:{state.turn_started_at}", "agy.screen"
    if not found or found.get("kind") != "quota" or observed is None:
        return None
    session = state.last_session_start.get("session_id") if isinstance(state.last_session_start, dict) else ""
    return {
        "runtime": runtime, "generation": registration["generation"], "pid": registration["pid"],
        "start_time": registration["start_time"],
        "session": str((error or {}).get("session_id") or session or ""), "target": target, "source": source,
        "observed_at": provider_quota.iso(observed), "turn": turn,
        "message": plain(api_credits.redact_secrets(found.get("message", ""))),
        "limit": found.get("limit", ""), "reset_at": provider_quota.iso(found.get("reset_at")),
        "account": account_of(state, registration),
        **({"count": found["count"]} if "count" in found else {}),
        "grace_seconds": _seconds(GRACE_ENV, DEFAULT_GRACE_SECONDS),
        "recheck_seconds": _seconds(RECHECK_ENV, recheck_default) if source != "anthropic.api_credits" else recheck_default,
    }


def pane_session(state: Any) -> tuple[str, float]:
    """The pane's current session, and when a hook last showed it: the newest of its SessionStart, its latest normal
    turn end and its failure. The SessionStart alone is not enough: a `claude -p` run from the pane's own shell tool
    announces itself through the same hook, and stood as the pane's session for hours (SYRD-1126)."""
    def seen(record: Any, session: Any, at: Any) -> tuple[str, float]:
        try:
            return (str(session or ""), float(at or 0)) if isinstance(record, dict) else ("", 0.0)
        except (TypeError, ValueError):
            return str(session or ""), 0.0

    start, checkout, error = (value if isinstance(value, dict) else {} for value in (
        state.last_session_start, getattr(state, "last_checkout", None), state.provider_error))
    account = checkout.get("account") if isinstance(checkout.get("account"), dict) else {}
    shown = [seen(start, start.get("session_id"), start.get("at")), seen(checkout, account.get("session_id"), checkout.get("at")),
             seen(error, error.get("session_id"), error.get("observed_at"))]
    return max((entry for entry in shown if entry[0]), key=lambda entry: entry[1], default=("", 0.0))


def account_of(state: Any, registration: dict[str, Any]) -> str:
    """The provider account a pane's current session runs as, as the pane hook read it from that session's own
    session-owner record and hashed it: at its latest StopFailure, else at its latest normal turn end (SYRD-735).
    "" unless the record names the registered process AND the pane's current session (`pane_session`): a
    replacement's account, or a new session's, is its own to show, and until it does it shares nothing."""
    session = pane_session(state)[0]
    for holder in (state.provider_error, state.last_checkout):
        record = holder.get("account") if isinstance(holder, dict) else None
        if isinstance(record, dict) and record.get("account") and session and record.get("session_id") == session \
                and _registered_process(record, registration):
            return str(record["account"])
    return ""


def shared_evidence(role: str, target: str, state: Any, registration: dict[str, Any], held: dict[str, Any],
                    account: str) -> dict[str, Any]:
    """`role`'s evidence that its account is the held role's: that hold's own failure, said for `role`'s registration
    (SYRD-735). Its time is the failure's, so it renews nothing the role has answered since."""
    session = pane_session(state)[0]
    return {
        "runtime": registration["runtime"], "generation": registration["generation"], "pid": registration["pid"],
        "start_time": registration["start_time"], "session": str(session or ""), "target": target,
        "source": openrouter_free.SHARED_SOURCE if registration["runtime"] == openrouter_free.RUNTIME else SHARED_SOURCE,
        "observed_at": held["observed_at"], "turn": f"shared:{held['role']}:{held['turn']}",
        "message": plain(f"shares {held['role']}'s account: {held['message']}"), "limit": held["limit"],
        "account": account,
        "reset_at": held["reset_at"], "grace_seconds": _seconds(GRACE_ENV, DEFAULT_GRACE_SECONDS),
        "recheck_seconds": _seconds(RECHECK_ENV, DEFAULT_RECHECK_SECONDS),
    }


def facts_for(state: Any, *, runtime: str = "", suppress_normal_end: bool = False) -> dict[str, Any]:
    """What can end a hold early: the pane's provider session and when it showed, and its latest normal turn end."""
    from .pane_activity_gate import IDLE_TURN_END_SOURCES

    session, shown_at = pane_session(state)
    ended = not suppress_normal_end and state.state == "idle" and state.source in IDLE_TURN_END_SOURCES
    # SYRD-1022: agy fires both PostInvocation and Stop for the same turn; keying normal_end_at on turn_started_at
    # prevents a Stop for the failed turn from exceeding evidence_at, while any subsequent normal turn recovers it.
    end_at = (state.turn_started_at if runtime == "agy" and state.turn_started_at is not None else state.updated_at) if ended else None
    return {"session": session, "session_at": shown_at, "normal_end_at": provider_quota.iso(end_at)}


def answered_on_account(state: Any, registration: dict[str, Any]) -> tuple[str, float] | None:
    """The account the pane's latest turn was answered on, and when that turn started; None when it does not show it.

    Only a whole turn: taken and ended by the registered process, ended by the hook's own record of a normal end
    (`last_checkout`, which a StopFailure never writes) after it started. That record names the account that answered,
    so it does not matter which session the pane showed since (SYRD-1126)."""
    checkout = state.last_checkout if isinstance(state.last_checkout, dict) else {}
    started = state.turn_started_at
    if state.state != "idle" or state.provider_error or started is None \
            or not _registered_process(state.turn_process, registration):
        return None
    try:
        ended = float(checkout["at"])
    except (KeyError, TypeError, ValueError):
        return None
    record = checkout.get("account")
    if ended < started or not _registered_process(record, registration) or not record.get("account"):
        return None
    return str(record["account"]), started


def _text(value: Any) -> str:
    """The listener's connection returns text as bytes."""
    return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray, memoryview)) else str(value)


def _present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_provider_quota_holds_present", None)
    if present is None:
        row = conn.execute("SELECT to_regprocedure('ticket_board.note_provider_quota(text, jsonb)') IS NOT NULL AS present").fetchone()
        present = bool(row and (row["present"] if isinstance(row, dict) else row[0]))
        listener._provider_quota_holds_present = present
    return present


def _agy_warning_fingerprint(lines: list[str] | None, cursor_y: int | None, state: Any) -> str:
    """Stable fingerprint of the current `⚠` warning or quota menu on an agy pane (SYRD-1061)."""
    if lines is None:
        return ""
    parts: list[str] = []
    if cursor_y is not None and provider_quota.agy_has_warning(lines, cursor_y):
        end = provider_quota._agy_transcript_end(lines, cursor_y)
        block = provider_quota._agy_last_block_above_composer(lines, end) if end else []
        parts.append("warn:" + " ".join(line.strip() for line in block[:3]))
    open_pr = provider_prompt.open_prompt(lines)
    if open_pr is not None and open_pr.kind == "agy_quota_limit":
        parts.append("menu:agy_quota_limit")
    if not parts:
        return ""
    turn_id = getattr(state, "turn_started_at", None) or getattr(state, "updated_at", None) or 0.0
    return f"{turn_id:.3f}|" + "|".join(parts)


def _has_pgu1089(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_pgu1089_present", None)
    if present is None:
        row = conn.execute(
            "SELECT to_regprocedure('ticket_board.end_provider_hold_recovered(bigint, text, boolean)') IS NOT NULL"
        ).fetchone()
        val = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else False
        present = listener._pgu1089_present = val is True or val in ("t", b"t", 1)
    return present


def run(listener: Any, conn: Any) -> dict[str, Any]:
    """One pass. Never stops the listener: a failure is logged, and the pass's deliveries still go."""
    gate = getattr(listener.activity_gate, "__self__", None)
    if gate is None or not hasattr(gate, "state_store") or not _present(listener, conn):
        return {}
    try:
        now = _wall_clock(gate)
        registrations = {
            _text(row["role"] if isinstance(row, dict) else row[0]): {
                "runtime": _text(row["runtime"] if isinstance(row, dict) else row[1]),
                "generation": int(row["generation"] if isinstance(row, dict) else row[2]),
                "pid": int(row["process_pid"] if isinstance(row, dict) else row[3]),
                "start_time": int(row["process_start_time"] if isinstance(row, dict) else row[4]),
            }
            for row in conn.execute("SELECT role, runtime, generation, process_pid, process_start_time "
                                    "FROM ticket_board.role_runtime_assignments "
                                    "WHERE process_pid IS NOT NULL").fetchall()
        }
        # SYRD-672: a safety refusal holds its whole account first; a quota is a smaller matter.
        provider_refusal.run(listener, conn, registrations)
        facts: dict[str, Any] = {}
        noted: dict[str, Any] = {}
        states: dict[str, Any] = {}
        agy_captures: dict[str, tuple[list[str] | None, int | None]] = {}
        agy_allowances: dict[str, str] = {}
        agy_models: dict[str, str] = {}
        agy_warn_fps: dict[str, str] = {}
        workflow = getattr(listener, "workflow", None)
        primary_billings = {
            str(r.get("name") or ""): str(r.get("billing") or "")
            for r in ((workflow or {}).get("roles") or [])
            if isinstance(r, dict) and r.get("name")
        } if isinstance(workflow, dict) else {}
        active_fb_billing: dict[str, tuple[str, str]] = {}
        try:
            for fb_row in conn.execute(
                "SELECT role, fallback_runtime, fallback_allowance "
                "FROM ticket_board.role_provider_fallbacks WHERE ended_at IS NULL"
            ).fetchall():
                fb_role = _text(fb_row["role"] if isinstance(fb_row, dict) else fb_row[0])
                fb_rt = _text(fb_row["fallback_runtime"] if isinstance(fb_row, dict) else fb_row[1])
                fb_al = _text((fb_row["fallback_allowance"] if isinstance(fb_row, dict) else fb_row[2]) or "")
                active_fb_billing[fb_role] = (
                    fb_rt,
                    api_credits.API_CREDITS_BILLING if fb_al == api_credits.API_CREDITS_ALLOWANCE else api_credits.PLAN_BILLING,
                )
        except Exception:
            pass

        def _active_billing(role_name: str, active_rt: str) -> str:
            fb_entry = active_fb_billing.get(role_name)
            if fb_entry is not None and fb_entry[0] == active_rt:
                return fb_entry[1]
            return primary_billings.get(role_name, "")

        # Pre-read states and agy panes once per pass.
        for role, target in sorted(gate.role_targets.items()):
            registration = registrations.get(role)
            if registration is None:
                continue
            try:
                state = gate.state_store.read(target)
            except OSError:
                continue
            if state is None:
                continue
            states[role] = state
            if registration["runtime"] == "agy":
                from . import listener_health

                live_model = listener_health.model_of(registration["pid"]) or ""
                agy_models[role] = live_model
                lines, cursor_y = _capture_agy_pane(gate, target)
                agy_captures[role] = (lines, cursor_y)
                agy_allowances[role] = _agy_role_allowance(listener, role, lines, live_model)
                agy_warn_fps[role] = _agy_warning_fingerprint(lines, cursor_y, state)

        # SYRD-1061: bounded non-blocking `agy usage` reading (primary source for all agy roles).
        usage_enabled = bool(agy_captures) and agy_usage.is_enabled(listener, gate)
        tracker = agy_usage.tracker_for(gate) if usage_enabled else None
        active_agy_holds = {
            h["role"]: h
            for h in _held(conn, "h.runtime = 'agy' AND h.state IN ('held', 'released')")
        }
        for h_role in active_agy_holds:
            agy_menu_recovery.note_outage(gate, h_role, now)

        warn_seen_at_map: dict[str, float] = {}
        if tracker is not None:
            tracker.reap(now, logger=listener.logger)
            urgent_probe = False
            need_probe = False
            unprobed_warnings: list[tuple[str, str]] = []
            for h_role, hold in active_agy_holds.items():
                reset_ep = hold.get("reset_epoch")
                if reset_ep is not None and now >= float(reset_ep):
                    if tracker.reading is None or tracker.reading.read_at < float(reset_ep):
                        urgent_probe = True
                elif tracker.reading is None or (now - tracker.reading.read_at) >= agy_usage.recheck_seconds():
                    need_probe = True
            for role, fp in agy_warn_fps.items():
                is_new, seen_at = tracker.note_warning(role, fp, now)
                if fp:
                    warn_seen_at_map[role] = seen_at
                if is_new:
                    urgent_probe = True
                    unprobed_warnings.append((role, fp))
            if urgent_probe and not tracker.in_failure_backoff(now):
                tracker.trigger(listener, gate, now, logger=listener.logger)
                for role, fp in unprobed_warnings:
                    tracker.mark_warning_probed(role, fp)
            elif need_probe and not tracker.is_fresh(now) and not tracker.in_failure_backoff(now):
                tracker.trigger(listener, gate, now, logger=listener.logger)

        reading = tracker.reading if (tracker is not None and tracker.reading is not None and tracker.reading.ok) else None
        reading_fresh = bool(reading is not None and tracker is not None and tracker.is_fresh(now))

        # Reconcile active agy holds against `agy usage` before generic reconcile_provider_quota_holds.
        if reading is not None and active_agy_holds:
            has_1089 = _has_pgu1089(listener, conn)
            for h_role, hold in list(active_agy_holds.items()):
                allow_name = hold.get("limit") or agy_allowances.get(h_role) or "gemini"
                st_allow = reading.allowance(allow_name)
                if st_allow is None:
                    continue
                st_role = states.get(h_role)
                fresh_warn_after_reading = bool(
                    agy_warn_fps.get(h_role)
                    and warn_seen_at_map.get(h_role, 0.0) > reading.read_at
                )
                if st_allow.out is False and reading_fresh:
                    if reading.read_at > float(hold["observed_epoch"]) and not fresh_warn_after_reading:
                        is_idle = st_role is not None and st_role.state == "idle"
                        if has_1089:
                            conn.execute(
                                "SELECT ticket_board.end_provider_hold_recovered(%s, %s, %s)",
                                (hold["id"], "agy_usage_recovered", is_idle),
                            )
                        else:
                            conn.execute(
                                "SELECT ticket_board.end_provider_hold(%s, %s, 'listener')",
                                (hold["id"], "agy_usage_recovered"),
                            )
                        active_agy_holds.pop(h_role, None)
                elif st_allow.out is True:
                    agy_menu_recovery.note_outage(gate, h_role, now)
                    reset_ep = hold.get("reset_epoch")
                    at_reset = reset_ep is not None and now >= float(reset_ep)
                    new_reset = st_allow.reset_at
                    reset_changed = (
                        new_reset is not None
                        and (reset_ep is None or abs(new_reset - float(reset_ep)) >= 5.0)
                        and new_reset > now
                    )
                    if (at_reset or reset_changed) and has_1089:
                        grace = _seconds(GRACE_ENV, DEFAULT_GRACE_SECONDS)
                        recheck = _seconds(RECHECK_ENV, DEFAULT_RECHECK_SECONDS)
                        new_deadline = (
                            new_reset + grace
                            if new_reset is not None and (new_reset + grace) > now
                            else now + recheck
                        )
                        msg = _agy_usage_message(listener, h_role, allow_name, reading)
                        conn.execute(
                            "SELECT ticket_board.extend_provider_hold(%s, %s::timestamptz, %s::timestamptz, %s::timestamptz, %s)",
                            (
                                hold["id"],
                                provider_quota.iso(reading.read_at),
                                provider_quota.iso(new_reset),
                                provider_quota.iso(new_deadline),
                                msg,
                            ),
                        )

        for role, target in sorted(gate.role_targets.items()):
            registration = registrations.get(role)
            state = states.get(role)
            if registration is None or state is None:
                continue
            screen_status: dict[str, bool] = {}
            evidence: dict[str, Any] | None = None
            suppress_normal_end = False
            if registration["runtime"] == "agy":
                allow_name = agy_allowances.get(role, "gemini")
                # A reading that is stale or older than the pane's current error must not overrule the screen backup.
                warn_after_reading = bool(
                    agy_warn_fps.get(role)
                    and reading is not None
                    and warn_seen_at_map.get(role, 0.0) > reading.read_at
                )
                reading_valid = reading_fresh and not warn_after_reading
                st_allow = reading.allowance(allow_name) if (reading_valid and reading is not None) else None
                if st_allow is not None and st_allow.out is True:
                    agy_menu_recovery.note_outage(gate, role, now)
                    cur_hold = active_agy_holds.get(role)
                    same_standing_hold = (
                        cur_hold is not None
                        and (cur_hold.get("limit") or allow_name) == allow_name
                        and (
                            (st_allow.reset_at is None and cur_hold.get("reset_epoch") is None)
                            or (
                                st_allow.reset_at is not None
                                and cur_hold.get("reset_epoch") is not None
                                and abs(st_allow.reset_at - float(cur_hold["reset_epoch"])) < 5.0
                            )
                        )
                    )
                    if not same_standing_hold:
                        evidence = _agy_usage_evidence(
                            listener, role, target, state, registration, allowance=allow_name, reading=reading
                        )
                    suppress_normal_end = True
                elif st_allow is None or st_allow.out is None:
                    # Screen backup when `agy usage` is unavailable, failed, stale, or older than the error.
                    if tracker is not None and tracker.in_flight():
                        suppress_normal_end = True
                    else:
                        evidence = evidence_for(
                            gate, role, target, state, registration,
                            model=agy_models.get(role, ""), status=screen_status, captured=agy_captures.get(role),
                            role_billing=_active_billing(role, registration["runtime"]),
                        )
                        if evidence is not None:
                            agy_menu_recovery.note_outage(gate, role, now)
                        suppress_normal_end = evidence is not None or bool(screen_status.get("unreadable"))
                else:
                    suppress_normal_end = False
            else:
                evidence = evidence_for(
                    gate, role, target, state, registration, status=screen_status,
                    role_billing=_active_billing(role, registration["runtime"]),
                )
                suppress_normal_end = evidence is not None or bool(screen_status.get("unreadable"))

            facts[role] = facts_for(state, runtime=registration["runtime"], suppress_normal_end=suppress_normal_end)
            if evidence is not None:
                row = conn.execute("SELECT ticket_board.note_provider_quota(%s, %s::jsonb)",
                                   (role, json.dumps(evidence, sort_keys=True, ensure_ascii=False))).fetchone()
                noted[role] = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else None

        lost = role_session_loss.open_losses(listener, conn)
        for held in _held(conn, "h.state IN ('held', 'released')"):
            # A session the pane showed before the refusal did not replace the one refused (SYRD-1126).
            if facts.get(held["role"], {}).get("session_at", 0) < float(held["observed_epoch"]):
                facts.get(held["role"], {}).pop("session", None)
            # Its new pane registers before the move is recorded; seen from the pane alone it looks reassigned (SYRD-1148).
            if held["role"] in lost or role_session_loss.switching(listener, held["role"]):
                facts.setdefault(held["role"], {})["moving"] = True
        row = conn.execute("SELECT ticket_board.reconcile_provider_quota_holds(%s::jsonb, clock_timestamp())",
                           (json.dumps(facts, sort_keys=True, ensure_ascii=False),)).fetchone()
        reconciled = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else None
        _end_answered_accounts(listener, conn, gate, registrations, states)
        noted.update(_share(conn, gate, registrations, states))  # after reconcile: only holds still standing share
        _dismiss_usage_menus(listener, conn, gate, registrations)

        # SYRD-1061: close agy quota menus with Esc (and restart with resume if Esc fails once quota is back).
        still_held_agy = {
            h["role"]
            for h in _held(conn, "h.runtime = 'agy' AND h.state = 'held' AND h.deadline > clock_timestamp()")
        }
        # Include any agy role with an open menu recovery episode even if its pane is currently missing (lines is None).
        agy_menu_roles = set(agy_captures) | set(agy_menu_recovery.state_for(gate).episodes)
        for role in sorted(agy_menu_roles):
            registration = registrations.get(role) or {"runtime": "agy", "pid": None}
            if registration.get("runtime") != "agy":
                continue
            target = gate.role_targets.get(role)
            if target is None:
                continue
            lines = agy_captures.get(role, (None, None))[0]
            allow_name = agy_allowances.get(role, "gemini")
            st_allow = reading.allowance(allow_name) if (reading_fresh and reading is not None) else None
            quota_available = None if (st_allow is None or st_allow.out is None) else (not st_allow.out)
            agy_menu_recovery.run_role(
                listener, conn, gate, role, target, registration, lines,
                now=now, quota_available=quota_available, held=(role in still_held_agy),
            )
    except Exception as exc:  # logged; never fatal to the pass
        listener.logger.warning("Provider quota hold pass failed: %s", exc)
        return {}
    began = {role: result for role, result in noted.items() if isinstance(result, dict) and not result.get("stale")}
    if began or (isinstance(reconciled, dict) and any(reconciled.values())):
        listener.logger.info("Provider quota holds: noted %s; reconciled %s", began, reconciled)
    return {"noted": noted, "reconciled": reconciled}


def _held(conn: Any, where: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT h.id, h.role, h.evidence_turn, h.evidence->>'message', h.evidence->>'limit', "
        "to_char(h.evidence_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00\"'), "
        "to_char(h.reset_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"'), "
        "extract(epoch FROM h.evidence_at), extract(epoch FROM h.reset_at), coalesce(h.evidence->>'account', '') "
        f"FROM ticket_board.provider_quota_holds h WHERE {where} ORDER BY h.id").fetchall()
    keys = ("id", "role", "turn", "message", "limit", "observed_at", "reset_at", "observed_epoch", "reset_epoch", "account")
    return [{key: (value if key in {"id", "observed_epoch", "reset_epoch"} or value is None else _text(value))
             for key, value in zip(keys, row.values() if isinstance(row, dict) else row)} for row in rows]


def ends_on_account(listener: Any, conn: Any) -> bool:
    """Whether the board ends the holds of an account that answers (pgu1102)."""
    row = conn.execute("SELECT to_regprocedure('ticket_board.end_provider_holds_on_account(text, timestamptz, text, text, "
                       "text[])') IS NOT NULL").fetchone() if not getattr(listener, "_pgu1102_present", False) else None
    if row is not None:
        listener._pgu1102_present = bool(next(iter(row.values())) if isinstance(row, dict) else row[0])
    return listener._pgu1102_present


def end_on_account(listener: Any, conn: Any, role: str, account: str, started: str | None, *, model: str, idle: list[str]) -> None:
    """Have the board end the holds that `role`'s answered turn on `account`, begun at `started`, answers for."""
    row = conn.execute("SELECT ticket_board.end_provider_holds_on_account(%s, %s::timestamptz, %s, %s, %s::text[])",
                       (account, started, role, model, idle)).fetchone()
    ended = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else None
    ended = json.loads(_text(ended)) if isinstance(ended, (str, bytes)) else ended
    if ended:
        listener.logger.info("Provider quota holds: %s's account answered a turn; ended the holds of %s", role,
                             ", ".join(sorted({str(item["role"]) for item in ended})))


def _end_answered_accounts(listener: Any, conn: Any, gate: Any, registrations: dict[str, Any], states: dict[str, Any]) -> None:
    """End every role's hold on an account that has answered a turn since: the User used a limit reset, or added credit
    (SYRD-1126). Until now a role's hold ended early only on its own turn, which a held or switched role never takes.

    The Director's turns count, though its pane is never held with the others. The board decides which holds a turn
    answers for (`end_provider_holds_on_account`), once each: an ended hold is not found again.
    """
    if not ends_on_account(listener, conn):
        return
    held = {_text(next(iter(r.values())) if isinstance(r, dict) else r[0]) for r in conn.execute(
        "SELECT DISTINCT h.evidence->>'account' FROM ticket_board.provider_quota_holds h "
        "WHERE coalesce(h.evidence->>'account', '') <> '' AND (h.state IN ('held', 'released') "
        "OR (h.state = 'ended' AND h.end_reason = 'fallback_switched' AND h.deadline > clock_timestamp()))").fetchall()}
    if not held:
        return
    from . import listener_health

    idle = sorted(role for role, state in states.items() if state.state == "idle")
    for role, state in sorted(states.items()):
        record = _openrouter_record(gate, gate.role_targets[role], registrations[role]) if role in registrations else None
        answered = openrouter_free.answered(record) if record is not None else answered_on_account(
            state, registrations[role]) if role in registrations else None
        if answered is None or answered[0] not in held:
            continue
        end_on_account(listener, conn, role, answered[0], provider_quota.iso(answered[1]),
                       model=listener_health.model_of(registrations[role]["pid"]) or "", idle=idle)


def _share(conn: Any, gate: Any, registrations: dict[str, Any], states: dict[str, Any]) -> dict[str, Any]:
    """Roles on a held role's provider account, held with it rather than woken to find out (SYRD-735).

    One account means both panes' own Claude transcripts name it for their registered processes -- never the
    runtime's name, so distinct accounts and other runtimes, which record none, stay apart. Left out: a role whose
    own normal turn ended after that failure (its account answered since), a role with a newer hold of its own, and
    the Director, whose pane goes on hearing the board. A hold's own role, or a hold shared from it, is no news: its
    evidence is no newer than theirs.
    """
    noted: dict[str, Any] = {}
    for held in _held(conn, "h.state = 'held'"):
        account = held["account"]  # as its own refusal named it: what that pane showed since says nothing of it
        for role, state in sorted(states.items()):
            registration = registrations.get(role)
            record = _openrouter_record(gate, gate.role_targets[role], registration) if registration else None
            own = str(record.get("account") or "") if record is not None else account_of(state, registration)
            if not account or role == "director" or own != account:
                continue
            from .pane_activity_gate import IDLE_TURN_END_SOURCES

            if record is not None:  # a turn's end says nothing here: it may have waited, or been refused too
                answered = openrouter_free.answered(record)
                if answered is not None and answered[1] > float(held["observed_epoch"]):
                    continue
            elif state.state == "idle" and state.source in IDLE_TURN_END_SOURCES and state.updated_at > float(held["observed_epoch"]):
                continue
            row = conn.execute("SELECT ticket_board.note_provider_quota(%s, %s::jsonb)", (role, json.dumps(
                shared_evidence(role, gate.role_targets[role], state, registration, held, account), sort_keys=True,
                ensure_ascii=False))).fetchone()
            noted[role] = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else None
    return noted


def _dismiss_usage_menus(listener: Any, conn: Any, gate: Any, registrations: dict[str, Any]) -> None:
    """Esc on Claude's usage-limit menu, in the pane of a role whose provider is held (SYRD-735).

    Measured on Claude Code 2.1.318 (tests/fixtures/syrd735_claude_usage_limit.json): Esc leaves the menu for the
    prompt, choosing nothing -- no request, no hook -- where Enter would take the highlighted option and a typed
    notice's digits could pick "Switch to usage credits". So the hold's one attempt meets a prompt, and nobody has to
    type through the menu. Only on a screen showing that menu, only for a held role, at most MENU_PRESSES per hold.
    """
    presses = gate.__dict__.setdefault("_usage_menu_presses", {})  # per hold, for as long as this listener runs
    press = getattr(gate, "key_runner", None) or subprocess.run  # tmux, as the gate's own captures run it
    for held in _held(conn, "h.state IN ('held', 'released') AND ticket_board.role_provider_hold_is_current(h.role, "
                            "clock_timestamp())"):
        target = gate.role_targets.get(held["role"])
        if target is None or presses.get(held["id"], 0) >= MENU_PRESSES or provider_refusal.typing_held(listener, conn, held["role"]):
            continue  # SYRD-756: a paused role's pane is pressed nothing
        try:
            capture = gate.capture_pane_runner(["tmux", "capture-pane", "-p", "-t", exact_tmux_target(target)],
                                               check=True, text=True, capture_output=True, timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            continue
        prompt = provider_prompt.open_prompt(capture.stdout.splitlines())
        if prompt is None or prompt.kind != "usage_limit":
            continue
        presses[held["id"]] = presses.get(held["id"], 0) + 1
        listener.logger.info("Pressing Esc on %s's usage-limit menu (hold %s): its provider is out of quota",
                             held["role"], held["id"])
        press(["tmux", "send-keys", "-t", exact_tmux_target(target), "Escape"], check=True, text=True, capture_output=True, timeout=2.0)


#: Director notices whose only cause, while a role's provider is held, is that
#: role being unavailable: dropped, since the hold's own notice already said it.
#: A permission prompt, a blocked pane or a long command is not that.
DIRECTOR_KINDS_ABOUT_ROLE = frozenset({"unresolved_turn", "escalation", "stall_escalation", "provider_capacity"})
HOLD_ERROR = "provider_quota_hold"


def _held_subject(conn: Any, ticket_id: str, payload: dict[str, Any]) -> str:
    """The held role a Director notice is about -- the one it names, else its ticket's owner; "" when not held."""
    named = str(payload.get("owner_role") or payload.get("role") or "").strip()
    if named:
        return named if _until(conn, named)[0] is not None else ""
    row = conn.execute("SELECT ticket_board.provider_held_ticket_owner(%s, clock_timestamp())", (ticket_id,)).fetchone()
    return _text((next(iter(row.values())) if isinstance(row, dict) else row[0]) or "") if row else ""


def _until(conn: Any, role: str) -> Any:
    row = conn.execute("SELECT ticket_board.role_provider_hold_until(%s, clock_timestamp()), clock_timestamp()",
                       (role,)).fetchone()
    if not row:
        return None, None
    values = list(row.values()) if isinstance(row, dict) else list(row)
    return values[0], values[1]


def hold_delivery(listener: Any, conn: Any, notification_id: int, attempts: int, kind: str, target_role: str,
                  ticket_id: str, payload: str, phase: str) -> bool:
    """True when a held provider takes this notice: requeued until the hold ends, or, for the Director, dropped.

    Asked at claim and again just before the send, like every other hold on
    delivery. A notice to the held role waits -- nothing about its work is
    cancelled -- and goes at the release, as the one fresh attempt.

    A held provider account (SYRD-672) is asked first, and fails closed.
    """
    if provider_refusal.hold_delivery(listener, conn, notification_id, attempts, kind, target_role, payload, phase):
        return True
    if role_session_loss.switching(listener, target_role):
        # SYRD-1155: its new pane is registered before the switch is recorded, and the model for this ticket would be
        # chosen from the old record. Recording the switch makes the notice due.
        listener.ledger.requeue(conn, notification_id, attempts, f"{HOLD_ERROR}: its switch is under way", delay_seconds=2.0)
        return True
    if not getattr(listener, "_provider_quota_holds_present", False):
        return False
    try:
        if ticket_size.hold_delivery(listener, conn, notification_id, attempts, kind, target_role, ticket_id, phase):
            return True
    except Exception as exc:  # never blocks a delivery on a failed check
        listener.logger.warning("Size limit check failed for notification %s: %s", notification_id, exc)
    try:
        parsed = json.loads(payload) if isinstance(payload, str) else (payload or {})
    except ValueError:
        parsed = {}
    parsed = parsed if isinstance(parsed, dict) else {}
    try:
        if target_role != "director":
            until, now_ts = _until(conn, target_role)
            if until is not None:
                listener.logger.info("Holding %s notification %s for %s at %s: its provider is out of quota until %s",
                                     kind, notification_id, target_role, phase, until)
                listener.ledger.requeue(conn, notification_id, attempts, f"{HOLD_ERROR} until {until.isoformat()}",
                                        delay_seconds=max((until - now_ts).total_seconds(), 1.0))
                return True
            if role_tickets.hold_delivery(listener, conn, notification_id, attempts, target_role, ticket_id, phase):
                return True  # SYRD-1167: before its share is asked, since that is the share of another provider
            if shared_allowance.hold_delivery(listener, conn, notification_id, attempts, kind, target_role, ticket_id, phase):
                return True  # SYRD-1104: its share of an allowance other projects use too comes first
            # SYRD-1061: before typing anything into an agy pane, ensure a fresh (< 5 min) `agy usage` reading
            # and close any open agy quota menu with Esc.
            gate = getattr(listener.activity_gate, "__self__", None)
            if gate is not None and hasattr(gate, "role_targets") and target_role in gate.role_targets:
                reg_row = conn.execute(
                    "SELECT runtime, generation, process_pid, process_start_time "
                    "FROM ticket_board.role_runtime_assignments WHERE role = %s AND process_pid IS NOT NULL",
                    (target_role,),
                ).fetchone()
                if reg_row:
                    rt = _text(reg_row["runtime"] if isinstance(reg_row, dict) else reg_row[0])
                    if rt == "agy":
                        reg = {
                            "runtime": rt,
                            "generation": int(reg_row["generation"] if isinstance(reg_row, dict) else reg_row[1]),
                            "pid": int(reg_row["process_pid"] if isinstance(reg_row, dict) else reg_row[2]),
                            "start_time": int(reg_row["process_start_time"] if isinstance(reg_row, dict) else reg_row[3]),
                        }
                        target = gate.role_targets[target_role]
                        now_wall = _wall_clock(gate)
                        try:
                            st_pane = gate.state_store.read(target)
                        except OSError:
                            st_pane = None
                        lines, cursor_y = _capture_agy_pane(gate, target)
                        warn_fp = _agy_warning_fingerprint(lines, cursor_y, st_pane)
                        if agy_usage.is_enabled(listener, gate):
                            tracker = agy_usage.tracker_for(gate)
                            tracker.reap(now_wall, logger=listener.logger)
                            is_new_warn, warn_seen_at = tracker.note_warning(target_role, warn_fp, now_wall)
                            reading_older_than_warn = bool(
                                warn_fp and (tracker.reading is None or tracker.reading.read_at < warn_seen_at)
                            )
                            need_probe = (
                                not tracker.is_fresh(now_wall)
                                or is_new_warn
                                or reading_older_than_warn
                            )
                            if need_probe and not tracker.in_failure_backoff(now_wall):
                                tracker.trigger(listener, gate, now_wall, logger=listener.logger)
                                if warn_fp:
                                    tracker.mark_warning_probed(target_role, warn_fp)
                            if tracker.in_flight() and (not tracker.is_fresh(now_wall) or reading_older_than_warn):
                                listener.ledger.requeue(
                                    conn, notification_id, attempts, "agy_usage_check_pending", delay_seconds=1.0
                                )
                                return True
                            reading_usable = bool(
                                tracker.reading is not None
                                and tracker.reading.ok
                                and tracker.is_fresh(now_wall)
                                and (not warn_fp or tracker.reading.read_at >= warn_seen_at)
                            )
                            if reading_usable:
                                from . import listener_health

                                live_model = listener_health.model_of(reg["pid"]) or ""
                                allow_name = _agy_role_allowance(listener, target_role, lines, live_model)
                                st_allow = tracker.reading.allowance(allow_name)
                                if st_allow is not None and st_allow.out is True:
                                    agy_menu_recovery.note_outage(gate, target_role, now_wall)
                                    ev = _agy_usage_evidence(
                                        listener, target_role, target, st_pane, reg,
                                        allowance=allow_name, reading=tracker.reading,
                                    )
                                    conn.execute(
                                        "SELECT ticket_board.note_provider_quota(%s, %s::jsonb)",
                                        (target_role, json.dumps(ev, sort_keys=True, ensure_ascii=False)),
                                    )
                                    until2, now_ts2 = _until(conn, target_role)
                                    delay = max((until2 - now_ts2).total_seconds(), 1.0) if (until2 and now_ts2) else 60.0
                                    listener.ledger.requeue(
                                        conn, notification_id, attempts,
                                        f"{HOLD_ERROR} until {until2.isoformat() if until2 else 'reset'}",
                                        delay_seconds=delay,
                                    )
                                    return True
                            elif warn_fp and st_pane is not None:
                                # Probe unavailable/failed while pane shows a warning: fall back to screen backup now.
                                from . import listener_health

                                live_model = listener_health.model_of(reg["pid"]) or ""
                                ev = evidence_for(
                                    gate, target_role, target, st_pane, reg,
                                    model=live_model, captured=(lines, cursor_y),
                                )
                                if ev is not None:
                                    agy_menu_recovery.note_outage(gate, target_role, now_wall)
                                    conn.execute(
                                        "SELECT ticket_board.note_provider_quota(%s, %s::jsonb)",
                                        (target_role, json.dumps(ev, sort_keys=True, ensure_ascii=False)),
                                    )
                                    until2, now_ts2 = _until(conn, target_role)
                                    delay = max((until2 - now_ts2).total_seconds(), 1.0) if (until2 and now_ts2) else 60.0
                                    listener.ledger.requeue(
                                        conn, notification_id, attempts,
                                        f"{HOLD_ERROR} until {until2.isoformat() if until2 else 'reset'}",
                                        delay_seconds=delay,
                                    )
                                    return True
                        menu_still_open = agy_menu_recovery.dismiss_before_delivery(
                            listener, conn, gate, target_role, target, now=now_wall
                        )
                        if menu_still_open:
                            listener.ledger.requeue(
                                conn, notification_id, attempts, "provider_prompt:agy_quota_limit", delay_seconds=5.0
                            )
                            return True
            return False
        if kind not in DIRECTOR_KINDS_ABOUT_ROLE or parsed.get("reason") in {HOLD_ERROR, "permission_prompt"}:
            return False
        role = _held_subject(conn, ticket_id, parsed)
        if not role:
            return False
    except Exception as exc:  # never blocks a delivery on a failed check
        listener.logger.warning("Provider quota hold check failed for notification %s: %s", notification_id, exc)
        return False
    listener.logger.info("Dropping %s notification %s about %s at %s: its provider is out of quota, as the Director was told",
                         kind, notification_id, role, phase)
    safe = listener.ledger.safe_json_payload(payload)
    listener.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role, kind=kind,
                          event="drop", busy_reason=HOLD_ERROR, detail={"payload": safe, "role": role, "phase": phase})
    listener.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role, kind=kind,
                          event="listener_ack", detail={"reason": HOLD_ERROR, "phase": phase})
    listener.ledger.ack(conn, notification_id)
    listener.ledger.forget(notification_id)
    return True
