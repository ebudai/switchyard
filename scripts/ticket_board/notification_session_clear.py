"""Ephemeral role session clear before a queued notification is sent."""

from __future__ import annotations

import json
import logging
import subprocess
from typing import Any, Callable

from . import attempt_restart, batch_detective, batch_rule, complexity_session, context_continuation, hermes_ticket_boundary, research_finding, session_context, test_tier, ticket_complexity
from .notification_ledger import NotificationLedger

#: What each supported CLI is told, in its own composer, to start the next
#: ticket on an empty conversation. Every runtime the workflow document accepts
#: has an entry, and a runtime with no entry is not cleared silently -- the
#: notification waits instead (SYRD-135). They all spell it the same way today;
#: the table is here because that is a fact about four products, not a property
#: of the mechanism, and the day one of them spells it differently this is the
#: one line that changes. What each of them does with a typed `/clear` was
#: probed in disposable panes and written down in
#: docs/pgu-816-clear-sessionstart-evidence.md: all four start a fresh
#: conversation, and only Claude and Codex also announce it through a hook --
#: which is why nothing here depends on the hook.
SESSION_CLEAR_COMMANDS = {
    "claude": "/clear",
    "claude-sdk": "/clear",
    "claude-glm": "/clear",
    "codex": "/clear",
    "agy": "/clear",
    # Hermes 0.15.2 asks before /new or /clear ("destroys conversation state",
    # 1/2/3, two minutes). The ticket typed next is swallowed by that question,
    # and when it times out Hermes exits. `now` is its own skip token (SYRD-693).
    # `/new` is Hermes's own fresh-conversation command; /clear also wipes the
    # screen (SYRD-727). Either empties only the conversation: Hermes's memory
    # and session search are closed by the config its process started from,
    # which is checked before this is typed (hermes_ticket_boundary).
    "hermes": "/new now",
    # Copilot 1.0.101 ends the old session and starts a new one at the next
    # prompt (tests/fixtures/copilot-1.0.101/hooks/resume-then-clear.jsonl).
    "copilot": "/clear",
}
#: The notification kinds that hand a ticket to a role as work to do now.
#: Everything else a pane receives is about work it already has -- a comment on
#: its own ticket, a reminder that it looks idle, the director's escalation
#: about somebody else -- and clearing on any of those would delete the context
#: of the very work being asked about.
SESSION_CLEAR_KINDS = frozenset({"transition", "awaiting_role"})
SESSION_CLEAR_FAILED_ERROR = "ephemeral_session_clear_failed"
SESSION_CLEAR_UNSUPPORTED_RUNTIME_ERROR = "ephemeral_session_clear_unsupported_runtime"
#: A notice about a ticket that has ended, to an ephemeral role whose pane does not hold that ticket (SYRD-734).
TERMINAL_WITHOUT_CONVERSATION = "terminal_notice_without_conversation"
#: How long to let a cleared CLI finish resetting before the ticket is typed
#: into it. Short, because the clear is a local composer action; non-zero,
#: because the message that follows is the whole point of the clear.
DEFAULT_SESSION_CLEAR_SETTLE_SECONDS = 0.5
#: The roles whose job is not to build what a notice names, each with the skill that carries its remit (SYRD-788).
ROLE_SKILLS = {"router": "switchyard-router", "librarian": "switchyard-librarian", batch_detective.ROLE: batch_detective.SKILL}
#: What such a role's cleared session reads first, before the ticket's notice. A cleared conversation knows nothing,
#: and a bare "<ticket> entered Implementation" reads as an assignment to build: Router's first cleared session
#: implemented SYRD-785 instead of routing it (SYRD-788). Claude and Codex also hear the role's onboarding from the
#: SessionStart hook at the clear; agy and Hermes run none there, so this line is what every runtime is told. An
#: implementer's notice is its assignment, so it still arrives verbatim (SYRD-106).
CLEARED_PREFACE = ("You are the {role} role, and your session was just cleared for this ticket. Before anything else, "
                   "load the {skill} skill and follow it, and your role's onboarding: act on this ticket only as {role}.")


