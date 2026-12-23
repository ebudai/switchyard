"""Whether this machine is a project's own VM, so its tenant is root here with no prompt (SYRD-906, decision 6).

The User, 2026-11-28: a tenant in its VM needs no sudo password and no User involvement; its Director and every role
may install and configure anything there. The VM is the boundary. So the grant that makes them root (`vm_root_grant`)
is installed only where this says the machine is that project's VM -- and never on a host, where the same grant would
hand a tenant the host.

**The declaration** is a root-owned file, `/etc/switchyard/project-vm.json`: `{"schema": ..., "slug": <project>}`.
The project VM runner's first-boot seed writes it into every project VM it makes (`project_vm.cloud_config`). On a VM
made before that, the VM account installs it once: `switchyard-project-vm ssh <slug> -- sudo install ...`.

**Believed only when nothing but root on a virtual machine could have made it:**
- the file is a regular file, owned by uid 0 itself (not merely by whoever runs this -- a tenant could create a file
  of its own anywhere it can write, and `no_follow.read_root_document`'s "root or the caller" rule would accept it),
  writable by nobody but its owner, read without following a link;
- `/etc/switchyard` and `/etc` are root's, writable by nobody else, and not links;
- it names this project;
- the CPU reports a hypervisor (`hypervisor` among /proc/cpuinfo's flags). A host operator who wrote the file on
  purpose would still not make the host a VM.

The review kit's own marker (`/etc/switchyard-test-vm`) is a different file and never counts.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

MARKER = Path("/etc/switchyard/project-vm.json")
SCHEMA = "switchyard.project-vm.v1"
CPUINFO = Path("/proc/cpuinfo")
#: Root's ids: the only owner whose declaration is believed and whose grant files are written. A suite running as
#: itself points these at its own ids to exercise the rest; nothing else changes them.
ROOT_UID = ROOT_GID = 0
#: The admin account a project VM's first-boot seed makes (`project_vm_supervisor.GUEST_USER`), and where images the
#: host's User hands over land in the VM: `<PASTE_BASE>/switchyard-paste/<slug>`, the admin's, under a root-owned
#: parent (SYRD-910).
GUEST_ADMIN = "switchyard-vm"
PASTE_BASE = Path("/var/lib")


def marker_text(slug: str) -> str:
    """What the runner's seed writes."""
    return json.dumps({"schema": SCHEMA, "slug": slug}, sort_keys=True) + "\n"


def _root_directory(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == ROOT_UID and not stat.S_IMODE(info.st_mode) & 0o022


def _marker_slug(marker: Path) -> str:
    """The slug a trustworthy marker names, or '' for any other file, or none."""
    if not all(_root_directory(directory) for directory in (marker.parent, marker.parent.parent)):
        return ""
    try:
        descriptor = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or stat.S_IMODE(info.st_mode) & 0o022:
            return ""
        raw = os.read(descriptor, 4096)
    finally:
        os.close(descriptor)
    try:
        document = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        return ""
    return str(document.get("slug") or "")


def hypervisor_present(cpuinfo: Path = CPUINFO) -> bool:
    try:
        text = cpuinfo.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.startswith("flags") and "hypervisor" in line.split(":", 1)[-1].split()
               for line in text.splitlines())


def declared_project(*, marker: Path | None = None, cpuinfo: Path | None = None) -> str:
    """The project this machine is the VM of, by the declaration above; '' on a host, or wherever it is not believed."""
    slug = _marker_slug(marker or MARKER)
    return slug if slug and hypervisor_present(cpuinfo or CPUINFO) else ""


def operator_restart_command(project: str, role: str) -> str:
    """What a person types to restart one role from outside its pane. That person is on the host: for a project in its
    own VM the command crosses into it (SYRD-1085)."""
    through = f"switchyard vm {project} -- " if vm_placed(project) else ""
    return f"{through}sudo switchyard restart-role {project} {role}"


def recovery_command(project: str, role: str) -> str:
    """What a person types to start a stopped role again: `recover-display` for the Director, which starts no other."""
    return f"switchyard recover-display {project}" if role == "director" else operator_restart_command(project, role)


def on_the_host(project: str) -> str:
    """Where a command said to a person is typed, when that is not the machine that says it."""
    return " on the host" if vm_placed(project) else ""


def vm_placed(slug: str, *, marker: Path | None = None, cpuinfo: Path | None = None) -> bool:
    """True only on the named project's own VM, by the declaration above; False everywhere else, a host included.
    The paths are read when it is asked, as `declared_project` reads them, so a suite's redirect holds (SYRD-1002)."""
    return bool(slug) and _marker_slug(marker or MARKER) == slug and hypervisor_present(cpuinfo or CPUINFO)
