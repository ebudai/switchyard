"""Currentness, supersession and serial queue decisions for queued notices (SYRD-487 scratch)."""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Callable

from . import background_episode, batch_rule, batch_testing, board_stall, held_notice_currency, project_completion, release_notice_currency, reminder_snooze, stall_episode, work_pause

TERMINAL_STATES = {"done", "cancelled"}
NUDGE_ELIGIBLE_STATES = {"in_progress", "inspection", "audit", "dat", "director_review", "analysis", "backlog"}
#: Kinds that say "this role has not moved". A handoff established after one of
#: them was generated says the opposite, so delivering it afterwards reports a
#: stall the board itself no longer believes in. `awaiting_role` is deliberately
#: absent: it IS the handoff's own bounded schedule, and dropping it here would
#: silence the very notifications the wait exists to send (SYRD-99).
SUPERSEDABLE_REMINDER_KINDS = frozenset({"idle_reminder", "nudge", "escalation"})
#: Kinds addressed to the control role by construction rather than by stage
#: ownership. On a declared board the ordinary resolver answers "whoever owns
#: this stage", which for an unresolved-turn handoff is the very role that
#: stopped -- so without this the Director's copy resolves to the owner, is
#: judged stale, and is dropped before delivery (SYRD-194).
DIRECTOR_BOUND_KINDS = frozenset({"escalation", "unresolved_turn"})
# The owner's "still yours" prompt and the Director's grace escalation after it.
# Both say a turn ended unresolved, so both are only true while it still is.
UNRESOLVED_TURN_KINDS = frozenset({"unresolved_turn_repair", "unresolved_turn"})
#: Distinct from `stale_notification`, which means the ticket moved, and from
#: `pane busy`, which means delivery was only postponed. This one means the
#: reminder was answered before it could be delivered.
SUPERSEDED_BY_AWAITING_ROLE = "superseded_by_awaiting_role"
#: The one stage a board with no declared workflow serialises, and the roles a
#: static workflow never serialises in it. Both were written inline before a
#: document could say otherwise; they are named here so it is visible that they
#: apply ONLY to a tenant with nothing to read, and so a declarative tenant's
#: answer comes from its own document rather than from these names (SYRD-37).
LEGACY_SERIAL_STAGE = "in_progress"
LEGACY_NON_SERIAL_ROLES = frozenset({"director", "audit", "inspector"})

#: A serial-focus queue announcement names one implementer and the reservation
#: holding them. Every reroute while the board stays in the same holding stage
#: writes another announcement with the same ticket, state and assignee, so the
#: ordinary currentness check cannot tell the obsolete ones apart: only the
#: queue identity distinguishes them (SYRD-108).
SUPERSEDED_QUEUE_NOTICE = "superseded_serial_focus_queue"
#: `announce_serial_focus_queue` renders a reservation it cannot name as this
#: text, while `queued_behind_ticket` keeps the empty string. Both spellings are
#: the same reservation, so neither may read as a change of identity.
UNNAMED_RESERVATION = "active work"


def claimed_row_still_queued(conn: Any, notification_id: int) -> bool:
    """False only when the board answers that the claimed row is gone; an answer that says nothing either way (no
    row, another shape) keeps the notice, as before SYRD-883 -- a real board always answers EXISTS."""
    result = conn.execute("SELECT EXISTS (SELECT FROM ticket_board.ticket_notification_queue WHERE id = %s) AS queued",
                          (notification_id,))
    row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
    if isinstance(row, dict):
        queued = row.get("queued")
    else:
        try:
            queued = row[0] if row is not None and len(row) == 1 else None
        except TypeError:
            queued = None
    return queued is not False


def _awaited_role(conn: Any, ticket_id: str) -> str:
    """Who the ticket's standing wait names, or nobody."""
    row = conn.execute("SELECT coalesce(btrim(awaiting_role), '') AS waiting FROM ticket_board.ticket_notification_state "
                       "WHERE ticket_id = %s", (ticket_id,)).fetchone()
    waiting = (row["waiting"] if isinstance(row, dict) else row[0]) if row else ""
    return waiting.decode() if isinstance(waiting, (bytes, bytearray, memoryview)) else str(waiting)


