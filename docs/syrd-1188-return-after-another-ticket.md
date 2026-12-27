# A ticket's next round does not start in another ticket's conversation (SYRD-1188)

## What happened

A ticket came back to an ephemeral role for another round, after the role had worked on a different ticket. Its
hand-off was typed with no `/clear`, so the round was done in the other ticket's conversation. All of it was read
again with every call, and the two tickets could be mixed up.

This was on purpose: SYRD-135 acceptance 4 had the clear once per ticket and role, "later returns to that role on the
same ticket" included. The Director replaced that part on 2026-12-27, for boards with no pull policy.

## The rule

On a board with no pull policy, a hand-off (`SESSION_CLEAR_KINDS`) to an ephemeral role clears when the role's pane
was cleared for another ticket since it last had this one. Otherwise the conversation is kept.

- **Asking:** `role_session_left_behind(ticket, role)`: no pull policy, and `ticket_context_superseded`.
- **Recording:** `record_role_session_clear` now records such a ticket again (`cleared_at` moves to now). So one
  clear is sent per return, also across a listener restart, and the ticket the pane was on is now the one left.
- **What counts as in between** is what moved the pane: a clear. News of another ticket writes none. Neither does a
  restart of the listener or the pane. A provider switch records again only the work that moves with the role.

`role_session_clear_pending` is unchanged. The size hold, the shared allowance and the provider fallback also read it,
as "this role has not started this ticket", and a further round is not that.

## Beside the other rules

- **Pull boards** are unchanged. The ticket's own conversation is restored, parked or reviewed afresh (SYRD-540,
  SYRD-875).
- **Package continuation (SYRD-626)** only runs under a pull policy, so it never meets this rule in one hand-off.
- **Complexity relaunch:** a pane relaunched for the returning ticket is recorded as that ticket's, and is not cleared
  on top. One the switch left untouched is cleared; the failure hold keeps it from being tried a second time.
- **An open ticket** still holds any clearing hand-off (SYRD-1132), so this clear never takes an unfinished ticket's
  conversation.
- **A released hold** is not a further round. An owner that had the ticket was told by a `ticket_update` and not
  cleared (SYRD-1150 acceptance), even with another ticket in between. SYRD-1210 changed that last part.
- **An ended ticket** has no further round: its notice is delivered as before.
- **A quota fallback switch while the returned ticket waits**, with nothing else open with the role: the switch takes it
  as the role's current, begun ticket (`role_current_tickets`) and records it as the new pane's, so it is handed over
  once, with no `/clear`.
- **The same with another ticket open:** that one moves to the new pane, and the returned one is cleared for when its
  turn comes.
- **A switch before the ticket returns** records nothing for it, so its return gets one `/clear`. That costs nothing on
  an empty conversation.
- **Session rows:** the clear path writes none for a further round. The delivery records that round; writing at the
  clear would have rewritten the earlier round's row with the ticket's new complexity.

## Upgrade

Migration `pgu1131`. Nothing is backfilled: the existing clear rows say which ticket each pane was cleared for last.
An older listener never asks the new question and records only first clears, so it behaves as before.

## Test

`tests/returned_ticket_clear_test.py`: the real listener on `open_ticket_hold_test`'s rig. Fifteen cases, among them a
board built by `d968e67e` and upgraded between the other ticket's review and the return. On `d968e67e` the reviewer,
implementer, question and upgraded-board cases fail with the hand-off typed and no `/clear`.
