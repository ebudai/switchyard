"""A notice held only because its role had no live runtime: delivered once the role registers (SYRD-902).

On 2026-11-28 the User resumed syrd and ocstab while their panes were still starting after a reboot. Every
released notice was claimed while its role had no live runtime assignment, and each requeue doubled the retry gap
(`role_runtime_unassigned`), up to the listener's five minutes. The panes registered seconds later, and nothing
reached them until those gaps ran out.

Order must not matter. Two halves close it:

- The board: registering a role's runtime (`register_role_runtime`, a row in `role_runtime_assignments`) makes
  that role's unclaimed notices held only for want of a runtime due now, and wakes the listener (pgu1064's trigger,
  `wake_notifications_for_registered_role`).
- Here: a registration can commit while the listener is mid-pass, after the pass read the assignments and before
  it requeues a notice it claimed for that role. The trigger leaves a claimed notice alone, so before backing a
  notice off as unassigned the listener reads the assignments again. If the role now has a live runtime, the notice
  is due at once, and the rest of the pass sees the role; if not, it backs off exactly as before, so a role that
  never registers is never retried in a loop.
"""

from __future__ import annotations

from typing import Any

#: Must match the trigger's filter in pgu1064 and schema.sql.
UNASSIGNED = "role_runtime_unassigned"
#: Requeued at once because the role registered while its notice was being judged.
REGISTERED = "role_runtime_registered"


def requeue_unassigned(listener: Any, conn: Any, notification_id: int, attempts: int, target_role: str) -> None:
    """Requeue a notice whose active role had no live runtime when this pass began."""
    listener.refresh_workflow(conn)
    if listener.role_targets.get(target_role) is not None:
        listener.logger.info("Notification %s: role %s registered its runtime during this pass; due now",
                             notification_id, target_role)
        listener.ledger.requeue(conn, notification_id, attempts, REGISTERED, delay_seconds=0)
        return
    listener.logger.info("Requeueing notification %s: active role %s has no live runtime assignment",
                         notification_id, target_role)
    listener.ledger.requeue(conn, notification_id, attempts, UNASSIGNED)
