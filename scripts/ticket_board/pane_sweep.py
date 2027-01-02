"""Every role's pane looked at together (SYRD-1109).

A look at a quiet pane sleeps one to two seconds between captures. One after another, a sweep over every pane took a
dozen seconds, a round made several, and no notice left meanwhile. What a look records, the gate records per pane.

The sweeps of one round follow each other at once, over the same panes, so they share a look that is still fresh
(SYRD-1289). They only say what a reminder or the stall digest is written from: before anything is typed into a pane, the
listener looks at it itself, each time.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time
from typing import Any

#: How long ago a look may have ended for a later sweep of the same round to go by it: about what a look itself takes.
SHARED_LOOK_SECONDS = 2.0


def busy_by_role(gate: Any, roles: list[str]) -> dict[str, bool]:
    """Whether the pane of each of these roles is busy, by the gate's reminder-strength look.

    Within a listener pass, a pane looked at a moment ago is not looked at again, unless its hook has written since.
    """
    from . import proc_table

    targets = {role: gate.role_targets[role] for role in roles if gate.role_targets.get(role) is not None}
    if not targets:
        return {}
    monotonic = getattr(gate, "monotonic", time.monotonic)
    cache = proc_table.SweepTableCache(monotonic=monotonic)
    looks: dict[str, tuple[float, Any, bool]] | None = getattr(gate, "pass_looks", None)  # None outside a pass

    def check(target: str) -> bool:
        if looks is None:
            with proc_table.use_sweep_cache(cache):
                return gate.eligibility_busy(target)
        state = gate.state_store.read(target)  # before the look, so that a turn starting during it makes it out of date
        known = looks.get(target)
        if known is not None and known[1] == state and monotonic() - known[0] <= SHARED_LOOK_SECONDS:
            return known[2]
        with proc_table.use_sweep_cache(cache):
            busy = gate.eligibility_busy(target)
        looks[target] = (monotonic(), state, busy)
        return busy

    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        return dict(zip(targets, pool.map(check, targets.values())))
