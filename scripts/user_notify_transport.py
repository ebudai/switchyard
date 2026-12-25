"""Host-to-board transport for `switchyard-user-notify`, supporting host units and project VMs (SYRD-1018).

A tenant running on the host is read and reported to over the Unix socket named by its root-owned systemd unit,
verified via `SO_PEERCRED` (`board_identity.board_get_for` / `board_post_for`).

A tenant running in its own project VM -- either migrated there (`tenant_placement.moved_to == "vm"`, leaving an
archived host unit on disk) or created VM-native with no host unit -- has no running board unit on the host. Its
supervisor (`project_vm_supervisor` / `project_vm_lanes`) listens on the host's `127.0.0.1:<board_port>` as the VM
account that owns `/var/lib/switchyard-vm-status`, and sends connections owned by host root down the `root` lane into
the guest's board. This module reads `/var/lib/switchyard-vm-status/<slug>.json` through `board_identity`'s
descriptor-walk checks, connects to `127.0.0.1:<board_port>`, proves via kernel `/proc/net/tcp`
(`ui_user_identity.tcp_peer_uid`) that the listening peer is that exact VM account (never another local user), and
exchanges bounded JSON HTTP requests over that proven socket -- working inside `switchyard-user-notify.service`'s
strict `ProtectHome=yes` / `NoNewPrivileges=yes` sandbox without ssh or host-side database access.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from scripts import board_supervisor_spec
from scripts import project_vm_status
from scripts import tenant_placement
from scripts import user_notify_setup as setup
from scripts.ticket_board import board_identity, ui_user_identity

#: How long to wait for the VM lane listener's `accept()` to materialize the server socket inode in `/proc/net/tcp`.
PEER_UID_WAIT_SECONDS = 0.25
PEER_UID_POLL_SECONDS = 0.01


def is_vm_project(project: str, paths: setup.Paths) -> bool:
    """Whether `project`'s live board runs inside a project VM rather than as a host board unit."""
    if tenant_placement.moved_to(project, paths.registry_dir) == "vm":
        return True
    unit_path = paths.unit_dir / board_identity.unit_name(project)
    if os.path.lexists(unit_path):
        return False
    vm_dir = paths.effective_vm_status_dir()
    return vm_dir is not None and os.path.lexists(vm_dir / f"{project}.json")


def _proven_tcp_peer_uid(
    sock: socket.socket,
    *,
    peer_uid_fn: Callable[[Any], int | None] = ui_user_identity.tcp_peer_uid,
    wait_seconds: float = PEER_UID_WAIT_SECONDS,
    poll_seconds: float = PEER_UID_POLL_SECONDS,
) -> int | None:
    """Read the loopback TCP peer UID from `/proc/net/tcp`, retrying briefly while the listener accepts the socket."""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        uid = peer_uid_fn(sock)
        if uid is not None or time.monotonic() >= deadline:
            return uid
        time.sleep(poll_seconds)


def vm_board_request(
    project: str,
    method: str,
    request_path: str,
    *,
    body: dict[str, Any] | None = None,
    limit: int = 64 << 10,
    status_dir: Path | None = None,
    owner_uid: int | None = None,
    anchor: Path | None = None,
    peer_uid_fn: Callable[[Any], int | None] = ui_user_identity.tcp_peer_uid,
) -> Any:
    """Bounded GET or POST to a project VM's board over `127.0.0.1:<port>`, proving the VM account owns the peer."""
    if method not in ("GET", "POST"):
        raise board_identity.BoardIdentityError(f"unsupported method {method!r}")
    if not request_path.startswith("/api/"):
        raise board_identity.BoardIdentityError(f"refusing to ask {project}'s VM board for {request_path!r}")
    port, _prefix, holder_uid = board_identity.vm_board_address_with_owner(
        project, status_dir=status_dir, owner_uid=owner_uid, anchor=anchor,
    )
    cap = min(limit, board_identity.MAX_ANSWER_BYTES)
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=board_identity.TIMEOUT_SECONDS)
    except OSError as exc:
        raise board_identity.BoardIdentityError(
            f"{project}'s VM board on 127.0.0.1:{port} does not answer ({exc.strerror or exc})"
        ) from None
    try:
        sock.settimeout(board_identity.TIMEOUT_SECONDS)
        actual_uid = _proven_tcp_peer_uid(sock, peer_uid_fn=peer_uid_fn)
        if actual_uid != holder_uid:
            raise board_identity.BoardIdentityError(
                f"127.0.0.1:{port} is answered by uid {actual_uid}, not {project}'s VM account (uid {holder_uid})"
            )
        connection = board_identity._ProvenConnection(sock)
        headers: dict[str, str] = {"Host": f"127.0.0.1:{port}", "Connection": "close"}
        encoded: bytes | None = None
        if method == "POST":
            encoded = json.dumps(body if body is not None else {}, sort_keys=True).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(encoded))
        connection.request(method, request_path, body=encoded, headers=headers)
        try:
            response = connection.getresponse()
            raw = response.read(cap + 1)
        except http.client.HTTPException as exc:
            raise board_identity.BoardIdentityError(
                f"{project}'s VM board answered {method} {request_path} with invalid HTTP ({type(exc).__name__})"
            ) from None
        if response.status == 404:
            return None
        ok_statuses = (200,) if method == "GET" else (200, 201)
        if response.status not in ok_statuses:
            raise board_identity.BoardIdentityError(
                f"{project}'s VM board answered {method} {request_path} with HTTP {response.status}"
            )
        if len(raw) > cap:
            raise board_identity.BoardIdentityError(
                f"{project}'s VM board answered {method} {request_path} with more than {cap} bytes"
            )
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise board_identity.BoardIdentityError(
                f"{project}'s VM board answered {method} {request_path} with no JSON"
            ) from None
    finally:
        sock.close()


