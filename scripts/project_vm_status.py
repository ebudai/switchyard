"""The project VM runner's host-side status record (SYRD-905), written by the runner and read by anyone.

Each project VM's supervisor (`project_vm_supervisor.py`, run as the dedicated VM account's user service) rewrites
`<status dir>/<slug>.json` every few seconds: whether the VM is up, its memory and CPU, its last start and last
stop, its board forward, and the limits its qemu actually runs with, read from `/proc/<qemu>/limits` and its cgroup.
The directory is the VM account's, made by the host setup script, mode 0755, and every record is 0644, so syrd (or
any account) reads it with no root and without reaching into the VM or its database (the User's decision 1).

A record says what its supervisor last saw, so a reader judges it before believing it (`judge`): a record from an
earlier host boot, one its supervisor stopped updating, or one whose supervisor is gone says the VM is down, with
the last start it recorded.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

SCHEMA = "switchyard.project-vm-status.v1"
#: Where the host setup script makes the status directory, owned by the VM account.
DEFAULT_STATUS_DIR = Path("/var/lib/switchyard-vm-status")
#: How often a supervisor rewrites its record, and how old a record of a live state may get before it is stale.
INTERVAL = 5.0
STALE_AFTER = 6 * INTERVAL
LIVE_STATES = ("starting", "running", "stopping")


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def record_path(status_dir: Path, slug: str) -> Path:
    return status_dir / f"{slug}.json"


def write(status_dir: Path, slug: str, record: dict) -> Path:
    """Replace the record atomically, readable by every account, so no reader ever sees half of one."""
    target = record_path(status_dir, slug)
    partial = status_dir / f".{slug}.json.{os.getpid()}"
    document = {"schema": SCHEMA, **record, "updated_at": time.time()}
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    try:
        os.fchmod(fd, 0o644)  # whatever this process's umask
        os.write(fd, (json.dumps(document, indent=1, sort_keys=True) + "\n").encode())
    finally:
        os.close(fd)
    os.replace(partial, target)
    return target


def read(status_dir: Path, slug: str) -> dict:
    try:
        document = json.loads(record_path(status_dir, slug).read_text())
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) and document.get("schema") == SCHEMA else {}


def slugs(status_dir: Path) -> list[str]:
    try:
        return sorted(p.stem for p in status_dir.glob("*.json") if not p.name.startswith("."))
    except OSError:
        return []


def supervisor_alive(record: dict) -> bool:
    """True when the recorded supervisor still runs this VM. Another account may not signal it (EPERM), and that
    still means it lives; its command line must name the runner and this slug, so a reused pid is never it."""
    pid = int(record.get("supervisor_pid") or 0)
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        words = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return b"_supervise" in words and str(record.get("slug", "")).encode() in words


def judge(record: dict, *, now: float | None = None, current_boot: str | None = None,
          alive=supervisor_alive) -> dict:
    """What a reader may believe of a record: `up` (True only for a running VM whose supervisor is alive and
    current), the state to show, and why when the record's own state is not believed."""
    if not record:
        return {"up": False, "state": "unknown", "why": "no status record"}
    now = time.time() if now is None else now
    current_boot = boot_id() if current_boot is None else current_boot
    state = str(record.get("state", "unknown"))
    if state not in LIVE_STATES:
        return {"up": False, "state": state, "why": ""}
    if record.get("boot_id") and current_boot and record["boot_id"] != current_boot:
        return {"up": False, "state": "down", "why": "recorded before the host last booted"}
    if not alive(record):
        return {"up": False, "state": "down", "why": "its supervisor is no longer running"}
    age = now - float(record.get("updated_at") or 0)
    if age > STALE_AFTER:
        return {"up": False, "state": "down", "why": f"its supervisor has not updated it for {age:.0f}s"}
    return {"up": state == "running", "state": state, "why": ""}


def _when(stamp) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(stamp))) if stamp else "never"


def describe(record: dict, verdict: dict) -> str:
    """One VM's status in a few lines, for people."""
    slug = record.get("slug", "?")
    head = f"{slug}: {verdict['state']}" + (f" ({verdict['why']})" if verdict["why"] else "")
    lines = [head]
    if verdict["up"]:
        memory, cpu = record.get("memory", {}), record.get("cpu", {})
        lines.append(f"  memory: qemu RSS {memory.get('rss_mib', '?')} MiB of a {memory.get('guest_mib', '?')} MiB "
                     f"guest (cgroup limit {memory.get('cgroup_max_mib', '?')} MiB)")
        lines.append(f"  cpu: {cpu.get('percent', '?')}% of one thread over the last {INTERVAL:.0f}s, "
                     f"{cpu.get('cpus', '?')} vCPUs (cgroup cpu.max {record.get('cgroup', {}).get('cpu.max', '?')})")
        board, forward = record.get("board", {}), record.get("forward", {})
        lines.append(f"  board: 127.0.0.1:{record.get('board_port', '?')} "
                     + ("answers" if board.get("answers") else f"does not answer ({board.get('error') or 'not yet'})")
                     + f"; forward {forward.get('state', '?')}"
                     + (f" ({forward['error']})" if forward.get("error") else ""))
    lines.append(f"  last start: {_when(record.get('last_start'))}")
    stop = record.get("last_stop") or {}
    if stop:
        lines.append(f"  last stop: {_when(stop.get('at'))}, {stop.get('how', '?')}")
    return "\n".join(lines)
