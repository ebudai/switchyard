#!/usr/bin/env python3
"""In a project's own VM, as root: inspect its board for host release notices or record one (SYRD-1014).

    sudo python3 -I -B /opt/switchyard/current/scripts/vm_release_notice.py inspect SLUG < payload.json
    sudo python3 -I -B /opt/switchyard/current/scripts/vm_release_notice.py tell    SLUG < payload.json

Run by the host's VM runner through the guest's admin account (`project_vm_release`), when host `./install` or
`switchyard-release-notice.timer` checks whether a host release is a real upgrade for a VM tenant:
- Nothing on the host connects to the guest's PostgreSQL cluster or knows its database name.
- This verifies it runs as root inside SLUG's own declared project VM (`vm_placement.vm_placed`), finds SLUG's
  database strictly from guest root's own provision and registry records (`database_auth_transition.root_tenants`),
  proves the guest board's running release from systemd and `/proc` (`board_identity.effective_unit`), and calls
  the guest's own `release_notice` helpers (`already_told`, `announced`, `tell` -> `note_release_available`).
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # python3 -I leaves the script's own directory off the path
    sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,39}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_MESSAGE_CHARS = 4000
MAX_INPUT_BYTES = 128 << 10


class NoticeRefusal(Exception):
    """Why the guest did not inspect or record a host release notice."""


def _find_database(
    slug: str,
    *,
    provision_root: Path | None = None,
    registry: Path | None = None,
    owner_uid: int = 0,
    root_tenants_fn: Callable[..., tuple[list[Any], list[str]]] | None = None,
) -> str:
    """`slug`'s board database, from guest root's own provision and registry records alone."""
    from scripts import database_auth_transition as transition
    from scripts.privileged_provision_records import switchyard_privileged_provision_root

    reg = registry if registry is not None else transition.REGISTRY
    prov = provision_root if provision_root is not None else switchyard_privileged_provision_root()
    if not (reg / f"{slug}.json").is_file():
        raise NoticeRefusal(f"{slug} is not a registered tenant in this VM")
    reader = root_tenants_fn or transition.root_tenants
    found, problems = reader(provision_root=prov, registry=reg, owner_uid=owner_uid)
    for tenant in found:
        if tenant.project == slug:
            return str(tenant.database)
    detail = next((problem for problem in problems if problem.startswith(f"{slug}:")), "")
    raise NoticeRefusal(detail or f"{slug} has no root provision record in this VM")


def _require_guest_root(
    slug: str,
    *,
    placed: Callable[[str], bool] | None = None,
    euid: Callable[[], int] | None = None,
) -> None:
    if not SLUG_RE.fullmatch(slug or ""):
        raise NoticeRefusal(f"not a project slug: {slug!r}")
    if (euid or os.geteuid)() != 0:
        raise NoticeRefusal("run it as root, in the VM")
    if placed is None:
        from scripts import vm_placement

        placed = vm_placement.vm_placed
    if not placed(slug):
        raise NoticeRefusal(f"this machine is not {slug}'s own VM (vm_placement): refusing")


def inspect_tenant(
    slug: str,
    *,
    new: str = "",
    placed: Callable[[str], bool] | None = None,
    euid: Callable[[], int] | None = None,
    provision_root: Path | None = None,
    registry: Path | None = None,
    owner_uid: int = 0,
    root_tenants_fn: Callable[..., tuple[list[Any], list[str]]] | None = None,
    current_release: Callable[[str], str] | None = None,
    already_told_fn: Callable[[str, str], bool] | None = None,
    announced_fn: Callable[[str], list[str]] | None = None,
) -> dict[str, Any]:
    """Prove `slug`'s running release in this VM and read which host releases its board already knows."""
    _require_guest_root(slug, placed=placed, euid=euid)
    if new and not COMMIT_RE.fullmatch(new):
        raise NoticeRefusal(f"not a full commit hash: {new!r}")
    database = _find_database(slug, provision_root=provision_root, registry=registry, owner_uid=owner_uid,
                              root_tenants_fn=root_tenants_fn)
    if current_release is None:
        from scripts.ticket_board.board_identity import effective_unit

        current_release = lambda project: effective_unit(project).release_commit
    if already_told_fn is None or announced_fn is None:
        from scripts import release_notice as rn

        already_told_fn = already_told_fn or rn.already_told
        announced_fn = announced_fn or rn.announced
    current = str(current_release(slug) or "")
    told = bool(already_told_fn(database, new)) if new else False
    prior = [commit for commit in announced_fn(database) if COMMIT_RE.fullmatch(commit or "")]
    return {"current": current, "already_told": told, "announced": prior}


