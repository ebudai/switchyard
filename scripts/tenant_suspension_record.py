"""The record that a tenant was stopped on purpose (SYRD-1000): `suspended.json` in its own state directory.

`switchyard stop` (`suspend_tenant`) writes it before anything stops; any start (`resume_tenant`, which `switchyard
start`, the bare launch and the tenant's control bridge all go through) removes it. Units cannot say this: the board
and listener come back at every boot. A project VM's window reads it, as the guest's admin, before a tab brings the
tenant back after the VM restarted (`project_vm_attach.tenant_stopped`), so a tenant stopped in its guest stays
stopped.

The directory is the owner's `~/.local/state/switchyard/projects/<slug>/`, beside the layout and presentation state.
As root, the record is written and removed by descriptor from the owner's home, never through a link
(`owner_writes`); as the owner, in its own tree. A tenant with no owner account keeps no record.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

NAME = "suspended.json"
SCHEMA = "switchyard.tenant-suspended.v1"


def record_path(config: Any, *, config_path: Path) -> Path | None:
    from scripts import team_launcher as launcher

    if not getattr(config, "run_as_user", ""):  # a tenant with no owner account keeps no record
        return None
    return launcher.default_layout_output_path(config, config_path=config_path).parent / NAME


def mark(config: Any, *, config_path: Path) -> str:
    """Record the stop; "" or why it was not recorded."""
    from scripts import owner_writes

    path = record_path(config, config_path=config_path)
    if path is None:
        return ""
    body = json.dumps({"schema": SCHEMA, "project": config.project,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n"
    try:
        if owner_writes.root_writes_for(config.run_as_user):
            owner_writes.write_owner_file(config.run_as_user, path, body, mode=0o600)
        else:  # the owner, in its own tree
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(body)
    except (OSError, SystemExit) as why:
        return (f"{config.project}'s stop was not recorded at {path} ({why}); a window in its VM would start it "
                "again after the VM restarts")
    return ""


def clear(config: Any, *, config_path: Path) -> str:
    """Remove the record, if there is one; "" or why it is still there."""
    from scripts import owner_writes

    path = record_path(config, config_path=config_path)
    if path is None:
        return ""
    try:
        if owner_writes.root_writes_for(config.run_as_user):
            if owner_writes.owner_entry_present(config.run_as_user, path):
                owner_writes.remove_root_record(config.run_as_user, path)
        elif os.path.lexists(path):
            path.unlink()
    except (OSError, SystemExit) as why:
        return (f"{config.project}'s stop record {path} is still there ({why}); a window in its VM will not bring it "
                "back after the VM restarts until a start removes it")
    return ""
