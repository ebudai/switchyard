#!/usr/bin/env python3
"""Root's half of a project VM's reports (SYRD-909): mint its credential for a report parent on this host.

    python3 -I -B /opt/switchyard/current/scripts/project_vm_report_credential.py SLUG PARENT VM_ACCOUNT

Run as root by the host setup (`switchyard-project-vm-host-setup --report-credential SLUG:PARENT`), the User's one
step. A tenant on this host is given its parent's credential by root reading the parent's `ticket-board.env`
(`upstream_report.refresh_upstream_report_credential`); a tenant in a VM cannot be, since nothing on the host reads
the guest, and nothing in the guest reads the host. So root mints it here, the same credential a host tenant would get
-- the parent's binding key bound to SLUG (`report_follow_up.bound_token`, SYRD-677), which files and follows up as
SLUG and nothing else -- and leaves it where the VM account reads it:

    /etc/switchyard/vm-report-credentials/SLUG/PARENT.env    root:<VM account's group> 0640, its directory 0750

The VM's supervisor hands it to the guest at each start (`project_vm_reports`, `vm_report_link.py`). Refused, with
nothing written:
- a SLUG this host has a tenant of: its credential would speak for that tenant;
- a SLUG with no project VM here (no status record the VM account holds, believed as syrd's readers believe it);
- a PARENT that is not a registered board root declared a report receiver (`--only accept-reports`), or whose
  board holds no binding key of its own: never the report secret every tenant once shared.
"""

from __future__ import annotations

import json
import os
import pwd
import stat
import sys
import tempfile
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # python3 -I leaves the script's own directory off the path
    sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from scripts.ticket_board import board_identity  # noqa: E402
from scripts.ticket_board.report_follow_up import PROJECT_SLUG_RE, bound_token, usable_binding_key  # noqa: E402

CREDENTIAL_ROOT = Path("/etc/switchyard/vm-report-credentials")
TOKEN_KEY = "TICKET_BOARD_TENANT_REPORT_TOKEN"
#: Root's id, whose files these are; a suite running as itself points it at its own.
ROOT_UID = ROOT_GID = 0


class MintRefusal(Exception):
    """Why no credential was minted."""


def credential_file(slug: str, parent: str, root: Path | None = None) -> Path:
    """Where the VM account reads it: `project_vm_reports.credential_file`, the same path."""
    return (root or CREDENTIAL_ROOT) / slug / f"{parent}.env"


def vm_status_holder(slug: str) -> int:
    """The uid holding SLUG's VM status record, believed as `board_identity.vm_board_address` believes it."""
    path = board_identity.VM_STATUS_DIR / f"{slug}.json"
    try:
        text = board_identity._read_vm_record(path, owner_uid=board_identity.TRUSTED_OWNER_UID,
                                              anchor=board_identity.ANCHOR)
        record = json.loads(text)
        holder = os.stat(board_identity.VM_STATUS_DIR).st_uid
    except (board_identity.BoardIdentityError, OSError, ValueError) as error:
        raise MintRefusal(f"{slug} has no project VM on this host ({error})") from None
    if not isinstance(record, dict) or record.get("schema") != board_identity.VM_STATUS_SCHEMA \
            or record.get("slug") != slug:
        raise MintRefusal(f"{slug} has no project VM on this host (its status record is not its own)")
    return holder


