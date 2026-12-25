#!/usr/bin/env python3
"""The project VM runner (SYRD-905): make, start, stop and report a project's VM, with no root.

    switchyard-project-vm create SLUG [--cpus N] [--mem-mib MIB] [--disk-gib GIB] [--memlock-mib MIB]
                                      [--board-port PORT] [--image QCOW2] [--board-ui-user ACCOUNT]
                                      [--report-parent PARENT] [--start]
    switchyard-project-vm board-ui-user SLUG [ACCOUNT...]
    switchyard-project-vm report-parent SLUG PARENT | report-parent SLUG --none
    switchyard-project-vm gpu SLUG lease | release   (the RTX 4070, to one VM at a time: project_vm_gpu, SYRD-913)
    switchyard-project-vm pane SLUG present | attach SLOT | image EXT [ROLE] | start | stop | restart
                                          (the host's window, Ctrl-V and `switchyard start|stop|restart`, via sudo)
    switchyard-project-vm pane SLUG shell [-- COMMAND...]   (`switchyard vm SLUG`, the same way: SYRD-1005)
    switchyard-project-vm pane SLUG probe   (does nothing: whether sudo runs it without a password, SYRD-1135)
    switchyard-project-vm pane SLUG resize [--mem-gib N] [--cpus N]   (`switchyard vm-resize SLUG`, SYRD-1115)
    switchyard-project-vm resize SLUG [--mem-gib N] [--cpus N]
    switchyard-project-vm start SLUG | stop SLUG
    switchyard-project-vm status [SLUG] [--json]
    switchyard-project-vm ssh SLUG [-- COMMAND...]
    switchyard-project-vm remove SLUG --confirm SLUG
    switchyard-project-vm fetch-image

Placing a project in a VM is opt-in, never the default (docs/project-vm-runner.md). Every command but `status` runs
as the dedicated VM account the host setup script makes (`switchyard-project-vm-host-setup`, run once by the
User): it owns the VMs' disks and keys under its home, and its user manager, lingering, starts each enabled VM at
boot and stops it at shutdown. Nothing here needs root, and nothing else on the host is changed.

Each VM is the user service `switchyard-project-vm-<slug>.service`, whose supervisor (`project_vm_supervisor.py`):
- runs qemu with virtio-balloon free-page reporting, and the memlock, CPU and memory limits the VM records;
- serves the board's port on the host's 127.0.0.1 at the same number, keeping who connected there: root (Tailscale
  Serve) and the VM's board UI users reach the guest's board as themselves (`project_vm_lanes`, SYRD-907);
- carries the tenant's reports to its report parent's board on the host, and those alone, with the credential the
  User minted on the host (`report-parent`, `project_vm_reports`, SYRD-909);
- asks the guest to power off when the service stops, and stops qemu only if it does not;
- writes the host-side status record any account reads with `status` (`project_vm_status.py`).

`status` is for any account, syrd's included: it reads only those records, never the VM or its database.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True

import project_vm_attach as panes  # noqa: E402
import project_vm_gpu as gpu  # noqa: E402
import project_vm_host_ports as host_ports  # noqa: E402
import project_vm_lanes as lanes  # noqa: E402
import project_vm_release as vm_release  # noqa: E402
import project_vm_resize as vm_resize  # noqa: E402
import project_vm_reports as reports  # noqa: E402
import project_vm_status as status  # noqa: E402
import vm_placement  # noqa: E402
import project_vm_supervisor as supervisor  # noqa: E402

IMAGE_URL = "https://geo.mirror.pkgbuild.com/images/latest/Arch-Linux-x86_64-cloudimg.qcow2"
IMAGE_NAME = "Arch-Linux-x86_64-cloudimg.qcow2"
INSTALLED_RUNNER = Path("/opt/switchyard/current/scripts/project_vm.py")
SLUG_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_")
# The longest socket path a VM may use, in bytes: its QMP and passt sockets. qemu (11.1.3, measured) binds up to 108,
# sun_path's full size, but the supervisor's QMP client is Python's socket module, which refuses a path with no room
# left for the NUL ("AF_UNIX path too long" from 108 on), as tests/vm_kit's SOCKET_PATH_MAX says (SYRD-914).
SOCKET_PATH_MAX = 107
KVM_DEVICE = "/dev/kvm"
#: The unit's stop timeout: the supervisor's own wait for the guest, and time to stop qemu after it.
STOP_TIMEOUT = supervisor.POWERDOWN_WAIT + 30


class RunnerError(SystemExit):
    def __init__(self, message: str) -> None:
        super().__init__(f"switchyard-project-vm: {message}")


def say(message: str) -> None:
    print(f"switchyard-project-vm: {message}", flush=True)


# --- where things live -------------------------------------------------------------------------------------------


def account_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def state_root(explicit: str | None) -> Path:
    return Path(explicit).resolve() if explicit else account_home()


def check_slug(slug: str) -> str:
    """A project slug, as `switchyard new` allows (`^[a-z0-9][a-z0-9_]{0,39}$`)."""
    if not slug or not set(slug) <= SLUG_CHARS or slug.startswith("_") or len(slug) > 40:
        raise RunnerError(f"a project slug is 1-40 of a-z, 0-9 and '_', not starting with '_': {slug!r}")
    return slug


def vm_dir(root: Path, slug: str) -> Path:
    return root / "vms" / check_slug(slug)


def unit_name(slug: str) -> str:
    return f"switchyard-project-vm-{slug}.service"


def unit_path(root: Path, slug: str) -> Path:
    return root / ".config" / "systemd" / "user" / unit_name(slug)


def read_info(directory: Path) -> dict:
    try:
        return json.loads((directory / "vm.json").read_text())
    except (OSError, ValueError):
        raise RunnerError(f"no project VM at {directory}") from None


def allocated_board_port(slug: str, *, base: int = 18_770, span: int = 10_000) -> int:
    """The port a project's board listens on, as the launcher allocates it (`team_launcher._allocated_board_port`),
    so the same slug's board is at the same port in its VM and, forwarded, on the host."""
    if slug == "pgu":
        return 8770
    digest = hashlib.blake2s(slug.encode("utf-8"), digest_size=2).digest()
    return base + (int.from_bytes(digest, "big") % span)