def _router_similar_cases_block(conn: Any, ticket_id: str, target_role: str, kind: str, logger: logging.Logger) -> str:
    """Record and format up to 5 similar past complexity cases for Router's hand-off (SYRD-1037).

    The cases are extra: a lookup that fails leaves the notice as it was, and is logged (SYRD-1069).
    """
    if target_role != "router" or kind not in SESSION_CLEAR_KINDS or conn is None:
        return ""
    try:
        present = conn.execute(
            "SELECT to_regprocedure('ticket_board.record_router_handoff_cases(text)') IS NOT NULL AS p"
        ).fetchone()
        if not (present and (present["p"] if isinstance(present, dict) else present[0])):
            return ""
        row = conn.execute(
            "SELECT ticket_board.record_router_handoff_cases(%s::text) AS snap",
            (ticket_id,),
        ).fetchone()
        if not row:
            return ""
        raw = row["snap"] if isinstance(row, dict) else row[0]
        if isinstance(raw, (bytes, bytearray, memoryview)):
            raw = raw.decode("utf-8", errors="replace")
        if isinstance(raw, str):
            raw = json.loads(raw)
        if not isinstance(raw, dict) or not raw.get("enabled"):
            return ""
        return ticket_complexity.format_router_handoff_cases(raw.get("cases") or [])
    except Exception as exc:
        logger.warning("similar past cases lookup failed for %s; Router's notice goes out without them: %s: %s",
                       ticket_id, type(exc).__name__, exc)
        return ""


def cleared_preface(role: str) -> str:
    """The line a cleared `role` reads before its notice, or "" for a role whose notice is its assignment."""
    skill = ROLE_SKILLS.get(role)
    return CLEARED_PREFACE.format(role=role, skill=skill) if skill else ""


