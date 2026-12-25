"""A role stays with its provider when that is about to work again, or does already (SYRD-1170).

On 2026-12-25 main was moved off Claude two minutes before its limit reset, and in the same second in which another role's
turn on the same account was seen to be answered. It lost its conversation and finished the ticket on a smaller model.

* `ending_soon`: the roles whose hold the listener waits out. It is asked before a switch is started.
* `over`: whether the hold a switch was started for still stands. The switch helper asks it last, right before it ends the
  role's pane. The board alone would not do: a listener pass can be half a minute away, so the panes' own records of
  answered turns are read as well.
* `end_answered`: the listener ends the holds such an answer ended, so that the role is not moved on its next pass.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from . import provider_quota, quota_hold

#: A new session reads the ticket and the code again before it changes anything. Over 25 tickets of syrd's implementers
#: (2026-12-18 to 25) that took 4.6 minutes in the median, over 12 in the slowest quarter, and 180,000 tokens. A switch in the
#: middle of a ticket loses the conversation on top, and the fallback is often a smaller model.
WAIT_SECONDS = 15 * 60.0
#: A provider's stated end may shift by a little (agy's does) without the hold having outlived it.
SHIFT_SECONDS = 60.0
#: Limits of the whole account. Another is one model family's, and only the board knows which turns answer for that.
WHOLE_ACCOUNT = frozenset({"", "five_hour", "seven_day"})


def ending_soon(listener: Any, conn: Any) -> set[str]:
    """The held roles whose provider has said when it works again, within `WAIT_SECONDS`.

    Not a hold with no known end, whose deadline is only the next look. And each hold is waited out once: one that still
    stands after an earlier deadline has passed is switched away from, or a provider that keeps saying "in ten minutes"
    would keep the role for good. A passed next look counts too, although the provider had given no end then: the hold's
    history does not say which of the two a deadline was. It takes a role that had no free fallback until then.
    """
    grace = min(quota_hold._seconds(quota_hold.GRACE_ENV, quota_hold.DEFAULT_GRACE_SECONDS), 3600.0)
    rows = conn.execute(
        "SELECT h.id, h.role, h.runtime, to_char(h.deadline, 'YYYY-MM-DD HH24:MI:SS TZ') "
        "FROM ticket_board.provider_quota_holds h "
        "JOIN ticket_board.role_runtime_assignments a ON a.role = h.role AND a.generation = h.generation "
        "WHERE h.state = 'held' AND h.deadline > clock_timestamp() "
        "AND h.deadline <= clock_timestamp() + make_interval(secs => %s) "
        "AND h.deadline <= h.reset_at + make_interval(secs => %s) "
        "AND NOT EXISTS (SELECT FROM jsonb_array_elements(h.history) e "
        "WHERE (e->>'deadline')::timestamptz < clock_timestamp() - make_interval(secs => %s))",
        (WAIT_SECONDS, grace + 1, SHIFT_SECONDS)).fetchall()
    found = [tuple(row.values()) if isinstance(row, dict) else tuple(row) for row in rows]
    said = listener.__dict__.setdefault("_waits_out_said", set())
    for number, role, runtime, until in found:
        if number not in said:
            said.add(number)
            listener.logger.info("Provider fallback: %s stays on %s and waits: its hold ends at %s",
                                 quota_hold._text(role), quota_hold._text(runtime), quota_hold._text(until))
    return {quota_hold._text(role) for _number, role, _runtime, _until in found}


def arguments(hold: Mapping[str, Any]) -> dict[str, Any]:
    """What the switch helper needs to look at the hold again; nothing when no provider's refusal is behind the switch."""
    if hold.get("refused_at") is None:
        return {}
    return {"held_since": float(hold["refused_at"]),
            "held_account": str(hold.get("account") or "") if hold.get("limit", "") in WHOLE_ACCOUNT else ""}


def over(role: str, holds: Iterable[Any], assignments: Mapping[str, Any], targets: Mapping[str, str], store: Any, *,
         since: float, account: str) -> dict[str, Any] | None:
    """Why `role` needs no other provider any more, as the helper's answer; None while its hold stands.

    `holds` is the board's list, read just now. `since` is the account's latest refusal: only a turn begun after it counts.
    """
    if not any(isinstance(h, Mapping) and h.get("role") == role and h.get("current") for h in holds):
        return {"detail": "its provider hold has ended; the role stays where it is"}
    for other, row in sorted(assignments.items()) if account else ():
        if other not in targets or not isinstance(row, Mapping) or row.get("process_pid") is None:
            continue
        try:
            state = store.read(targets[other])
        except OSError:
            continue
        found = state and quota_hold.answered_on_account(state, {"pid": row["process_pid"], "start_time": row.get("process_start_time")})
        if found and found[0] == account and found[1] > since:
            return {"detail": f"its provider account answered {other}'s turn; the role stays where it is",
                    "answered": {"role": other, "account": account, "started": found[1]}}
    return None


def end_answered(listener: Any, conn: Any, answered: Any) -> None:
    """End the holds on an account that the helper saw answer. By the next pass that pane may be in another turn, which
    shows no answer yet."""
    gate = getattr(listener.activity_gate, "__self__", None)
    if not isinstance(answered, Mapping) or gate is None or not quota_hold.ends_on_account(listener, conn):
        return
    idle = []
    for role, target in sorted(gate.role_targets.items()):
        try:
            state = gate.state_store.read(target)
        except OSError:
            continue
        if state is not None and state.state == "idle":
            idle.append(role)
    quota_hold.end_on_account(listener, conn, str(answered["role"]), str(answered["account"]),
                              provider_quota.iso(float(answered["started"])), model="", idle=idle)
