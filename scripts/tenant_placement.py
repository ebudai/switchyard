"""Where a migrated tenant runs: root's note on the copy it left behind (SYRD-912, decision 5).

A tenant moved into its project VM, or back, leaves the other copy stopped and archived: its board units disabled, its
accounts locked (so the uid and home path stay reserved for the way back), and root's registry record on that side
marked here:

    "placement": {"state": "archived", "moved_to": "vm" | "host", "at": <UTC time>, "by": <operator>}

Root alone writes the record (`switchyard-project-vm-migrate`), and every account reads it. What it decides:
- **The archived copy does not start by mistake** (`archived_refusal`, asked by `resume_tenant`, which every start
  goes through: `switchyard start`, the bare `switchyard <slug>`, the tenant-control bridge). If a provider rotates
  refresh tokens, two copies running would leave one of them signed out.
- **On the host, an archived-to-VM tenant is the VM's** (`moved_to`): its bare `switchyard <slug>` opens the VM's
  window (SYRD-908), and the VM checks that refuse a slug the host has a tenant of (SYRD-909's mint, SYRD-910's
  paste) treat it as the VM project it is.
- **The board's port is the running copy's** (`runs_here`): the VM's supervisor listens on the host's
  `127.0.0.1:<board port>` (SYRD-907) only while the host's copy is not the one that runs.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

PLACEMENT_KEY = "placement"
ARCHIVED = "archived"
DESTINATIONS = ("vm", "host")
DEFAULT_REGISTRY_DIR = Path("/etc/switchyard/projects")
REGISTRY_SCHEMA = "switchyard.project-registry.v1"
MIGRATE_COMMAND = "/opt/switchyard/current/scripts/switchyard-project-vm-migrate"


def _registry(registry_dir: Path | None) -> Path:
    """As the launcher resolves it (`switchyard_registry_dir`), whenever the launcher is loaded -- so a suite that
    points the launcher at its own directory is answered from there, never from root's. Where it is not (the VM
    supervisor, which does not load it), the same reading: the variable, else root's directory."""
    if registry_dir is not None:
        return registry_dir
    launcher = sys.modules.get("scripts.team_launcher")
    if launcher is not None and hasattr(launcher, "switchyard_registry_dir"):
        return Path(launcher.switchyard_registry_dir())
    configured = os.environ.get("SWITCHYARD_PROJECT_REGISTRY_DIR", "").strip()
    return Path(configured) if configured else DEFAULT_REGISTRY_DIR


def _record(slug: str, registry_dir: Path | None) -> dict[str, Any]:
    if not slug or "/" in slug or slug.startswith("."):
        return {}
    try:
        raw = json.loads((_registry(registry_dir) / f"{slug}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) and raw.get("schema") == REGISTRY_SCHEMA else {}


def placement(slug: str, registry_dir: Path | None = None) -> dict[str, Any]:
    """Root's placement note for `slug` here, when it is one; {} for none."""
    held = _record(slug, registry_dir).get(PLACEMENT_KEY)
    if not isinstance(held, dict) or held.get("state") != ARCHIVED or held.get("moved_to") not in DESTINATIONS:
        return {}
    return held


def moved_to(slug: str, registry_dir: Path | None = None) -> str:
    """'vm' or 'host' for a copy archived here after a move; '' for a tenant that runs here (or none)."""
    return str(placement(slug, registry_dir).get("moved_to") or "")


def runs_here(slug: str, registry_dir: Path | None = None) -> bool:
    """Whether this machine's root has `slug` registered and running here: a registry record not archived after a
    move. On the host, a project VM of that slug then leaves the board's port to it (`project_vm_supervisor`)."""
    return bool(_record(slug, registry_dir)) and not placement(slug, registry_dir)


def archived_refusal(slug: str, registry_dir: Path | None = None) -> str:
    """Why this copy of `slug` must not start, or ''."""
    held = placement(slug, registry_dir)
    if not held:
        return ""
    where, back = ("its project VM", "to-host") if held["moved_to"] == "vm" else ("the host", "to-vm")
    return (f"{slug} was moved to {where} at {held.get('at', '?')}; this copy is archived (stopped, its accounts "
            f"locked) and does not start, so the two never run at once. Moving it back is the User's step: "
            f"`SHELL=/bin/bash pkexec {MIGRATE_COMMAND} {back} {slug}`")


def mark(slug: str, destination: str, *, by: str, registry_dir: Path | None = None) -> str:
    """As root: note this copy archived, moved to `destination`. '' or why not."""
    if destination not in DESTINATIONS:
        return f"{destination!r} is not vm or host"
    value = {"state": ARCHIVED, "moved_to": destination, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "by": by}
    return _update(slug, lambda payload: payload.__setitem__(PLACEMENT_KEY, value), registry_dir)


def clear(slug: str, *, registry_dir: Path | None = None) -> str:
    """As root: this copy runs here again. '' or why not."""
    return _update(slug, lambda payload: payload.pop(PLACEMENT_KEY, None), registry_dir)


def _update(slug: str, change, registry_dir: Path | None) -> str:
    from scripts.board_ui_record import _write_atomically

    path = _registry(registry_dir) / f"{slug}.json"
    payload = _record(slug, registry_dir)
    if not payload:
        return f"{path} is not {slug}'s registry record"
    change(payload)
    try:
        _write_atomically(path, payload)
    except OSError as error:
        return f"{path} cannot be written ({error})"
    return ""
