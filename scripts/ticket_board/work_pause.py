"""The Director's pause switch, the listener's half (SYRD-756).

The board records the pause (`ticket_board.pause_work`, `resume_work`; pgu1036): drain or stop, who set it, why and
since when. This module does what only the listener can, while one stands:

* **Delivery** (`hold_delivery`, asked first at a notice's claim and again just before its send): a notice to any
  role but the Director waits, requeued as `work_paused` -- held, not dropped, and not yet judged stale either, so
  what it is about is decided at the resume, once, when the resume makes it due. A check that cannot be made holds,
  as the account hold's does (SYRD-672). Everything else the listener would type --
  a context restore, a resume command, a capacity retry, a submit press, a menu press -- asks `typing_held`, which
  now says held for a paused role too. The Director is not paused, but a reminder to act waits for the resume as well
  (SYRD-1228; DIRECTOR_REMINDER_KINDS, and a hand-off after its first notice). An image the desktop owner pastes to a role (image_handoff) is the User's own
  message, as typing into the pane is, and still goes.
* **Stop now** (`run`, at the start of every pass and between deliveries). For each paused role's pane:
  - a turn that was running when stop was set (the hook's turn start before `stop_since`) is interrupted once, with
    its runtime's own interrupt, measured offline on each CLI this host runs (tests/fixtures/syrd756_probe): Claude
    Code, Codex and agy Esc, Copilot Esc Esc (one Esc does nothing there). Hermes's own interrupt is a message: typed
    while it works (`msg=interrupt`, its default busy input), the message stops the turn and becomes the next
    prompt, so for Hermes the pause notice is that message. Ctrl-C only for claude-sdk, whose pane reads it itself and
    never exits on it; a second press or an idle pane turns it into an exit in the others. A pane waiting on its
    provider's own question is left alone: an Esc there answers it. A turn begun after stop was set was begun by a
    person typing, which still works, and is left alone too -- unless the runtime says it began the turn itself, as
    claude-sdk does for a background command that finished (SYRD-1116) and as Claude Code's task-notification prompt
    shows for `claude` and `claude-glm` (SYRD-1169), or that its prompt was sent before the
    interrupt and waited behind it (SYRD-1139): that one is interrupted whenever it began, each time, while the stop
    stands.
  - Claude Code, Codex and Copilot run no turn-end hook for an interrupted turn, and agy ran none offline: the pane
    hook still says busy. Once the screen shows the runtime's own words for an interrupted turn and is still, with
    no provider question open, the turn is over and the hook state is written idle (`listener.work_pause_interrupt`),
    as SYRD-594 does for a Codex turn its capacity error ended. Claude Code puts a prompt it had not yet answered
    back in the composer; that is recorded as `prompt_returned`, and nothing is typed over it.
  - Once its interrupted turn is over, the role is given one notice, once, typed here at an empty composer with no
    provider question open -- not queued, since a background command left running under the pane would hold any
    queued delivery until it ended. No other hold is passed: a held provider account or one out of quota is typed
    nothing.
  - A prompt a role scheduled for itself (`CronCreate`, `ScheduleWakeup`, `/loop`) runs the hook like a typed one;
    only Claude Code's transcript marks its turn, written after the hook. Read here (SYRD-1193), a stop interrupts it
    whenever it began. A turn whose mark cannot be read counts as typed. Claude Code puts a scheduled *command*
    (`/loop ...`, `/foo`) it had not yet answered back in the composer, where it would hold every later notice: it is
    cleared with Claude Code's own Esc Esc, in the pass that interrupts, and only when the composer holds exactly a
    prompt the transcript says a schedule fired.
  - Background commands under the pane -- its own sessions, as the lease pass finds them -- are reported to the
    Director once, with pid, command and ticket. Nothing is killed.

* **Drain** (`run`, the same passes): a running turn finishes, but a scheduled prompt's turn that began after the
  drain was set is a new start, and is interrupted the same way (SYRD-1193). No notice is typed.

The Director's pane is never touched. The pause is the database's; a restarted listener reads it there, and so
delivers nothing while paused.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any
from . import batch_testing
from .claude_sdk_turns import KEPT_SOURCE, SELF_STARTED_SOURCE, WAITING_SOURCE
from .tmux_target import exact_tmux_target

#: The pane hook's source for a turn `claude` or `claude-glm` began itself: its prompt is a task notification (SYRD-1169).
CLI_SELF_STARTED_SOURCES = ("claude.background.UserPromptSubmit", "claude-glm.background.UserPromptSubmit")
#: Busy records of a `claude-sdk` pane between two turns, its next prompt still waiting (SYRD-1318): the screen looks
#: like an ended turn's there, and is not. The second is the session start of a `/clear` with a prompt behind it.
BETWEEN_TURNS_SOURCES = (WAITING_SOURCE, "claude-sdk.SessionStart")
#: Turns a stop pause interrupts whenever they began: nobody typed them after it.
UNTYPED_SOURCES = (SELF_STARTED_SOURCE, KEPT_SOURCE, *CLI_SELF_STARTED_SOURCES)
HOLD_ERROR = "work_paused"
#: The pause's own queued notices: the resume's, and the Director's four (background commands, roles not started, a pause
#: the User set, and a drain interrupt past 2m after hand-in). The board decides whether each is still current
#: (notification_eligibility); the stop notice is typed by `run`, not queued.
DIRECTOR_NOTICE_KINDS = frozenset({"work_pause_background", "work_resume_not_started", "work_pause_director",
                                   "work_pause_drain_interrupt"})
NOTICE_KINDS = DIRECTOR_NOTICE_KINDS | {"work_resumed"}
#: Reminders that the Director has not acted yet (SYRD-1228): held while work is paused, as acting is what the pause
#: says not to do. A hand-off's first notice is not one; its later steps are.
DIRECTOR_REMINDER_KINDS = frozenset({"unresolved_turn_repair", "unresolved_turn", "idle_reminder", "nudge"})
#: What a hand-off typed during a pause says of itself.
PAUSED_HANDOFF_WORDS = "Work is paused: this can wait until the resume."
#: How long a role's turn may keep running after handing in a ticket during a drain before the listener interrupts it (SYRD-1225).
DRAIN_HANDIN_GRACE_SECONDS = 120.0
#: How far before a drain began a hand-in still counts as "shortly before the drain" (SYRD-1225): older hand-ins
#: belong to a turn already working on its own unfinished ticket and are left alone.
DRAIN_PRE_HANDIN_WINDOW_SECONDS = 120.0
#: Message typed into a MESSAGE_INTERRUPT runtime (Hermes) to stop a lingering post-hand-in turn during a drain.
DRAIN_INTERRUPT_MESSAGE = "Work is paused (drain): end this turn and start nothing new."
#: How often a held notice asks again while the pause stands; the resume makes it due at once.
RECHECK_SECONDS = 300.0
#: Each runtime's own interrupt for a running turn, as tmux key names (measured, tests/fixtures/syrd756_probe).
INTERRUPT_KEYS = {"claude": ("Escape",), "claude-sdk": ("C-c",), "claude-glm": ("Escape",), "codex": ("Escape",), "agy": ("Escape",), "copilot": ("Escape", "Escape")}
#: Runtimes whose interrupt is a message typed while they work, and the busy input row that says so.
MESSAGE_INTERRUPT = {"hermes": "msg=interrupt"}
#: What each runtime draws for a turn its interrupt ended (measured): its screen's word that the turn is over.
INTERRUPTED_WORDS = {
    "claude": "Interrupted · What should Claude do instead?",
    "claude-sdk": "Interrupted · ready for next prompt",
    "claude-glm": "Interrupted · What should Claude do instead?",
    "codex": "■ Conversation interrupted",
    "copilot": "Operation cancelled by user",
    "agy": "Interrupted · What should Antigravity CLI do instead?",
}
SETTLE_SOURCE = "listener.work_pause_interrupt"
#: The pause between the presses of a two-key interrupt (Copilot's Esc Esc).
KEY_GAP_SECONDS = 0.3
#: How much of the bottom of a screen holds the latest turn's end.
SCREEN_TAIL_LINES = 24
#: The transcript's `turnOrigin` for the turn of a prompt the role scheduled for itself (SYRD-1193).
SCHEDULED_ORIGIN = "scheduled"
#: How long before the hook's turn start a mark found without a prompt id may have been written and still be this turn's.
MARK_SLACK_SECONDS = 10.0
#: The runtimes that put an unanswered command back in the composer, and clear it on Esc Esc (measured 2.1.358).
RETURNING_RUNTIMES = ("claude", "claude-glm")
#: How often a pass that interrupted a scheduled turn looks again for what was put back.
RETURN_LOOKS = 8
#: A fired prompt's record this long, spaces aside, may be only the start of the prompt.
FIRE_CUT_CHARS = 120


def _one(conn: Any, sql: str, params: tuple = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return next(iter(row.values())) if isinstance(row, dict) else row[0]


def _present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_work_pause_present", None)
    if present is None:
        value = _one(conn, "SELECT to_regprocedure('ticket_board.role_paused(text)') IS NOT NULL")
        present = listener._work_pause_present = value is True or value in ("t", b"t", 1)
    return present


def current(conn: Any) -> dict[str, Any] | None:
    """The pause standing now, or None."""
    row = _one(conn, "SELECT to_jsonb(p) FROM ticket_board.work_pauses p WHERE p.ended_at IS NULL")
    if isinstance(row, (str, bytes)):
        row = json.loads(row)
    return row if isinstance(row, dict) else None


def role_paused(conn: Any, role: str) -> int | None:
    value = _one(conn, "SELECT ticket_board.role_paused(%s)", (role,))
    return int(value) if value is not None else None


def paused_seconds(conn: Any, since: float) -> float:
    """How long work has been paused since `since` (epoch seconds), up to now: what a clock measured in Python adds to
    its deadline so it does not run while paused. 0 on a board older than the pause."""
    if not _one(conn, "SELECT to_regprocedure('ticket_board.unpaused_since(timestamp with time zone, timestamp with "
                      "time zone)') IS NOT NULL"):
        return 0.0
    value = _one(conn, "SELECT extract(epoch FROM ticket_board.unpaused_since(to_timestamp(%s), clock_timestamp()) "
                       "- to_timestamp(%s))", (since, since))
    return max(float(value or 0.0), 0.0)


def hold_delivery(listener: Any, conn: Any, notification_id: int, attempts: int, kind: str, target_role: str,
                  ticket_id: str, payload: Any, phase: str) -> bool:
    """True when the pause takes this notice: requeued as `work_paused`, to be asked again, never sent now."""
    if target_role == "director" and kind != batch_testing.NOTICE_KIND and not _director_reminder(kind, payload):
        return False
    try:
        if not _present(listener, conn):
            return False
        # SYRD-1221, SYRD-1228: a batch is work to start, and a reminder asks for it, so these wait for the Director's
        # resume too.
        paused = role_paused(conn, target_role) if target_role != "director" else (current(conn) or {}).get("id")
    except Exception as exc:
        why = f"{HOLD_ERROR}: the pause could not be checked ({type(exc).__name__})"
    else:
        if paused is None:
            return False
        why = f"{HOLD_ERROR}: pause {paused}"
    listener.logger.info("Holding %s notification %s for %s at %s: %s", kind, notification_id, target_role, phase, why)
    listener.ledger.requeue(conn, notification_id, attempts, why, delay_seconds=RECHECK_SECONDS)
    return True


def paused_handoff_text(conn: Any, kind: str, message: str) -> str:
    """A hand-off notice typed while work is paused says it can wait (SYRD-1228). Only the Director's first notice is
    ever typed then: every other one is held. The words go straight after the ticket id, as directorctl types only the
    first 200 characters of a notice to the Director."""
    if kind != "awaiting_role" or conn is None:
        return message
    try:
        paused = current(conn)
    except Exception:  # a board that cannot say is sent the notice as it is
        return message
    if paused is None:
        return message
    ticket, separator, rest = message.partition(" -- ")
    if not separator:
        return f"{PAUSED_HANDOFF_WORDS} {message}"
    return f"{ticket}{separator}{PAUSED_HANDOFF_WORDS} {rest}"


def _director_reminder(kind: str, payload: Any) -> bool:
    if kind != "awaiting_role":
        return kind in DIRECTOR_REMINDER_KINDS
    try:
        parsed = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
        return int(parsed["step"]) > 1
    except (KeyError, TypeError, ValueError):
        return False


def typing_held(listener: Any, conn: Any, role: str) -> bool:
    """Whether the pause holds anything typed into this role's pane now; a check that cannot be made holds."""
    if role == "director":
        return False
    try:
        return _present(listener, conn) and role_paused(conn, role) is not None
    except Exception as exc:
        listener.logger.warning("Not typing to %s: the work pause could not be checked (%s)", role, type(exc).__name__)
        return True


