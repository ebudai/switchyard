#!/usr/bin/env python3
"""In a project's own VM, as root: connect its tenant to its report parent on the host (SYRD-909).

    sudo python3 -I -B /opt/switchyard/current/scripts/vm_report_link.py SLUG PARENT URL TICKET_PREFIX NAME < token

Run by the host's VM supervisor through the guest's admin account at each start (`project_vm_reports`), with the
credential root minted on the host on stdin. What `switchyard upgrade SLUG --only upstream-report` does for a tenant on
the host, here, where the parent is not registered and its credential cannot be read:
- the tenant's link, so its panes carry TICKET_BOARD_REPORT_URL and the credential's path
  (`upstream_report.record_upstream_report_link`);
- the credential, 0600 and the tenant owner's, where the link says (`_write_owner_private_file`);
- root's registry record here: `report_parent` declared on the host (`report_ancestry.HOST_PLACEMENT`), so the chain
  `file-report --to` and the listener's close notices walk ends at that board, with its history and root's note that
  the credential was issued.
The same declaration again changes nothing. Refused anywhere but SLUG's own VM (`vm_placement.vm_placed`), and for a
credential not bound to SLUG.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # python3 -I leaves the script's own directory off the path
    sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from scripts import vm_placement  # noqa: E402
from scripts.host_accounts import home_dir_for_user  # noqa: E402
from scripts.ticket_board import report_ancestry as ra  # noqa: E402
from scripts.ticket_board.report_follow_up import PROJECT_SLUG_RE, named_project  # noqa: E402

URL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})")
TICKET_PREFIX = re.compile(r"[A-Z][A-Z0-9]{0,15}")
TOKEN_LIMIT = 4096


class LinkRefusal(Exception):
    """Why the tenant was not connected."""


def checked(argv: list[str], token: str) -> tuple[str, str, str, str, str]:
    if len(argv) != 5:
        raise LinkRefusal("usage: vm_report_link.py SLUG PARENT URL TICKET_PREFIX NAME, the credential on stdin")
    slug, parent, url, prefix, name = argv
    if not (PROJECT_SLUG_RE.fullmatch(slug) and PROJECT_SLUG_RE.fullmatch(parent)) or slug == parent:
        raise LinkRefusal(f"{slug!r} and {parent!r} must be two project slugs")
    port = URL.fullmatch(url)
    if not port or not 0 < int(port.group(1)) < 65536:
        raise LinkRefusal(f"the parent's board is reached at http://127.0.0.1:<port> in the VM, not {url!r}")
    if not TICKET_PREFIX.fullmatch(prefix):
        raise LinkRefusal(f"{prefix!r} is not a ticket prefix")
    if not (name.isprintable() and 0 < len(name) <= 80):
        raise LinkRefusal("the parent's name is printable text, at most 80 characters")
    if named_project(token) != slug:
        raise LinkRefusal(f"the credential is not bound to {slug}: only one root minted for {slug} on the host is "
                          "taken")
    return slug, parent, url, prefix, name


def declare(slug: str, link: ra.Link, *, registry_dir: Path, now: str, by: str) -> bool:
    """report_parent on the host, its history and root's note of the credential; True when anything changed."""
    from scripts import report_parent

    value = {"project": link.project, "url": link.url, "ticket_prefix": link.ticket_prefix, "name": link.name,
             "placement": ra.HOST_PLACEMENT}
    changed = []

    def change(payload: dict[str, Any]) -> bool:
        held = payload.get(ra.PARENT_KEY) if isinstance(payload.get(ra.PARENT_KEY), dict) else {}
        note = payload.get(ra.CREDENTIALS_KEY) if isinstance(payload.get(ra.CREDENTIALS_KEY), dict) else {}
        same = {k: held.get(k) for k in value} == value
        noted = isinstance(note.get(link.project), dict) and note[link.project].get("via") == "vm-host"
        if same and noted:
            return False
        if not same:
            payload[ra.PARENT_KEY] = {**value, "recorded_at": now, "recorded_by": by}
            history = payload.get(ra.HISTORY_KEY) if isinstance(payload.get(ra.HISTORY_KEY), list) else []
            payload[ra.HISTORY_KEY] = [*history, {"from": str(held.get("project") or ""), "to": link.project,
                                                  "at": now, "by": by, "reason": "its parent on the host, across its "
                                                  "VM (switchyard-project-vm report-parent)"}]
        payload[ra.CREDENTIALS_KEY] = {**note, link.project: {"issued_at": now, "bound": True, "via": "vm-host"}}
        changed.append(True)
        return True

    problem = report_parent._update_record(slug, change, registry_dir)
    if problem:
        raise LinkRefusal(f"root's registry record of {slug} was not written: {problem}")
    return bool(changed)


