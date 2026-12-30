"""The ticket notify listener's record of each queued notification (SYRD-484).

Everything the listener writes to the board about one notification goes
through `NotificationLedger`: the trace rows that say what happened to it, and
its disposition -- acked as delivered, discarded, requeued with backoff, or
dead-lettered. Each is one statement on the listener's autocommit connection,
and the board function it calls owns the idempotency; a trace that fails is
logged, never fatal, so tracing can never wedge delivery.

The ledger also owns the one piece of delivery state those writes share:
which notifications already have their deferral traced. A notification that
waits behind a busy pane is requeued on every pass; its deferral is traced
once, and forgotten when the notification reaches a terminal disposition.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from . import background_hold, composer_hold
from .pg_interval import seconds_interval


#: A pane that is only busy is tried again this soon at the latest (SYRD-1109). Doubling up to five minutes left a
#: notice waiting long after its pane was free, whenever no round caught the idle moment.
BUSY_REQUEUE_CAP_SECONDS = 15.0


class NotificationLedger:
    def __init__(self, *, logger: Any, requeue_base_seconds: float, requeue_max_seconds: float) -> None:
        self.logger = logger
        self.requeue_base_seconds = requeue_base_seconds
        self.requeue_max_seconds = requeue_max_seconds
        #: Notifications whose current deferral has already been traced.
        self._traced_gate_defer_notifications: set[int] = set()
        #: What each of those was last traced as held for: a hold whose reason changes is traced again (SYRD-1089).
        self._traced_hold_reason: dict[int, str] = {}

    def backoff_seconds(self, attempts: int) -> float:
        # Bounded: a role can be down until its provider's weekly limit resets, and past 1024 the power no longer fits a
        # float, which ended every pass of the listener (SYRD-1155).
        exponent = min(max(attempts - 1, 0), 64)
        return min(self.requeue_max_seconds, self.requeue_base_seconds * (2**exponent))

    def safe_json_payload(self, payload: str) -> Any:
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return payload

    def trace(
        self,
        conn: Any,
        *,
        notification_id: int,
        ticket_id: str,
        target_role: str,
        kind: str,
        event: str,
        pane_busy: bool | None = None,
        busy_reason: str | None = None,
        region_digest: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        pane_state = None if pane_busy is None else ("busy" if pane_busy else "idle")
        try:
            conn.execute(
                """