def project_paused(listener: Any, conn: Any) -> bool:
    """Whether any pause stands: no claim, route or worker start begins meanwhile. A check that cannot be made holds."""
    try:
        return _present(listener, conn) and current(conn) is not None
    except Exception as exc:
        listener.logger.warning("Starting nothing: the work pause could not be checked (%s)", type(exc).__name__)
        return True


def _epoch(value: Any) -> float | None:
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        return float(value.timestamp())
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def _screen(gate: Any, target: str) -> list[str] | None:
    """The pane's rows down to its last drawn one: these CLIs draw from the top and leave the rest of the pane blank."""
    try:
        capture = gate.capture_pane_runner(["tmux", "capture-pane", "-p", "-t", exact_tmux_target(target)],
                                           check=True, text=True, capture_output=True, timeout=2.0)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = capture.stdout.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _keys(gate: Any, target: str, *keys: str, literal: bool = False) -> None:
    gate.capture_pane_runner(["tmux", "send-keys", "-t", exact_tmux_target(target), *(["-l"] if literal else []), *keys],
                             check=True, text=True, capture_output=True, timeout=5.0)


def _row(conn: Any, pause: int, role: str) -> dict[str, Any]:
    value = _one(conn, "SELECT to_jsonb(w) FROM ticket_board.work_pause_roles w WHERE pause_id = %s AND role = %s",
                 (pause, role))
    if isinstance(value, (str, bytes)):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


