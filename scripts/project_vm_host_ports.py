"""The board ports host tenants hold, so a project VM never forwards one (SYRD-919, from SYRD-905's audit).

A project VM's forwards bind the host's `127.0.0.1:<port>` when the VM starts, and a VM enabled at boot can start
before a host tenant's board does: a forward on that board's port would take it, and the board would then fail to
bind. So the runner refuses such a port at `create` and at `start` (a tenant may be added after `create`), naming the
tenant, and the supervisor never binds one, whatever its record says.

A host tenant's port, as this account can see it:
* root's unit for its board, `/etc/systemd/system/<slug>-ticket-board.service`, read as root's
  (`board_identity.unit_board_address`): the port the board really listens on;
* for a tenant root's registry names whose unit is not there yet (provisioning), the port the launcher allocates it
  (`allocated_board_port`, the same formula).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from ticket_board import board_identity

UNIT_SUFFIX = "-ticket-board.service"
REGISTRY_DIR = Path("/etc/switchyard/projects")
REGISTRY_SCHEMA = "switchyard.project-registry.v1"


def allocated_board_port(slug: str, *, base: int = 18_770, span: int = 10_000) -> int:
    """The port the launcher allocates a project's board (`team_launcher._allocated_board_port`)."""
    if slug == "pgu":
        return 8770
    digest = hashlib.blake2s(slug.encode("utf-8"), digest_size=2).digest()
    return base + (int.from_bytes(digest, "big") % span)


def host_board_ports(*, unit_dir: Path | None = None, registry_dir: Path | None = None, owner_uid: int | None = None,
                     anchor: Path | None = None) -> dict[int, str]:
    """{port: tenant} for every host tenant's board this account can see."""
    units = unit_dir or board_identity.UNIT_DIR
    found: dict[int, str] = {}
    try:
        names = sorted(os.listdir(units))
    except OSError:
        names = []
    for name in names:
        slug = name[: -len(UNIT_SUFFIX)] if name.endswith(UNIT_SUFFIX) else ""
        if not slug or not board_identity.PROJECT.fullmatch(slug):
            continue  # a canary unit's name is `<slug>-ticket-board-canary.service`, which does not end so
        try:
            port, _prefix = board_identity.unit_board_address(slug, unit_dir=units, owner_uid=owner_uid, anchor=anchor)
        except (board_identity.BoardIdentityError, OSError):
            continue  # not root's, or not a board unit: it holds no port this can trust
        found.setdefault(port, slug)
    configured = os.environ.get("SWITCHYARD_PROJECT_REGISTRY_DIR", "").strip()
    registry = registry_dir or (Path(configured) if configured else REGISTRY_DIR)
    try:
        records = sorted(registry.glob("*.json"))
    except OSError:
        records = []
    seen = set(found.values())
    for record in records:
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        slug = str(data.get("slug") or "") if isinstance(data, dict) and data.get("schema") == REGISTRY_SCHEMA else ""
        if slug == record.stem and board_identity.PROJECT.fullmatch(slug) and slug not in seen:
            found.setdefault(allocated_board_port(slug), slug)
    return found


def collision(slug: str, board_port: int, forward_ports: list[int], held: dict[int, str]) -> str:
    """Why this VM's ports take a host tenant's board port, or ''. Its own board port may be its own slug's host
    tenant's (a tenant moved into its VM keeps its port, SYRD-912); no forward may be any tenant's."""
    owner = held.get(board_port)
    if owner and owner != slug:
        return f"its board port {board_port} is host tenant {owner}'s board port"
    taken = [(port, held[port]) for port in forward_ports if port in held]
    if taken:
        return "its forwarded port " + ", ".join(f"{port} is host tenant {tenant}'s board port"
                                                  for port, tenant in taken)
    return ""