SELECT ticket_board.record_notification_trace(
    %s::text,
    %s::bigint,
    %s::text,
    %s::text,
    %s::text,
    %s::text,
    %s::text,
    %s::text,
    %s::jsonb
)
""",
                (
                    ticket_id,
                    notification_id,
                    target_role,
                    kind,
                    event,
                    pane_state,
                    busy_reason,
                    region_digest,
                    # Raw text, not \u escapes: a board whose database is SQL_ASCII cannot translate those, and a
                    # message with one character outside ASCII lost its whole trace (SYRD-595).
                    json.dumps(detail or {}, sort_keys=True, ensure_ascii=False),
                ),
            )
        except Exception as exc:  # Trace failures must not wedge delivery.
            self.logger.warning("Failed to record notification trace for %s/%s: %s", notification_id, event, exc)

    def ack(self, conn: Any, notification_id: int) -> None:
        conn.execute("SELECT ticket_board.ack_notification(%s::bigint)", (notification_id,))

    def discard(self, conn: Any, notification_id: int, reason: str) -> None:
        """Remove a queued notification that was never delivered.

        Not an ack: ack_notification records delivery accounting, and for an
        idle_reminder that means incrementing idle_reminder_count, which turns
        the next idle wave into an escalation to the director (SYRD-32).
        """
        conn.execute(
            "SELECT ticket_board.discard_notification(%s::bigint, %s::text)",
            (notification_id, reason),
        )

    def begin_pass(self, conn: Any) -> None:
        """A delivery pass begins: the claim leaves out what this pass then holds for a busy pane (SYRD-1109)."""
        conn.execute("SELECT set_config('ticket_board.delivery_pass_began', clock_timestamp()::text, false)")

    def requeue(
        self,
        conn: Any,
        notification_id: int,
        attempts: int,
        error: str,
        *,
        delay_seconds: float | None = None,
    ) -> None:
        if delay_seconds is None:
            delay_seconds = self.backoff_seconds(attempts)
            if error == "pane busy":  # the words reset_notification_backoff_for_idle_roles matches too
                delay_seconds = min(delay_seconds, BUSY_REQUEUE_CAP_SECONDS)
        if error.startswith(background_hold.OWNER_BACKGROUND_WORK):
            background_hold.note(self, conn, notification_id, background_hold.OWNER_BACKGROUND_WORK)  # SYRD-557
        conn.execute(
            "SELECT ticket_board.requeue_notification(%s::bigint, %s::interval, %s::text)",
            (notification_id, seconds_interval(delay_seconds), error[:500]),
        )

    def dead_letter(
        self,
        conn: Any,
        notification_id: int,
        reason: str,
        *,
        target: str,
        message: str,
        attempts: int,
        payload: str,
        error_output: str = "",
    ) -> None:
        conn.execute(
            "SELECT ticket_board.dead_letter_notification(%s::bigint, %s::text, %s::jsonb)",
            (
                notification_id,
                reason[:500],
                json.dumps(
                    {
                        "target": target,
                        "message": message,
                        "attempts": attempts,
                        "payload": self.safe_json_payload(payload),
                        **({"error_output": error_output[-1000:]} if error_output else {}),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                ),
            ),
        )
        self.forget(notification_id)

    def trace_deferral_once(self, conn: Any, *, notification_id: int, detail: Callable[[], dict[str, Any]], **fields: Any) -> None:
        """Trace a deferral the first time this notification is deferred, or for a new reason, not on every requeue.

        Every activity-gate deferral is also noted as a hold, when background
        work is what holds it, so a hold that lasts can be told to the Director
        (SYRD-557).
        """
        computed: list[dict[str, Any]] = []

        def once() -> dict[str, Any]:
            if not computed:
                computed.append(detail())
            return computed[0]

        if fields.get("event") == "gate_defer":
            reason = str(fields.get("busy_reason") or "")
            # SYRD-583: a child hold's alert names the children holding it.
            holders = once().get("anti_clobber", {}).get("holders") if reason in background_hold.HOLD_REASONS else None
            background_hold.note(self, conn, notification_id, reason, holders, ticket_id=str(fields.get("ticket_id") or ""),
                                 role=str(fields.get("target_role") or ""))
            # SYRD-570: a composer hold under a trusted idle hook opens or joins
            # the role's episode; any other deferral ends it.
            trusted = reason in composer_hold.HOLD_REASONS and bool(once().get("anti_clobber", {}).get("trusted_idle"))
            # SYRD-920: with the draft holding it and its pane, so a changed draft is a new stall.
            composer_hold.note(self, conn, notification_id, str(fields.get("target_role") or ""), reason, trusted,
                               once().get("anti_clobber", {}).get("draft") if trusted else None,
                               str(once().get("target") or "") if trusted else "")
        # The latest trace is what the board and `switchyard status` say the notice waits for (SYRD-1089).
        held_for = str(fields.get("busy_reason") or "")
        if (notification_id not in self._traced_gate_defer_notifications
                or self._traced_hold_reason.get(notification_id, held_for) != held_for):
            self.trace(conn, notification_id=notification_id, detail=once(), **fields)
            self._traced_gate_defer_notifications.add(notification_id)
        self._traced_hold_reason[notification_id] = held_for

    def forget(self, notification_id: int) -> None:
        """The notification reached a terminal disposition; a later deferral of the same id is news again."""
        self._traced_gate_defer_notifications.discard(notification_id)
        self._traced_hold_reason.pop(notification_id, None)