def runner_path() -> Path:
    """What the unit runs: the installed release's runner by its `current` path when that is this file, so a new
    release takes effect at the VM's next start; otherwise this file."""
    here = Path(__file__).resolve()
    try:
        if INSTALLED_RUNNER.resolve() == here:
            return INSTALLED_RUNNER
    except OSError:
        pass
    return here


# --- preflight ---------------------------------------------------------------------------------------------------


def refuse_root() -> None:
    if os.geteuid() == 0:
        raise RunnerError("refusing to run as root: project VMs are the VM account's, and need nothing of root")


def owned_status_dir(status_dir: Path) -> None:
    """The host setup script makes the status directory for the VM account; anyone else is not the runner."""
    try:
        st = status_dir.stat()
    except OSError:
        raise RunnerError(f"{status_dir} does not exist: the User runs switchyard-project-vm-host-setup first") \
            from None
    if st.st_uid != os.getuid():
        raise RunnerError(f"{status_dir} is not this account's: run the runner as the VM account the host setup "
                          "made (sudo -u switchyard-vm switchyard-project-vm ...)")


def user_env() -> dict:
    """systemctl --user as this account, also from `sudo -u`, which clears the session's variables."""
    uid = os.getuid()
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    if not Path(env["XDG_RUNTIME_DIR"]).is_dir():
        raise RunnerError(f"{env['XDG_RUNTIME_DIR']} does not exist: this account's user manager is not running "
                          "(the host setup script enables lingering for it)")
    return env