def link(argv: list[str], stdin: TextIO, *, registry_dir: Path | None = None,
         placed: Callable[[str], bool] = vm_placement.vm_placed, euid: Callable[[], int] = os.geteuid,
         home_for_user: Callable[[str], Path | None] = home_dir_for_user,
         print_func: Callable[[str], None] = print) -> list[str]:
    """Connect the tenant; returns what changed."""
    from scripts import team_launcher as launcher
    from scripts import upstream_report as ur

    token = stdin.read(TOKEN_LIMIT + 1).strip()
    slug, parent, url, prefix, name = checked(argv, token)
    if euid() != 0:
        raise LinkRefusal("run it as root, in the VM")
    if not placed(slug):
        raise LinkRefusal(f"this machine is not {slug}'s own VM (vm_placement): a parent across a VM is declared "
                          "only there")
    directory = registry_dir or launcher.switchyard_registry_dir()
    entry = next((e for e in launcher._registry_project_entries(directory) if e.slug == slug), None)
    if entry is None:
        raise LinkRefusal(f"{slug} is not a tenant of this VM")
    recorded, problem = launcher.root_recorded_owner(slug, entry.config_path)
    if recorded is None or problem:
        raise LinkRefusal(problem or f"root holds no record of whose project {slug} is")
    config = launcher.load_project_config(slug, entry.config_path)
    changed = []
    linked, problems = launcher.record_upstream_report_link(config, config_path=entry.config_path,
                                                            upstream_report_url=url, home_for_user=home_for_user,
                                                            print_func=print_func)
    if problems:
        raise LinkRefusal("; ".join(problems))
    if linked is not config:
        changed.append("link")
    destination = ur.upstream_report_credential_path(linked, home_for_user=home_for_user)
    owner = str(linked.run_as_user or "").strip()
    if destination is None or not owner:
        raise LinkRefusal(f"{slug}'s credential has nowhere to go (no owner account or credential path)")
    current, _ = ur._board_env_report_token(destination, owner)
    if current != token or not ur._credential_is_private(destination, owner):
        written = ur._write_owner_private_file(destination, f"{ur.UPSTREAM_REPORT_TOKEN_KEY}={token}\n",
                                               owner_user=owner, home_for_user=home_for_user)
        if written:
            raise LinkRefusal(f"{slug}'s credential was not written: {written}")
        changed.append("credential")
    from scripts import report_parent

    if declare(slug, ra.Link(parent, name, url, prefix, ra.HOST_PLACEMENT), registry_dir=directory,
               now=report_parent._now(), by="switchyard-project-vm"):
        changed.append("parent")
    said = ", ".join(changed) or "nothing: already connected"
    print_func(f"switchyard: {slug} files reports to {name} ({parent}) on the host at {url}; changed {said}"
               + ("; its running panes take the link at their next launch (`switchyard restart-role`)"
                  if "link" in changed else ""))
    return changed


def main(argv: list[str]) -> int:
    try:
        link(argv, sys.stdin)
    except LinkRefusal as refusal:
        print(f"switchyard: {refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
