#!/usr/bin/env python3
"""In a project's own VM, as root: is its Director stopped? (SYRD-1114)

    sudo python3 -I -B /opt/switchyard/current/scripts/vm_director_check.py SLUG

The host's phone bridge sees neither this VM's restart records nor its processes, so the VM's supervisor runs this
through the guest's admin account (`project_vm_supervisor.Supervisor.tend_director`) and records the answer in the
VM's status record, which the bridge reads. It is the bridge's own rule for a project on the host
(`user_notify.stopped_director`), asked here: a self-restart that ended `stopped` while the board registers no live
Director. A tenant stopped on purpose (`tenant_suspension_record`) is never reported, whatever that record says.

It reads only, and prints one JSON line: `{"schema": ..., "stopped": <the restart's transaction, or "">}`.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # python3 -I leaves the script's own directory off the path
    sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from scripts import user_notify as bridge  # noqa: E402
from scripts import user_notify_setup as setup  # noqa: E402

SCHEMA = "switchyard.vm-director-check.v1"


def stopped_on_purpose(project: str, registry_dir: Path) -> bool:
    """Whether `switchyard stop` recorded this tenant as stopped, and no start has removed that since."""
    from scripts import team_launcher as launcher
    from scripts import tenant_suspension_record

    entry = next((e for e in launcher._registry_project_entries(registry_dir) if e.slug == project), None)
    if entry is None:
        return False
    config = launcher.load_project_config(project, entry.config_path)
    record = tenant_suspension_record.record_path(config, config_path=entry.config_path)
    return record is not None and os.path.lexists(record)


def check(project: str, *, paths: setup.Paths | None = None, record: Callable[[str], dict | None] | None = None,
          reader: Callable[[str, str], Any] | None = None, live: Callable[[int, int], bool] | None = None,
          suspended: Callable[[str, Path], bool] = stopped_on_purpose) -> str:
    """The transaction of the restart that left `project`'s Director stopped here, or ''."""
    paths = paths or setup.Paths()
    if suspended(project, paths.registry_dir):
        return ""
    return bridge.stopped_director(
        project, record or (lambda slug: bridge.default_director_record(slug, paths.registry_dir)),
        reader or (lambda slug, path: bridge.default_reader(slug, path, paths)), live or bridge._process_is_live)


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not setup.PROJECT.fullmatch(argv[0]):
        print("usage: vm_director_check.py SLUG", file=sys.stderr)
        return 2
    print(json.dumps({"schema": SCHEMA, "stopped": check(argv[0])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