def _last_handin(listener: Any, conn: Any, role: str) -> dict[str, Any] | None:
    """This role's latest hand-in (ticket_id, action, handed_in_at), or None (SYRD-1225)."""
    if conn is None:
        return None
    present = getattr(listener, "_work_pause_handin_present", None)
    if present is None:
        value = _one(conn, "SELECT to_regprocedure('ticket_board.role_last_handin(text)') IS NOT NULL")
        present = listener._work_pause_handin_present = value is True or value in ("t", b"t", 1)
    if not present:
        return None
    value = _one(conn, "SELECT ticket_board.role_last_handin(%s)", (role,))
    if isinstance(value, (str, bytes)):
        value = json.loads(value)
    return value if isinstance(value, dict) else None


def _agy_turn_started_at(gate: Any, target: str) -> float | None:
    """First PreInvocation timestamp of agy's current multi-call turn, or None (SYRD-1225)."""
    store = getattr(gate, "state_store", None)
    if store is None or not hasattr(store, "_target_path"):
        return None
    try:
        parsed = json.loads(store._target_path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = parsed.get("agy_turn_started_at") if isinstance(parsed, dict) else None
    return float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None


def _records(path: str, marker: bytes, also: bytes = b"") -> Any:
    """The transcript's records whose line holds `marker` and `also`; one still being written is passed over."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as handle:  # never waits, whatever it names
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return
        for line in handle:
            if marker not in line or also not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def _turn_mark(path: str, prompt_id: str) -> tuple[str, float] | None:
    """What the transcript says began a turn, and when: the named prompt's, or with no name the newest turn's."""
    found = None
    try:
        for record in _records(path, b'"turnOrigin"', prompt_id.encode()):
            if record.get("type") != "user" or not record.get("turnOrigin") \
                    or (prompt_id and record.get("promptId") != prompt_id):
                continue
            when = _epoch(record.get("timestamp"))
            if when is not None:
                found = (str(record["turnOrigin"]), when)
                if prompt_id:
                    break
    except (OSError, ValueError):
        return None
    return found


def _fired_prompts(path: str) -> list[str]:
    """Every prompt a schedule has fired in this conversation, whole, as it was queued. The fire's own record says
    which these are, but keeps only a long one's start (measured: 200 characters)."""
    try:
        fired = ["".join(str(record.get("prompt") or "").split()) for record in _records(path, b'"scheduled_task_fire"')
                 if record.get("subtype") == "scheduled_task_fire"]
        queued = [str(record.get("content") or "") for record in _records(path, b'"queue-operation"')
                  if record.get("operation") == "enqueue"]
    except (OSError, ValueError):
        return []

    def is_fired(text: str) -> bool:
        whole = "".join(text.split())
        # A cut start loses its last character, which can be half of one.
        return any(whole == start or (len(start) >= FIRE_CUT_CHARS and whole.startswith(start[:-1])) for start in fired)

    return [text for text in queued if is_fired(text)]


def _put_back(listener: Any, gate: Any, target: str, state: Any) -> bool:
    """Whether the composer holds a scheduled prompt Claude Code put back, and nothing else."""
    from . import delivery_proof, pane_composer

    if scheduled_at(listener, state) is None:
        return False  # a person's prompt put back stays where it is
    shown = delivery_proof.read_composer(gate, target)
    if not shown:
        return False

    def plain(text: str) -> str:  # the reader sets a row's leading `>` aside as a prompt's glyph
        return "".join(c for c in text if c not in pane_composer.PROMPT_GLYPHS)

    return any(pane_composer.holds_only(plain(shown), plain(sent))
               for sent in _fired_prompts(str(state.turn_prompt["transcript"])))


def scheduled_at(listener: Any, state: Any) -> float | None:
    """When the scheduled prompt's turn that the pane record names began; None for any other, or one not readable."""
    named, turn = getattr(state, "turn_prompt", None), getattr(state, "turn_started_at", None)
    if not isinstance(named, dict) or not named.get("transcript") or turn is None:
        return None
    prompt_id = str(named.get("id") or "")
    key = (str(named["transcript"]), prompt_id or turn)
    known = listener.__dict__.setdefault("_scheduled_turns", {})
    if key not in known:
        mark = _turn_mark(key[0], prompt_id)
        if mark is None or (not prompt_id and mark[1] < turn - MARK_SLACK_SECONDS):
            return None  # not written yet: asked again next pass, and typed until then
        known[key] = mark[1] if mark[0] == SCHEDULED_ORIGIN else None
    return known[key]


def run(listener: Any, conn: Any) -> int:
    """One pass of a pause; returns how many panes were interrupted. Never fatal to the pass."""
    gate = getattr(listener.activity_gate, "__self__", None)
    if gate is None or not hasattr(gate, "state_store") or not getattr(gate, "role_targets", None):
        return 0
    try:
        if not _present(listener, conn):
            return 0
        pause = current(conn)
        if pause is None or pause.get("mode") not in ("drain", "stop"):
            return 0
        since = _epoch(pause.get("stop_since" if pause["mode"] == "stop" else "began_at"))
        interrupted = 0
        for role, target in sorted(gate.role_targets.items()):
            if role_paused(conn, role) != int(pause["id"]):
                continue  # the Director, and a role with no pane: the board says which roles a pause holds
            try:
                interrupted += _role(listener, conn, gate, pause, since, role, target)
            except Exception as exc:  # one pane's failure is not the others'
                listener.logger.warning("Work pause pass failed for %s: %s", role, exc)
        return interrupted
    except Exception as exc:
        listener.logger.warning("Work pause pass failed: %s", exc)
        return 0


def _role(listener: Any, conn: Any, gate: Any, pause: dict[str, Any], since: float | None, role: str,
          target: str) -> int:
    """`since`: when the stop was set, or the drain began."""
    pause_id, stop = int(pause["id"]), pause["mode"] == "stop"
    runtime = str((getattr(gate, "role_runtimes", None) or {}).get(role) or "")
    if stop:
        _report_background(listener, conn, gate, pause_id, role, target)
    state = gate.state_store.read(target)
    record = _row(conn, pause_id, role)
    raw_turn = getattr(state, "turn_started_at", None) if state is not None else None
    turn = (_agy_turn_started_at(gate, target) if runtime == "agy" else None) or raw_turn
    interrupted = 0
    # Recorded with every interrupt: a prompt typed as the turn is interrupted runs the hook under this id, and must
    # not be read as that turn again (SYRD-1193).
    prompt = str((getattr(state, "turn_prompt", None) or {}).get("id") or "")
    if state is not None and state.state in ("busy", "blocked") and turn is not None and since is not None:
        # A stop ends what was running and what nobody typed; a drain ends a scheduled prompt begun during it
        # (SYRD-1193), or a turn still running 2 minutes after handing in its ticket (SYRD-1225).
        ends = stop and (turn <= since or state.source in UNTYPED_SOURCES)
        drain_handin: dict[str, Any] | None = None
        if not ends:
            began = scheduled_at(listener, state)
            if began is not None and (stop or began > since):
                ends = not prompt or (record.get("interrupt") or {}).get("prompt") != prompt
        if not ends and not stop:
            handin = _last_handin(listener, conn, role)
            handed_at = _epoch(handin.get("handed_in_at")) if handin else None
            if (handed_at is not None and handed_at >= turn
                    and handed_at >= since - DRAIN_PRE_HANDIN_WINDOW_SECONDS
                    and (time.time() - max(handed_at, since)) >= DRAIN_HANDIN_GRACE_SECONDS):
                ends = True
                drain_handin = handin
        if ends:  # once per turn: the board records it first, and refuses it twice
            if drain_handin is not None:
                extra = {"why": "drain_post_handin", "ticket": str(drain_handin.get("ticket_id") or ""),
                         "action": str(drain_handin.get("action") or "")}
                interrupted = _interrupt(listener, conn, gate, pause_id, role, target, runtime, turn, prompt, extra=extra)
            else:
                interrupted = _interrupt(listener, conn, gate, pause_id, role, target, runtime, turn, prompt)
            record = _row(conn, pause_id, role)
            if interrupted and runtime in RETURNING_RUNTIMES and scheduled_at(listener, state) is not None:
                # Now, not at the next pass: a resume in between would leave what was put back in the composer.
                for _ in range(RETURN_LOOKS):
                    time.sleep(KEY_GAP_SECONDS)
                    state = gate.state_store.read(target)
                    if getattr(state, "turn_started_at", None) != turn:
                        return interrupted  # another turn has begun: not this one's to end
                    _settle(listener, conn, gate, pause_id, role, target, runtime, state)
                    record = _row(conn, pause_id, role)
                    if record.get("settled"):
                        break
    if record.get("interrupted_at") and not record.get("settled") and record.get("turn_started_at") == turn:
        _settle(listener, conn, gate, pause_id, role, target, runtime, state)
        record = _row(conn, pause_id, role)
    elif record.get("interrupted_at") and not record.get("settled") and state is not None and state.state == "idle":
        _one(conn, "SELECT ticket_board.note_work_pause_settled(%s, %s, 'idle')", (pause_id, role))
        record = _row(conn, pause_id, role)
    if stop and record.get("settled") == "idle":
        _tell(listener, conn, gate, pause_id, role, target)  # once: the board records it before it is typed
    return interrupted


def _may_type(listener: Any, conn: Any, role: str) -> bool:
    """No other hold forbids typing into this pane: a held provider account or a provider out of quota."""
    from . import provider_refusal, quota_hold

    if provider_refusal.typing_held(listener, conn, role, pause=False):
        return False
    try:
        return quota_hold._until(conn, role)[0] is None
    except Exception:  # a check that cannot be made holds
        return False


def _tell(listener: Any, conn: Any, gate: Any, pause_id: int, role: str, target: str) -> None:
    """The stop's one notice, typed once the interrupted turn is over: at an empty composer, with no question open."""
    if not _may_type(listener, conn, role):
        return
    composing = gate._target_cursor_state(target)
    if composing is None or composing or gate._open_prompt_trace(target) is not None:
        return  # someone's text in the composer, or the provider's own question: never typed over
    notice = _one(conn, "SELECT ticket_board.note_work_pause_notice(%s, %s)", (pause_id, role))
    if isinstance(notice, (str, bytes)):
        notice = json.loads(notice)
    if not isinstance(notice, dict) or not notice.get("text"):
        return
    from .notification_dispatch import display_message

    try:
        listener.sender(target, display_message(notice["text"]))
    except Exception as exc:  # recorded as told; the Director sees it in the read, and the pane is never typed twice
        listener.logger.warning("Work paused: %s's notice could not be typed: %s", role, exc)
        return
    listener.logger.info("Work paused: %s told, on %s", role, notice.get("ticket"))


def _interrupt(listener: Any, conn: Any, gate: Any, pause_id: int, role: str, target: str, runtime: str,
               turn: float, prompt: str, *, extra: dict[str, Any] | None = None) -> int:
    from . import provider_prompt

    lines = _screen(gate, target)
    if lines is None:
        return 0
    if provider_prompt.open_prompt(lines) is not None:
        return 0  # its provider's own question: an Esc would answer it, and nothing runs until a person does
    if runtime in MESSAGE_INTERRUPT:
        drain_handin = bool(extra and extra.get("why") == "drain_post_handin")
        if not drain_handin and (current(conn) or {}).get("mode") != "stop":
            return 0  # no drain message to send without recording an unperformed interrupt
        if not any(MESSAGE_INTERRUPT[runtime] in line for line in lines[-SCREEN_TAIL_LINES:]):
            return 0  # not its busy input row: typing now would not interrupt anything
        if not _may_type(listener, conn, role):
            return 0
        detail = {"by": "message", "row": MESSAGE_INTERRUPT[runtime], **(extra or {})}
        if not _one(conn, "SELECT ticket_board.note_work_pause_interrupt(%s, %s, %s, %s, %s::jsonb)",
                    (pause_id, role, runtime, turn, json.dumps(detail))):
            return 0
        if drain_handin:
            text = DRAIN_INTERRUPT_MESSAGE
        else:
            notice = _one(conn, "SELECT ticket_board.note_work_pause_notice(%s, %s)", (pause_id, role))
            if isinstance(notice, (str, bytes)):
                notice = json.loads(notice)
            text = notice.get("text") if isinstance(notice, dict) else None
            if not text:
                return 0  # told already, or nothing to hang it on: no message, so no interrupt
        listener.logger.info("Work paused: interrupting %s's %s turn with the pause notice (its own interrupt)",
                             role, runtime)
        _keys(gate, target, text, literal=True)
        time.sleep(KEY_GAP_SECONDS)
        _keys(gate, target, "Enter")
        _one(conn, "SELECT ticket_board.note_work_pause_settled(%s, %s, 'typed')", (pause_id, role))
        return 1
    keys = INTERRUPT_KEYS.get(runtime)
    if not keys:
        listener.logger.warning("Work paused: %s runs %s, whose interrupt is not known; its turn is left to finish",
                                role, runtime or "an unknown runtime")
        return 0
    # How many of the runtime's "interrupted" lines the screen shows already: the interrupt's own adds one more.
    before = _said(lines, runtime)
    detail = {"by": "keys", "keys": list(keys), "said_before": before,
              **({"prompt": prompt} if prompt else {}), **(extra or {})}
    if not _one(conn, "SELECT ticket_board.note_work_pause_interrupt(%s, %s, %s, %s, %s::jsonb)",
                (pause_id, role, runtime, turn, json.dumps(detail))):
        return 0
    listener.logger.info("Work paused: interrupting %s's %s turn with %s", role, runtime, " ".join(keys))
    for index, key in enumerate(keys):
        if index:
            time.sleep(KEY_GAP_SECONDS)
        _keys(gate, target, key)
    return 1


def _said(lines: list[str], runtime: str) -> int:
    """How many lines of the screen carry the runtime's own words for an interrupted turn."""
    words = INTERRUPTED_WORDS.get(runtime)
    return sum(1 for line in lines if words and words in line.replace("\xa0", " "))


def _settle(listener: Any, conn: Any, gate: Any, pause_id: int, role: str, target: str, runtime: str,
            state: Any) -> None:
    """The interrupted turn is over once its runtime says so on a still screen -- one more of its "interrupted" lines
    than before the interrupt -- or, for Claude Code, once the prompt is back in its composer; write it idle then."""
    if state is None or state.state not in ("busy", "blocked"):
        _one(conn, "SELECT ticket_board.note_work_pause_settled(%s, %s, 'idle')", (pause_id, role))
        return
    if getattr(state, "source", "") in BETWEEN_TURNS_SOURCES:
        return  # the pane says idle itself once nothing waits in it
    lines = _screen(gate, target)
    if runtime not in INTERRUPTED_WORDS or lines is None:
        return
    record = _row(conn, pause_id, role)
    said = _said(lines, runtime) > int(((record.get("interrupt") or {}).get("said_before")) or 0)
    if gate._working_timer_trace(target, sample_delay_seconds=gate.idle_working_timer_sample_delay_seconds) is not None:
        return  # still moving
    composing = gate._target_cursor_state(target)
    if gate._open_prompt_trace(target) is not None or composing is None:
        return
    cleared = listener.__dict__.setdefault("_cleared_returns", set())
    turn = (pause_id, role, state.turn_started_at)
    if composing and runtime in RETURNING_RUNTIMES and _put_back(listener, gate, target, state):
        listener.logger.info("Work paused: clearing the scheduled prompt put back in %s's composer", role)
        cleared.add(turn)  # the turn is over, though nothing on the screen says so once this is gone
        _keys(gate, target, "Escape")
        time.sleep(KEY_GAP_SECONDS)
        _keys(gate, target, "Escape")
        time.sleep(KEY_GAP_SECONDS)
        composing = gate._target_cursor_state(target)
        if composing is None or (composing and _put_back(listener, gate, target, state)):
            return  # asked again
    returned = runtime in RETURNING_RUNTIMES and composing and not said
    if not (said or returned or turn in cleared):
        return
    if getattr(gate.state_store.read(target), "turn_started_at", None) != state.turn_started_at:
        return  # a turn began during this look: writing idle would leave it running, never interrupted (SYRD-1249)
    gate.state_store.write(target, "idle", source=SETTLE_SOURCE)
    how = "prompt_returned" if composing else "idle"  # text in the composer: nothing is typed over it
    if _one(conn, "SELECT ticket_board.note_work_pause_settled(%s, %s, %s)", (pause_id, role, how)):
        listener.logger.info("Work paused: %s's interrupted turn is over (%s)", role, how)


def _report_background(listener: Any, conn: Any, gate: Any, pause_id: int, role: str, target: str) -> None:
    """Background commands under the pane, once per pause: pid, command and ticket, to the Director. None killed."""
    if not hasattr(gate, "_pane_pid"):
        return  # once per pause: the board refuses a second report
    from . import background_child, execution_lease_pass
    from . import notify_listener as nl

    pane_pid = gate._pane_pid(target)
    if pane_pid is None:
        return
    table = list(gate.process_table_reader())
    sample = nl.descendant_work_sample(pane_pid, table)
    provider_started = next((float(row[4]) for row in table if int(row[0]) == pane_pid and len(row) > 4), 0.0)
    furniture_until = provider_started + gate.LAUNCHER_SEED_SETTLE_SECONDS
    holders = [h for h in background_child.describe(sample, sample.detached, (), proc_root=Path(gate.proc_root))
               if h.detached and h.started_at > furniture_until]  # a report needs no process group to signal
    if not holders:
        return
    terminal = listener.activity_hold._terminal_states()
    # The ticket a command's lease was recorded under (SYRD-1120); worked out only for one with no lease, as a kick-back
    # since it started would name another (SYRD-1152).
    leased = execution_lease_pass.leased_tickets(conn, role, holders, table, Path(gate.proc_root), pane_pid)
    commands = [{"pid": h.pid, **({"pgid": h.pgid} if h.pgid > 0 else {}), "command": h.summary,
                 "ticket": leased[h.key] if h.key in leased
                 else execution_lease_pass.role_ticket(conn, role, terminal, h)}
                for h in holders]
    if _one(conn, "SELECT ticket_board.report_work_pause_background(%s, %s, %s::jsonb)",
            (pause_id, role, json.dumps(commands))):
        listener.logger.info("Work paused: %s's background commands reported to the Director: %s", role,
                             ", ".join(str(c["pid"]) for c in commands))


def describe(payload: dict[str, Any]) -> str:
    """`ticket-board-read pause`: what stands, and how to change or end it."""
    pause = payload.get("pause")
    if not pause:
        lines = ["Work is not paused."]
        for p in (payload.get("recent") or [])[:1]:
            lines.append(f"Last pause {p['id']} ({p['mode']}): set by {p['began_by']} at {p['began_at']} -- {p['reason']}; "
                         f"resumed by {p.get('ended_by')} at {p.get('ended_at')} -- "
                         f"{p.get('end_reason') or 'no reason given'}")
        return "\n".join(lines)
    mode = {"drain": "DRAIN (no notifications; finish the turn you are in and start nothing new)",
            "stop": "STOP NOW (running turns interrupted; nothing new starts)"}.get(pause["mode"], pause["mode"])
    lines = [f"WORK PAUSED -- {mode}", f"  pause {pause['id']}, set by {pause['began_by']} at {pause['began_at']}: "
                                      f"{pause['reason']}"]
    for change in pause.get("changes") or []:
        lines.append(f"  changed {change.get('from')} -> {change.get('to')} by {change.get('by')} at {change.get('at')}: "
                     f"{change.get('reason')}")
    lines.extend(f"  {line}" for line in (payload.get("drain") or {}).get("detail") or [])  # SYRD-1179
    held = pause.get("held") or {}
    lines.append("  held for: " + (", ".join(f"{role} ({count})" for role, count in sorted(held.items())) or "nothing yet"))
    for r in pause.get("roles") or []:
        bits = []
        if r.get("interrupted_at"):
            bits.append(f"interrupted {r['interrupted_at']}" + (f", {r['settled']}" if r.get("settled") else ", ending"))
        if r.get("noticed_at"):
            bits.append(f"told on {r.get('notice_ticket')}")
        if r.get("background"):
            bits.append("background left running: " + ", ".join(f"pid {c.get('pid')}" for c in r["background"]))
        if bits:
            lines.append(f"  {r['role']}: " + "; ".join(bits))
    lines.append("  the Director's pane is exempt; the Publisher keeps publishing")
    lines.append("  change: ticket-board-write pause-work --mode drain|stop --reason-file PATH")
    lines.append("  end:    ticket-board-write resume-work [--reason-file PATH]  (a reason is optional)")
    return "\n".join(lines)
