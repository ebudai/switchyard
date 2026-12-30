"""Activity gating, stale reminders, and bounded finished-turn holds."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import (
    background_child,
    background_episode,
    batch_rule,
    blocked_pane,
    composer_hold,
    delivery_proof,
    execution_lease_pass,
)
from .notification_dispatch import ComposerSnapshot, NotificationDispatch
from .notification_eligibility import TERMINAL_STATES, NotificationEligibility
from .notification_ledger import NotificationLedger
from .pane_activity_gate import TRUSTED_IDLE_SOURCES

# Reminders addressed to the same role they are about. Their whole claim is
# "you appear idle on this ticket", so observing that role work voids them.
# 'escalation' is deliberately absent: it goes to the director about someone
# else's stall, so the director's own pane says nothing about that stall.
SELF_REMINDER_KINDS = frozenset({"nudge", "idle_reminder"})

#: How long a handoff may wait behind a FINISHED turn's descendants before it
#: is delivered anyway and the wait is escalated in the record. Fifteen minutes:
#: long enough that an ordinary verification run started before the turn-end
#: hook finishes inside it, short enough that nobody loses most of an hour to a
#: poll loop nothing will ever satisfy. The live stall ran 38 minutes and was
#: ended by a human (SYRD-212).
DEFAULT_PRIOR_TURN_HOLD_MAX_SECONDS = 900.0

#: How many consecutive probes a prior turn's descendant must keep using CPU on
#: before it is believed to be progressing rather than waking. See
#: `ORPHANED_PRIOR_TURN_WAITER` (SYRD-212).
#: A descendant of a finished turn that is still spending CPU, but only in the
#: bursts a poll loop spends it in: awake on one probe, asleep on the next.
#:
#: SYRD-101 classified a prior turn's leftovers by lifecycle and made an
#: exception for progress, so that an hour-long sweep from before the turn-end
#: hook keeps its pane quiet. The exception was tested only for whether ANY
#: survivor's CPU had risen, and a shell polling a task-output file every ten
#: seconds raises it too. So the exception swallowed the rule: routing SYRD-211
#: to App on 2026-09-18, notification 2842 sat undelivered for 38 minutes
#: against a pane whose trusted hook had said idle at 21:02, because a SYRD-210
#: poll loop started at 20:49 woke often enough to look like work (SYRD-212).
#:
#: The difference is not what the process is called; it is whether it is making
#: progress or waiting. A build advances on every probe. A waiter advances on
#: some and not others, which is what this reason names.
ORPHANED_PRIOR_TURN_WAITER = "orphaned_prior_turn_waiter"
#: A prior turn's descendant that IS progressing: CPU rising on consecutive
#: probes, not in bursts. Held as work, exactly as SYRD-101 requires, but said
#: with its own name so that a trace can tell it apart from this turn's work
#: and from a waiter (SYRD-212).
PRIOR_TURN_CHILD_WORK = "prior_turn_child_work"
#: The holds a later handoff may not wait behind indefinitely: both come from a
#: turn the runtime has already declared finished. `pane_child_work` is absent
#: on purpose -- that is the CURRENT turn working, and interrupting it is what
#: the activity gate exists to prevent.
PRIOR_TURN_HOLD_REASONS = frozenset({PRIOR_TURN_CHILD_WORK, ORPHANED_PRIOR_TURN_WAITER})
#: Every hold a pane's children make: a finished turn's, and work started since
#: the runtime's last turn ended. Either can be a ticket's lapsed lease (SYRD-583).
CHILD_HOLD_REASONS = PRIOR_TURN_HOLD_REASONS | {"pane_child_work"}
#: Why a queued handoff was dropped instead of delivered: the owner reached the
#: ticket without it, so delivering would hand them the same assignment twice.
OWNER_ALREADY_ACTED = "owner_already_acted"
PRIOR_TURN_HOLD_DELIVER = "deliver"
PRIOR_TURN_HOLD_DISCARD = "discard"
#: The gate's word for a finished turn's leftovers that make no progress (pane_activity_gate's own constant). Not busy,
#: unless what is left is work for a ticket the role still owns (SYRD-984).
STALE_PRIOR_TURN_CHILD_WORK = "stale_prior_turn_child_work"


@dataclass(frozen=True)
class ActivityTrace:
    busy: bool
    reason: str
    region_digest: str = ""


@dataclass(frozen=True)
class StartingTrace(ActivityTrace):
    """A provider still inside the launcher's settling time: its notice is due when that is over, not a backoff later (SYRD-1089)."""

    retry_after: float | None = None


@dataclass(frozen=True)
class ComposerHoldTrace(ActivityTrace):
    """The gate's composer verdict, and whether the runtime's own trusted hook says the turn is over (SYRD-570).

    Built here, from the gate's trace and its hook state, so the gate's own
    traces stay exactly what they were.
    """

    trusted_idle: bool = False
    #: SYRD-920: the draft the composer holds (`composer_hold.draft_fingerprint`), read only when the turn is over.
    draft: dict[str, Any] | None = None