def board_address(project: str, paths: setup.Paths) -> tuple[int, str]:
    """(loopback port, ticket prefix) for either a project VM tenant or a host board unit."""
    if is_vm_project(project, paths):
        return board_identity.vm_board_address(
            project, status_dir=paths.effective_vm_status_dir(), owner_uid=paths.owner_uid, anchor=paths.anchor,
        )
    return board_identity.unit_board_address(
        project, unit_dir=paths.unit_dir, owner_uid=paths.owner_uid, anchor=paths.anchor,
    )


def board_read(
    project: str,
    path: str,
    paths: setup.Paths,
    *,
    limit: int = 64 << 10,
    peer_uid_fn: Callable[[Any], int | None] = ui_user_identity.tcp_peer_uid,
) -> Any:
    """Read an `/api/...` JSON route from `project`'s live board (VM loopback or host Unix socket)."""
    if is_vm_project(project, paths):
        return vm_board_request(
            project, "GET", path, limit=limit, status_dir=paths.effective_vm_status_dir(),
            owner_uid=paths.owner_uid, anchor=paths.anchor, peer_uid_fn=peer_uid_fn,
        )
    return board_identity.board_get_for(
        project, unit_dir=paths.unit_dir, owner_uid=paths.owner_uid, anchor=paths.anchor,
    )("", path, limit)


def board_post(
    project: str,
    path: str,
    payload: dict[str, Any],
    paths: setup.Paths,
    *,
    limit: int = 64 << 10,
    peer_uid_fn: Callable[[Any], int | None] = ui_user_identity.tcp_peer_uid,
) -> Any:
    """POST JSON to an `/api/...` route on `project`'s live board (VM loopback or host Unix socket)."""
    if is_vm_project(project, paths):
        return vm_board_request(
            project, "POST", path, body=payload, limit=limit, status_dir=paths.effective_vm_status_dir(),
            owner_uid=paths.owner_uid, anchor=paths.anchor, peer_uid_fn=peer_uid_fn,
        )
    return board_identity.board_post_for(
        project, unit_dir=paths.unit_dir, owner_uid=paths.owner_uid, anchor=paths.anchor,
    )(path, payload, limit)


def _vm_record(project: str, paths: setup.Paths) -> dict:
    """A project VM's status record, read as `board_identity` trusts it, or {}."""
    vm_dir = paths.effective_vm_status_dir()
    if vm_dir is None:
        return {}
    try:
        raw = board_identity._read_vm_record(vm_dir / f"{project}.json", owner_uid=paths.owner_uid, anchor=paths.anchor)
        record = json.loads(raw)
    except (board_identity.BoardIdentityError, OSError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("schema") != board_identity.VM_STATUS_SCHEMA \
            or record.get("slug") != project:
        return {}
    return record


def vm_board_state(
    project: str,
    paths: setup.Paths,
    *,
    judge_fn: Callable[[dict], dict] = project_vm_status.judge,
) -> str:
    """Map a project VM's trusted status record to systemd-style `active` / `inactive` / `failed` / `unknown`."""
    record = _vm_record(project, paths)
    if not record:
        return "unknown"
    try:
        verdict = judge_fn(record)
    except (OSError, ValueError):
        return "unknown"
    state = str(verdict.get("state") or "")
    if state in ("failed", "down"):
        return "failed"
    if state == "stopped":
        return "inactive"
    if verdict.get("up") or state in ("running", "degraded", "starting"):
        return "active"
    return "unknown"


def vm_stopped_director(
    project: str,
    paths: setup.Paths,
    *,
    judge_fn: Callable[[dict], dict] = project_vm_status.judge,
) -> str:
    """The restart that left a project VM's Director stopped, as the VM's own check answered it (`director.stopped`
    in its trusted status record, SYRD-1114), or ''. Only a VM that is up is believed: one stopped or gone says
    nothing about its Director."""
    record = _vm_record(project, paths)
    if not record or not judge_fn(record).get("up"):
        return ""
    held = record.get("director")
    stopped = held.get("stopped") if isinstance(held, dict) else None
    return stopped if isinstance(stopped, str) else ""


def board_state(
    project: str,
    paths: setup.Paths,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    supervisor: board_supervisor_spec.Paths | None = None,
    judge_fn: Callable[[dict], dict] = project_vm_status.judge,
) -> str:
    """`failed`, `active`, `inactive`, or `unknown` for a VM tenant, supervised board, or systemd board unit."""
    if is_vm_project(project, paths):
        return vm_board_state(project, paths, judge_fn=judge_fn)
    supervisor = supervisor or board_supervisor_spec.Paths()
    if os.path.lexists(supervisor.tenant_record(project)):
        try:
            tenants = json.loads(supervisor.status_path().read_text()).get("tenants") or []
        except (OSError, ValueError, AttributeError):
            return "unknown"
        state = next((t.get("state") for t in tenants if isinstance(t, dict) and t.get("project") == project), "")
        return {"failed": "failed", "running": "active"}.get(str(state), str(state) or "unknown")
    result = runner(["systemctl", "show", "-p", "ActiveState", "--value", board_identity.unit_name(project)],
                    capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    return result.stdout.strip() if result.returncode == 0 else "unknown"