class NotificationSessionClear:
    def __init__(
        self, *, logger: logging.Logger, ledger: NotificationLedger,
        role_runtimes: Callable[[], dict[str, str]],
        ephemeral_roles: Callable[[], set[str]],
        announced_queue_identity: Callable[[str], object],
        sender: Callable[[], Callable[[str, str], object]],
        failure_reason: Callable[[BaseException, str], str],
        sleeper: Callable[[float], None],
        settle_seconds: Callable[[], float],
        gate: Callable[[], Any] = lambda: None,
        boundary: Callable[[str], str] | None = None,
        terminal: Callable[[Any, str], bool] = lambda _conn, _ticket_id: False,
        refresh_workflow: Callable[[Any], None] | None = None,
    ) -> None:
        self.logger = logger
        self.ledger = ledger
        self.role_runtimes = role_runtimes
        self.ephemeral_roles = ephemeral_roles
        self.announced_queue_identity = announced_queue_identity
        self.sender = sender
        self.failure_reason = failure_reason
        self.sleeper = sleeper
        self.settle_seconds = settle_seconds
        #: The pane activity gate, for the hook state a ticket's conversation is proven from (SYRD-540).
        self.gate = gate
        #: Why a Hermes pane may not be cleared into a ticket, or "" (SYRD-693); read at call time, so tests reach it.
        self.boundary = boundary or (lambda target: hermes_ticket_boundary.open_reason(target))
        #: Whether a ticket is in a terminal stage now (SYRD-734).
        self.terminal = terminal
        #: Refresh listener workflow & registered PIDs after a pane relaunch (SYRD-1036).
        self.refresh_workflow = refresh_workflow
        #: (ticket, role) cleared and not yet told its role: the next notice delivered to it is (SYRD-788).
        self.cleared: set[tuple[str, str]] = set()

    def _session_clear_is_due(self, conn: Any, ticket_id: str, target_role: str, kind: str, payload: str) -> bool:
        """Whether this delivery is a handoff of this ticket that an ephemeral role must start on a cleared session.

        The first one, or one after the role was handed another ticket (SYRD-1188).
        Four independent questions, and every one of them has to say yes. The
        kind, because a comment or a reminder is about work the pane already has. The role, because ephemerality is declared per role and
        absent means false. The queue announcement, because being told a ticket
        is reserved for you later is not the ticket becoming yours now -- that
        is the same distinction the serial-focus gate above draws, and clearing
        on the announcement would erase the work the role is still doing. And
        the board, because "first" has to survive listener restarts.

        A database that cannot answer raises rather than returning False: the
        contract is that the ticket does not arrive until the clear has, and a
        failed read is not evidence that the clear already happened.
        """
        if target_role not in self.ephemeral_roles():
            return False
        if self.announced_queue_identity(payload) is not None:
            return False
        if kind == batch_detective.NOTICE_KIND:
            return True  # SYRD-1231: every hand-off of a batch starts from the record, a repeated one too
        if kind not in SESSION_CLEAR_KINDS:
            # Not a hand-off, so never a clear; but nothing about a pulled
            # ticket reaches a pane that does not hold its conversation (SYRD-540).
            return self._restore_decision(conn, ticket_id, target_role, handoff=False) != "deliver"
        result = conn.execute(
            "SELECT ticket_board.role_session_clear_pending(%s::text, %s::text)",
            (ticket_id, target_role),
        )
        row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
        if row is None:
            return False
        pending = row["role_session_clear_pending"] if isinstance(row, dict) else row[0]
        # A pulled ticket handed back to a pane that no longer holds its
        # conversation gets it back first, or is parked (SYRD-540); an ephemeral
        # implementer whose pane model differs from the ticket's current complexity
        # also enters `_clear_role_session` to switch or record why not (SYRD-1036).
        return (
            bool(pending)
            or self._restore_decision(conn, ticket_id, target_role, handoff=True, probe=True) != "deliver"
            or complexity_session.switch_needed(self, conn, ticket_id, target_role)
            or self.back_after_another(conn, ticket_id, target_role)
        )

    def back_after_another(self, conn: Any, ticket_id: str, target_role: str) -> bool:
        """Whether this is a further round of a ticket whose conversation the pane left for another ticket's (SYRD-1188).

        The board says so, on a board with no pull policy only. An ended ticket has no further round."""
        present = conn.execute("SELECT to_regprocedure('ticket_board.role_session_left_behind(text,text)') IS NOT NULL "
                               "AS present").fetchone()
        if not (present.get("present") is True if isinstance(present, dict) else present and present[0] is True):
            return False  # a board from before the function
        row = conn.execute("SELECT ticket_board.role_session_left_behind(%s::text, %s::text) AS behind",
                           (ticket_id, target_role)).fetchone()
        behind = row.get("behind") if isinstance(row, dict) else row and row[0]
        return behind is True and not self.terminal(conn, ticket_id)

    def _first_handoff(self, conn: Any, ticket_id: str, target_role: str) -> bool:
        row = conn.execute("SELECT ticket_board.role_session_clear_pending(%s::text, %s::text) AS p",
                           (ticket_id, target_role)).fetchone()
        return bool(row) and bool(row["p"] if isinstance(row, dict) else row[0])

    def _context_listener(self) -> Any:
        from types import SimpleNamespace
        return SimpleNamespace(role_runtimes=self.role_runtimes(), sender=self.sender(), logger=self.logger)

    def _restore_decision(self, conn: Any, ticket_id: str, target_role: str, *, handoff: bool, probe: bool = False) -> str:
        """session_context.before_delivery; `probe` only reads (status), so asking whether a clear is due acts on nothing."""
        import time
        if probe:
            status = session_context._status(conn, ticket_id, target_role)
            return "act" if session_context.needs_action(status, self.gate(), target_role) else "deliver"
        return session_context.before_delivery(self._context_listener(), conn, self.gate(), ticket_id=ticket_id,
                                               role=target_role, now=time.time(), handoff=handoff)

    def announced(self, conn: Any, ticket_id: str, target_role: str, kind: str, message: str) -> str:
        """The notice as it is delivered: a cleared session is told its role first (SYRD-788), and a continued
        ticket's hand-off says so first (SYRD-626). A hand-off says the ticket's test tier after it (SYRD-836), how to
        test it where the project tests in batches (SYRD-1223), and a research ticket's brief or finding (SYRD-842). Router hand-offs also include up to 5 similar past complexity
        cases when enabled (SYRD-1037), and a ticket to be done again says so (SYRD-1262). A test batch names no ticket, so its hand-off has nothing of these (SYRD-1231)."""
        if kind == batch_detective.NOTICE_KIND:
            return f"{batch_detective.CLEARED_PREFACE}\n\n{message}" if target_role in self.ephemeral_roles() else message
        message = batch_rule.handoff(conn, ticket_id, target_role, kind, test_tier.handoff(conn, ticket_id, kind, message))
        message = research_finding.handoff(conn, ticket_id, kind, message)
        message = attempt_restart.handoff(conn, ticket_id, target_role, kind, message)
        cases_block = _router_similar_cases_block(conn, ticket_id, target_role, kind, self.logger)
        if cases_block:
            message = f"{message}\n\n{cases_block}"
        if (ticket_id, target_role) in self.cleared:
            self.cleared.discard((ticket_id, target_role))
            if cleared_preface(target_role):
                return f"{cleared_preface(target_role)}\n\n{message}"
        if kind not in SESSION_CLEAR_KINDS or target_role not in self.ephemeral_roles():
            if kind in SESSION_CLEAR_KINDS:
                complexity_session.note_non_ephemeral_if_rated(
                    conn, ticket_id, target_role,
                    runtime=self.role_runtimes().get(target_role, ""), gate=self.gate(),
                )
            return message
        return context_continuation.announced(conn, ticket_id, target_role, message)

    def _record_session_clear(self, conn: Any, ticket_id: str, target_role: str) -> bool:
        result = conn.execute(
            "SELECT ticket_board.record_role_session_clear(%s::text, %s::text)",
            (ticket_id, target_role),
        )
        row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
        if row is None:
            return False
        recorded = row["record_role_session_clear"] if isinstance(row, dict) else row[0]
        return bool(recorded)

    def _note_session(self, conn: Any, ticket_id: str, target_role: str, runtime: str, *, session_id: str = "") -> None:
        """Record the session row of a ticket's first hand-off; `session_id` when it goes on in one that is known."""
        from . import provider_fallback

        live_model, live_effort = complexity_session._running_model_effort(self.gate(), target_role, conn=conn)
        cx_lvl, _ = complexity_session._ticket_complexity_row(conn, ticket_id)
        provider_fallback.note_session(
            conn, ticket_id=ticket_id, role=target_role, runtime=runtime,
            model=live_model or "", effort=live_effort or "", complexity=cx_lvl, session_id=session_id,
            new_round=attempt_restart.begins(attempt_restart.status(conn, ticket_id)),
        )

    def _pane_session(self, target_role: str) -> str:
        """The conversation the role's registered process last said it is in, or ""."""
        start = session_context.last_session_start(self.gate(), target_role)
        return str(start["session_id"]) if start and not session_context._other_process(self.gate(), target_role, start) else ""

    def _clear_role_session(
        self,
        conn: Any,
        *,
        notification_id: int,
        ticket_id: str,
        target_role: str,
        kind: str,
        target: str,
        message: str,
        attempts: int,
        keep_model_reason: str = "",
    ) -> bool:
        """Send the role's CLI its clear command, or go on without one, and say whether the ticket may follow.

        Recording happens after the send returns, never before: a row written
        first would mark a clear that did not happen, and the ticket would then
        be delivered onto the previous one's context with the board believing
        the opposite. A send that fails leaves no row, so the requeued
        notification tries again.
        """
        batch = kind == batch_detective.NOTICE_KIND  # about no ticket: the one it hangs on is not asked (SYRD-1231)
        if not batch and self.terminal(conn, ticket_id):
            # SYRD-734: the ticket has ended, and this pane does not hold its conversation -- that is why a clear or a
            # restore is due at all. Clearing it, or bringing the old conversation back, only to have a model read
            # that the ticket is over spends a whole turn on nothing: on MEFP, a cancelled canary's notice started a
            # fresh local Qwen session on an idle worker. Nobody can act on an ended ticket, so the notice ends here.
            self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role,
                              kind=kind, event="drop", busy_reason=TERMINAL_WITHOUT_CONVERSATION, detail={"target": target})
            self.ledger.discard(conn, notification_id, TERMINAL_WITHOUT_CONVERSATION)
            return False
        runtime = self.role_runtimes().get(target_role, "")
        command = SESSION_CLEAR_COMMANDS.get(runtime, "")
        handoff = kind in SESSION_CLEAR_KINDS
        returning = False
        if not batch and (not handoff or not self._first_handoff(conn, ticket_id, target_role)):
            # SYRD-1036: on subsequent hand-offs (Audit raise, returning ticket, rework),
            # compare pane model with the ticket's current complexity before delivering or restoring.
            if handoff:
                cx_sub = complexity_session.before_subsequent_handoff(
                    self, conn, notification_id=notification_id, ticket_id=ticket_id,
                    target_role=target_role, kind=kind, target=target, attempts=attempts,
                    keep_model_reason=keep_model_reason,
                )
                if cx_sub is False:
                    return False
            # SYRD-540: a pulled ticket whose conversation the pane does not hold.
            # It is never cleared: restored and proven first, or parked.
            decision = self._restore_decision(conn, ticket_id, target_role, handoff=handoff)
            if decision == "deliver":
                # SYRD-1188: with no pull policy nothing restores it, and the pane is on another ticket's conversation.
                # A pane relaunched for this hand-off has been recorded as this ticket's, and is not asked again.
                returning = handoff and self.back_after_another(conn, ticket_id, target_role)
                if not returning:
                    return True
            elif decision == "park":
                self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role,
                                  kind=kind, event="drop", busy_reason="ticket_context_parked", detail={"target": target})
                self.ledger.discard(conn, notification_id, "ticket_context_parked")
                return False
            else:
                # Bounded: a restore is confirmed or parked within its own deadlines.
                self.ledger.requeue(conn, notification_id, attempts, f"ticket_context_{decision}",
                                    delay_seconds=session_context.RESUME_WAIT_SECONDS / 3)
                return False
        if runtime == "hermes":
            # SYRD-693: /clear empties the conversation, not Hermes's memory; only the config it started from
            # does. Asked before a continuation too (Audit, on b308740b): carrying a pane on does not close it.
            reason = self.boundary(target)
            if reason:
                self.logger.warning("Holding notification %s for %s: ephemeral Hermes role %s: %s",
                                    notification_id, ticket_id, target_role, reason)
                self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role,
                                  kind=kind, event="session_clear_failed",
                                  busy_reason=hermes_ticket_boundary.HERMES_BOUNDARY_OPEN_ERROR,
                                  detail={"target": target, "runtime": runtime, "reason": reason, "attempts": attempts})
                self.ledger.requeue(conn, notification_id, attempts,
                                    f"{hermes_ticket_boundary.HERMES_BOUNDARY_OPEN_ERROR}: {reason}")
                return False
        # SYRD-1260: a research ticket goes on in the conversation the pane is in, so nothing else is asked to continue it.
        research = not batch and research_finding.keeps_conversation(conn, ticket_id, target_role)
        # SYRD-626/1036: continue a sibling conversation only when the pane's model matches
        # the child ticket's resolved complexity; otherwise start fresh on the target model.
        if not batch and not research and not complexity_session.should_skip_continuation(self, conn, ticket_id, target_role):
            continued = context_continuation.before_clear(self, conn, notification_id=notification_id, ticket_id=ticket_id,
                                                          target_role=target_role, kind=kind, target=target, attempts=attempts)
            if continued is True:
                complexity_session.note_continued(self, conn, ticket_id, target_role)
                return True
            if continued is False:
                return False
        # SYRD-1036: per-ticket complexity selects an ephemeral implementer's model and effort at session start.
        cx_switched = None if batch else complexity_session.before_clear(
            self, conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role, kind=kind, target=target, attempts=attempts,
            keep_model_reason=keep_model_reason)
        if cx_switched is not None:
            return cx_switched
        if research and research_finding.keeps_conversation(conn, ticket_id, target_role, record=True):
            self._note_session(conn, ticket_id, target_role, runtime, session_id=self._pane_session(target_role))
            self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role,
                              kind=kind, event="research_conversation_kept",
                              detail={"target": target, "runtime": runtime, "attempts": attempts})
            return True
        if not command:
            self.logger.error(
                "Holding notification %s for %s: no clear command is known for runtime %r of ephemeral role %s",
                notification_id, ticket_id, runtime, target_role,
            )
            self.ledger.trace(
                conn,
                notification_id=notification_id,
                ticket_id=ticket_id,
                target_role=target_role,
                kind=kind,
                event="session_clear_failed",
                busy_reason=SESSION_CLEAR_UNSUPPORTED_RUNTIME_ERROR,
                detail={"target": target, "runtime": runtime, "attempts": attempts},
            )
            self.ledger.requeue(
                conn, notification_id, attempts, SESSION_CLEAR_UNSUPPORTED_RUNTIME_ERROR
            )
            return False
        try:
            self.sender()(target, command)
        except (subprocess.SubprocessError, OSError) as exc:
            failure_reason = self.failure_reason(exc, target)
            self.logger.warning(
                "Failed to clear the session of ephemeral role %s before %s: %s",
                target_role, ticket_id, exc,
            )
            self.ledger.trace(
                conn,
                notification_id=notification_id,
                ticket_id=ticket_id,
                target_role=target_role,
                kind=kind,
                event="session_clear_failed",
                busy_reason=failure_reason,
                detail={
                    "target": target,
                    "runtime": runtime,
                    "command": command,
                    "attempts": attempts,
                },
            )
            if failure_reason == "tmux_target_missing":
                self.ledger.dead_letter(
                    conn,
                    notification_id,
                    failure_reason,
                    target=target,
                    message=message,
                    attempts=attempts,
                    payload="",
                )
            else:
                self.ledger.requeue(
                    conn, notification_id, attempts, f"{SESSION_CLEAR_FAILED_ERROR}: {failure_reason}"
                )
            return False
        recorded = not batch and self._record_session_clear(conn, ticket_id, target_role)
        if not batch and not returning:  # a further round is recorded when delivered; noted here, it would rewrite the last round's row
            self._note_session(conn, ticket_id, target_role, runtime)
        if not batch:
            self.cleared.add((ticket_id, target_role))
        self.ledger.trace(
            conn,
            notification_id=notification_id,
            ticket_id=ticket_id,
            target_role=target_role,
            kind=kind,
            event="session_clear",
            detail={
                "target": target,
                "runtime": runtime,
                "command": command,
                "recorded": recorded,
                "attempts": attempts,
            },
        )
        if self.settle_seconds() > 0:
            self.sleeper(self.settle_seconds())
        return True