@dataclass(frozen=True)
class ChildHoldTrace(ActivityTrace):
    """The gate's child-work verdict, and what was holding the pane (SYRD-583).

    Built here, like `ComposerHoldTrace`, so the gate's own traces stay exactly
    what they were.
    """

    holders: tuple[background_child.Holder, ...] = ()


@dataclass(frozen=True)
class BlockedHoldTrace(ActivityTrace):
    """A blocked hook's hold, with what wrote it and what runs under the pane (SYRD-633).

    The reason stays `hook_blocked`, so nothing about the hold changes: the
    children are named, never released past, because a notice typed into a
    question answers it.
    """

    holders: tuple[background_child.Holder, ...] = ()
    blocked: dict[str, Any] | None = None


class NotificationActivityHold:
    def __init__(
        self,
        *,
        activity_gate: Callable[[], Callable[[str], bool]],
        work_evidence_reasons: Callable[[], frozenset[str]],
        logger: logging.Logger,
        ledger: NotificationLedger,
        eligibility: NotificationEligibility,
        dispatch: NotificationDispatch,
        prior_turn_hold_max_seconds: float,
        monotonic: Callable[[], float],
    ) -> None:
        self.activity_gate = activity_gate
        self.work_evidence_reasons = work_evidence_reasons
        self.logger = logger
        self.ledger = ledger
        self.eligibility = eligibility
        self.dispatch = dispatch
        self.prior_turn_hold_max_seconds = max(0.0, prior_turn_hold_max_seconds)
        self.monotonic = monotonic
        #: When each still-queued handoff first waited behind a finished turn's
        #: descendants. Keyed by notification, because the bound belongs to the
        #: handoff that is waiting rather than to the pane it waits on.
        self._prior_turn_hold_started_at: dict[int, float] = {}
        #: SYRD-1109: the panes this delivery pass has found busy at a first look, and what it saw.
        self._busy_this_pass: dict[str, ActivityTrace] = {}
        #: SYRD-1295: why a notification released past another owned ticket's run keeps the pane's current model.
        self._keep_model_reason: dict[int, str] = {}
        #: SYRD-1321: other owned tickets' `(holder, origin)` pairs a notification was released past.
        self._other_ticket_holders: dict[int, list[tuple[background_child.Holder, dict[str, Any]]]] = {}

    def begin_pass(self, conn: Any) -> None:
        """A delivery pass begins: each held notice is looked at once in it, and each busy pane once (SYRD-1109)."""
        self._busy_this_pass.clear()
        self._keep_model_reason.clear()
        self._other_ticket_holders.clear()
        self.ledger.begin_pass(conn)

    def keep_model_reason(self, notification_id: int) -> str:
        """Why the pane's current model must be kept when `notification_id` was released past another ticket's run."""
        return self._keep_model_reason.get(notification_id, "")

    def other_ticket_holders(self, notification_id: int) -> list[tuple[background_child.Holder, dict[str, Any]]]:
        """Other owned tickets' `(holder, origin)` pairs that `notification_id` was released past (SYRD-1321)."""
        return list(self._other_ticket_holders.get(notification_id, ()))

    @staticmethod
    def _decode_text(value: Any) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8")
        return str(value)

    def _activity_trace(self, target: str, pane_busy: bool) -> ActivityTrace:
        gate_owner = getattr(self.activity_gate(), "__self__", None)
        last_trace = getattr(gate_owner, "last_trace", None)
        if callable(last_trace):
            trace = last_trace(target)
            if isinstance(trace, ActivityTrace):
                if trace.busy and trace.reason in composer_hold.HOLD_REASONS:
                    # SYRD-570: whether the runtime's own trusted hook says the
                    # turn is over while the composer holds the pane.
                    trusted = composer_hold.trusted_idle(gate_owner.state_store.read(target))
                    draft = None
                    if trusted:  # SYRD-920: which draft holds it, so a changed one is a new stall
                        try:
                            draft = composer_hold.draft_fingerprint(delivery_proof.read_composer(gate_owner, target))
                        except Exception as exc:  # evidence for the alert, never a reason the hold changes
                            self.logger.warning("Failed to read %s's draft: %s", target, exc)
                    return ComposerHoldTrace(trace.busy, trace.reason, trace.region_digest, trusted, draft)
                if trace.busy and trace.reason == blocked_pane.HOOK_BLOCKED:
                    try:
                        found = blocked_pane.read(gate_owner, target)
                    except Exception as exc:  # evidence for the trace, never a reason the hold changes
                        self.logger.warning("Failed to describe %s's blocked hook: %s", target, exc)
                        found = None
                    if found is not None:
                        return BlockedHoldTrace(trace.busy, trace.reason, trace.region_digest, found.holders,
                                                found.as_detail())
                child_holders = getattr(gate_owner, "child_holders", None)
                holders = child_holders(target) if trace.busy and trace.reason in CHILD_HOLD_REASONS and callable(
                    child_holders) else ()
                if holders:
                    return ChildHoldTrace(trace.busy, trace.reason, trace.region_digest, holders)
                return trace
        return ActivityTrace(pane_busy, "busy" if pane_busy else "idle")

    def _activity_state_for_notification(self, kind: str, target: str, *, pre_send_recheck: bool = False,
                                         conn: Any = None, role: str = "") -> tuple[bool, ActivityTrace]:
        """Whether this destination is working, for any kind and any role.

        One gate for everything. The anti-clobber gate reports a working agent
        as free -- it only guards a human's half-typed line -- so any kind
        allowed to use it is a kind that can be typed into a running turn. That
        exemption is what put "please read /tmp/directorctl_payload..." into
        Main's composer mid-implementation, and it is gone.

        Nothing here reads a role name, a project, a port or a CLI name. The
        activity gate resolves the destination's runtime from the declared
        workflow and reads that runtime's own hook state, so a role added or
        re-hosted later is covered without being named.

        At the pre-send recheck, given the board connection and the role, a
        finished turn's leftovers that belong to a ticket the role still owns
        are that ticket's work, and hold (SYRD-984).

        For the Director, a finished turn's background command
        (`PRIOR_TURN_HOLD_REASONS`) does not hold delivery: starting a long
        background batch and ending its turn to wait for notices is the
        Director's normal mode, and a notice starts a new turn beside it
        without disturbing the command (SYRD-1226). Active turns, current-turn
        child work, open prompts, and composing still hold the Director's pane.
        """
        if pre_send_recheck:
            gate_owner = getattr(self.activity_gate(), "__self__", None)
            pre_send_full_busy = getattr(gate_owner, "pre_send_busy", None)
            if callable(pre_send_full_busy):
                pane_busy = bool(pre_send_full_busy(target))
                pane_busy, trace = self._owned_leftovers(conn, role, target, pane_busy, self._activity_trace(target, pane_busy))
                return self._director_prior_turn_passthrough(role, target, pane_busy, trace)
        # SYRD-1109: a pane found busy stays so for the rest of the pass. A look at a moving screen takes over a second,
        # and a dozen notices held for one pane held up every other role's. Only "busy" is reused: a send has its own looks.
        if not pre_send_recheck and target in self._busy_this_pass:
            return True, self._busy_this_pass[target]
        pane_busy = self.activity_gate()(target)
        trace = self._activity_trace(target, pane_busy)
        pane_busy, trace = self._director_prior_turn_passthrough(role, target, pane_busy, trace)
        if not pre_send_recheck and self._should_defer_for_activity(trace):
            self._busy_this_pass[target] = trace
        return pane_busy, trace

    def _director_prior_turn_passthrough(
        self, role: str, target: str, pane_busy: bool, trace: ActivityTrace
    ) -> tuple[bool, ActivityTrace]:
        """A finished turn's background command does not hold an idle Director pane (SYRD-1226)."""
        if role != "director" or not trace.busy:
            return pane_busy, trace
        if trace.reason in PRIOR_TURN_HOLD_REASONS:
            if isinstance(trace, ChildHoldTrace):
                return False, ChildHoldTrace(False, trace.reason, trace.region_digest, trace.holders)
            return False, ActivityTrace(False, trace.reason, trace.region_digest)
        if trace.reason == "pane_child_work" and self._director_holders_from_finished_turn(target, trace):
            if isinstance(trace, ChildHoldTrace):
                return False, ChildHoldTrace(False, PRIOR_TURN_CHILD_WORK, trace.region_digest, trace.holders)
            return False, ActivityTrace(False, PRIOR_TURN_CHILD_WORK, trace.region_digest)
        return pane_busy, trace

    def _director_holders_from_finished_turn(self, target: str, trace: ActivityTrace) -> bool:
        """Whether every holder behind a Director `pane_child_work` trace was spawned by a finished turn's detached command."""
        return self._holders_from_finished_turn(target, trace)

    def _holders_from_finished_turn(self, target: str, trace: ActivityTrace) -> bool:
        """Whether every holder behind a `pane_child_work` trace was spawned by a finished turn's detached command.

        Runners like `tests/sweep.py` start each suite in a new session
        (`start_new_session=True`, `bwrap --new-session`) after `trusted_idle_at`,
        so `PaneActivityGate._prior_turn_children` leaves those nested sessions
        out and reports `pane_child_work`. Walking `ppid` in the process table
        attributes them to the finished turn's detached ancestor without
        touching commands started directly under the pane session (SYRD-1226, SYRD-1295).
        """
        holders = tuple(getattr(trace, "holders", ()) or ())
        if not holders:
            return False
        if all(holder.finished_turn for holder in holders):
            return True
        gate = getattr(self.activity_gate(), "__self__", None)
        state_store = getattr(gate, "state_store", None)
        pane_pid_of = getattr(gate, "_pane_pid", None)
        table_reader = getattr(gate, "process_table_reader", None)
        if state_store is None or not callable(pane_pid_of) or not callable(table_reader):
            return False
        state = state_store.read(target)
        if state is None or state.state != "idle" or state.source not in TRUSTED_IDLE_SOURCES:
            return False
        trusted_idle_at = state.turn_ended_at or state.updated_at
        if trusted_idle_at <= 0:
            return False
        pane_pid = pane_pid_of(target)
        if pane_pid is None:
            return False
        try:
            table = table_reader()
        except OSError:
            return False
        parent_of: dict[int, int] = {}
        session_of: dict[int, int] = {}
        started_of: dict[int, float] = {}
        for row in table:
            pid = int(row[0])
            parent_of[pid] = int(row[1])
            if len(row) > 3:
                session_of[pid] = int(row[3])
            if len(row) > 4:
                started_of[pid] = float(row[4])
        pane_session = session_of.get(pane_pid)
        if pane_session is None:
            return False
        for holder in holders:
            if holder.finished_turn:
                continue
            cur = holder.pid
            seen: set[int] = set()
            matched = False
            while cur > 1 and cur != pane_pid and cur not in seen:
                seen.add(cur)
                if (
                    session_of.get(cur, pane_session) != pane_session
                    and 0 < started_of.get(cur, 0.0) <= trusted_idle_at
                ):
                    matched = True
                    break
                cur = parent_of.get(cur, 0)
            if not matched:
                return False
        return True

    def _owned_leftovers(self, conn: Any, role: str, target: str, pane_busy: bool,
                         trace: ActivityTrace) -> tuple[bool, ActivityTrace]:
        """A finished turn's leftovers for a ticket the role still owns hold the pane; anything else is as it was.

        Live (SYRD-984): Audit's turn ended "Waiting for the sweep" on SYRD-981's
        suite run. Claude's idle_prompt hook then wrote idle again, moving the
        turn end past every process of the sweep, and the sweep used no CPU over
        the gate's sample: `stale_prior_turn_child_work`, not busy, and SYRD-983's
        handoff was typed into the wait. The sweep's execution lease was open,
        for a ticket Audit still held. A command under such a lease is that
        ticket's work (SYRD-616): it holds until it ends or the ticket leaves
        the role's hands. Anything else stays what it was -- delivered past, as
        SYRD-101 decided and SYRD-636 reports.
        """
        if pane_busy or conn is None or not role or role == "director" or trace.reason != STALE_PRIOR_TURN_CHILD_WORK:
            return pane_busy, trace
        gate_owner = getattr(self.activity_gate(), "__self__", None)
        child_holders = getattr(gate_owner, "child_holders", None)
        holders = tuple(child_holders(target) or ()) if callable(child_holders) else ()
        owned = self._owned_tickets(conn, role, holders)
        if not owned:
            return pane_busy, trace
        self.logger.info("Pane %s: a finished turn's work for %s, still %s's, holds it", target, ", ".join(owned), role)
        return True, ChildHoldTrace(True, PRIOR_TURN_CHILD_WORK, trace.region_digest, holders)

    def _owned_tickets(self, conn: Any, role: str, holders: tuple[background_child.Holder, ...]) -> list[str]:
        """The tickets, still this role's and in a stage that is not terminal, of the holders' open execution leases.

        Only an open lease (SYRD-616) says a command is the role's work for a
        ticket. A worktree alone does not: a quiet job a queued ticket's
        worktree left behind is SYRD-636's leftover, delivered past and
        reported. Never fatal: an older board, or one that cannot answer, owns
        nothing here, and every hold is what it was.
        """
        if conn is None or not holders:
            return []
        try:
            if not background_child._one_value(conn.execute(
                    "SELECT to_regclass('ticket_board.execution_leases') IS NOT NULL").fetchone()):
                return []
            rows = conn.execute(
                "SELECT t.id, t.state, t.assignee FROM ticket_board.execution_leases l "
                "JOIN ticket_board.tickets t ON t.id = l.ticket_id "
                "WHERE l.role = %s AND l.ended_at IS NULL AND l.child = ANY(%s::text[])",
                (role, [holder.key for holder in holders])).fetchall()
        except Exception as exc:
            self.logger.warning("Failed to read the leases behind %s: %s", [h.key for h in holders], exc)
            return []
        terminal, owned = self._terminal_states(), set()
        for row in rows:
            values = [row[name] for name in ("id", "state", "assignee")] if isinstance(row, dict) else list(row)[:3]
            ticket, state, assignee = (value.decode() if isinstance(value, bytes) else str(value or "") for value in values)
            if not background_child.lapsed({"id": ticket, "state": state, "assignee": assignee}, role, terminal):
                owned.add(ticket)
        return sorted(owned)

    def _is_active_ticket(self, conn: Any, ticket_id: str, role: str) -> bool:
        """Whether `ticket_id` is `role`'s active ticket in `serial_focus` (SYRD-1295).

        Never fatal: an older board without `serial_focus`, a role without a
        serial slot (such as a reviewer), or a connection that cannot answer
        returns False so SYRD-984's hold stays as it was.
        """
        if conn is None or not ticket_id or not role:
            return False
        try:
            if not background_child._one_value(conn.execute(
                    "SELECT to_regclass('ticket_board.serial_focus') IS NOT NULL").fetchone()):
                return False
            row = conn.execute(
                "SELECT ticket_id FROM ticket_board.serial_focus WHERE implementer = %s",
                (role,),
            ).fetchone()
        except Exception as exc:
            self.logger.warning("Failed to read active ticket for %s: %s", role, exc)
            return False
        if row is None:
            return False
        active_id = self._decode_text(row["ticket_id"] if isinstance(row, dict) else (row[0] or ""))
        return active_id == ticket_id

    def _notification_created_at(self, conn: Any, notification_id: int) -> str:
        """When the held queue row itself was created, as text (SYRD-1295)."""
        if conn is None or not notification_id:
            return ""
        try:
            row = conn.execute(
                "SELECT created_at::text AS created_at FROM ticket_board.ticket_notification_queue WHERE id = %s",
                (notification_id,),
            ).fetchone()
        except Exception as exc:
            self.logger.warning("Failed to read created_at for notification %s: %s", notification_id, exc)
            return ""
        if row is None:
            return ""
        value = row["created_at"] if isinstance(row, dict) else row[0]
        return "" if value is None else self._decode_text(value).strip()

    def _finished_turn_other_ticket_lease_pairs(
        self,
        conn: Any,
        role: str,
        target: str,
        ticket_id: str,
        activity_trace: ActivityTrace,
        holders: tuple[background_child.Holder, ...],
    ) -> list[tuple[background_child.Holder, dict[str, Any]]]:
        """Owned other-ticket `(holder, origin)` pairs behind a finished turn's nested `pane_child_work` (SYRD-1295, SYRD-1321).

        Returns the sorted `(holder, origin)` pairs when the pane is trusted-idle,
        every holder descends from a finished turn's detached command, every holder
        resolves to an open execution lease of a ticket `role` still owns, and
        none of those tickets is `ticket_id`. Returns `[]` otherwise so current-turn
        work, unknown commands, and commands of `ticket_id` itself keep holding.
        """
        if conn is None or not role or not target or not holders:
            return []
        if not self._holders_from_finished_turn(target, activity_trace):
            return []
        gate = getattr(self.activity_gate(), "__self__", None)
        pane_pid_of = getattr(gate, "_pane_pid", None)
        table_reader = getattr(gate, "process_table_reader", None)
        if not callable(pane_pid_of) or not callable(table_reader):
            return []
        pane_pid = pane_pid_of(target)
        if pane_pid is None:
            return []
        try:
            if not background_child._one_value(conn.execute(
                    "SELECT to_regclass('ticket_board.execution_leases') IS NOT NULL").fetchone()):
                return []
            table = list(table_reader())
            proc_root = Path(getattr(gate, "proc_root", None) or "/proc")
            leased = execution_lease_pass.leased_tickets(conn, role, list(holders), table, proc_root, pane_pid)
        except Exception as exc:
            self.logger.warning("Failed to resolve nested leases for %s: %s", role, exc)
            return []
        if any(not leased.get(holder.key) for holder in holders):
            return []
        wanted = sorted({leased[holder.key] for holder in holders})
        if ticket_id in wanted:
            return []
        try:
            rows = conn.execute(
                "SELECT id, state, assignee FROM ticket_board.tickets WHERE id = ANY(%s::text[])",
                (wanted,),
            ).fetchall()
        except Exception as exc:
            self.logger.warning("Failed to read tickets for nested leases %s: %s", wanted, exc)
            return []
        terminal, known = self._terminal_states(), {}
        for row in rows:
            values = [row[name] for name in ("id", "state", "assignee")] if isinstance(row, dict) else list(row)[:3]
            tid, state, assignee = (value.decode() if isinstance(value, bytes) else str(value or "") for value in values)
            origin = {"id": tid, "state": state, "assignee": assignee}
            if not background_child.lapsed(origin, role, terminal):
                known[tid] = origin
        if len(known) != len(wanted):
            return []
        return sorted(
            ((holder, known[leased[holder.key]]) for holder in holders),
            key=lambda pair: (pair[1]["id"], pair[0].pid),
        )

    def _finished_turn_other_ticket_leases(
        self,
        conn: Any,
        role: str,
        target: str,
        ticket_id: str,
        activity_trace: ActivityTrace,
        holders: tuple[background_child.Holder, ...],
    ) -> list[str]:
        """Owned other-ticket leases behind a `pane_child_work` trace from a finished turn's nested sessions (SYRD-1295)."""
        pairs = self._finished_turn_other_ticket_lease_pairs(
            conn, role, target, ticket_id, activity_trace, holders
        )
        return sorted({origin["id"] for _, origin in pairs})

    def _should_defer_for_activity(self, activity_trace: ActivityTrace) -> bool:
        return activity_trace.busy

    def _reminder_is_stale_for_activity(self, kind: str, activity_trace: ActivityTrace) -> bool:
        """Whether a queued self-directed reminder has been voided by real work.

        Requeueing such a reminder behind a busy pane only re-delivers a claim
        that is already false, which is how SYRD-32 was seen live: the Inspector
        was mid-review and still received "you appear idle". The idle generators
        raise a fresh reminder if the owner genuinely stalls again, so dropping
        loses nothing. Only work evidence counts -- a pane held busy for some
        other reason still requeues.
        """
        return kind in SELF_REMINDER_KINDS and activity_trace.reason in self.work_evidence_reasons()

    def _drop_stale_reminder(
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
        activity_trace: ActivityTrace,
        composer_before: ComposerSnapshot,
        phase: str,
    ) -> None:
        self.logger.info(
            "Dropping stale %s notification %s for %s: %s is working (%s)",
            kind,
            notification_id,
            ticket_id,
            target,
            activity_trace.reason,
        )
        self.ledger.trace(
            conn,
            notification_id=notification_id,
            ticket_id=ticket_id,
            target_role=target_role,
            kind=kind,
            event="drop",
            pane_busy=True,
            busy_reason="stale_reminder_work_observed",
            region_digest=activity_trace.region_digest,
            detail={
                **self.dispatch._delivery_diagnostic_detail(
                    target=target,
                    message=message,
                    attempts=attempts,
                    activity_trace=activity_trace,
                    before=composer_before,
                    decision="drop",
                    reason="stale_reminder_work_observed",
                ),
                "phase": phase,
            },
        )
        self.ledger.trace(
            conn,
            notification_id=notification_id,
            ticket_id=ticket_id,
            target_role=target_role,
            kind=kind,
            event="listener_discard",
            detail={"reason": "stale_reminder_work_observed", "phase": phase},
        )
        # Never ack here: this reminder was suppressed, not delivered, and
        # ack_notification would credit it as a completed reminder round.
        self.ledger.discard(conn, notification_id, "stale_reminder_work_observed")
        self.ledger.forget(notification_id)

    def _release_prior_turn_hold(
        self,
        conn: Any,
        *,
        notification_id: int,
        ticket_id: str,
        target_role: str,
        kind: str,
        activity_trace: ActivityTrace,
    ) -> str:
        """Decide whether a handoff has waited behind a finished turn too long.

        Returns "" to leave the ordinary gate alone, `PRIOR_TURN_HOLD_DISCARD`
        when the owner has already reached this ticket without us, and
        `PRIOR_TURN_HOLD_DELIVER` when the wait is over the bound and the
        handoff should go out with the wait recorded against it.

        Only holds from a turn that has ENDED are bounded. This turn's own work
        is not: interrupting it is precisely what the activity gate exists to
        prevent, and no clock here may override that.
        """
        reason = "" if activity_trace is None else activity_trace.reason
        if target_role == "director" and reason in PRIOR_TURN_HOLD_REASONS:
            # A finished turn's background command does not hold an idle
            # Director pane, so it needs no bound, escalation, or self-alert
            # (SYRD-1226).
            self._prior_turn_hold_started_at.pop(notification_id, None)
            return ""
        if kind == batch_rule.RULE_KIND and reason in CHILD_HOLD_REASONS:
            # A batch-testing rule notice bypasses child-work holds directly when
            # the pane is trusted-idle with an empty composer (SYRD-1281), so it
            # never triggers a prior-turn timeout or child-process alert.
            self._prior_turn_hold_started_at.pop(notification_id, None)
            return ""
        if activity_trace is not None and not activity_trace.busy:
            return ""
        holders = tuple(getattr(activity_trace, "holders", ()) or ()) if reason in CHILD_HOLD_REASONS else ()
        origins = self._holder_origins(conn, holders)
        # A child whose ticket is no longer this role's is a lapsed lease: it
        # holds nothing. Every holder has to be one; work for a ticket the role
        # still owns keeps the pane exactly as before (SYRD-583).
        lapsed = bool(holders) and all(
            background_child.lapsed(origins.get(holder.key), target_role, self._terminal_states()) for holder in holders)
        gate = getattr(self.activity_gate(), "__self__", None)
        target = (getattr(gate, "role_targets", None) or {}).get(target_role, "")
        other_owned: list[str] = []
        other_pairs: list[tuple[background_child.Holder, dict[str, Any]]] = []
        if not lapsed and reason not in PRIOR_TURN_HOLD_REASONS:
            # SYRD-1295: a finished turn's leased run for another ticket (such
            # as `tests/sweep.py` spawning suites in new sessions after the turn
            # ended) reports `pane_child_work`. When the pane is trusted-idle,
            # the notice is the handoff for the role's active ticket, and every
            # holder traces to a finished turn's owned lease of another ticket,
            # SYRD-212's 15-minute bound applies rather than forgetting the wait.
            if (
                reason == "pane_child_work"
                and kind == "transition"
                and holders
                and self._is_active_ticket(conn, ticket_id, target_role)
            ):
                other_pairs = self._finished_turn_other_ticket_lease_pairs(
                    conn, target_role, target, ticket_id, activity_trace, holders
                )
                other_owned = sorted({origin["id"] for _, origin in other_pairs})
            if not other_owned:
                # Whatever is holding it now, it is not a finished turn's leftovers.
                # Forgetting the wait is deliberate: a pane that went back to work
                # for its CURRENT turn starts the bound again if it later falls back
                # to a prior-turn hold. An idle verdict is not that: the first gate
                # never samples children, and its idle word on every pass reset the
                # bound the recheck was counting (SYRD-583).
                if activity_trace is None or activity_trace.busy:
                    self._prior_turn_hold_started_at.pop(notification_id, None)
                return ""
        # A finished turn's command under an open lease of a ticket this role
        # still owns is that ticket's work: no clock releases a notice past it
        # (SYRD-984). Exception (SYRD-1295): when the held notice is the
        # handoff for this role's active ticket and every owned command belongs
        # to other tickets, SYRD-212's 15-minute bound applies so an idle role
        # learns its active ticket changed; the command is untouched.
        if not lapsed and not other_owned:
            owned = self._owned_tickets(conn, target_role, holders)
            if owned:
                if not (
                    kind == "transition"
                    and ticket_id not in owned
                    and self._is_active_ticket(conn, ticket_id, target_role)
                ):
                    return ""
                other_owned = owned
                owned_set = set(owned)
                other_pairs = sorted(
                    (
                        (holder, origins[holder.key])
                        for holder in holders
                        if (origins.get(holder.key) or {}).get("id") in owned_set
                    ),
                    key=lambda pair: (pair[1]["id"], pair[0].pid),
                )
        now = self.monotonic()
        started = self._prior_turn_hold_started_at.setdefault(notification_id, now)
        held = now - started
        if not lapsed and held < self.prior_turn_hold_max_seconds:
            return ""
        # Only a handoff can be the same assignment twice. A comment's notice
        # is a different message, whatever was sent before it (SYRD-583). Count
        # only sends at or after this queue row was created so an earlier
        # handoff of the same ticket (before a kick-back, reroute, or unblock
        # within the same visit) cannot discard a newer handoff as
        # `owner_already_acted`, while a SYRD-212 duplicate (queued first, then
        # the owner told while it waited) is still dropped (SYRD-1295, SYRD-1299).
        since = self._notification_created_at(conn, notification_id) if kind == "transition" else ""
        notified_at = (
            self._owner_already_notified_at(conn, ticket_id, target_role, since=since)
            if kind == "transition"
            else ""
        )
        if notified_at:
            self.eligibility._drop_superseded_notification(
                conn,
                notification_id=notification_id,
                ticket_id=ticket_id,
                target_role=target_role,
                kind=kind,
                detail={
                    "held_seconds": round(held, 1),
                    "held_reason": activity_trace.reason,
                    "owner_notified_at": notified_at,
                },
                phase="prior_turn_hold",
                reason=OWNER_ALREADY_ACTED,
            )
            self._prior_turn_hold_started_at.pop(notification_id, None)
            return PRIOR_TURN_HOLD_DISCARD
        escalated = background_child.COMPLETED_TICKET_CHILD if lapsed else ORPHANED_PRIOR_TURN_WAITER
        self.logger.warning(
            "Delivering notification %s for %s past %s (%s) held %.0fs",
            notification_id, ticket_id, escalated, activity_trace.reason, held,
        )
        self.ledger.trace(
            conn,
            notification_id=notification_id,
            ticket_id=ticket_id,
            target_role=target_role,
            kind=kind,
            event="gate_escalate",
            pane_busy=True,
            busy_reason=escalated,
            detail={
                "held_seconds": round(held, 1),
                "held_reason": activity_trace.reason,
                "bound_seconds": self.prior_turn_hold_max_seconds,
                "holders": [{**holder.as_detail(), "ticket": origins.get(holder.key)} for holder in holders],
            },
        )
        # The child is still running, and nothing here stops it: the Director
        # is told once what it is and how to end only it (SYRD-583) -- once per
        # command, and only for one still there and long enough or overdue to
        # matter (SYRD-704).
        identity = getattr(gate, "role_identities", {}).get(target_role)
        background_episode.tell(self.ledger, conn, notification_id, holders, origins, gate=gate, role=target_role,
                                provider_pid=getattr(identity, "pid", None), terminal=self._terminal_states())
        if other_owned:
            # SYRD-1295: keep the pane's current model so `apply-model` does not
            # refuse over the detached command and restart the 15-minute wait.
            tickets = ", ".join(other_owned)
            self._keep_model_reason[notification_id] = (
                f"kept pane model while background command for {tickets} is running (prior-turn bound)"
            )
            # SYRD-1321: record the running other-ticket holders so the delivered
            # notice carries SYRD-1247's note naming each command and ticket.
            if other_pairs:
                self._other_ticket_holders[notification_id] = other_pairs
        else:
            self._keep_model_reason.pop(notification_id, None)
            self._other_ticket_holders.pop(notification_id, None)
        self._prior_turn_hold_started_at.pop(notification_id, None)
        return PRIOR_TURN_HOLD_DELIVER

    def _recheck_release(self, conn: Any, release: str, *, activity_trace: ActivityTrace, **notice: Any) -> str:
        """The first gate's release, if the recheck still sees that hold; otherwise the recheck's own.

        Only the pre-send recheck samples a pane's children, so a finished
        turn's hold that only it saw was never bounded and never released:
        SYRD-581 waited seven hours behind one (SYRD-583).
        """
        if release == PRIOR_TURN_HOLD_DELIVER and (
                not activity_trace.busy or activity_trace.reason in PRIOR_TURN_HOLD_REASONS):
            if not activity_trace.busy and "notification_id" in notice:
                self._other_ticket_holders.pop(notice["notification_id"], None)
            return release
        return self._release_prior_turn_hold(conn, activity_trace=activity_trace, **notice)

    def _terminal_states(self) -> set[str]:
        workflow = getattr(self.eligibility, "workflow", None)
        if workflow:
            return {stage["name"] for stage in workflow["stages"] if stage["terminal"]}
        return set(TERMINAL_STATES)

    def _holder_origins(self, conn: Any, holders: tuple[background_child.Holder, ...]) -> dict[str, dict[str, Any]]:
        """The ticket each holder was started for, as the board has it. Never fatal."""
        if not holders:
            return {}
        try:
            return background_child.origins(conn, holders)
        except Exception as exc:  # An unknown origin is no lease; the hold stays as it was.
            self.logger.warning("Failed to read the tickets behind %s: %s", [h.key for h in holders], exc)
            return {}

    def _owner_already_notified_at(self, conn: Any, ticket_id: str, target_role: str, *, since: str = "") -> str:
        """When this ticket's owner was last sent this assignment, if ever.

        The board's own `active_work_notified_at`: the newest successful send of
        a transition for this ticket, to this role, in the state it is in now,
        since the ticket last entered this stage for this owner (SYRD-1299).
        Read here rather than assumed, because it is the difference between a
        handoff nobody has seen -- which must go out -- and a second copy of one
        they already have (SYRD-212). When `since` is given (such as the held
        queue row's `created_at`), only sends at or after that timestamp count
        too (SYRD-1295).
        """
        stage_owner_bound = (
            "  AND (\n"
            "      greatest(ns.entered_current_state_at, (to_jsonb(ns)->>'current_assignment_at')::timestamptz) IS NULL\n"
            "      OR trace.ts >= greatest(ns.entered_current_state_at, (to_jsonb(ns)->>'current_assignment_at')::timestamptz)\n"
            "  )\n"
        )
        if since:
            result = conn.execute(
                f"""
SELECT max(trace.ts)::text AS last_sent_at
FROM ticket_board.notification_trace trace
JOIN ticket_board.tickets t ON t.id = trace.ticket_id
LEFT JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
WHERE trace.ticket_id = %s
  AND trace.target_role = %s
  AND trace.kind = 'transition'
  AND trace.event = 'send'
  AND trace.ticket_state_at_event = t.state
{stage_owner_bound}  AND trace.ts >= %s::timestamptz
""",
                (ticket_id, target_role, since),
            )
        else:
            result = conn.execute(
                f"""
SELECT max(trace.ts)::text AS last_sent_at
FROM ticket_board.notification_trace trace
JOIN ticket_board.tickets t ON t.id = trace.ticket_id
LEFT JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id
WHERE trace.ticket_id = %s
  AND trace.target_role = %s
  AND trace.kind = 'transition'
  AND trace.event = 'send'
  AND trace.ticket_state_at_event = t.state
{stage_owner_bound}""",
                (ticket_id, target_role),
            )
        row = result.fetchone()
        if row is None:
            return ""
        value = row["last_sent_at"] if isinstance(row, dict) else row[0]
        # max() over no sends is one row holding NULL, not no row. Read as the
        # text "None", it discarded every handoff nobody had ever been sent
        # (SYRD-583).
        return "" if value is None else self._decode_text(value).strip()