def tell_tenant(
    slug: str,
    *,
    new: str,
    current: str,
    text: str,
    placed: Callable[[str], bool] | None = None,
    euid: Callable[[], int] | None = None,
    provision_root: Path | None = None,
    registry: Path | None = None,
    owner_uid: int = 0,
    root_tenants_fn: Callable[..., tuple[list[Any], list[str]]] | None = None,
    current_release: Callable[[str], str] | None = None,
    tell_fn: Callable[[str, str, str, str], str] | None = None,
) -> dict[str, str]:
    """Record one host release notice on `slug`'s own board in this VM via `note_release_available`."""
    _require_guest_root(slug, placed=placed, euid=euid)
    if not COMMIT_RE.fullmatch(new or "") or not COMMIT_RE.fullmatch(current or ""):
        raise NoticeRefusal("a release notice names two full commit hashes")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE_CHARS:
        raise NoticeRefusal(f"a release notice carries a message of 1 to {MAX_MESSAGE_CHARS} characters")
    database = _find_database(slug, provision_root=provision_root, registry=registry, owner_uid=owner_uid,
                              root_tenants_fn=root_tenants_fn)
    if current_release is None:
        from scripts.ticket_board.board_identity import effective_unit

        current_release = lambda project: effective_unit(project).release_commit
    running = str(current_release(slug) or "")
    if running == new:
        return {"outcome": "already_running"}
    if running != current:
        raise NoticeRefusal(f"{slug}'s board now runs {running!r}, not {current}")
    if tell_fn is None:
        from scripts import release_notice as rn

        tell_fn = rn.tell
    return {"outcome": str(tell_fn(database, new, current, text))}


def _unwrap(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise NoticeRefusal("payload must be a JSON object")
    if "payload" in payload and "script" in payload and isinstance(payload["payload"], dict):
        return payload["payload"]
    return payload


def run_payload(action: str, slug: str, payload: Any, *, stdout: TextIO | None = None,
                stderr: TextIO | None = None, **seams: Any) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    try:
        data = _unwrap(payload)
        if action == "inspect":
            result = inspect_tenant(slug, new=str(data.get("new") or ""), **seams)
        elif action == "tell":
            result = tell_tenant(slug, new=str(data.get("new") or ""), current=str(data.get("current") or ""),
                                 text=data.get("message") if isinstance(data.get("message"), str) else "", **seams)
        else:
            raise NoticeRefusal("action must be inspect or tell")
    except Exception as exc:  # noqa: BLE001 - crisp single-line failure for host caller
        detail = str(exc).strip().splitlines()[0][:300] if str(exc).strip() else type(exc).__name__
        err.write(f"switchyard: {detail}\n")
        err.flush()
        return 1
    out.write(json.dumps(result, sort_keys=True) + "\n")
    out.flush()
    return 0


def main(argv: list[str] | None = None, stdin: TextIO | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        sys.stderr.write("switchyard: usage: vm_release_notice.py inspect|tell SLUG\n")
        return 2
    raw = (sys.stdin if stdin is None else stdin).read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        sys.stderr.write(f"switchyard: payload exceeds {MAX_INPUT_BYTES} bytes\n")
        return 1
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        sys.stderr.write(f"switchyard: invalid JSON payload: {exc}\n")
        return 1
    return run_payload(args[0], args[1], payload)


if __name__ == "__main__":
    raise SystemExit(main())