class NotificationEligibility:
    def __init__(self, *, logger: Any, ledger: Any, workflow: Callable[[], Any], decode_text: Callable[[Any], str]) -> None:
        self.logger = logger
        self.ledger = ledger
        self._workflow = workflow
        self.decode_text = decode_text
        self._queue_present_this_pass: bool | None = None

    @property
    def workflow(self) -> Any:
        return self._workflow()

    def begin_pass(self) -> None:
        """A delivery pass begins: the board's published order is asked once in it, not once per notice (SYRD-1323)."""
        self._queue_present_this_pass = None

    def _serial_queue_present(self, conn: Any) -> bool:
        """Whether this board has the published order, ticket_board.serial_queue(). A board older than the queue
        has nothing to read, so nothing waits behind anything there (SYRD-1323)."""
        present = self._queue_present_this_pass
        if present is None:
            row = conn.execute("SELECT to_regprocedure('ticket_board.serial_queue()') IS NOT NULL AS present").fetchone()
            present = bool(row is not None and (row["present"] if isinstance(row, dict) else row[0]))
            self._queue_present_this_pass = present
        return present

    def _current_ticket_state(self, conn: Any, ticket_id: str) -> tuple[str, str, bool, bool, bool] | None:
        result = conn.execute(
            """
SELECT state,
       assignee,
       manually_controlled,
       coalesce((to_jsonb(t)->>'parked')::boolean, false) AS parked,
       ticket_board.ticket_has_unresolved_blockers(id) AS has_unresolved_blockers
FROM ticket_board.tickets t
WHERE id = %s
""",
            (ticket_id,),
        )
        row = result.fetchone()
        if row is None:
            return None
        if isinstance(row, dict):
            return (
                self.decode_text(row["state"]),
                self.decode_text(row["assignee"]),
                bool(row["manually_controlled"]),
                bool(row["parked"]),
                bool(row["has_unresolved_blockers"]),
            )
        return self.decode_text(row[0]), self.decode_text(row[1]), bool(row[2]), bool(row[3]), bool(row[4])

    def _current_target_role(self, kind: str, state: str, assignee: str) -> str | None:
        cfg = getattr(self, "workflow", None)
        if cfg and kind == "triage":
            # Untriaged work is addressed by stage ownership, which is the one
            # question the ordinary resolver answers with "nobody" (SYRD-120).
            from .workflow_config import unassigned_stage_owner
            return unassigned_stage_owner(cfg, state, assignee)
        if cfg and kind not in DIRECTOR_BOUND_KINDS:
            from .workflow_config import notification_role
            return notification_role(cfg, state, assignee)
        if kind == "transition":
            if state == "analysis":
                return "director"
            if state == "in_progress":
                return assignee if assignee != "unassigned" else None
            if state == "inspection":
                return "inspector"
            if state == "audit":
                return "audit"
            if state == "dat":
                return "director"
            if state == "user_review":
                return None
            if state == "director_review":
                return "director"
            return None
        if kind in DIRECTOR_BOUND_KINDS:
            return "director"
        if state == "in_progress":
            return assignee if assignee != "unassigned" else None
        if state == "inspection":
            return "inspector"
        if state in {"audit", "dat", "director_review", "analysis", "backlog"}:
            return "director" if state in {"analysis", "backlog", "dat", "director_review"} else "audit"
        return None

    def _superseding_awaiting_role(
        self, conn: Any, notification_id: int, ticket_id: str, kind: str
    ) -> dict[str, Any] | None:
        """The handoff that makes an already-queued reminder wrong to deliver.

        A reminder, a nudge and an escalation all assert the same thing: the role
        that owns this ticket has not moved it. An awaiting-role handoff
        established after that wave was generated asserts the opposite -- the
        owner did move, and the next step belongs to somebody else.

        `notify_idle_turn_end_nudges()` and `notify_idle_stall_nudges()` already
        refuse to generate reminders while a wait is active. That is the enqueue
        half, and it is not enough on its own. The wait can
        also begin *after* the wave is generated, while the target's pane is
        busy, and the queued row then survives every deferral and is delivered
        later against a board that no longer agrees with it. That is what
        happened: an Ops escalation queued at 07:40:18 was deferred repeatedly on
        a busy Director pane and delivered at 07:50:56, more than eight minutes
        after Ops set `awaiting_role=director` at 07:42:37. Ops was not stuck, and
        the Director and the User were interrupted for it repeatedly (SYRD-99).

        Decided from the ticket's current notification state -- the awaiting role,
        the identity of the wait and its age -- rather than from the payload's
        copy of the state and assignee, which is precisely what did not change.
        Returns the trace detail when the reminder is superseded, or None.
        """
        if kind not in SUPERSEDABLE_REMINDER_KINDS:
            return None
        # `created_at` is when this wave was generated, and it is the only column
        # that means that: `updated_at` moves on every claim and every requeue,
        # so comparing against it would make each deferral look like a fresh
        # reminder and nothing would ever be superseded. The dedupe upsert leaves
        # `created_at` alone for the same reason.
        result = conn.execute(
            """
SELECT ns.awaiting_role,
       ns.awaiting_since_at,
       q.created_at AS queued_at,
       ticket_board.ticket_awaiting_role_is_active(
           ns.awaiting_role, ns.awaiting_since_at, clock_timestamp()
       ) AS wait_is_active,
       (ns.awaiting_since_at > q.created_at) AS established_after_queueing
FROM ticket_board.ticket_notification_queue q
JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = q.ticket_id
WHERE q.id = %s AND q.ticket_id = %s
""",
            (notification_id, ticket_id),
        )
        row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
        if row is None:
            return None
        if isinstance(row, dict):
            awaiting_role, awaiting_since_at, queued_at, wait_is_active, established_after = (
                row["awaiting_role"], row["awaiting_since_at"], row["queued_at"],
                row["wait_is_active"], row["established_after_queueing"],
            )
        else:
            awaiting_role, awaiting_since_at, queued_at, wait_is_active, established_after = row[:5]
        # A wait that was cleared, or one whose window has expired, supersedes
        # nothing: the owner is answerable again and the reminder is the truth.
        if not wait_is_active or not established_after:
            return None
        return {
            "awaiting_role": self.decode_text(awaiting_role),
            "awaiting_since_at": str(awaiting_since_at),
            "queued_at": str(queued_at),
            "superseded_kind": kind,
        }

    def hold_for_delivery(self, conn: Any, connect: Callable[[], Any], ticket_id: str,
                          target_role: str, payload: str = "") -> "DeliveryHold | None":
        """Hold the row that decides whether this notice is current, from its last read through its send (SYRD-631).

        ticket_board.hold_for_delivery takes the ticket row FOR SHARE NOWAIT, in
        a transaction on a connection of its own -- the listener's own stays in
        autocommit, where a step that catches a failed statement and goes on
        still can. Every write to this ticket that could retire the notice
        locks its row first (a blocker is set through the ticket); for a
        transition notice, another ticket unblocking can also take the role's
        serial slot without touching this row until `mark_notification_sending`
        commits before `held_recheck` (SYRD-1279). None when a write holds it
        now, or no connection could be made: the notice waits a pass. An empty
        hold on a board without the function, which has nothing to hold."""
        present = conn.execute(
            "SELECT to_regprocedure('ticket_board.hold_for_delivery(text,text)') IS NOT NULL AS present").fetchone()
        if present is None or not bool(present["present"] if isinstance(present, dict) else present[0]):
            return DeliveryHold(None)
        try:
            held = connect()
            held.execute("BEGIN")
            row = held.execute("SELECT ticket_board.hold_for_delivery(%s, %s) AS held", (ticket_id, target_role)).fetchone()
            # A deadline notice is current while any ticket its batch released as ready is: hold each (SYRD-679).
            all_held = bool(row["held"] if isinstance(row, dict) else row[0]) and reminder_snooze.hold_due_members(held, payload)
        except Exception as exc:  # no hold, no send: the next pass asks again
            self.logger.warning("Could not hold %s for delivery: %s", ticket_id, exc)
            return None
        hold = DeliveryHold(held, conn)
        if not all_held:
            hold.release()
            return None
        # Were a later step of the listener's own to need the held row, it would wait on itself where no
        # deadlock check can see it: a bound turns that into an error instead of a listener that never returns.
        conn.execute("SET lock_timeout = '10s'")
        return hold

    def drop_if_stale(self, conn: Any, *, notification_id: int, ticket_id: str, target_role: str, kind: str,
                      payload: str, phase: str = "") -> bool:
        """Acknowledge and trace a notification that is no longer current; True if it was dropped.

        Asked when a notification is claimed and again immediately before its
        send (`phase` "pre_send_recheck"), so a hold never outlives the facts
        that made the notice deliverable (SYRD-631).

        Under the hold (`phase` "held_recheck") the claimed row must also still be
        queued (SYRD-883). A ticket that left its stage or owner after the claim
        had that row retired (SYRD-881); if it came back before the hold, it looks
        current again, and the copy claimed into memory would be sent beside the
        new entry's own hand-off. The hold locks the ticket row, which every move
        must update, so a retirement either committed before it -- and the row is
        gone here -- or waits until after the send."""
        if phase == "held_recheck" and not claimed_row_still_queued(conn, notification_id):
            self.logger.info("Dropping notification %s for %s: its queued row was retired after it was claimed",
                             notification_id, ticket_id)
            self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role,
                              kind=kind, event="drop", busy_reason="retired_after_claim",
                              detail={"payload": self.ledger.safe_json_payload(payload), "phase": phase})
            self.ledger.forget(notification_id)
            return True
        transition_premise = held_notice_currency.overtaken_transition_reason(
            conn, notification_id=notification_id, ticket_id=ticket_id,
            target_role=target_role, kind=kind, payload=payload,
        )
        if transition_premise is None and self._notification_is_current(conn, ticket_id, target_role, payload):
            return False
        self.logger.info("Dropping stale notification %s for %s%s: %s", notification_id, ticket_id,
                         f" at {phase}" if phase else "", payload)
        safe = self.ledger.safe_json_payload(payload)
        # SYRD-675: a stall escalation's drop names what has happened since it was queued.
        premise = stall_episode.stale_reason(self, conn, payload) if kind == "stall_escalation" else None
        snooze = reminder_snooze.due_stale_reason(conn, payload)  # SYRD-679: why a deadline notice went stale
        release = release_notice_currency.premise(conn, kind, payload)  # SYRD-918: why a release notice went stale
        self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role,
                          kind=kind, event="drop", busy_reason="stale_notification",
                          detail={"payload": safe, **({"phase": phase} if phase else {}),
                                  **({"stall_premise": premise} if premise else {}),
                                  **({"snooze_premise": snooze} if snooze else {}),
                                  **({"release_premise": release} if release else {}),
                                  **({"transition_premise": transition_premise} if transition_premise else {})})
        self.ledger.trace(conn, notification_id=notification_id, ticket_id=ticket_id, target_role=target_role,
                          kind=kind, event="listener_ack",
                          detail={"reason": "stale_notification", **({"phase": phase} if phase else {})})
        self.ledger.ack(conn, notification_id)
        self.ledger.forget(notification_id)
        return True

    @staticmethod
    def delivered_text(kind: str, payload: str, message: str, *, conn: Any = None,
                       notification_id: int | None = None, attempts: int = 1) -> str:
        """The text a notice is typed with: a release notice names the release that runs now (SYRD-918), a hand-off
        typed during a pause says it can wait (SYRD-1228), and a requeued notice delayed behind a hold carries its
        queue age (SYRD-1017)."""
        text = release_notice_currency.delivered_text(kind, payload, message)
        text = batch_rule.delivered_text(conn, kind, payload, text)
        text = work_pause.paused_handoff_text(conn, kind, text)
        return held_notice_currency.annotate_held_text(
            conn, notification_id=notification_id, attempts=attempts, message=text,
        )

    def _drop_superseded_notification(
        self,
        conn: Any,
        *,
        notification_id: int,
        ticket_id: str,
        target_role: str,
        kind: str,
        detail: dict[str, Any],
        phase: str,
        reason: str = SUPERSEDED_BY_AWAITING_ROLE,
    ) -> None:
        """Remove one superseded notification, saying exactly why it went.

        The detail is what distinguishes the two supersessions this listener
        knows about -- a handoff that answered a reminder, and a reroute that
        replaced a queue announcement -- so it is logged whole rather than
        summarised into a sentence that only fits one of them.
        """
        self.logger.info(
            "Dropping %s notification %s for %s as %s: %s",
            kind, notification_id, ticket_id, reason,
            ", ".join(f"{key}={value}" for key, value in sorted(detail.items())),
        )
        self.ledger.trace(
            conn,
            notification_id=notification_id,
            ticket_id=ticket_id,
            target_role=target_role,
            kind=kind,
            event="drop",
            busy_reason=reason,
            detail={**detail, "phase": phase},
        )
        self.ledger.trace(
            conn,
            notification_id=notification_id,
            ticket_id=ticket_id,
            target_role=target_role,
            kind=kind,
            event="listener_discard",
            detail={"reason": reason, "phase": phase},
        )
        # Discarded, never acked. This reminder was answered before it could be
        # delivered, and `ack_notification` records delivery accounting:
        # for an idle_reminder it increments idle_reminder_count, which the next
        # idle wave reads as "already reminded" and turns into an escalation to
        # the Director (SYRD-32). Acking here would answer one false escalation
        # by scheduling the next one.
        self.ledger.discard(conn, notification_id, reason)
        self.ledger.forget(notification_id)

    @staticmethod
    def _queue_identity_key(queued_for: str, reserved_by: str) -> tuple[str, str]:
        """One spelling of a queue identity, whichever side it was read from.

        The announcement renders a reservation it cannot name as `active work`
        while the ticket column keeps the empty string, and neither of those is
        a change of identity. Comparison is on this key; what gets traced is
        what was actually written, because `PGU-2` is the ticket id and `pgu-2`
        is not.
        """
        reservation = str(reserved_by or "").strip()
        return (
            str(queued_for or "").strip().lower(),
            "" if reservation.lower() == UNNAMED_RESERVATION else reservation.lower(),
        )

    def _announced_queue_identity(self, payload: str) -> tuple[str, str] | None:
        """The queue identity an announcement was written for, or None.

        Only a serial-focus announcement carries `queued_for`, so every other
        notification returns None here and keeps exactly the checks it had.
        """
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict):
            return None
        queued_for = str(parsed.get("queued_for") or "").strip()
        if not queued_for:
            return None
        return queued_for, str(parsed.get("reserved_by") or "").strip()

    def _superseded_queue_notice(self, conn: Any, ticket_id: str, payload: str) -> dict[str, Any] | None:
        """Whether a queue announcement still describes where the ticket waits.

        `queued_for_assignee` and `queued_behind_ticket` are rewritten by every
        route the board accepts and cleared by any route that is not held, so
        they are the live answer to the question the announcement was written
        to answer. A reroute between enqueue and send leaves the announcement
        naming an implementer the Director is no longer waiting on, and the
        instruction in it -- route it again once that reservation clears -- is
        then wrong in a way the reader cannot see (SYRD-108).
        """
        announced = self._announced_queue_identity(payload)
        if announced is None:
            return None
        result = conn.execute(
            """
SELECT queued_for_assignee, queued_behind_ticket
FROM ticket_board.tickets
WHERE id = %s
""",
            (ticket_id,),
        )
        row = result.fetchone()
        if row is None:
            return None
        if isinstance(row, dict):
            queued_for, queued_behind = row["queued_for_assignee"], row["queued_behind_ticket"]
        else:
            queued_for, queued_behind = row[0], row[1]
        current = (
            self.decode_text(queued_for).strip(),
            self.decode_text(queued_behind).strip(),
        )
        if self._queue_identity_key(*current) == self._queue_identity_key(*announced):
            return None
        return {
            "reason": SUPERSEDED_QUEUE_NOTICE,
            "announced_queued_for": announced[0],
            "announced_reserved_by": announced[1] or UNNAMED_RESERVATION,
            "current_queued_for": current[0],
            "current_reserved_by": current[1] or UNNAMED_RESERVATION,
        }

    def terminal(self, conn: Any, ticket_id: str) -> bool:
        """Whether the ticket is in a terminal stage now: nobody can act on it any more (SYRD-734)."""
        current = self._current_ticket_state(conn, ticket_id)
        terminal_states = {stage["name"] for stage in self.workflow["stages"] if stage["terminal"]} if getattr(self, "workflow", None) else TERMINAL_STATES
        return current is not None and current[0] in terminal_states

    def _notification_is_current(self, conn: Any, ticket_id: str, target_role: str, payload: str) -> bool:
        current = self._current_ticket_state(conn, ticket_id)
        if current is None:
            return False
        current_state, current_assignee, manually_controlled, parked, has_unresolved_blockers = current

        terminal_states = {stage["name"] for stage in self.workflow["stages"] if stage["terminal"]} if getattr(self, "workflow", None) else TERMINAL_STATES
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            return current_state not in terminal_states
        if not isinstance(parsed, dict):
            return current_state not in terminal_states

        payload_ticket_id = str(parsed.get("id", ticket_id)).strip().upper()
        if payload_ticket_id and payload_ticket_id != ticket_id:
            return False

        expected_state = str(parsed.get("state") or parsed.get("new_state") or "").strip()
        if expected_state and current_state != expected_state:
            return False

        expected_assignee = str(parsed.get("assignee") or "").strip().lower()
        if expected_assignee and current_assignee != expected_assignee:
            return False

        kind = str(parsed.get("kind") or "").strip().lower()
        # SYRD-797: "the wait on X was cleared" only while no wait stands on the ticket. A clear empties it, so a wait
        # standing now was raised since: on SAPI-69 a clear's wake, queued while ops was busy, reached ops after it
        # had asked again, and said its new wait was cleared.
        if kind == "ticket_update" and re.fullmatch(r"the wait on \S+ was cleared", str(parsed.get("change_summary") or "")):
            if _awaited_role(conn, ticket_id):
                return False
        # SYRD-1276: an answered notice speaks of one wait. Its words are true while that wait stands -- or, once a
        # Librarian's answer has ended it, while no other does; a newer wait rewords the row (pgu1155).
        if parsed.get("wait_answered"):
            if parsed.get("ends_wait"):
                if _awaited_role(conn, ticket_id):
                    return False
            else:
                row = conn.execute("SELECT coalesce(awaiting_since_at = %s::timestamptz, false) AS same "
                                   "FROM ticket_board.ticket_notification_state WHERE ticket_id = %s",
                                   (parsed.get("awaiting_since_at"), ticket_id)).fetchone()
                if not (row and (row["same"] if isinstance(row, dict) else row[0])):
                    return False
        # A snooze batch's deadline notice is about the batch, addressed to the
        # role that set it; the ticket it hangs on proves nothing (SYRD-537).
        # Only while a ticket it calls ready is still the one snoozed (SYRD-679).
        if kind == reminder_snooze.REMINDER_SNOOZE_DUE:
            return reminder_snooze.due_stale_reason(conn, payload) is None
        # A pull policy's idle-capacity alert is about the ready queue and is
        # for the Director: current while its ticket still waits there, which
        # the state and assignee checks above already establish (SYRD-539).
        # SYRD-704: an alert about background work only while the process group it names is still there.
        if kind == "background_child" and not background_episode.alert_is_current(parsed):
            return False
        if kind in {"pull_idle_capacity", "ticket_context", "delivery_proof", "background_hold", "composer_hold",
                    "background_child", "blocked_pane", "uat_question", "execution_lease",
                    "provider_quota_hold", "invalid_user_wait", "audit_return_missing",
                    "report_follow_up", "report_closed",  # SYRD-827 report ended
                    "pull_pinned_rework", "tool_denials", "draft_splice", "fresh_start", "hermes_default",
                    "provider_fallback_failure",
                    "autonomous_mode_summary", "agy_menu_recovery",
                    "complexity_streak", "model_choice", "provider_fallback_return", "test_time",
                    "api_credits_key_refused", "guides_left", "attempt_restart"}:  # SYRD-539..1262
            return target_role == "director"
        # SYRD-1157: a cross-model flag only while its ticket is still the flagged role's and, for one about a fallback,
        # the role is still on that fallback.
        if kind in {"cross_model_fallback", "cross_model_complexity"}:
            row = conn.execute("SELECT ticket_board.cross_model_notice_is_current(%s::jsonb) AS current",
                               (payload,)).fetchone()
            return target_role == "director" and bool(row and (row["current"] if isinstance(row, dict) else row[0]))
        # SYRD-799: a release ready notice is the Director's; SYRD-918: while its release is newer than what runs, and
        # no later one was announced since.
        if kind == release_notice_currency.KIND:
            return target_role == "director" and release_notice_currency.stale_reason(conn, parsed) is None
        # SYRD-672: a provider account hold's notice is the Director's while that hold stands, whatever its ticket does.
        if kind == "provider_safety_hold":
            row = conn.execute("SELECT EXISTS (SELECT FROM ticket_board.provider_account_holds WHERE id = %s "
                               "AND cleared_at IS NULL) AS current", (int(parsed.get("hold") or 0),)).fetchone()
            return target_role == "director" and bool(row["current"] if isinstance(row, dict) else row[0])
        # SYRD-738: the replacement Director's packet notice, while that rebind is the one the Director runs on.
        if kind == "director_rebind":
            row = conn.execute("SELECT ticket_board.director_rebind_notice_is_current(%s::jsonb) AS current",
                               (payload,)).fetchone()
            return target_role == "director" and row is not None and bool(
                row["current"] if isinstance(row, dict) else row[0])
        # SYRD-739: a break-glass hand-back, while it was handed back and the Director's account is not held.
        if kind == "break_glass_handback":
            row = conn.execute("SELECT ticket_board.break_glass_notice_is_current(%s::jsonb) AS current",
                               (payload,)).fetchone()
            return target_role == "director" and row is not None and bool(
                row["current"] if isinstance(row, dict) else row[0])
        # SYRD-725: the User's answer to an operator wait is the Director's, while a blocker it names stands.
        if kind == "operator_response":
            row = conn.execute("SELECT ticket_board.operator_response_is_current(%s::jsonb) AS current",
                               (payload,)).fetchone()
            return target_role == "director" and row is not None and bool(
                row["current"] if isinstance(row, dict) else row[0])
        # SYRD-726: the owner's request to review a blocker is the Director's, while the request and its blocker stand.
        if kind == "blocker_review":
            row = conn.execute("SELECT ticket_board.blocker_review_is_current(%s::jsonb) AS current", (payload,)).fetchone()
            return target_role == "director" and bool(row["current"] if isinstance(row, dict) else row[0])
        # SYRD-756: the pause's queued notices, whatever the ticket they hang on does, while they still say something
        # true: a resume notice and the Director's not-started list while no pause stands, and the background report while
        # its pause stands. The report and the list are the Director's.
        if kind in work_pause.NOTICE_KINDS:
            row = conn.execute("SELECT ticket_board.work_pause_notice_is_current(%s::jsonb) AS current", (payload,)).fetchone()
            return bool(row and (row["current"] if isinstance(row, dict) else row[0])) and (
                (target_role == "director") == (kind in work_pause.DIRECTOR_NOTICE_KINDS))
        # SYRD-616: a role is told its own command was interrupted, whatever its ticket has done since.
        if kind == "execution_lease_interrupted":
            return target_role != "director"
        # SYRD-843: a plan finding is the Director's; a milestone's re-plan notice is the Director's and the plan owner's.
        if kind == "plan_finding":
            return target_role == "director"
        if kind == "plan_milestone_complete":
            return True
        # SYRD-842: a research timebox notice is the Director's, while its ticket is still in that round of Research.
        if kind == "research_timebox":
            row = conn.execute("SELECT ticket_board.research_timebox_notice_is_current(%s::jsonb) AS current",
                               (payload,)).fetchone()
            return target_role == "director" and bool(row and (row["current"] if isinstance(row, dict) else row[0]))
        # SYRD-637: the board stall digest is the Director's, and only while its episode is still open.
        if kind == board_stall.NOTICE_KIND:
            return target_role == "director" and board_stall.notice_is_current(conn, payload)
        # SYRD-924: "not complete, no work set up" is the Director's while its spell is on and the project not complete.
        if kind == project_completion.NOTICE_KIND:
            return target_role == "director" and project_completion.notice_is_current(conn, payload)
        if kind in batch_testing.NOTICE_KINDS:  # SYRD-1221: while no batch was started since; SYRD-1230: while it stands
            return target_role == "director" and batch_testing.notice_is_current(conn, payload)
        if kind == batch_testing.JUDGE_KIND:  # SYRD-1231: the board says whose the batch is
            return target_role != "director" and batch_testing.notice_is_current(conn, payload)
        if kind == batch_testing.RULE_KIND:  # SYRD-1281: while the rule still stands and the role still holds the work
            return target_role != "director" and batch_testing.notice_is_current(conn, payload)
        # SYRD-594: a capacity retry, or the Director's alert, only while its episode still wants it:
        # the ticket is in the round the episode was opened in, and a retry is the episode's latest.
        if kind in {"capacity_retry", "provider_capacity"}:
            row = conn.execute("SELECT ticket_board.provider_capacity_retry_is_current(%s::jsonb) AS current",
                               (payload,)).fetchone()
            if row is None or not bool(row["current"] if isinstance(row, dict) else row[0]):
                return False
            if kind == "provider_capacity":
                return target_role == "director"
        # SYRD-595: one recipient per stall. An open episode decides who may be told: the owner while it is
        # being prompted, the Director once it was escalated, and then only by the escalation itself.
        if kind in stall_episode.NOTICE_KINDS and not stall_episode.notice_is_current(
                self, conn, ticket_id, target_role, payload):
            return False
        terminal_states = {stage["name"] for stage in self.workflow["stages"] if stage["terminal"]} if getattr(self,"workflow",None) else TERMINAL_STATES
        if current_state in terminal_states:
            return (
                kind == "transition"
                and expected_state in terminal_states
                and current_state == expected_state
            )
        # SYRD-582: a ticket queued behind its implementer's active work is
        # not their work yet, whatever was queued for them about it before --
        # a comment's owner notice delivered Otto's OTTO-134 as work the board
        # then refused to accept. Its activation hands it over once, and the
        # ticket it hands over carries every change. Asked of the board's
        # published order (serial_queue, which the listener may read), only in
        # a declared implementation stage.
        #
        # SYRD-631: and blocked work that waits behind ANOTHER active ticket of
        # its owner's, unless the owner was already handed it. SYRD-614 waited
        # behind Ops's active SYRD-613; the Director blocked it, and the
        # "changed by director: blockers -- re-read it before continuing"
        # notice waited an hour behind Ops's busy pane and was then delivered,
        # telling Ops to continue a ticket that was neither its work nor
        # workable. An owner whose only work this is (blocked, nothing else
        # active) is told, as before (SYRD-148's operator wait). So is one that
        # was handed the ticket in this visit to the stage -- a transition sent
        # to it since the ticket entered the stage, the record the board shows
        # as delivered active work: it was working on it. One that never was
        # hears of it when the ticket is activated, once, with every change.
        if (target_role == current_assignee and getattr(self, "workflow", None)
                and any(stage["name"] == current_state and stage["kind"] == "implementation"
                        for stage in self.workflow["stages"])):
            if self._serial_queue_present(conn):
                queued = conn.execute(
                    """
SELECT coalesce(bool_or(NOT q.active), false) AS waiting,
       coalesce(bool_or(q.active_ticket <> '' AND q.active_ticket <> q.ticket_id), false) AS behind_other,
       EXISTS (SELECT FROM ticket_board.notification_trace trace
               JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = trace.ticket_id
               WHERE trace.ticket_id = %s AND trace.target_role = %s AND trace.kind = 'transition'
                 AND trace.event = 'send' AND trace.ts >= ns.entered_current_state_at) AS handed_over
FROM ticket_board.serial_queue() q
WHERE q.ticket_id = %s AND q.implementer = %s
""",
                    (ticket_id, current_assignee, ticket_id, current_assignee),
                ).fetchone()
                waiting, behind_other, handed_over = (
                    ((queued["waiting"], queued["behind_other"], queued["handed_over"]) if isinstance(queued, dict)
                     else (queued[0], queued[1], queued[2])) if queued is not None else (False, False, False))
                if waiting and (not has_unresolved_blockers or (behind_other and not handed_over)):
                    return False
        # SYRD-517: a turn-end prompt or grace escalation queued before the
        # ticket was held (or blocked, or put in a wait) was still delivered
        # after it -- MEFP-114's Director was told, turn after turn, that a
        # deliberately held ticket was unresolved. The generator already asks
        # ticket_turn_is_resolved before it enqueues; delivery now asks the
        # same question, so the two cannot disagree. Dropping the stale row
        # loses nothing: once the hold is lifted, the next unresolved turn
        # is prompted afresh. SYRD-619: for the unresolved-turn notices a
        # recorded dependency counts however long it has waited, as it does
        # for their generator.
        if kind in UNRESOLVED_TURN_KINDS or kind == "stall_escalation":
            resolved = conn.execute(
                "SELECT ticket_board.ticket_turn_end_is_resolved(%s, clock_timestamp()) AS resolved"
                if kind in UNRESOLVED_TURN_KINDS else
                "SELECT ticket_board.ticket_turn_is_resolved(%s, clock_timestamp()) AS resolved",
                (ticket_id,),
            ).fetchone()
            if bool(resolved["resolved"] if isinstance(resolved, dict) else resolved[0]):
                return False
        if kind == "stall_escalation":  # SYRD-595: the Director's one message about a stall
            return target_role == "director"
        # SYRD-514: an escalation queued in an earlier round (before a
        # submission and return, or a reassignment away and back) matches the
        # current state and assignee again, so the checks above keep it. The
        # generator only escalates prompts made since the current assignment
        # began; delivery applies the same bound to the prompt time the
        # escalation carries.
        if kind == "unresolved_turn":
            try:
                prompted_at = datetime.fromisoformat(str(parsed.get("prompted_at")))
            except ValueError:
                prompted_at = None
            if prompted_at is not None and prompted_at.tzinfo is not None:
                # to_jsonb keeps a board without the SYRD-514 column readable: no column, no bound.
                row = conn.execute(
                    """
SELECT (to_jsonb(ns)->>'current_assignment_at')::timestamptz > %s AS predates
FROM ticket_board.ticket_notification_state ns
WHERE ns.ticket_id = %s
""",
                    (prompted_at, ticket_id),
                ).fetchone()
                if row is not None and bool(row["predates"] if isinstance(row, dict) else row[0]):
                    return False
        # SYRD-527: the owner's repair prompt from an earlier round matches the
        # current state and assignee again after a submission and return, or a
        # reassignment away and back, exactly as the escalation above did. Its
        # payload carries no prompt time, and none is invented: its own queue
        # row is stamped created_at by the board when the prompt is generated
        # -- once per turn identity, and a refresh never moves it -- so rows
        # queued by any release have one. The same bound applies: a prompt made
        # before the current assignment began is not about this round.
        if kind == "unresolved_turn_repair":
            # to_jsonb keeps a board without the SYRD-514 column readable: no column, no bound.
            row = conn.execute(
                """
SELECT bool_or((to_jsonb(ns)->>'current_assignment_at')::timestamptz > q.created_at) AS predates
FROM ticket_board.ticket_notification_queue q
JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = q.ticket_id
WHERE q.ticket_id = %s AND q.kind = 'unresolved_turn_repair' AND q.payload = %s::jsonb
""",
                (ticket_id, payload),
            ).fetchone()
            if row is not None and bool(row["predates"] if isinstance(row, dict) else row[0]):
                return False
        if kind == "awaiting_role":
            # Wait identity, not delivery ACK or comments, controls resolution.
            # Expired windows prevent a restart from delivering a reminder burst.
            if (self.workflow and not any(stage["name"] == current_state and not stage["terminal"] and stage["kind"] != "draft" for stage in self.workflow["stages"])) or (not self.workflow and current_state not in {"in_progress", "inspection", "audit", "user_review"}):
                return False
            expected_target = "director" if parsed.get("step") == 4 else parsed.get("awaiting_role")
            if target_role != expected_target:
                return False
            # A handoff tells a named role to act now, and a ticket whose own
            # dependency has not resolved cannot say that. The board refuses to
            # create such a wait and clears one a later blocker overtakes, so
            # this is the third place the same rule is checked rather than the
            # first: the queue row may have been written before any of that,
            # and `has_unresolved_blockers` is already read here (SYRD-148).
            if has_unresolved_blockers:
                return False
            # SYRD-1276: once the awaited role has answered, only the escalation is left, 30 minutes after its last
            # comment. to_jsonb keeps a board without the column readable: no column, nobody has answered.
            # SYRD-1323: a board older than the queue has no queued ticket, so its escalation is decided as before SYRD-1309.
            if self._serial_queue_present(conn):
                escalation = ("OR (%s AND clock_timestamp() >= answered.at + interval '30 minutes'\n"
                              "               AND NOT EXISTS (SELECT FROM ticket_board.serial_queue() sq\n"
                              "                               WHERE sq.ticket_id = ns.ticket_id AND NOT sq.active))")
            else:
                escalation = "OR (%s AND clock_timestamp() >= answered.at + interval '30 minutes')"
            row = conn.execute(
                f"""
SELECT EXISTS (
    SELECT 1 FROM ticket_board.ticket_notification_state ns
    CROSS JOIN LATERAL (SELECT (to_jsonb(ns)->>'awaiting_answered_at')::timestamptz AS at) answered
    WHERE ns.ticket_id = %s AND ns.awaiting_role = %s
      AND ns.awaiting_since_at = %s::timestamptz
      AND clock_timestamp() < %s::timestamptz
      AND (answered.at IS NULL OR answered.at < ns.awaiting_since_at
           -- SYRD-1309: an answered wait's escalation is not for a ticket queued behind its implementer's work;
           -- announce_held_wait_answer re-arms it when the ticket takes up the slot. serial_queue is the view the
           -- listener may read (ticket_serial_waiting is not granted to it).
           {escalation})
)
""",
                (ticket_id, parsed.get("awaiting_role"), parsed.get("awaiting_since_at"), parsed.get("expires_at"),
                 parsed.get("step") == 4),
            ).fetchone()
            return bool(row["exists"] if isinstance(row, dict) else row[0])
        if kind == "escalation":
            return (
                target_role == "director"
                and current_state in NUDGE_ELIGIBLE_STATES
                and current_assignee != "unassigned"
                and not manually_controlled
                and not parked
                and not has_unresolved_blockers
            )
        required_final_review_handoff = (
            kind == "transition"
            and expected_state == "director_review"
            and current_state == "director_review"
            and expected_assignee == "director"
            and current_assignee == "director"
            and target_role == "director"
        )
        # Scheduling flags hold owner work and optional reminders. They do
        # not undo a completed handoff to the Director's final review.
        if kind in {"idle_reminder", "nudge", "triage", "capacity_retry"} and (
            manually_controlled or parked or has_unresolved_blockers
        ) and not required_final_review_handoff:
            return False
        # ... and manual control does not undo any other handoff either. A
        # transition notification exists only because somebody OTHER than the
        # recipient moved this ticket into a stage that role owns: both of
        # those were decided when the row was enqueued, and a held ticket
        # enqueues one precisely when the work changes hands (SYRD-107).
        # Dropping it here undid that fix for every held ticket. Live on
        # SYRD-146: submitted commit-exempt to inspection, Inspector assigned,
        # the listener running with its original PID, and nothing ever sent --
        # the Director had put the rollout under manual control while the
        # handoff was still queued, and every retry threw it away as stale
        # (SYRD-178). Parked and blocked still stop it: neither says the work
        # can be done now.
        if kind == "transition" and (
            parked or has_unresolved_blockers
        ) and not required_final_review_handoff:
            return False

        # SYRD-962: no nudge is the Director's by bypass any more. The idle-stall nudge goes to the idle owner, and
        # this rule matches it; a nudge addressed to the Director about work it does not own (notify_due_nudges') is
        # dropped here, as it was before SYRD-951 -- the Director gets the PRIORITY escalation instead.
        # SYRD-1276: that the awaited role answered may be for the Director on a ticket it does not own, when the role
        # it asked is the owner.
        if parsed.get("wait_answered") and target_role == "director":
            return True
        current_target_role = self._current_target_role(kind, current_state, current_assignee)
        return current_target_role == target_role if getattr(self, "workflow", None) else current_target_role is None or current_target_role == target_role

    def _serial_gate_stage(self, target_role: str, payload: str) -> str:
        """The stage this notification would put `target_role` to work in, if it is serial there.

        Empty when nothing should be held: not a transition, not addressed to
        the role it names, or a stage this role is allowed to hold several
        tickets in at once.

        A declared workflow answers from the document -- the role owns the
        stage, and the role is serial in it. Without a document there is nothing
        to read, so the legacy rule stands unchanged: the implementation stage
        only, and not for the review and control roles a static workflow names
        (SYRD-37).
        """
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            return ""
        if not isinstance(parsed, dict):
            return ""
        if str(parsed.get("kind") or "").strip().lower() != "transition":
            return ""
        state = str(parsed.get("new_state") or "").strip()
        if not state:
            return ""
        assignee = str(parsed.get("assignee") or target_role).strip().lower()
        if assignee != target_role:
            return ""
        workflow = getattr(self, "workflow", None)
        if not workflow:
            if state != LEGACY_SERIAL_STAGE or target_role in LEGACY_NON_SERIAL_ROLES:
                return ""
            return state
        from .workflow_config import role_is_serial_in

        return state if role_is_serial_in(workflow, target_role, state) else ""

    def _finish_current_blocker(self, conn: Any, ticket_id: str, target_role: str, payload: str) -> str:
        stage = self._serial_gate_stage(target_role, payload)
        if not stage:
            return ""
        result = conn.execute(
            "SELECT ticket_board.finish_current_stage_blocker(%s::text, %s::text, %s::text)",
            (ticket_id, target_role, stage),
        )
        row = result.fetchone()
        if row is None:
            return ""
        if isinstance(row, dict):
            return self.decode_text(row.get("id", ""))
        return self.decode_text(row[0])


class DeliveryHold:
    """A notice's ticket row, held FOR SHARE by a transaction of its own until release (SYRD-631)."""

    def __init__(self, conn: Any, listener_conn: Any = None) -> None:
        self.conn, self.listener_conn = conn, listener_conn

    def wanted(self) -> bool:
        """Whether a board write is already waiting on the held row: it was made after the last read and before
        the send, so the notice yields to it rather than overtake it."""
        if self.conn is None:
            return False
        row = self.conn.execute(
            "SELECT EXISTS (SELECT FROM pg_locks l WHERE l.locktype = 'transactionid' AND NOT l.granted "
            "AND l.transactionid::text = pg_current_xact_id_if_assigned()::text) AS wanted").fetchone()
        return bool(row["wanted"] if isinstance(row, dict) else row[0])

    def release(self) -> None:
        if self.conn is None:
            return
        try:
            self.conn.execute("ROLLBACK")
        finally:
            self.conn.close()
            self.conn = None
            if self.listener_conn is not None:
                self.listener_conn.execute("RESET lock_timeout")