def systemctl(*words: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(["systemctl", "--user", *words], env=user_env(), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True)
    if check and done.returncode != 0:
        raise RunnerError(f"systemctl --user {' '.join(words)} exited {done.returncode}: "
                          f"{(done.stderr or done.stdout).strip()[-800:]}")
    return done


def tool(argv: list[str], what: str) -> None:
    done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if done.returncode != 0:
        raise RunnerError(f"{what}: `{argv[0]}` exited {done.returncode}: {(done.stderr or done.stdout).strip()[-1500:]}")


# --- the image ---------------------------------------------------------------------------------------------------


def fetch_image(root: Path, *, url: str = IMAGE_URL) -> Path:
    """The Arch cloud image, verified against the mirror's published SHA-256, downloaded once."""
    images = root / "images"
    images.mkdir(parents=True, exist_ok=True)
    target = images / IMAGE_NAME
    if target.exists() and (images / f"{IMAGE_NAME}.verified").exists():
        return target
    with urllib.request.urlopen(url + ".SHA256", timeout=60) as response:
        expected = response.read().decode().split()[0].lower()
    partial = images / f"{IMAGE_NAME}.part"
    digest = hashlib.sha256()
    say(f"downloading {url}")
    with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as out:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != expected:
        partial.unlink(missing_ok=True)
        raise RunnerError(f"{url}: SHA-256 {digest.hexdigest()} is not the published {expected}")
    partial.rename(target)
    (images / f"{IMAGE_NAME}.verified").write_text(expected + "\n")
    say(f"verified {target} ({expected})")
    return target


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


# --- create ------------------------------------------------------------------------------------------------------


def cloud_config(directory: Path, slug: str, public_key: str) -> dict:
    """The first boot's cloud-config: the guest's admin account with this VM's key and passwordless sudo (the VM is
    the boundary, decision 6), and the guest's ssh host key and no other, made on the host so the host pins it."""
    return {
        "hostname": f"{slug}-vm",
        "users": [{"name": supervisor.GUEST_USER, "groups": ["wheel"], "sudo": "ALL=(ALL) NOPASSWD:ALL",
                   "shell": "/bin/bash", "lock_passwd": True, "ssh_authorized_keys": [public_key]}],
        "growpart": {"mode": "auto", "devices": ["/"]},
        # The declaration that this is the project's own VM (SYRD-906): root's, so a tenant here is root with no
        # prompt once Switchyard provisions it, and never on a host (vm_placement.py says what is believed).
        "write_files": [{"path": str(vm_placement.MARKER), "permissions": "0644", "owner": "root:root",
                         "content": vm_placement.marker_text(slug)}],
        "ssh_deletekeys": True,
        "ssh_genkeytypes": [],
        "ssh_keys": {"ed25519_private": (directory / supervisor.HOST_KEY).read_text(),
                     "ed25519_public": (directory / f"{supervisor.HOST_KEY}.pub").read_text().strip()},
    }


def seed_iso(directory: Path, slug: str) -> None:
    seed = directory / "seed"
    seed.mkdir()
    (seed / "meta-data").write_text(f"instance-id: {slug}-{int(time.time())}\nlocal-hostname: {slug}-vm\n")
    config = cloud_config(directory, slug, (directory / "key.pub").read_text().strip())
    (seed / "user-data").write_text("#cloud-config\n" + json.dumps(config, indent=1) + "\n")
    maker = next((t for t in ("xorriso", "mkisofs", "genisoimage") if shutil.which(t)), None)
    if maker is None:
        raise RunnerError("building the first-boot seed needs xorriso, mkisofs or genisoimage")
    tool([maker, *(["-as", "mkisofs"] if maker == "xorriso" else []), "-quiet", "-V", "cidata", "-J", "-r",
          "-o", str(directory / "seed.iso"), str(seed)], f"{slug}: building its first-boot seed")
    shutil.rmtree(seed)


def pin_host_key(directory: Path, slug: str) -> None:
    kind, key = (directory / f"{supervisor.HOST_KEY}.pub").read_text().split()[:2]
    (directory / "known_hosts").write_text(f"switchyard-project-vm-{slug} {kind} {key}\n")


def memory_max_mib(mem_mib: int) -> int:
    """The cgroup's memory limit: the guest's memory, and room for qemu itself and its I/O (an eighth, at least
    a GiB). Pages the guest frees go back to the host, so this bounds the VM's worst case, not its usual use."""
    return mem_mib + max(1024, mem_mib // 8)


def unit_text(root: Path, status_dir: Path, info: dict) -> str:
    runner = runner_path()
    start = [sys.executable, "-s", "-B", str(runner), "--state-dir", str(root), "--status-dir", str(status_dir),
             "_supervise", info["slug"]]
    return f"""# Made by switchyard-project-vm create (SYRD-905). Remade by `create`; edit the VM with the runner, not here.
[Unit]
Description=Switchyard project VM {info['slug']}
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=simple
ExecStart={shlex.join(start)}
# SIGTERM to the supervisor alone: it asks the guest to power off before anything stops qemu.
KillMode=mixed
TimeoutStopSec={STOP_TIMEOUT}
Restart=on-failure
RestartSec=15
MemoryMax={memory_max_mib(int(info['mem_mib']))}M
CPUQuota={int(info['cpus']) * 100}%

[Install]
WantedBy=default.target
"""


def free_port(avoid: set[int]) -> int:
    for _ in range(50):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port not in avoid:
            return port
    raise RunnerError("could not find a free local port for the VM's ssh")


def ports_in_use(root: Path) -> set[int]:
    used = set()
    for config in (root / "vms").glob("*/vm.json"):
        try:
            info = json.loads(config.read_text())
            used |= {int(info["board_port"]), int(info["ssh_port"]), *map(int, info.get("forward_ports", []))}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return used


def lane_sockets(directory: Path, users: list[dict]) -> list[Path]:
    return [lanes.socket_path(directory, lane)
            for lane in (lanes.ADMIN, lanes.ROOT, *(f"user-{entry['account']}" for entry in users))]


def set_board_ui_users(root: Path, slug: str, accounts: list[str]) -> dict:
    """Record who this VM's board takes as the User from the host (none clears it); the next start uses it."""
    refuse_root()
    directory = vm_dir(root, check_slug(slug))
    try:
        info = json.loads((directory / "vm.json").read_text())
        users = lanes.board_ui_users(accounts)
    except OSError:
        raise RunnerError(f"{slug} has no project VM here ({directory})") from None
    except lanes.LaneRefusal as refusal:
        raise RunnerError(f"{slug}: {refusal}") from None
    for socket_path in lane_sockets(directory, users):
        if len(os.fsencode(str(socket_path))) > SOCKET_PATH_MAX:
            raise RunnerError(f"{slug}: its lane socket would be {socket_path}, over {SOCKET_PATH_MAX} bytes")
    info["board_ui_users"] = users
    partial = directory / ".vm.json.new"
    partial.write_text(json.dumps(info, indent=1) + "\n")
    partial.replace(directory / "vm.json")
    named = ", ".join(f"{u['account']} (uid {u['uid']})" for u in users) or "nobody"
    print(f"switchyard-project-vm: {slug}'s board takes {named} as the User from the host, from its next start "
          f"(`switchyard-project-vm stop {slug}` then `start {slug}`). In the VM, its board must name the same "
          f"account: `switchyard new|upgrade {slug} --board-ui-user ACCOUNT=TAILNET_LOGIN`.")
    return info


def report_parent_record(slug: str, parent: str, info: dict) -> dict:
    """Where the VM's reports go: PARENT's board on this host, its port and ticket prefix from root's unit for it (as
    syrd's readers find a board), its name from root's world-readable registry record. Refuses a parent that is not a
    board here, or whose port the VM already uses."""
    from ticket_board import board_identity
    from ticket_board import report_ancestry

    if not reports.PROJECT.fullmatch(parent) or parent == slug:
        raise RunnerError(f"{slug}: its report parent is another project's slug, not {parent!r}")
    try:
        port, prefix = board_identity.unit_board_address(parent)
    except board_identity.BoardIdentityError as error:
        raise RunnerError(f"{slug}: {parent} has no board on this host to report to ({error})") from None
    if port in (info.get("board_port"), info.get("ssh_port"), *info.get("forward_ports", [])):
        raise RunnerError(f"{slug}: {parent}'s board port {port} is one this VM already uses")
    name = str(report_ancestry.registry_record(parent, report_ancestry.registry_dir()).get("name") or parent)
    record = reports.parent_of({**info, "report_parent": {"project": parent, "port": port, "ticket_prefix": prefix,
                                                          "name": name}})
    if not record:
        raise RunnerError(f"{slug}: {parent}'s board did not say a usable ticket prefix ({prefix!r})")
    return record


def set_report_parent(root: Path, slug: str, parent: str | None) -> dict:
    """Record where the VM's reports go (None: nowhere); the next start uses it."""
    refuse_root()
    directory = vm_dir(root, check_slug(slug))
    try:
        info = json.loads((directory / "vm.json").read_text())
    except OSError:
        raise RunnerError(f"{slug} has no project VM here ({directory})") from None
    if parent is None:
        info.pop("report_parent", None)
    else:
        if len(os.fsencode(str(directory / reports.SOCKET_NAME))) > SOCKET_PATH_MAX:
            raise RunnerError(f"{slug}: its report socket would be over {SOCKET_PATH_MAX} bytes")
        info["report_parent"] = report_parent_record(slug, parent, info)
    partial = directory / ".vm.json.new"
    partial.write_text(json.dumps(info, indent=1) + "\n")
    partial.replace(directory / "vm.json")
    if parent is None:
        say(f"{slug}: files no reports to the host from its next start")
        return info
    held = info["report_parent"]
    say(f"{slug}: files reports to {held['name']} ({parent}, {held['ticket_prefix']}) at http://127.0.0.1:"
        f"{held['port']} inside the VM, from its next start (`stop {slug}` then `start {slug}`)")
    try:
        reports.read_credential(reports.credential_file(slug, parent))
    except reports.RelayRefusal as refusal:
        say(f"{slug}: not yet able to: {refusal}")
    return info


def set_gpu(root: Path, slug: str, *, leased: bool) -> dict:
    """Lease the card to SLUG's VM, or release it; the VM's next start uses it (project_vm_gpu)."""
    refuse_root()
    directory = vm_dir(root, check_slug(slug))
    # One lease or release at a time, from reading the records to writing this one: two VMs leasing at once would
    # otherwise each find no holder and both record the card (SYRD-1004).
    with open(root / gpu.LOCK_NAME, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            info = json.loads((directory / "vm.json").read_text())
        except (OSError, ValueError):
            raise RunnerError(f"{slug} has no project VM here ({directory})") from None
        if leased:
            try:
                info = gpu.lease(directory, info, root / "vms")
            except gpu.GpuRefusal as refusal:
                raise RunnerError(f"{slug}: {refusal}") from None
        else:
            info.pop("gpu", None)
        partial = directory / ".vm.json.new"
        partial.write_text(json.dumps(info, indent=1) + "\n")
        partial.replace(directory / "vm.json")
    if leased:
        say(f"{slug}: holds the GPU (IOMMU group {info['gpu']['group']}: {', '.join(info['gpu']['functions'])}) from "
            f"its next start, booting OVMF with its memory pinned (`stop {slug}` then `start {slug}`)")
    else:
        say(f"{slug}: holds no GPU from its next start, and boots as before the lease")
    return info


def create(root: Path, status_dir: Path, slug: str, *, cpus: int, mem_mib: int, disk_gib: int,
           memlock_mib: int | None, board_port: int | None, image: str | None, start: bool,
           forward_ports: list[int] = (), board_ui_users: list[str] = (), report_parent: str = "") -> dict:
    refuse_root()
    owned_status_dir(status_dir)
    try:
        users = lanes.board_ui_users(list(board_ui_users))
    except lanes.LaneRefusal as refusal:
        raise RunnerError(f"{slug}: {refusal}") from None
    if cpus < 1 or mem_mib < 1024 or disk_gib < 8:
        raise RunnerError("a project VM needs at least 1 CPU, 1024 MiB of memory and 8 GiB of disk")
    if not os.access(KVM_DEVICE, os.R_OK | os.W_OK):
        raise RunnerError(f"{KVM_DEVICE} is not usable by this account")
    directory = vm_dir(root, slug)
    for socket_path in (directory / "qmp.sock", directory / "passt.sock", directory / reports.SOCKET_NAME,
                        *lane_sockets(directory, users)):
        if len(os.fsencode(str(socket_path))) > SOCKET_PATH_MAX:
            raise RunnerError(f"{slug}: its socket would be {socket_path}, over {SOCKET_PATH_MAX} bytes")
    if directory.exists() or unit_path(root, slug).exists():
        raise RunnerError(f"{slug} already has a project VM ({directory}): `remove` it first, or use another slug")
    port = allocated_board_port(slug) if board_port is None else board_port
    used = ports_in_use(root)
    if port in used:
        raise RunnerError(f"{slug}: board port {port} is already another project VM's")
    extra = list(forward_ports)
    for other in extra:
        if not 1 <= other <= 65535 or other == port or extra.count(other) > 1 or other in used:
            raise RunnerError(f"{slug}: --forward-port {other} is not a port of its own (1-65535, not the board's "
                              f"{port}, not given twice, not another project VM's)")
    taken = host_ports.collision(slug, port, extra, host_ports.host_board_ports())  # SYRD-919
    if taken:
        raise RunnerError(f"{slug}: {taken}; a VM forwarding it could take that board's port at boot")
    parent = report_parent_record(slug, report_parent, {"slug": slug, "board_port": port, "forward_ports": extra}) \
        if report_parent else {}
    backing = Path(image).resolve() if image else fetch_image(root)
    if not backing.is_file():
        raise RunnerError(f"no image at {backing}")
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.parent.chmod(0o700)
    directory.mkdir(mode=0o700)  # atomically ours
    try:
        for key, comment in (("key", f"switchyard-project-vm-{slug}"),
                             (supervisor.HOST_KEY, f"switchyard-project-vm-{slug}-host")):
            tool(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(directory / key)],
                 f"{slug}: making its ssh keys")
        pin_host_key(directory, slug)
        seed_iso(directory, slug)
        # A disk of its own, not an overlay: the VM keeps it for as long as the project lives in it, whatever
        # becomes of the downloaded image.
        tool(["qemu-img", "convert", "-q", "-O", "qcow2", str(backing), str(directory / "disk.qcow2")],
             f"{slug}: copying {backing} to its disk")
        tool(["qemu-img", "resize", "-q", str(directory / "disk.qcow2"), f"{disk_gib}G"], f"{slug}: sizing its disk")
        info = {"slug": slug, "cpus": cpus, "mem_mib": mem_mib, "disk_gib": disk_gib,
                "memlock_mib": mem_mib + 1024 if memlock_mib is None else memlock_mib,
                "board_port": port, "forward_ports": extra, "ssh_port": free_port(used | {port, *extra}),
                "board_ui_users": users,
                **({"report_parent": parent} if parent else {}),
                "image": str(backing),
                "image_sha256": file_sha256(backing), "created_at": time.time()}
        (directory / "vm.json").write_text(json.dumps(info, indent=1) + "\n")
        unit = unit_path(root, slug)
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(unit_text(root, status_dir, info))
        status.write(status_dir, slug, {"slug": slug, "state": "stopped", "board_port": port,
                                        "ssh_port": info["ssh_port"], "cpus": cpus, "mem_mib": mem_mib,
                                        "last_start": 0, "last_stop": {}})
        systemctl("daemon-reload")
        systemctl("enable", unit_name(slug))
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        unit_path(root, slug).unlink(missing_ok=True)
        status.record_path(status_dir, slug).unlink(missing_ok=True)
        raise
    say(f"{slug}: made ({cpus} vCPUs, {mem_mib} MiB, {disk_gib} GiB disk; board 127.0.0.1:{port}, ssh "
        f"127.0.0.1:{info['ssh_port']}); {unit_name(slug)} is enabled, so it starts at boot")
    if start:
        start_vm(root, slug)
    return info


# --- start, stop, remove, ssh ------------------------------------------------------------------------------------


def unit_state(slug: str) -> str:
    """The systemd user unit state string for `slug` (e.g. active, inactive, failed)."""
    return (systemctl("is-active", unit_name(slug), check=False).stdout or "").strip()


def unit_active(slug: str) -> bool:
    """Whether this VM's user service is currently active."""
    return systemctl("is-active", "--quiet", unit_name(slug), check=False).returncode == 0


def resize_vm_cmd(
    root: Path,
    status_dir: Path,
    slug: str,
    *,
    mem_gib: int | None = None,
    cpus: int | None = None,
    check_only: bool = False,
    allow_running: bool = False,
) -> dict:
    """Inspect or resize a project VM's memory and CPUs (SYRD-1115)."""
    refuse_root()
    slug = check_slug(slug)
    try:
        return vm_resize.resize_vm(
            root, status_dir, slug, mem_gib=mem_gib, cpus=cpus, check_only=check_only,
            allow_running=allow_running, unit_text_fn=unit_text, unit_path_fn=unit_path,
            memory_max_mib_fn=memory_max_mib, unit_state_fn=unit_state,
            daemon_reload_fn=lambda: systemctl("daemon-reload"),
            status_read_fn=status.read, status_write_fn=status.write, say=say,
        )
    except vm_resize.ResizeRefusal as refusal:
        raise RunnerError(str(refusal)) from None


def enable_vm(slug: str) -> None:
    """Ensure this VM's unit is enabled so a running tenant comes back after a host reboot (SYRD-1028)."""
    if systemctl("is-enabled", "--quiet", unit_name(slug), check=False).returncode != 0:
        systemctl("enable", unit_name(slug))


def disable_vm(slug: str) -> None:
    """Disable this VM's unit so a stopped tenant stays stopped across a host reboot (SYRD-1028)."""
    systemctl("disable", unit_name(slug), check=False)


def start_vm(root: Path, slug: str, *, enable: bool = True) -> None:
    refuse_root()
    directory = vm_dir(root, slug)
    info = read_info(directory)
    # SYRD-919: a host tenant made since `create` may hold one of its ports now.
    taken = host_ports.collision(slug, int(info["board_port"]), [int(p) for p in info.get("forward_ports", [])],
                                 host_ports.host_board_ports())
    if taken:
        raise RunnerError(f"{slug}: not started: {taken}. `remove` it and `create` it again with other ports")
    # SYRD-1028: fail clearly (naming the card's current driver) before starting or enabling the unit if the
    # leased GPU is on loan to the host or otherwise unready. Skip when the unit is already active so its own
    # passt stream-port sockets do not trip squatted().
    if info.get("gpu") and not unit_active(slug):
        gpu_problem = gpu.readiness(directory, info)
        if gpu_problem:
            raise RunnerError(f"{slug}: not started: {gpu_problem}")
    systemctl("start", unit_name(slug))
    if enable:
        systemctl("enable", unit_name(slug))
    say(f"{slug}: started ({unit_name(slug)}); `status {slug}` shows when its board answers")


def stop_vm(root: Path, slug: str, *, disable: bool = True) -> None:
    """Stop the service: the supervisor asks the guest to power off, and waits for it."""
    refuse_root()
    read_info(vm_dir(root, slug))
    systemctl("stop", unit_name(slug))
    if disable:
        disable_vm(slug)
    say(f"{slug}: stopped" + (" (disabled at boot)" if disable else ""))


def remove(root: Path, status_dir: Path, slug: str, *, confirm: str) -> None:
    refuse_root()
    directory = vm_dir(root, slug)
    read_info(directory)
    if confirm != slug:
        raise RunnerError(f"remove deletes {slug}'s disk: say --confirm {slug}")
    if systemctl("is-active", "--quiet", unit_name(slug), check=False).returncode == 0:
        raise RunnerError(f"{slug} is running: `stop {slug}` first")
    systemctl("disable", unit_name(slug), check=False)
    unit_path(root, slug).unlink(missing_ok=True)
    systemctl("daemon-reload")
    shutil.rmtree(directory)
    status.record_path(status_dir, slug).unlink(missing_ok=True)
    say(f"{slug}: removed (its disk, keys and unit)")


def ssh_vm(root: Path, slug: str, words: list[str]) -> int:
    """A shell in the guest as its admin, or `words` run there. `--` ends ssh's options before the destination:
    OpenSSH reads options again after it otherwise, and shlex.join leaves `-oProxyCommand=...` bare, which would run
    on the host as this account -- reachable by the User through `pane SLUG shell` (SYRD-1005)."""
    refuse_root()
    directory = vm_dir(root, slug)
    info = read_info(directory)
    argv = ["ssh", *supervisor.ssh_options(directory, slug), "-o", "ObscureKeystrokeTiming=no",
            *(["-t"] if sys.stdin.isatty() else []), "-p", str(info["ssh_port"]), "--",
            f"{supervisor.GUEST_USER}@127.0.0.1", *([shlex.join(words)] if words else [])]
    return subprocess.run(argv).returncode


def run_release_notice(root: Path, slug: str, action: str, *, commit: str = "", stdin=None) -> int:
    """`release-notice SLUG inspect [--commit SHA] | tell`: VM-account-only bridge for host release_notice.py."""
    refuse_root()
    directory = vm_dir(root, check_slug(slug))
    info = read_info(directory)
    try:
        if action == "inspect":
            result = vm_release.inspect_in_guest(directory, info, commit)
        elif action == "tell":
            raw = (stdin or sys.stdin).read(65536)
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise vm_release.VmReleaseError("tell payload must be a JSON object")
            outcome = vm_release.tell_in_guest(directory, info, str(data.get("new") or ""),
                                               str(data.get("current") or ""),
                                               data.get("message") if isinstance(data.get("message"), str) else "")
            result = {"outcome": outcome}
        else:
            raise vm_release.VmReleaseError(f"unknown release-notice action {action!r}")
    except (vm_release.VmReleaseError, ValueError) as exc:
        print(f"switchyard-project-vm: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


# --- status ------------------------------------------------------------------------------------------------------


def show_status(status_dir: Path, slug: str | None, *, as_json: bool) -> int:
    names = [check_slug(slug)] if slug else status.slugs(status_dir)
    shown = []
    for name in names:
        record = status.read(status_dir, name)
        shown.append({"slug": name, "record": record, "verdict": status.judge(record)})
    if as_json:
        print(json.dumps(shown, indent=1, sort_keys=True))
    elif not shown:
        print(f"no project VMs recorded in {status_dir}")
    else:
        print("\n".join(status.describe(item["record"] or {"slug": item["slug"]}, item["verdict"]) for item in shown))
    return 0 if all(item["record"] for item in shown) else 1


# --- the command -------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="switchyard-project-vm", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-dir", help="where the VMs' disks and keys live (default: this account's home)")
    parser.add_argument("--status-dir", default=str(status.DEFAULT_STATUS_DIR),
                        help="the host-side status records (default %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("create", help="make a project VM and enable it to start at boot")
    p.add_argument("slug", help="the project's slug")
    p.add_argument("--cpus", type=int, default=4, help="virtual CPUs, and the cgroup's CPU quota (default 4)")
    p.add_argument("--mem-mib", type=int, default=8192, help="guest memory in MiB (default 8192)")
    p.add_argument("--disk-gib", type=int, default=64, help="the VM's disk in GiB (default 64)")
    p.add_argument("--memlock-mib", type=int, help="RLIMIT_MEMLOCK for qemu in MiB (default: guest memory + 1024)")
    p.add_argument("--board-port", type=int, help="the board's port (default: the launcher's port for the slug)")
    p.add_argument("--image", help="a qcow2 image to copy instead of the verified Arch cloud image")
    p.add_argument("--forward-port", type=int, action="append", default=[], metavar="PORT",
                   help="another guest service to forward from the host's 127.0.0.1 at the same number, as the board "
                        "is (repeatable). Forward only read-only services, e.g. a git daemon without receive-pack: "
                        "every account on the host can reach it")
    p.add_argument("--board-ui-user", action="append", default=[], metavar="ACCOUNT",
                   help="a host account whose connections reach the VM's board as the User, as the same-named guest "
                        "account: its desktop browser's confirmations (repeatable; the board in the VM must name it "
                        "too, with --board-ui-user ACCOUNT=TAILNET_LOGIN)")
    p.add_argument("--report-parent", default="", metavar="PARENT",
                   help="the board on this host its tenant reports to (as `report-parent`; the User mints its "
                        "credential with the host setup's --report-credential SLUG:PARENT)")
    p.add_argument("--start", action="store_true", help="start it now too")
    p = sub.add_parser("board-ui-user", help="set the host accounts a VM's board takes as the User (none clears)")
    p.add_argument("slug")
    p.add_argument("accounts", nargs="*", metavar="ACCOUNT")
    p = sub.add_parser("report-parent", help="the board on this host a VM's tenant files reports to, and gets close "
                                             "notices from (--none: no board)")
    p.add_argument("slug")
    p.add_argument("parent", nargs="?")
    p.add_argument("--none", action="store_true")
    p = sub.add_parser("gpu", help="lease the RTX 4070 to a VM (one at a time), or release it, from its next start")
    p.add_argument("slug")
    p.add_argument("action", choices=("lease", "release"))
    for name, text in (("start", "start a project VM's service"),
                       ("stop", "stop it: the guest is asked to power off first")):
        sub.add_parser(name, help=text).add_argument("slug")
    p = sub.add_parser("status", help="the host-side status records, for any account")
    p.add_argument("slug", nargs="?")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("ssh", help="a shell, or the command after --, in the VM as its admin account")
    p.add_argument("slug")
    p = sub.add_parser("remove", help="delete a stopped project VM: its disk, keys and unit")
    p.add_argument("slug")
    p.add_argument("--confirm", default="", help="the slug again")
    p = sub.add_parser("resize", help="show or change a project VM's memory and CPUs (SYRD-1115)")
    p.add_argument("slug")
    p.add_argument("--mem-gib", type=int, help="guest memory in GiB (>= 1)")
    p.add_argument("--cpus", type=int, help="virtual CPUs (>= 1)")
    p.add_argument("--check-only", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--allow-running", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("fetch-image", help="download and verify the Arch cloud image once")
    p = sub.add_parser("release-notice", help="SLUG inspect [--commit SHA] | SLUG tell: host release-notice bridge "
                                              "(run as the VM account by root's release_notice.py, SYRD-1014)")
    p.add_argument("slug")
    p.add_argument("action", choices=("inspect", "tell"))
    p.add_argument("--commit", default="", help="inspect: check whether the guest board already recorded this commit")
    sub.add_parser("pane", help="SLUG present | SLUG attach SLOT | SLUG image EXT [ROLE] | SLUG start|stop|restart | "
                                "SLUG upgrade|reboot | SLUG install-release COMMIT | SLUG resize [--mem-gib N] "
                                "[--cpus N] | SLUG shell [-- COMMAND...] | SLUG probe (does nothing): "
                                "what the host window's tabs, its Ctrl-V and the host's `switchyard start|stop|restart`, "
                                "`switchyard vm-upgrade|vm-restart|vm-install-release|vm-resize` and `switchyard vm` "
                                "run, through the sudoers rule the host setup's --desktop-user installs "
                                "(SYRD-908, SYRD-910, SYRD-999, SYRD-1009, SYRD-1005, SYRD-1014, SYRD-1115)")
    argv = list(sys.argv[1:] if argv is None else argv)
    words = argv[argv.index("--") + 1:] if "--" in argv else []
    head = argv[:argv.index("--")] if "--" in argv else argv
    at = 0
    while at < len(head) and head[at] in ("--state-dir", "--status-dir"):
        at += 2  # the global options, each with its value; the command is the first word after them
    if head[at:at + 1] == ["pane"]:  # a host window's tab, through root's sudoers rule (SYRD-908): its words alone
        if at and os.environ.get("SUDO_UID"):
            print("switchyard-project-vm: through sudo, a pane takes no options before `pane`", file=sys.stderr)
            return 2
        options = parser.parse_args([*head[:at], "status"])
        refuse_root()
        if len(head) < at + 3:
            print("switchyard-project-vm: pane SLUG present | attach SLOT | image EXT [ROLE] | start | stop | restart "
                  "| upgrade | reboot | install-release COMMIT | resize [--mem-gib N] [--cpus N] | "
                  "shell [-- COMMAND...]", file=sys.stderr)
            return 2
        if head[at + 2:] == ["probe"]:  # SYRD-1135: does nothing; that sudo ran it is what the host asked
            return 0
        directory = vm_dir(state_root(options.state_dir), head[at + 1])
        try:
            info = json.loads((directory / "vm.json").read_text())
        except (OSError, ValueError):
            print(f"switchyard-project-vm: {head[at + 1]} has no project VM here", file=sys.stderr)
            return 2
        # SYRD-1005: `shell` is the runner's own ssh verb, after the pane's caller check; only it takes `-- COMMAND`.
        # SYRD-1009: `reboot` is the runner's own stop and start, their lines on stderr (stdout carries its facts).
        # SYRD-1028: `start`/`present` boot a stopped VM and wait for its board; `stop` powers it off after panes stop.
        slug, root = head[at + 1], state_root(options.state_dir)

        def _quiet(fn, *a, **kw):
            with contextlib.redirect_stdout(sys.stderr):
                return fn(*a, **kw)

        def restart() -> None:
            _quiet(stop_vm, root, slug, disable=False)
            _quiet(start_vm, root, slug, enable=False)

        def _pane_resize(resize_words: list[str]) -> int:
            try:
                mem_gib, cpus, check_only, allow_running = vm_resize.parse_resize_words(resize_words)
            except vm_resize.ResizeRefusal as refusal:
                print(f"switchyard-project-vm: {refusal}", file=sys.stderr)
                return 2
            try:
                resize_vm_cmd(root, Path(options.status_dir), slug, mem_gib=mem_gib, cpus=cpus,
                              check_only=check_only, allow_running=allow_running)
            except SystemExit as stop:
                if isinstance(stop.code, str):
                    print(stop.code, file=sys.stderr)
                    return 1
                return int(stop.code or 1)
            return 0

        return panes.main(directory, info, head[at + 2:], command=words if "--" in argv else None,
                          ssh=lambda command: ssh_vm(root, slug, command), restart=restart,
                          start_vm=lambda: _quiet(start_vm, root, slug),
                          stop_vm=lambda: _quiet(stop_vm, root, slug),
                          enable_vm=lambda: _quiet(enable_vm, slug),
                          disable_vm=lambda: _quiet(disable_vm, slug),
                          unit_active=lambda: unit_active(slug),
                          status=lambda: status.read(Path(options.status_dir), slug),
                          resize=_pane_resize)
    if "_supervise" in head:  # the unit's own command: not for people
        at = head.index("_supervise")
        options = parser.parse_args([*head[:at], "status"])
        refuse_root()
        directory = vm_dir(state_root(options.state_dir), head[at + 1])
        return supervisor.supervise(directory, Path(options.status_dir))
    args = parser.parse_args(head)
    root, status_dir = state_root(args.state_dir), Path(args.status_dir)
    if args.command == "status":
        return show_status(status_dir, args.slug, as_json=args.json)
    refuse_root()
    if args.command == "create":
        create(root, status_dir, check_slug(args.slug), cpus=args.cpus, mem_mib=args.mem_mib,
               disk_gib=args.disk_gib, memlock_mib=args.memlock_mib, board_port=args.board_port, image=args.image,
               start=args.start, forward_ports=args.forward_port, board_ui_users=args.board_ui_user,
               report_parent=args.report_parent)
    elif args.command == "report-parent":
        if bool(args.parent) == args.none:
            raise RunnerError("report-parent SLUG PARENT, or report-parent SLUG --none")
        set_report_parent(root, args.slug, None if args.none else args.parent)
    elif args.command == "gpu":
        set_gpu(root, args.slug, leased=args.action == "lease")
    elif args.command == "board-ui-user":
        set_board_ui_users(root, args.slug, args.accounts)
    elif args.command == "start":
        start_vm(root, args.slug)
    elif args.command == "stop":
        stop_vm(root, args.slug)
    elif args.command == "remove":
        remove(root, status_dir, args.slug, confirm=args.confirm)
    elif args.command == "resize":
        resize_vm_cmd(root, status_dir, args.slug, mem_gib=args.mem_gib, cpus=args.cpus,
                      check_only=args.check_only, allow_running=args.allow_running)
    elif args.command == "ssh":
        return ssh_vm(root, args.slug, words)
    elif args.command == "fetch-image":
        fetch_image(root)
    elif args.command == "release-notice":
        return run_release_notice(root, args.slug, args.action, commit=args.commit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
