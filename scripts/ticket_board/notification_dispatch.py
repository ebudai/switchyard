"""Outbound ticket-notification transport, diagnostics, and receipt confirmation."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

from . import delivery_proof, director_capacity
from .notification_ledger import NotificationLedger
from .runtime_paths import directorctl_path
from .tmux_target import exact_tmux_target

DEFAULT_DIRECTORCTL_SEND_TIMEOUT_SECONDS = 10.0
DEFAULT_DIRECTORCTL = directorctl_path(__file__)
#: SYRD-944: directorctl's answers under DIRECTORCTL_HOLD_DRAFT=1 -- the composer held a draft, so nothing was typed;
#: a draft was begun under the notice's own keys, so Enter was not pressed.
HOLD_DRAFT_EXIT = 75
DRAFT_SPLICED_EXIT = 76
#: SYRD-1192: set on the listener's directorctl calls. directorctl refuses a hand-typed send to a role while work is
#: paused; the listener's delivery obeys the pause itself, and the one notice of a stop goes through directorctl too.
BOARD_DELIVERY = {"DIRECTORCTL_BOARD_DELIVERY": "1"}
#: What directorctl says it typed, under the same flag, once the keys have gone (SYRD-979).
TYPED_LINE = "directorctl: typed "
#: A notice a draft holds waits as for an active pane (the listener's PANE_BUSY_REQUEUE_ERROR, the same words).
DRAFT_HOLD_ERROR = "pane busy"
DRAFT_SPLICED_EVENT = "draft_spliced"


@dataclass(frozen=True)
class ComposerSnapshot:
    available: bool
    marker_found: bool = False
    active: bool = False
    content_sha256: str = ""
    content_length: int = 0
    error: str = ""

    def as_trace_detail(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "marker_found": self.marker_found,
            "active": self.active,
            "content_sha256": self.content_sha256,
            "content_length": self.content_length,
            "error": self.error,
        }


def display_message(message: str) -> str:
    return message.replace(
        "needs director triage in analysis",
        "needs director triage in Triage",
    )


class DirectorctlSender:
    def __init__(
        self,
        directorctl_bin: str = DEFAULT_DIRECTORCTL,
        *,
        timeout_seconds: float = DEFAULT_DIRECTORCTL_SEND_TIMEOUT_SECONDS,
        director_typing_max_attempts: int = 0,
    ) -> None:
        self.directorctl_bin = directorctl_bin
        self.timeout_seconds = timeout_seconds
        self.director_typing_max_attempts = director_typing_max_attempts

    def __call__(self, target: str, message: str) -> dict[str, Any]:
        env = {**os.environ, **BOARD_DELIVERY}
        env["DIRECTORCTL_DIRECTOR_TYPING_MAX_ATTEMPTS"] = str(self.director_typing_max_attempts)
        env["DIRECTORCTL_DIAGNOSTICS"] = "1"
        env["DIRECTORCTL_HOLD_DRAFT"] = "1"  # SYRD-944: never typed into a draft, never "delivering anyway"
        proc = subprocess.run(
            [self.directorctl_bin, "send", target, message],
            check=True,
            timeout=self.timeout_seconds,
            env=env,
            text=True,
            capture_output=True,
        )
        typed = typed_text(proc.stdout)
        return {**parse_directorctl_diagnostic(proc.stdout), **({"typed": typed} if typed else {})}

    def submit_only(self, target: str, composer: str) -> None:
        """Press submit while the composer still holds only this text; directorctl refuses otherwise (SYRD-979)."""
        subprocess.run([self.directorctl_bin, "submit", target], check=True, timeout=self.timeout_seconds, text=True,
                       capture_output=True, env={**os.environ, **BOARD_DELIVERY, "DIRECTORCTL_SUBMIT_ONLY": composer})

    def submit(self, target: str) -> None:
        """Press submit on text already in the composer, typing nothing (SYRD-565)."""
        subprocess.run([self.directorctl_bin, "submit", target], check=True, timeout=self.timeout_seconds,
                       text=True, capture_output=True, env={**os.environ, **BOARD_DELIVERY})


def typed_text(output: str | bytes | None) -> str:
    """What directorctl said it typed into the pane; '' when it typed nothing, or does not say (SYRD-979)."""
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output or ""
    return next((line[len(TYPED_LINE):] for line in text.splitlines() if line.startswith(TYPED_LINE)), "")


def parse_directorctl_diagnostic(output: str | None) -> dict[str, Any]:
    if not output:
        return {}
    for line in output.splitlines():
        prefix = "directorctl: diagnostic "
        if not line.startswith(prefix):
            continue
        try:
            parsed = json.loads(line[len(prefix):])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


#: How long a sent notice has to show up as a turn in the recipient's own
#: hook state before it is recorded as unconfirmed rather than delivered.
DEFAULT_SUBMISSION_CONFIRM_SECONDS = 15.0
DEFAULT_SUBMISSION_POLL_SECONDS = 0.25
SEND_UNCONFIRMED_EVENT = "send_unconfirmed"
# Why a send is unconfirmed: no turn started within the bound; the target has
# no hook state; the activity gate has no witness to ask.
NO_SUBMISSION_WITNESSED = "no_submission_witnessed"
NO_HOOK_STATE = "no_hook_state"
NO_SUBMISSION_WITNESS = "no_submission_witness"


#: Why a send failed when the fault is the BOARD'S routing, not the pane:
#: directorctl resolves a role's live target through the board's runtime
#: assignment and refuses when it cannot. The pane may be perfectly alive -- on
#: mefp it was, the whole time -- and the assignment comes back when the
#: declaration and the worker agree again, so this is retried, never
#: dead-lettered as a missing pane (SYRD-264).
RUNTIME_ASSIGNMENT_UNRESOLVED = "runtime_assignment_unresolved"
RUNTIME_ASSIGNMENT_MARKERS = (
    "cannot resolve runtime assignment",
    "runtime assignment for",
)


def delivery_error_output(exc: BaseException) -> str:
    """What the failed process SAID -- never the command line that ran it.

    A CalledProcessError's own text is "Command '[..., 'send', 'mefp-ops:0.0',
    ...]' returned non-zero exit status 1": it contains the target by
    construction. Reading that as evidence is how any failure whose output
    merely contained "not found" was classified as a missing tmux pane.
    """
    if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        parts: list[str] = []
        for value in (exc.stderr, getattr(exc, "stdout", None) or getattr(exc, "output", None)):
            if isinstance(value, bytes):
                parts.append(value.decode("utf-8", errors="replace"))
            elif isinstance(value, str):
                parts.append(value)
        return "\n".join(part for part in parts if part)
    return str(exc)


def delivery_failure_reason(exc: BaseException, target: str) -> str:
    output = delivery_error_output(exc).lower()
    if any(marker in output for marker in RUNTIME_ASSIGNMENT_MARKERS):
        return RUNTIME_ASSIGNMENT_UNRESOLVED
    target_session = target.split(":", 1)[0].lower()
    missing_target_markers = (
        "can't find pane",
        "can't find window",
        "can't find session",
        "can't find client",
        "no such session",
        "session not found",
        "can't establish current session",
    )
    if any(marker in output for marker in missing_target_markers):
        return "tmux_target_missing"
    if target_session and target_session in output and "not found" in output:
        return "tmux_target_missing"
    return str(exc)


def tmux_target_exists(target: str, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> bool | None:
    try:
        proc = runner(
            ["tmux", "has-session", "-t", exact_tmux_target(target)],
            text=True,
            capture_output=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0:
        return True
    reason = delivery_failure_reason(
        subprocess.CalledProcessError(proc.returncode, proc.args, output=proc.stdout, stderr=proc.stderr),
        target,
    )
    if reason == "tmux_target_missing":
        return False
    return None


class NotificationDispatch:
    def __init__(
        self, *, logger: logging.Logger, ledger: NotificationLedger,
        sender: Callable[[], Callable[[str, str], object]],
        activity_gate: Callable[[], Callable[[str], bool]],
        submission_witness: Callable[[], Callable[[str, float], bool | None] | None],
        wall_clock: Callable[[], float], monotonic: Callable[[], float],
        sleeper: Callable[[float], None],
        submission_confirm_seconds: Callable[[], float],
        submission_poll_seconds: Callable[[], float],
    ) -> None:
        self.logger = logger
        self.ledger = ledger
        self.sender = sender
        self.activity_gate = activity_gate
        self.submission_witness = submission_witness
        self.wall_clock = wall_clock
        self.monotonic = monotonic
        self.sleeper = sleeper
        self.submission_confirm_seconds = submission_confirm_seconds
        self.submission_poll_seconds = submission_poll_seconds
        #: Panes handed a notice their CLI has not drawn yet, and until when nothing else is typed there (SYRD-979).
        self.undrawn: dict[str, float] = {}
        #: What was typed for each parked notice, so the proof pass can tell an edit from a composer read in part
        #: (SYRD-1124). Held here only: the record keeps a hash.
        self.parked_text: dict[int, str] = {}

    def _composer_snapshot(self, target: str) -> ComposerSnapshot:
        gate_owner = getattr(self.activity_gate(), "__self__", None)
        composer_snapshot = getattr(gate_owner, "composer_snapshot", None)
        if callable(composer_snapshot):
            try:
                snapshot = composer_snapshot(target)
            except Exception as exc:
                return ComposerSnapshot(False, error=str(exc))
            if isinstance(snapshot, ComposerSnapshot):
                return snapshot
        return ComposerSnapshot(False, error="snapshot_unavailable")

    def _delivery_diagnostic_detail(
        self,
        *,
        target: str,
        message: str,
        attempts: int,
        activity_trace: Any,
        before: ComposerSnapshot,
        decision: str,
        reason: str,
        after: ComposerSnapshot | None = None,
        directorctl_diagnostic: dict[str, Any] | None = None,
        error_output: str = "",
    ) -> dict[str, Any]:
        after_detail = after.as_trace_detail() if after is not None else None
        composer_changed = (
            after is not None
            and before.available
            and after.available
            and before.content_sha256 != after.content_sha256
        )
        suspected_clobber = decision == "send" and before.active
        return {
            "target": target,
            "message": message,
            "attempts": attempts,
            # What the failed send actually printed. The reason above is a
            # classification of this, and mefp's dead letter kept only the
            # classification -- so "tmux_target_missing" could not be checked
            # against the text it was derived from (SYRD-264).
            **({"error_output": error_output[-1000:]} if error_output else {}),
            "anti_clobber": {
                "busy": activity_trace.busy,
                "reason": activity_trace.reason,
                "region_digest": activity_trace.region_digest,
                # SYRD-570: a composer hold while the runtime's trusted hook says idle.
                "trusted_idle": bool(getattr(activity_trace, "trusted_idle", False)),
                # SYRD-920: the draft holding it -- its sha256, length and a short excerpt, never the whole text.
                **({"draft": activity_trace.draft} if getattr(activity_trace, "draft", None) else {}),
                # SYRD-583: what was holding the pane, when its children were.
                **({"holders": [holder.as_detail() for holder in activity_trace.holders]}
                   if getattr(activity_trace, "holders", ()) else {}),
                # SYRD-633: a blocked hook's source, instant, classification and session.
                **({"blocked": activity_trace.blocked} if getattr(activity_trace, "blocked", None) else {}),
            },
            "decision": decision,
            "decision_reason": reason,
            "composer_before": before.as_trace_detail(),
            "composer_after": after_detail,
            "composer_changed": composer_changed,
            "suspected_clobber": suspected_clobber,
            "directorctl": directorctl_diagnostic or {},
            # SYRD-595: the provider conversation it was typed into, when the pane's hook recorded one, so a
            # provider that resumes that very conversation is not handed the ticket again.
            **({"provider_session": session} if (session := self._provider_session(target)) else {}),
        }

    def _provider_session(self, target: str) -> str | None:
        """The session id of the pane's latest SessionStart, as its hook recorded it; None if unknown."""
        store = getattr(getattr(self.activity_gate(), "__self__", None), "state_store", None)
        try:
            state = store.read(target) if store is not None else None
        except Exception:  # a diagnostic: never the reason a send fails
            return None
        start = getattr(state, "last_session_start", None)
        session = start.get("session_id") if isinstance(start, dict) else None
        return str(session) if session else None

    def _park_if_unsubmitted(self, conn: Any, gate: Any, before: str | None, *, notification_id: int, ticket_id: str,
                             target_role: str, kind: str, target: str, sent_at: float, reason: str, typed: str,
                             error_output: str = "", keys_sent: bool = False) -> bool:
        """SYRD-565: text still in the composer is never delivered; park it for the proof pass.

        Only the notice's own text: a turn the notice started redraws the composer row, and that is not the notice
        left behind (SYRD-734). Or, when the send ended with its keys gone (`keys_sent`) and the composer does not show
        them yet, by what was typed: requeued, it would be typed again behind itself (SYRD-979)."""
        after = delivery_proof.read_composer(gate, target) if gate is not None else None
        shown = delivery_proof.left_in_composer(before, after, typed)
        if not shown and not (keys_sent and gate is not None):
            return False
        self.logger.warning("Notification %s for %s is still in %s's composer (%s); parked, not delivered",
                            notification_id, ticket_id, target, reason)
        self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role,
                          kind=kind, event=delivery_proof.UNSUBMITTED_EVENT, pane_busy=False, busy_reason=reason,
                          region_digest="", detail={"composer_length": len(after or ""),
                                                    # SYRD-1150: submitted later, it is recorded as sent, and is still news.
                                                    **({"only_news": True} if kind != "transition" and self._only_news(
                                                        conn, ticket_id, target_role) else {}),
                                                    **({"error_output": error_output[-500:]} if error_output else {})})
        delivery_proof.park_unsubmitted(conn, notification_id, target, sent_at, after or "", "" if shown else typed)
        self.parked_text[notification_id] = typed
        if not shown:
            self.undrawn[target] = self.monotonic() + delivery_proof.DRAW_GRACE_SECONDS
        self.ledger.forget(notification_id)
        return True

    def park_left_alone(self, conn: Any, activity_trace: Any, *, notification_id: int, ticket_id: str, target_role: str,
                        kind: str, target: str, message: str) -> bool:
        """SYRD-979: a pane held only by this very notice, typed there and never submitted, is not held by a draft: the
        proof pass finishes it. Its send left no record -- an older release's, or a listener stopped in the middle."""
        gate = delivery_proof.gate_of(self)
        if not activity_trace.busy or activity_trace.reason != "human_composing" or gate is None:
            return False
        composer = delivery_proof.read_composer(gate, target)
        if not composer or not delivery_proof.holds_notice(composer, display_message(message)):
            return False
        return self._park_if_unsubmitted(conn, gate, "", notification_id=notification_id, ticket_id=ticket_id,
                                         target_role=target_role, kind=kind, target=target, sent_at=self.wall_clock(),
                                         reason="notice_left_alone", typed=composer)

    def _hold_for_draft(self, conn: Any, *, notification_id: int, ticket_id: str, target_role: str, kind: str,
                        target: str, attempts: int, phase: str, spliced: bool = False) -> bool:
        """SYRD-944: a composer holding someone's draft is never typed into; the notice waits, as for an active pane.

        A draft begun under the notice's own keys -- directorctl saw it before Enter, and pressed none -- holds the
        notice's text now: the Director is told once, naming the pane, so the person knows to look at what they wrote.
        Nothing here touches the draft."""
        self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role, kind=kind,
                          event=DRAFT_SPLICED_EVENT if spliced else "gate_defer", pane_busy=True,
                          busy_reason="human_composing", region_digest="", detail={"phase": phase, "target": target})
        if spliced:
            try:
                conn.execute("SELECT ticket_board.note_draft_splice(%s::bigint, %s::text)", (notification_id, target))
            except Exception as exc:  # the hold must never depend on its own report
                self.logger.warning("Failed to tell the Director of a draft spliced in %s: %s", target, exc)
        self.logger.info("Notification %s for %s held: %s's composer holds a draft (%s)", notification_id, ticket_id,
                         target, phase)
        self.ledger.requeue(conn, notification_id, attempts, DRAFT_HOLD_ERROR)
        return False

    def _only_news(self, conn: Any, ticket_id: str, target_role: str) -> bool:
        """Whether a notice that is no hand-off brings the role news of a ticket it was not handed: held, or its hand-off
        still queued. Asked at the send, as neither can be read afterwards (SYRD-1150)."""
        if not ticket_id:
            return False
        try:
            present = conn.execute("SELECT to_regprocedure('ticket_board.ticket_notice_is_news(text,text)') IS NOT NULL "
                                   "AS news").fetchone()
            if not (present.get("news") if isinstance(present, dict) else present and present[0]):
                return False  # a board from before the function
            row = conn.execute("SELECT ticket_board.ticket_notice_is_news(%s::text, %s::text) AS news",
                               (ticket_id, target_role)).fetchone()
        except Exception as exc:
            self.logger.warning("Could not tell whether a notice about %s is only news to %s: %s", ticket_id, target_role, exc)
            return False
        if isinstance(row, dict):
            return row.get("news") is True
        return isinstance(row, (tuple, list)) and bool(row) and row[0] is True

    def _await_submission(self, target: str, since: float) -> tuple[bool | None, str]:
        """Wait, bounded, for the recipient's own hooks to record a turn.

        (True, ""): a turn started after the send. Anything else is not
        receipt, and says why: (False, NO_SUBMISSION_WITNESSED) -- none within
        the bound; (None, NO_HOOK_STATE) -- the target has no hook state to
        read; (None, NO_SUBMISSION_WITNESS) -- this gate cannot be asked at all.
        "Cannot tell" stays None in the record, never either answer.
        """
        witnessed = self.submission_witness()
        if witnessed is None:
            gate_owner = getattr(self.activity_gate(), "__self__", None)
            witnessed = getattr(gate_owner, "submission_witnessed", None)
        if not callable(witnessed):
            return None, NO_SUBMISSION_WITNESS
        deadline = self.monotonic() + self.submission_confirm_seconds()
        while True:
            answer = witnessed(target, since)
            if answer is None:
                return None, NO_HOOK_STATE
            if answer:
                return True, ""
            if self.monotonic() >= deadline:
                return False, NO_SUBMISSION_WITNESSED
            self.sleeper(self.submission_poll_seconds())

    def mark_sending(self, conn: Any, notification_id: int) -> bool:
        """SYRD-1279: mark a claimed transition notice as sending before held_recheck."""
        try:
            conn.execute("SELECT ticket_board.mark_notification_sending(%s::bigint)", (notification_id,))
            return True
        except Exception as exc:
            self.logger.warning("Failed to mark notification %s as sending: %s", notification_id, exc)
            return False

    def settle_after_aborted_send(self, conn: Any, target_role: str) -> None:
        """SYRD-1279: settle the role's serial slot in its own statement after a marked send did not type."""
        try:
            conn.execute("SELECT ticket_board.settle_aborted_sending_focus(%s::text)", (target_role,))
        except Exception as exc:
            self.logger.warning("Failed to settle serial focus for %s after aborted send: %s", target_role, exc)

    def send(
        self, conn: Any, *, notification_id: int, ticket_id: str,
        target_role: str, kind: str, target: str, message: str,
        payload: str, attempts: int, pane_busy: bool,
        activity_trace: Any, composer_before: ComposerSnapshot,
    ) -> bool:
        """Send once and classify receipt; never resend an unconfirmed composer."""
        directorctl_diagnostic: dict[str, Any] = {}
        # SYRD-565: submission is read from the composer itself, before and after.
        gate = delivery_proof.gate_of(self)
        composer_text_before = delivery_proof.read_composer(gate, target) if gate is not None else None
        held = dict(conn=conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role, kind=kind,
                    target=target, attempts=attempts)
        if composer_text_before:  # SYRD-944: the last read before the keys holds a draft: nothing is typed
            return self._hold_for_draft(**held, phase="send_check")
        if self.undrawn.get(target, 0.0) > self.monotonic():  # SYRD-979: another notice's keys are still to be drawn
            return self._hold_for_draft(**held, phase="undrawn")
        typed = display_message(message)
        send_started_at = self.wall_clock()
        try:
            sender_result = self.sender()(target, display_message(message))
            if isinstance(sender_result, dict):
                directorctl_diagnostic = sender_result
                typed = directorctl_diagnostic.pop("typed", "") or typed
        except (subprocess.SubprocessError, OSError) as exc:
            code = exc.returncode if isinstance(exc, subprocess.CalledProcessError) else None
            keys = typed_text(getattr(exc, "stdout", None))  # SYRD-979: what it typed, when it got that far
            typed = keys or typed
            parked = dict(notification_id=notification_id, ticket_id=ticket_id, target_role=target_role, kind=kind,
                          target=target, sent_at=send_started_at, typed=typed)
            if code == DRAFT_SPLICED_EXIT and self._park_if_unsubmitted(conn, gate, composer_text_before, **parked,
                                                                        reason="notice_left_alone"):
                return False  # SYRD-979: no splice: the composer holds the notice and nothing else
            if code in (HOLD_DRAFT_EXIT, DRAFT_SPLICED_EXIT):  # SYRD-944: directorctl's own last look
                return self._hold_for_draft(**held, phase="directorctl_check" if code == HOLD_DRAFT_EXIT
                                            else DRAFT_SPLICED_EVENT, spliced=code == DRAFT_SPLICED_EXIT)
            if isinstance(exc, subprocess.CalledProcessError):
                stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout
                directorctl_diagnostic = parse_directorctl_diagnostic(stdout if isinstance(stdout, str) else None)
            failure_reason = delivery_failure_reason(exc, target)
            error_output = delivery_error_output(exc)
            # directorctl can fail AFTER typing -- its own submit check gave up.
            # Requeued as a failure, the text would be typed a second time.
            if self._park_if_unsubmitted(conn, gate, composer_text_before, **parked, reason="sender_failed_after_input",
                                         error_output=error_output, keys_sent=bool(keys)):
                return False
            if failure_reason == "tmux_target_missing":
                self.logger.error(
                    "Dead-lettering ticket notification %s because target %s does not exist; role %s is undeliverable until its tmux session is restored",
                    notification_id,
                    target,
                    target_role,
                )
            else:
                self.logger.warning("Failed to deliver queued ticket notification through directorctl: %s", exc)
            composer_after = self._composer_snapshot(target)
            self.ledger.trace(
                conn,
                notification_id=notification_id,
                ticket_id=ticket_id,
                target_role=target_role,
                kind=kind,
                event="send_failed",
                pane_busy=pane_busy,
                busy_reason=failure_reason,
                region_digest=activity_trace.region_digest,
                detail=self._delivery_diagnostic_detail(
                    target=target,
                    message=message,
                    attempts=attempts,
                    activity_trace=activity_trace,
                    before=composer_before,
                    after=composer_after,
                    decision="send_failed",
                    reason=failure_reason,
                    directorctl_diagnostic=directorctl_diagnostic,
                    error_output=error_output,
                ),
            )
            if failure_reason == "tmux_target_missing":
                self.ledger.dead_letter(
                    conn,
                    notification_id,
                    failure_reason,
                    target=target,
                    message=message,
                    attempts=attempts,
                    payload=payload,
                    error_output=error_output,
                )
            else:
                # Including runtime_assignment_unresolved: the board's
                # routing for this role will return, and the notice is
                # delivered then rather than lost now (SYRD-264).
                self.ledger.requeue(conn, notification_id, attempts, failure_reason)
            return False
        composer_after = self._composer_snapshot(target)
        if self._park_if_unsubmitted(conn, gate, composer_text_before, notification_id=notification_id,
                                     ticket_id=ticket_id, target_role=target_role, kind=kind, target=target,
                                     sent_at=send_started_at, reason="text_left_in_composer", typed=typed):
            return False
        # directorctl returning 0 is not delivery: its check is what the
        # pane looks like, and a pane already busy on another turn looks
        # submitted whatever happened -- so MEFP-1's Final Sign-Off notice
        # was recorded delivered and never seen (SYRD-268). Delivered now
        # needs the recipient's own hooks to have recorded a turn.
        # "Cannot tell" is not receipt either: without the recipient's
        # own record the notice is unconfirmed, whatever the reason.
        submission, unconfirmed_reason = self._await_submission(target, send_started_at)
        if submission is False and gate is not None and delivery_proof.left_in_composer(
                "", delivery_proof.read_composer(gate, target), typed) is False:
            # SYRD-565: the text left the composer and no turn has started yet --
            # a slow preflight looks exactly like this. Left it, though the row may
            # show the starting turn's own marks rather than nothing (SYRD-734). The notice is in, so it is
            # acknowledged with its receipt still watched, not settled as missed.
            unconfirmed_reason = delivery_proof.RECEIPT_PENDING
        ticket_blocked = False
        if ticket_id:
            try:
                blocked_row = conn.execute(
                    "SELECT ticket_board.ticket_has_unresolved_blockers(%s::text) AS blocked",
                    (ticket_id,),
                ).fetchone()
                if isinstance(blocked_row, dict):
                    ticket_blocked = bool(blocked_row.get("blocked"))
                elif isinstance(blocked_row, (tuple, list)) and blocked_row:
                    ticket_blocked = bool(blocked_row[0])
            except Exception:
                ticket_blocked = False
        only_news = kind != "transition" and self._only_news(conn, ticket_id, target_role)
        if submission is not True:
            self.logger.warning(
                "Notification %s for %s was sent to %s but its receipt is not witnessed (%s); "
                "recording it unconfirmed, not delivered",
                notification_id, ticket_id, target, unconfirmed_reason,
            )
            unconfirmed_detail = self._delivery_diagnostic_detail(
                target=target,
                message=message,
                attempts=attempts,
                activity_trace=activity_trace,
                before=composer_before,
                after=composer_after,
                decision=SEND_UNCONFIRMED_EVENT,
                reason=unconfirmed_reason,
                directorctl_diagnostic=directorctl_diagnostic,
            )
            unconfirmed_detail["submission"] = {
                "witnessed": submission,
                "waited_seconds": self.submission_confirm_seconds(),
                "since": send_started_at,
            }
            if ticket_blocked:
                unconfirmed_detail["ticket_blocked"] = True
            if only_news:
                unconfirmed_detail["only_news"] = True
            self.ledger.trace(
                conn,
                notification_id=notification_id,
                ticket_id=ticket_id,
                target_role=target_role,
                kind=kind,
                event=SEND_UNCONFIRMED_EVENT,
                pane_busy=pane_busy,
                busy_reason=unconfirmed_reason,
                region_digest=activity_trace.region_digest,
                detail=unconfirmed_detail,
            )
            # Not re-sent automatically: the text may be sitting in the
            # composer, and typing it again would put it there twice. The
            # board reports it unconfirmed; the owner of the stage decides.
            if unconfirmed_reason == delivery_proof.RECEIPT_PENDING:
                delivery_proof.watch_receipt(conn, notification_id, target, send_started_at, send_started_at)
            else:
                self.ledger.ack(conn, notification_id)
            self.ledger.forget(notification_id)
            return False
        send_detail = self._delivery_diagnostic_detail(
            target=target,
            message=message,
            attempts=attempts,
            activity_trace=activity_trace,
            before=composer_before,
            after=composer_after,
            decision="send",
            reason=activity_trace.reason,
            directorctl_diagnostic=directorctl_diagnostic,
        ) | {"submission": {"witnessed": submission, "since": send_started_at,
                            # SYRD-728: the turn it started, by the recipient's own hook; no later turn is it.
                            "turn": director_capacity.started_turn(gate, target, send_started_at)}}
        if ticket_blocked:
            send_detail["ticket_blocked"] = True
        if only_news:
            send_detail["only_news"] = True
        self.ledger.trace(
            conn,
            notification_id=notification_id,
            ticket_id=ticket_id,
            target_role=target_role,
            kind=kind,
            event="send",
            pane_busy=pane_busy,
            busy_reason=activity_trace.reason,
            region_digest=activity_trace.region_digest,
            detail=send_detail,
        )
        self.ledger.trace(
            conn,
            notification_id=notification_id,
            ticket_id=ticket_id,
            target_role=target_role,
            kind=kind,
            event="listener_ack",
            pane_busy=pane_busy,
            busy_reason=activity_trace.reason,
            region_digest=activity_trace.region_digest,
            detail={"target": target},
        )
        self.ledger.ack(conn, notification_id)
        self.ledger.forget(notification_id)
        self.logger.info("Delivered queued notification %s for %s to %s: %s", notification_id, ticket_id, target, payload)
        return True