def parent_secrets(parent: str, registry_dir: Path | None = None) -> tuple[str, str]:
    """(the parent board's report secret, its binding key), read as root reads a tenant's report credential."""
    from scripts import owner_writes, upstream_report, upstream_report_sinks
    from scripts import team_launcher as launcher

    directory = registry_dir or launcher.switchyard_registry_dir()
    entry = next((e for e in launcher._registry_project_entries(directory) if e.slug == parent), None)
    if entry is None:
        raise MintRefusal(f"{parent} is not a project registered on this host")
    record = upstream_report_sinks._registry_record(parent, directory)
    if not upstream_report_sinks.is_declared(record):
        raise MintRefusal(f"{parent}'s board is not declared a report receiver: `sudo switchyard upgrade {parent} "
                          "--only accept-reports` first")
    recorded, problem = launcher.root_recorded_owner(parent, entry.config_path, strict=False)
    if not recorded:
        raise MintRefusal(f"root holds no record of whose project {parent} is ({problem or 'none'})")
    try:
        url = str(owner_writes.read_owner_json(recorded, entry.config_path).get("board_url") or "").strip()
    except (OSError, ValueError, SystemExit) as error:
        raise MintRefusal(f"{parent}'s configuration cannot be read ({error})") from None
    upstream, board_env, board_owner, problem = upstream_report.upstream_report_board_owner(url,
                                                                                           registry_dir=directory)
    if problem or upstream != parent:
        raise MintRefusal(f"{parent}'s board cannot be read: {problem or f'{url} is {upstream}'}")
    secret, problem = upstream_report._board_env_report_token(board_env, board_owner)
    if problem:
        raise MintRefusal(f"{parent}'s board holds no report token: {problem}")
    key, _missing = upstream_report._board_env_report_token(board_env, board_owner,
                                                            key=upstream_report.REPORT_BINDING_KEY)
    if not usable_binding_key(secret, key):
        raise MintRefusal(f"{parent}'s board has no binding key of its own, so it cannot give a credential bound to "
                          f"one project; a full `sudo switchyard upgrade {parent}` gives it one")
    return secret, key


def _root_directory(path: Path, *, group: int, mode: int) -> None:
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise MintRefusal(f"{path} is not a directory")
    os.chown(path, ROOT_UID, group, follow_symlinks=False)
    os.chmod(path, mode)


def write_credential(path: Path, token: str, *, group: int) -> None:
    """The file, root's and readable by the VM account's group alone, written whole or not at all. Every directory on
    the way is root's, so nobody but root can put a link where it is written."""
    _root_directory(path.parent.parent, group=ROOT_GID, mode=0o755)
    _root_directory(path.parent, group=group, mode=0o750)
    descriptor, partial = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchown(descriptor, ROOT_UID, group)
        os.fchmod(descriptor, 0o640)
        os.write(descriptor, f"{TOKEN_KEY}={token}\n".encode())
        os.fsync(descriptor)
        os.close(descriptor)
        os.replace(partial, path)
    except BaseException:
        os.unlink(partial)
        raise


def mint(slug: str, parent: str, account: str, *, root: Path | None = None, registry_dir: Path | None = None,
         euid: Callable[[], int] = os.geteuid, print_func: Callable[[str], None] = print) -> Path:
    if euid() != ROOT_UID:
        raise MintRefusal("run it as root: the host setup's --report-credential SLUG:PARENT does")
    for name, value in (("SLUG", slug), ("PARENT", parent)):
        if not PROJECT_SLUG_RE.fullmatch(value):
            raise MintRefusal(f"{name} must be a project slug: {value!r}")
    if slug == parent:
        raise MintRefusal(f"{slug} cannot be its own report parent")
    try:
        entry = pwd.getpwnam(account)
    except KeyError:
        raise MintRefusal(f"the VM account {account} does not exist") from None
    from scripts import team_launcher as launcher

    directory = registry_dir or launcher.switchyard_registry_dir()
    from scripts import tenant_placement

    if os.path.lexists(directory / f"{slug}.json") and tenant_placement.moved_to(slug, directory) != "vm":
        raise MintRefusal(f"{slug} is a tenant on this host: a credential bound to {slug} would speak for it")
    holder = vm_status_holder(slug)
    if holder != entry.pw_uid:
        raise MintRefusal(f"{slug}'s project VM is not {account}'s")
    _secret, key = parent_secrets(parent, directory)
    path = credential_file(slug, parent, root)
    write_credential(path, bound_token(key, slug), group=entry.pw_gid)
    print_func(f"switchyard-project-vm: {slug}'s credential for {parent}'s board, bound to {slug}, is in {path} "
               f"(root's, readable by {account}). `switchyard-project-vm report-parent {slug} {parent}` connects the "
               "VM; it takes effect at its next start")
    return path


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: project_vm_report_credential.py SLUG PARENT VM_ACCOUNT", file=sys.stderr)
        return 2
    try:
        mint(*argv)
    except MintRefusal as refusal:
        print(f"switchyard-project-vm: no report credential minted: {refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
