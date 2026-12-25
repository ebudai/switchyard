"""Every role's pane looked at together (SYRD-1109).

A look at a quiet pane sleeps one to two seconds between captures. One after another, a sweep over every pane took a
dozen seconds, a round made several, and no notice left meanwhile. What a look records, the gate records per pane.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any


def busy_by_role(gate: Any, roles: list[str]) -> dict[str, bool]:
    """Whether the pane of each of these roles is busy, by the gate's reminder-strength look."""
    targets = {role: gate.role_targets[role] for role in roles if gate.role_targets.get(role) is not None}
    if not targets:
        return {}
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        return dict(zip(targets, pool.map(gate.eligibility_busy, targets.values())))
