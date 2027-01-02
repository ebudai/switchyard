"""One project VM, run for as long as its user service runs (SYRD-905).

`project_vm.py _supervise SLUG` is the ExecStart of the VM account's `switchyard-project-vm-<slug>.service`. It:
- sets the limits qemu runs with before starting it: RLIMIT_MEMLOCK as the VM records (for a later passthrough
  guest, whose memory vfio pins), and no real-time priority or negative nice (SYRD-895). Its cgroup's memory and
  CPU limits are the unit's (`MemoryMax=`, `CPUQuota=`);
- runs qemu with virtio-balloon free-page reporting, so host memory falls back when the guest frees it (SYRD-901
  section 3);
- for the VM holding the GPU lease (`project_vm_gpu`, SYRD-913), boots OVMF on q35 with the card passed through and
  no balloon (vfio pins every page), once the card is checked to be this account's to pass through;
- gives the guest its network through passt, never slirp, so the guest is a machine on the outside network and
  nothing more (decision 6: nothing in the VM reaches the host). Under slirp a guest reaches the host's 127.0.0.1
  as 10.0.2.2, and every board on the host takes a request that says it is local as the User's (Audit, SYRD-905
  round 1). passt maps nothing to the host's loopback (`--map-host-loopback none`), and every connection it makes
  for the guest is bound to the interface of the host's default route (`--outbound-if4/6`), which cannot reach the
  host's loopback or its tailnet addresses either (measured: ENETUNREACH and no answer, where an unbound socket
  reached both). Where that interface has no usable IPv6, passt before 2026_12_23.4f22a85 refuses `--outbound-if6`,
  so the guest is IPv4 only (`--ipv4-only`), never IPv6 unbound (SYRD-980; rule kept for older passt, SYRD-1337). The guest's DNS is the host's upstream servers, since the host's
  own stub is on its loopback. The guest's ssh is passt's inbound forward on the host's 127.0.0.1;
- serves the board's port on the host's 127.0.0.1 at the same number, because the board's UI confirmations require
  `Host: 127.0.0.1:<its own port>` (`ui_delegation._same_origin`), and carries each connection into the guest's own
  loopback (where the board listens) down the lane its host owner picks, so the guest's board still knows root
  (Tailscale Serve) and the User's desktop from anyone else (`project_vm_lanes`, SYRD-907). Each lane is an ssh
  restarted whenever it ends;
- for a VM with a report parent on the host (`report-parent`), carries its reports there and nothing else: a relay on
  a unix socket of its own, reached from the guest's 127.0.0.1:<parent port> through one ssh `-R`, passes a report,
  its follow-up, the board's public identity and the project's closed reports, and refuses every other request; and
  once per start it gives the guest the credential root minted, and its link (`project_vm_reports`, SYRD-909). The
  link ends at its deadline, its whole group, and is retried; and while this host runs a tenant of the VM's slug
  itself, whom the slug-bound credential would speak for too, nothing crosses (SYRD-922);
- every minute, as the guest's admin, removes the images the User handed into the VM once past their 15 minutes
  (`project_vm_attach.sweep_script`, SYRD-923): the guest's listener, the tenant's, cannot;
- every minute, as the guest's admin, asks whether the tenant's Director is stopped (`vm_director_check`) and says so
  in the status record, which the host's phone bridge reads (SYRD-1114);
- rewrites the host-side status record every few seconds (`project_vm_status`);
- on SIGTERM (the unit stopping, at a host shutdown too) asks the guest to power off, waits, and only then stops
  qemu, and records which of the two ended it.

qemu, passt and the board's forward die with the supervisor (PR_SET_PDEATHSIG), and the unit's KillMode=mixed sends
SIGTERM to the supervisor alone, so the guest is always asked first.
"""

from __future__ import annotations

import json
import os
import re
import resource
import shlex
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import project_vm_gpu as gpu
import project_vm_host_ports as host_ports
import project_vm_lanes as lanes
import project_vm_reports as reports
import project_vm_status as status
import tenant_limits
import tenant_placement

GUEST_USER = "switchyard-vm"  # the guest's admin account, made by the VM's first-boot seed
HOST_KEY = "host_ed25519"
#: How long the guest has to power off after it is asked, before qemu is stopped (the unit allows longer).
POWERDOWN_WAIT = 90
BOARD_PROBE_EVERY = 30.0
FORWARD_BACKOFF_MAX = 10.0
#: The guest's link (SYRD-922): one ssh (ConnectTimeout 5), sudo and one short python run there. A hang guard, far
#: past that: a link still running then is ended, its whole group, and tried again as after a failure.
LINK_DEADLINE = 300.0
#: The guest's side of the lanes (SYRD-948): one ssh as the admin, then accounts, keys and an sshd reload as root, in
#: seconds. The same hang guard: a setup still running then is ended, its whole group, and tried again as after a
#: failure, in 30 s.
SETUP_DEADLINE = 300.0
#: How often the supervisor asks whether this host runs a tenant of the VM's slug itself.
HOST_COPY_EVERY = 5.0
#: How often the guest's handed-over images past their 15 minutes are removed (SYRD-923): the guest's listener runs as
#: the tenant and cannot, and a host's access service does it every few seconds. Each sweep is one ssh as the admin.
PASTE_SWEEP_EVERY = 60.0
#: How often the guest is asked whether its Director is stopped (SYRD-1114), one ssh as the admin each; also the hang
#: guard on one such check.
DIRECTOR_CHECK_EVERY = 60.0
#: The guest's half of that question, in its own release.
DIRECTOR_CHECK_SCRIPT = "/opt/switchyard/current/scripts/vm_director_check.py"
DIRECTOR_CHECK_SCHEMA = "switchyard.vm-director-check.v1"


def ssh_options(directory: Path, slug: str) -> list[str]:
    """For every ssh to the guest: only this VM's key, and only the host key its seed gave the guest, pinned in its
    own known_hosts. No ssh config is read, so nothing there can loosen these."""
    return ["-F", "/dev/null", "-i", str(directory / "key"), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={directory / 'known_hosts'}",
            "-o", f"HostKeyAlias=switchyard-project-vm-{slug}", "-o", "HostKeyAlgorithms=ssh-ed25519",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]


def qemu_argv(directory: Path, info: dict) -> list[str]:
    return ["qemu-system-x86_64", "-enable-kvm", "-cpu", "host", "-smp", str(info["cpus"]),
            "-m", str(info["mem_mib"]), "-name", f"switchyard-project-vm-{info['slug']}",
            "-drive", f"file={directory / 'disk.qcow2'},if=virtio,discard=unmap",
            # A disk, not a CD, so the first boot cannot miss it: it is on the root disk's own driver (SYRD-1269).
            "-drive", f"file={directory / 'seed.iso'},if=virtio,format=raw,readonly=on",
            "-netdev", f"stream,id=n0,server=off,addr.type=unix,addr.path={directory / 'passt.sock'}",
            "-device", "virtio-net-pci,netdev=n0",
            # Host memory follows the guest's: pages the guest frees go back to the host (SYRD-901 section 3).
            # Not with the GPU: vfio pins every page, so none can go back (project_vm_gpu).
            *([] if info.get("gpu") else ["-device", "virtio-balloon-pci,free-page-reporting=on"]),
            *gpu.qemu_args(directory, info),
            "-display", "none", "-serial", f"file:{directory / 'serial.log'}",
            "-qmp", f"unix:{directory / 'qmp.sock'},server=on,wait=off"]


#: Where the host's default route and upstream DNS servers are read from (tests point them at files of their own).
ROUTE_TABLE = Path("/proc/net/route")
IF_INET6 = Path("/proc/net/if_inet6")
#: if_inet6 flags of an address passt will not use, or that may yet go: deprecated, tentative, failed DAD (SYRD-980).
UNUSABLE_IPV6_FLAGS = 0x20 | 0x40 | 0x08
RESOLV_FILES = (Path("/run/systemd/resolve/resolv.conf"), Path("/etc/resolv.conf"))
#: Interfaces the guest's connections are never bound to: from them the host's own services are in reach.
REFUSED_INTERFACES = ("lo", "tailscale")


class NetworkRefusal(Exception):
    """Why the guest cannot be given a network that keeps it off the host."""


def outbound_interface() -> str:
    """The interface of the host's IPv4 default route (the lowest metric)."""
    routes = []
    try:
        lines = ROUTE_TABLE.read_text().splitlines()[1:]
    except OSError as error:
        raise NetworkRefusal(f"cannot read the host's routes ({error})") from None
    for line in lines:
        fields = line.split()
        if len(fields) >= 8 and fields[1] == "00000000" and fields[7] == "00000000":
            routes.append((int(fields[6]), fields[0]))
    if not routes:
        raise NetworkRefusal("the host has no IPv4 default route, so there is no outside network to give the guest")
    interface = min(routes)[1]
    if interface.startswith(REFUSED_INTERFACES):
        raise NetworkRefusal(f"the host's default route is through {interface}, from which the guest would reach "
                             "the host's own services")
    return interface


def outbound_ipv6(interface: str) -> bool:
    """Whether `interface` has IPv6 that passt will bind the guest's connections to: a global-scope address on it
    that is not deprecated, tentative or failed. Measured (SYRD-980, SYRD-1337): on passt through 2026_12_04.a39d958
    (2026_10_02.cba3570 and 2026_12_04.a39d958), with only a link-local address -- a default route or not -- or a
    deprecated one, `--outbound-if6` exits 1, "External interface not usable". From 2026_12_23.4f22a85, passt starts
    there (printing "No IPv6 nameserver available for NDP/DHCPv6" without an IPv6 nameserver); this rule stays so
    older passt still starts. A file that cannot be read (IPv6 off in the kernel) is no IPv6."""
    try:
        lines = IF_INET6.read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if len(fields) < 6 or fields[5] != interface:
            continue
        try:
            scope, flags = int(fields[3], 16), int(fields[4], 16)
        except ValueError:
            continue
        if scope == 0 and not flags & UNUSABLE_IPV6_FLAGS:
            return True
    return False


def upstream_dns() -> list[str]:
    """The host's upstream DNS servers: never one on its loopback (the stub) or the tailnet's (100.64.0.0/10)."""
    import ipaddress
    for path in RESOLV_FILES:
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        found = []
        for line in lines:
            words = line.split()
            if len(words) >= 2 and words[0] == "nameserver":
                try:
                    address = ipaddress.ip_address(words[1].split("%")[0])
                except ValueError:
                    continue
                if not (address.is_loopback or address.is_link_local
                        or address in ipaddress.ip_network("100.64.0.0/10")):
                    found.append(str(address))
        if found:
            return found[:3]
    raise NetworkRefusal("the host names no upstream DNS server off its loopback "
                         f"({', '.join(map(str, RESOLV_FILES))})")


def guest_dns(dns: list[str], ipv6: bool) -> list[str]:
    """The upstream servers the guest can reach: without IPv6, the IPv4 ones only."""
    return dns if ipv6 else [server for server in dns if ":" not in server]


def passt_argv(directory: Path, info: dict, interface: str, dns: list[str], ipv6: bool) -> list[str]:
    """Every connection bound to `interface`: both families, or IPv4 alone where it has no usable IPv6. Never IPv6
    on and unbound, which would let the guest's IPv6 reach the host's own addresses (SYRD-919, SYRD-980)."""
    families = ["--outbound-if4", interface, "--outbound-if6", interface] if ipv6 else \
        ["--ipv4-only", "--outbound-if4", interface]
    return ["passt", "--foreground", "--quiet", "--socket", str(directory / "passt.sock"),
            "--map-host-loopback", "none", *families,
            *(word for server in dns for word in ("--dns", server)),
            "-t", f"127.0.0.1/{info['ssh_port']}:22", *gpu.stream_args(info)]


def forwarded_ports(info: dict) -> list[int]:
    """The board's port, then any other the VM forwards (`create --forward-port`): each from the host's 127.0.0.1
    into the guest's loopback at the same number. Only into the guest: nothing here gives the guest the host."""
    return [int(info["board_port"]), *(int(p) for p in info.get("forward_ports", []))]


def forward_argv(directory: Path, info: dict) -> list[str]:
    """The admin lane (the board, for anyone the other lanes do not take) and the VM's other forwarded ports."""
    tunnels = [word for port in forwarded_ports(info)[1:] for word in ("-L", f"127.0.0.1:{port}:127.0.0.1:{port}")]
    return ["ssh", *ssh_options(directory, info["slug"]), "-o", "ExitOnForwardFailure=yes", "-N",
            *lanes.lane_tunnel(directory, info, lanes.ADMIN), *tunnels, "-p", str(info["ssh_port"]),
            f"{GUEST_USER}@127.0.0.1"]


def lane_argv(directory: Path, info: dict, lane: str, account: str) -> list[str]:
    """One of the board's other lanes, logged into the guest as `account`: its key there opens the board's port only."""
    return ["ssh", *ssh_options(directory, info["slug"]), "-o", "ExitOnForwardFailure=yes", "-N",
            *lanes.lane_tunnel(directory, info, lane), "-p", str(info["ssh_port"]), f"{account}@127.0.0.1"]


def guest_setup_argv(directory: Path, info: dict) -> list[str]:
    """The guest's side of the lanes, as root through the admin account (`project_vm_lanes.guest_setup_script`)."""
    return ["ssh", *ssh_options(directory, info["slug"]), "-p", str(info["ssh_port"]), f"{GUEST_USER}@127.0.0.1",
            "sudo", "-n", "bash", "-s"]


def reports_argv(directory: Path, info: dict, parent: dict) -> list[str]:
    """The guest's 127.0.0.1:<parent port> to the relay's socket here (`project_vm_reports`): reports, nothing else."""
    return ["ssh", *ssh_options(directory, info["slug"]), "-o", "ExitOnForwardFailure=yes", "-N",
            "-R", f"127.0.0.1:{parent['port']}:{directory / reports.SOCKET_NAME}", "-p", str(info["ssh_port"]),
            f"{GUEST_USER}@127.0.0.1"]


def report_link_argv(directory: Path, info: dict, parent: dict) -> list[str]:
    """The guest's side, as root through the admin account, in the guest's own release; the credential on stdin."""
    command = ["sudo", "-n", "python3", "-I", "-B", reports.LINK_SCRIPT, info["slug"], parent["project"],
               f"http://127.0.0.1:{parent['port']}", parent["ticket_prefix"], parent["name"]]
    return ["ssh", *ssh_options(directory, info["slug"]), "-p", str(info["ssh_port"]), f"{GUEST_USER}@127.0.0.1",
            shlex.join(command)]


def director_check_argv(directory: Path, info: dict) -> list[str]:
    """The guest's answer about its own Director, as root through the admin account, in the guest's own release."""
    command = ["sudo", "-n", "python3", "-I", "-B", DIRECTOR_CHECK_SCRIPT, info["slug"]]
    return ["ssh", *ssh_options(directory, info["slug"]), "-p", str(info["ssh_port"]), f"{GUEST_USER}@127.0.0.1",
            shlex.join(command)]


def stopped_transaction(said: str) -> str | None:
    """The restart a guest's answer says left its Director stopped, '' for none, or None for no such answer. The guest
    is not trusted: only a restart's own transaction id is kept, and the bridge's text is its own."""
    try:
        answer = json.loads(said.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return None
    if not isinstance(answer, dict) or answer.get("schema") != DIRECTOR_CHECK_SCHEMA:
        return None
    stopped = answer.get("stopped")
    return stopped if isinstance(stopped, str) and re.fullmatch(r"[0-9a-f]{32}|", stopped) else None


def qmp(directory: Path, command: str) -> bool:
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(5)
            conn.connect(str(directory / "qmp.sock"))
            conn.recv(4096)
            for message in ({"execute": "qmp_capabilities"}, {"execute": command}):
                conn.sendall(json.dumps(message).encode() + b"\n")
                conn.recv(4096)
        return True
    except OSError:
        return False


# --- what the host sees of qemu ----------------------------------------------------------------------------------


def proc_limits(pid: int) -> dict:
    """`/proc/<pid>/limits` as {name: [soft, hard]}, the limits the process really runs with."""
    found = {}
    try:
        lines = Path(f"/proc/{pid}/limits").read_text().splitlines()[1:]
    except OSError:
        return found
    for line in lines:
        name, values = line[:26].strip(), line[26:].split()
        if name and len(values) >= 2:
            found[name] = values[:2]
    return found


def cgroup_dir(pid: int) -> Path | None:
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return Path("/sys/fs/cgroup") / line[3:].lstrip("/")
    except OSError:
        pass
    return None


def cgroup_values(pid: int) -> dict:
    found = {}
    directory = cgroup_dir(pid)
    for name in ("memory.max", "memory.current", "cpu.max"):
        try:
            found[name] = (directory / name).read_text().strip() if directory else ""
        except OSError:
            found[name] = ""
    return found


def rss_mib(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def cpu_seconds(pid: int) -> float | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def mib(value: str) -> int | str:
    return int(value) // (1 << 20) if value.isdigit() else value


TICKET_PREFIX = re.compile(r"[A-Z][A-Z0-9]{0,15}")


def board_prefix(port: int) -> str:
    """The board's ticket prefix, from its diagnostics (small, unlike /api/board), for the host's readers that find
    the board by this record (`board_identity.vm_board_address`); '' when it does not say one."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/diagnostics", timeout=10) as response:
            body = json.loads(response.read(1 << 20) or b"{}")
    except Exception:  # noqa: BLE001 - no prefix this time; the next probe asks again
        return ""
    prefix = body.get("ticket_prefix") if isinstance(body, dict) else None
    return prefix if isinstance(prefix, str) and TICKET_PREFIX.fullmatch(prefix) else ""


def probe_board(port: int, prefix: str = "") -> dict:
    """The board's cheapest read, through the forward: `GET /api/build`; and its prefix, once, when it first answers."""
    checked = {"checked_at": time.time()}
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/build", timeout=5) as response:
            body = json.loads(response.read(65536) or b"{}")
        return {**checked, "answers": True, "status": response.status, "ticket_prefix": prefix or board_prefix(port),
                "build_id": status.printable(str(body.get("build_id", ""))[:80]) if isinstance(body, dict) else ""}
    except Exception as error:  # noqa: BLE001 - any failure is "does not answer", said in its own words
        # The guest's own words (an HTTP reason phrase) are in it: kept printable (SYRD-919).
        return {**checked, "answers": False, "error": status.printable(f"{type(error).__name__}: {error}"[:200]),
                **({"ticket_prefix": prefix} if prefix else {})}


#: This process, the supervisor: the parent every child it starts must still have once it has asked to die with it.
SUPERVISOR = os.getpid()


def die_with_supervisor() -> None:
    """In a child, before exec: die when the supervisor does. qemu and the board's forward never outlive it, even
    when it is killed outright, so neither keeps the VM or the board's port with nobody tending them."""
    import ctypes
    ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    if os.getppid() != SUPERVISOR:  # it died between the fork and the line above, so no signal will come
        os._exit(1)


def end_process(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class BoundedChild:
    """A short step in the guest, through ssh (SYRD-922): in a process group of its own, its stderr drained while it
    runs (only the last TAIL_BYTES kept, so a flood neither fills the pipe nor grows the supervisor), and ended --
    the whole group -- once its deadline passes."""

    TAIL_BYTES = 4096

    def __init__(self, argv: list[str], *, stdin_data: bytes, deadline: float, answers: bool = False) -> None:
        self.deadline, self.tail, self.said, self.timed_out = deadline, b"", b"", False
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE if answers else subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, preexec_fn=die_with_supervisor, process_group=0)
        self.drain = threading.Thread(target=self._drain, daemon=True)
        self.drain.start()
        #: With `answers`, what it printed, the last TAIL_BYTES of it (`answer`).
        self.listen = threading.Thread(target=self._listen, daemon=True) if answers else None
        if self.listen is not None:
            self.listen.start()
        try:
            self.process.stdin.write(stdin_data)
            self.process.stdin.close()
        except OSError:  # it ended before reading: its exit says why
            pass

    def _drain(self) -> None:
        while chunk := self.process.stderr.read1(65536):
            self.tail = (self.tail + chunk)[-self.TAIL_BYTES:]

    def _listen(self) -> None:
        while chunk := self.process.stdout.read1(65536):
            self.said = (self.said + chunk)[-self.TAIL_BYTES:]

    def answer(self) -> str:
        if self.listen is not None:
            self.listen.join(1)
        return self.said.decode("utf-8", "replace")

    def poll(self, now: float) -> int | None:
        """Its exit status once it has ended; past the deadline, it is ended first (`timed_out`)."""
        code = self.process.poll()
        if code is None and now >= self.deadline:
            self.timed_out = True
            self.end()
            code = self.process.returncode
        return code

    def end(self) -> None:
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except OSError:
            pass
        self.process.wait()

    def last_line(self) -> str:
        self.drain.join(1)
        lines = self.tail.decode("utf-8", "replace").strip().splitlines()
        return lines[-1] if lines else ""


# --- the run -----------------------------------------------------------------------------------------------------


class Supervisor:
    def __init__(self, directory: Path, status_dir: Path) -> None:
        self.directory = directory
        self.status_dir = status_dir
        self.info = json.loads((directory / "vm.json").read_text())
        self.slug = self.info["slug"]
        # SYRD-919: no port a host tenant's board holds is bound here, though the record names it: a VM started at
        # boot could take it before that board starts. `create` and `start` refuse it; a boot does not ask them.
        held = host_ports.host_board_ports()
        self.refused_ports = {port: held[port] for port in self.info.get("forward_ports", []) if port in held}
        self.info["forward_ports"] = [port for port in self.info.get("forward_ports", []) if port not in held]
        owner = held.get(int(self.info["board_port"]))
        self.board_port_owner = owner if owner and owner != self.slug else ""
        previous = status.read(status_dir, self.slug)
        self.record = {"slug": self.slug, "state": "starting", "boot_id": status.boot_id(),
                       "supervisor_pid": os.getpid(), "qemu_pid": 0, "cpus": self.info["cpus"],
                       "mem_mib": self.info["mem_mib"], "board_port": self.info["board_port"],
                       "ssh_port": self.info["ssh_port"], "last_start": previous.get("last_start", 0),
                       "last_stop": previous.get("last_stop", {}), "forward": {"state": "waiting"},
                       "board": {}, "memory": {}, "cpu": {}, "limits": {}, "cgroup": {},
                       **({"refused_ports": {str(port): tenant for port, tenant in self.refused_ports.items()}}
                          if self.refused_ports else {}),
                       **({"gpu": dict(self.info["gpu"])} if self.info.get("gpu") else {})}
        self.stop_signal = 0
        self.qemu: subprocess.Popen | None = None
        self.passt: subprocess.Popen | None = None
        #: {lane: {"process", "started", "next", "failures", "state"}}; the admin lane's state is the record's forward.
        self.tunnels: dict[str, dict] = {}
        self.listener = lanes.Listener(directory, self.info)
        self.listen_next = 0.0
        self.setup: BoundedChild | None = None
        self.setup_next = 0.0
        self.guest_ready = False
        self.parent = reports.parent_of(self.info)
        self.relay = reports.Relay(directory, self.info, self.parent) if self.parent else None
        self.link: BoundedChild | None = None
        self.link_next = 0.0
        self.linked = False
        self.host_copy, self.host_copy_next = False, 0.0
        self.paste_sweep: BoundedChild | None = None
        self.paste_sweep_next = 0.0
        self.director_check: BoundedChild | None = None
        self.director_check_next = 0.0
        self.last_cpu: tuple[float, float] | None = None
        self.next_probe = 0.0

    def write(self) -> None:
        status.write(self.status_dir, self.slug, self.record)

    def asked(self, signum, _frame) -> None:
        self.stop_signal = self.stop_signal or signum

    def set_limits(self) -> str:
        """The limits qemu inherits. Returns why they cannot be set, or ''."""
        tenant_limits.drop_inherited_scheduling()
        memlock = int(self.info["memlock_mib"]) << 20
        try:
            resource.setrlimit(resource.RLIMIT_MEMLOCK, (memlock, memlock))
        except (ValueError, OSError) as error:
            hard = resource.getrlimit(resource.RLIMIT_MEMLOCK)[1]
            granted = "unlimited" if hard == resource.RLIM_INFINITY else f"{hard >> 20} MiB"
            return (f"RLIMIT_MEMLOCK {self.info['memlock_mib']} MiB is above the {granted} this account may lock "
                    f"(the host setup script grants it): {error}")
        return ""

    def start_network(self) -> str:
        """passt, the guest's network, up and listening. Returns why it cannot be, or ''."""
        try:
            interface, dns = outbound_interface(), upstream_dns()
        except NetworkRefusal as refusal:
            return f"no network for the guest: {refusal}"
        # SYRD-980: read at each start, as the interface is, so a host that gains IPv6 gives it at the next.
        ipv6 = outbound_ipv6(interface)
        dns = guest_dns(dns, ipv6)
        if not dns:
            return (f"no network for the guest: {interface} has no usable IPv6, and the host names no IPv4 "
                    "upstream DNS server")
        sock = self.directory / "passt.sock"
        sock.unlink(missing_ok=True)
        self.passt = subprocess.Popen(passt_argv(self.directory, self.info, interface, dns, ipv6),
                                      stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, preexec_fn=die_with_supervisor)
        deadline = time.monotonic() + 15
        while not sock.exists() and self.passt.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if not sock.exists():
            if self.passt.poll() is None:
                self.passt.kill()
            self.passt.wait()
            said = (self.passt.stderr.read() or b"").decode("utf-8", "replace").strip()[-300:]
            return f"passt, the guest's network, did not start (exit {self.passt.returncode}): {said}"
        self.record["network"] = {"via": "passt", "outbound": interface, "ipv6": ipv6, "dns": dns,
                                  "host_loopback": "none"}
        return ""

    def stop_network(self) -> None:
        if self.passt is not None and self.passt.poll() is None:
            self.passt.terminate()
            try:
                self.passt.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.passt.kill()
                self.passt.wait()
        (self.directory / "passt.sock").unlink(missing_ok=True)

    def start_qemu(self) -> None:
        serial = self.directory / "serial.log"
        if serial.exists():
            serial.replace(self.directory / "serial.log.1")
        (self.directory / "qmp.sock").unlink(missing_ok=True)
        self.qemu = subprocess.Popen(qemu_argv(self.directory, self.info), stdin=subprocess.DEVNULL,
                                     preexec_fn=die_with_supervisor)
        now = time.time()
        self.record.update(state="running", qemu_pid=self.qemu.pid, last_start=now)
        print(f"{time.ctime(now)} qemu {self.qemu.pid} started", flush=True)

    def tend_tunnel(self, lane: str, argv: list[str], now: float) -> dict:
        """Keep one lane's ssh running, restarting it with a growing pause while it keeps failing. Returns its state."""
        tunnel = self.tunnels.setdefault(lane, {"process": None, "started": 0.0, "next": 0.0, "failures": 0,
                                                "state": {"state": "waiting"}})
        process = tunnel["process"]
        if process is not None and process.poll() is None:
            if tunnel["state"].get("state") != "up" and now - tunnel["started"] > 5:
                tunnel["state"] = {"state": "up", "since": tunnel["started"]}
            if now - tunnel["started"] > 60:
                tunnel["failures"] = 0
            return tunnel["state"]
        if process is not None:
            error = (process.stderr.read() or b"").decode("utf-8", "replace").strip().splitlines()
            tunnel["failures"] += 1
            pause = min(FORWARD_BACKOFF_MAX, 2.0 ** tunnel["failures"])
            tunnel["state"] = {"state": "retrying", "exit": process.returncode,
                               "error": (error[-1] if error else "")[:200], "retry_in": pause}
            tunnel["process"], tunnel["next"] = None, now + pause
        if now < tunnel["next"]:
            return tunnel["state"]
        tunnel["process"] = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.PIPE, preexec_fn=die_with_supervisor)
        tunnel["started"] = now
        if tunnel["state"].get("state") != "retrying":
            tunnel["state"] = {"state": "starting"}
        return tunnel["state"]

    def tend_setup(self, now: float) -> None:
        """The guest's side of the lanes, once per run, as soon as the admin lane is up; retried while it fails."""
        if self.guest_ready:
            return
        if self.setup is not None:
            # SYRD-948: as the link is (SYRD-922): its stderr drained while it runs, ended with its group at its deadline.
            if self.setup.poll(now) is None:
                return
            code = self.setup.process.returncode
            self.guest_ready = code == 0 and not self.setup.timed_out
            self.record["lanes_setup"] = ({"ok": True, "at": now} if self.guest_ready else
                                          {"ok": False, "error": f"the guest's setup did not finish in "
                                                                 f"{SETUP_DEADLINE:.0f} s; ended, and tried again in 30 s"}
                                          if self.setup.timed_out else
                                          {"ok": False, "exit": code,
                                           "error": status.printable(self.setup.last_line()[:200])})
            self.setup, self.setup_next = None, now + 30
            return
        if now < self.setup_next or self.tunnels.get(lanes.ADMIN, {}).get("state", {}).get("state") != "up":
            return
        try:
            script = lanes.guest_setup_script(self.info, (self.directory / "key.pub").read_text())
        except (OSError, lanes.LaneRefusal) as refusal:
            self.record["lanes_setup"] = {"ok": False, "error": str(refusal)[:200]}
            self.setup_next = now + 30
            return
        self.setup = BoundedChild(guest_setup_argv(self.directory, self.info), stdin_data=script.encode(),
                                  deadline=now + SETUP_DEADLINE)

    def tend_forward(self, now: float) -> None:
        """The host's listener and every lane: the admin lane always, the others once the guest has taken them."""
        if now >= self.listen_next and (tenant_placement.runs_here(self.slug) or self.board_port_owner):
            # The host's own copy of this tenant runs (before a move into the VM, or after one back): the port is its
            # board's, so this VM's listener steps aside (SYRD-912).
            self.listener.close()
            self.listen_next = now + 1
            self.record["listen"] = {"state": "yielded", "error": f"host tenant {self.board_port_owner}'s board has the port"
                                     if self.board_port_owner else f"{self.slug} runs on the host; its board has the port"}
        elif self.listener.server is None and now >= self.listen_next:
            why = self.listener.bind()
            self.listen_next = now + 5
            self.record["listen"] = {"state": "up"} if not why else {"state": "retrying", "error": why[:200]}
        self.record["forward"] = dict(self.tend_tunnel(lanes.ADMIN, forward_argv(self.directory, self.info), now))
        self.tend_setup(now)
        states = {lanes.ADMIN: self.record["forward"].get("state")}
        for lane, account in lanes.lanes(self.info, GUEST_USER).items():
            if lane != lanes.ADMIN and self.guest_ready:
                states[lane] = self.tend_tunnel(lane, lane_argv(self.directory, self.info, lane, account), now)["state"]
        self.record["forward"]["lanes"] = states
        self.record["forward"]["carried"] = {**self.listener.counts, "fallbacks": self.listener.fallbacks}

    def tend_reports(self, now: float) -> None:
        """A report parent's relay, the guest's link to it once per run, and the ssh that carries it (SYRD-909)."""
        if self.relay is None:
            return
        state = self.record.setdefault("reports", {"parent": self.parent["project"], "port": self.parent["port"]})
        if now >= self.host_copy_next:
            self.host_copy, self.host_copy_next = tenant_placement.runs_here(self.slug), now + HOST_COPY_EVERY
        if self.host_copy:
            # SYRD-922: a tenant of this slug runs on the host itself, created after the VM's credential was minted.
            # That credential is an HMAC of the parent's binding key and the slug, so it is the very one the host
            # tenant holds, and the guest keeps its copy whatever is on disk here. This stand-down -- the relay being
            # the guest's only way to the parent -- is what keeps it from crossing; nothing revokes the VM's copy alone.
            self.stand_reports_down()
            state.pop("tunnel", None)
            state.pop("link", None)
            parent = self.parent["project"]
            state["relay"] = {"state": "yielded", "error": (
                f"{self.slug} is a tenant on this host. This VM's report credential is bound to the slug {self.slug}, "
                f"so it is the same credential that tenant holds, valid while {parent}'s binding key is, and the guest "
                f"keeps its copy. Nothing from this VM crosses to {parent}'s board while {self.slug} runs here. No step "
                f"revokes this VM's copy alone: rotating {parent}'s binding key revokes every child's credential, and "
                f"retiring the VM removes its copy.")}
            return
        if self.relay.server is None:
            why = self.relay.bind()
            state["relay"] = {"state": "up"} if not why else {"state": "retrying", "error": why[:200]}
        if not self.guest_ready:
            return
        if self.link is not None and self.link.poll(now) is not None:
            code = self.link.process.returncode
            self.linked = code == 0 and not self.link.timed_out
            state["link"] = ({"ok": True, "at": now} if self.linked else
                             {"ok": False, "error": f"the guest's link did not finish in {LINK_DEADLINE:.0f} s; ended, "
                                                    "and tried again in a minute"} if self.link.timed_out else
                             {"ok": False, "exit": code, "error": status.printable(self.link.last_line()[:200])})
            self.link, self.link_next = None, now + 60
        if not self.linked and self.link is None and now >= self.link_next:
            try:
                token = reports.read_credential(reports.credential_file(self.slug, self.parent["project"]))
            except reports.RelayRefusal as refusal:
                state["link"] = {"ok": False, "error": str(refusal)[:200]}
                self.link_next = now + 60
            else:
                self.link = BoundedChild(report_link_argv(self.directory, self.info, self.parent),
                                         stdin_data=token.encode() + b"\n", deadline=now + LINK_DEADLINE)
        if self.relay.server is not None:
            state["tunnel"] = dict(self.tend_tunnel("reports", reports_argv(self.directory, self.info, self.parent),
                                                    now))
        state["carried"] = dict(self.relay.counts)

    def tend_paste_sweep(self, now: float) -> None:
        """Every minute once the guest is ready, as its admin: the handed-over images past their 15 minutes removed, the
        same sweep each handoff runs first, so the role's "deleted at" is true without another paste (SYRD-923)."""
        if not self.guest_ready:
            return
        if self.paste_sweep is not None:
            if self.paste_sweep.poll(now) is None:
                return
            code = self.paste_sweep.process.returncode
            self.record["paste_sweep"] = (
                {"ok": True, "at": now} if code == 0 and not self.paste_sweep.timed_out else
                {"ok": False, "at": now, "error": f"the sweep did not finish in {PASTE_SWEEP_EVERY:.0f} s; ended"}
                if self.paste_sweep.timed_out else
                {"ok": False, "at": now, "exit": code, "error": status.printable(self.paste_sweep.last_line()[:200])})
            self.paste_sweep = None
        if now >= self.paste_sweep_next:
            import project_vm_attach as attach  # here, not above: it imports this module

            self.paste_sweep_next = now + PASTE_SWEEP_EVERY
            self.paste_sweep = BoundedChild(attach.ssh_argv(self.directory, self.info, attach.sweep_script(self.slug),
                                                            tty=False), stdin_data=b"", deadline=now + PASTE_SWEEP_EVERY)

    def tend_director(self, now: float) -> None:
        """Every minute once the guest is ready, as its admin: whether the tenant's Director is stopped, into the
        status record for the host's phone bridge (SYRD-1114). A check that fails says nothing about the Director, so
        it clears the last answer: a guest whose release predates the check is asked again and reports nothing."""
        if not self.guest_ready:
            return
        if self.director_check is not None:
            if self.director_check.poll(now) is None:
                return
            code, timed_out = self.director_check.process.returncode, self.director_check.timed_out
            stopped = stopped_transaction(self.director_check.answer()) if code == 0 and not timed_out else None
            self.record["director"] = (
                {"ok": True, "at": now, "stopped": stopped} if stopped is not None else
                {"ok": False, "at": now, "error": f"the check did not finish in {DIRECTOR_CHECK_EVERY:.0f} s; ended"}
                if timed_out else
                {"ok": False, "at": now, "exit": code,
                 "error": status.printable(self.director_check.last_line()[:200])})
            self.director_check = None
        if now >= self.director_check_next:
            self.director_check_next = now + DIRECTOR_CHECK_EVERY
            self.director_check = BoundedChild(director_check_argv(self.directory, self.info), stdin_data=b"",
                                               deadline=now + DIRECTOR_CHECK_EVERY, answers=True)

    def stop_reports(self) -> None:
        """The relay closed and the guest's link ended; the next run links again."""
        if self.relay is not None:
            self.relay.close()
        if self.link is not None and self.link.process.poll() is None:
            self.link.end()
        self.link, self.linked = None, False

    def stand_reports_down(self) -> None:
        """As stop_reports, and the -R ssh that carries the relay ended too."""
        self.stop_reports()
        tunnel = self.tunnels.pop("reports", None)
        if tunnel is not None:
            end_process(tunnel["process"])

    def stop_forward(self) -> None:
        self.listener.close()
        self.stop_reports()
        if self.paste_sweep is not None and self.paste_sweep.process.poll() is None:
            self.paste_sweep.end()
        self.paste_sweep = None
        if self.director_check is not None and self.director_check.process.poll() is None:
            self.director_check.end()
        self.director_check = None
        self.record.pop("director", None)  # a VM on its way down says nothing about its Director
        if self.setup is not None and self.setup.process.poll() is None:
            self.setup.end()  # its whole group (SYRD-948)
        for process in [tunnel["process"] for tunnel in self.tunnels.values()]:
            end_process(process)
        self.tunnels, self.setup = {}, None
        for lane in [lanes.ADMIN, lanes.ROOT, *(f"user-{a}" for a in lanes.user_lanes(self.info).values())]:
            lanes.socket_path(self.directory, lane).unlink(missing_ok=True)

    def observe(self, now: float) -> None:
        pid = self.qemu.pid
        seconds = cpu_seconds(pid)
        percent = None
        if seconds is not None and self.last_cpu is not None and now > self.last_cpu[0]:
            percent = round(100 * (seconds - self.last_cpu[1]) / (now - self.last_cpu[0]), 1)
        if seconds is not None:
            self.last_cpu = (now, seconds)
        groups = cgroup_values(pid)
        self.record["memory"] = {"rss_mib": rss_mib(pid), "guest_mib": self.info["mem_mib"],
                                 "cgroup_max_mib": mib(groups["memory.max"]),
                                 "cgroup_current_mib": mib(groups["memory.current"])}
        self.record["cpu"] = {"cpus": self.info["cpus"], "percent": percent,
                              "seconds": round(seconds, 1) if seconds is not None else None}
        self.record["cgroup"] = groups
        self.record["limits"] = {name: values for name, values in proc_limits(pid).items()
                                 if name in ("Max locked memory", "Max realtime priority", "Max nice priority",
                                             "Max address space", "Max cpu time")}
        if now >= self.next_probe:
            self.record["board"] = probe_board(int(self.info["board_port"]),
                                               self.record.get("board", {}).get("ticket_prefix", ""))
            # SYRD-1028: while booting (board not answering yet), re-probe at status.INTERVAL so
            # `switchyard start <vm-tenant>` sees readiness promptly; steady state stays at BOARD_PROBE_EVERY.
            self.next_probe = now + (BOARD_PROBE_EVERY if self.record["board"].get("answers") else status.INTERVAL)

    def power_off(self) -> str:
        """Ask the guest to power off, wait for it, and stop qemu only if it does not. Returns how it ended."""
        self.record["state"] = "stopping"
        self.write()
        self.stop_forward()
        if not qmp(self.directory, "system_powerdown"):
            how = "stopped at once: its monitor did not answer the power-off request"
        else:
            try:
                self.qemu.wait(timeout=POWERDOWN_WAIT)
                return "the guest powered off when asked"
            except subprocess.TimeoutExpired:
                how = f"stopped: the guest had not powered off {POWERDOWN_WAIT}s after it was asked"
        self.qemu.terminate()
        try:
            self.qemu.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.qemu.kill()
            self.qemu.wait()
        return how

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.asked)
        signal.signal(signal.SIGINT, self.asked)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        refusal = self.set_limits() or gpu.readiness(self.directory, self.info) or self.start_network()
        if refusal:
            self.record.update(state="failed", why=refusal)
            self.write()
            print(refusal, flush=True)
            return 1
        self.start_qemu()
        self.write()
        next_write = 0.0
        while self.qemu.poll() is None and not self.stop_signal and self.passt.poll() is None:
            now = time.time()
            self.tend_forward(now)
            self.tend_reports(now)
            self.tend_paste_sweep(now)
            self.tend_director(now)
            if now >= next_write:
                self.observe(now)
                self.write()
                next_write = now + status.INTERVAL
            time.sleep(0.5)
        network_ended = self.passt.poll() is not None and not self.stop_signal
        if self.qemu.poll() is None and network_ended:  # the guest has lost its network: stop it, as a failure
            how = f"its network (passt) ended with status {self.passt.returncode}; {self.power_off()}"
            clean = False
        elif self.qemu.poll() is None:  # asked to stop
            how = self.power_off()
            clean = how.startswith("the guest powered off")
        else:
            self.stop_forward()
            code = self.qemu.returncode
            clean = code == 0
            how = "the guest powered off by itself" if clean else f"qemu ended with status {code}"
        self.stop_network()
        self.record.update(state="stopped" if clean or self.stop_signal else "failed", qemu_pid=0,
                           forward={"state": "down"}, board={},
                           last_stop={"at": time.time(), "how": how, "clean": clean,
                                      "qemu_exit": self.qemu.returncode})
        self.write()
        (self.directory / "qmp.sock").unlink(missing_ok=True)
        print(f"{time.ctime()} {how} (qemu exit {self.qemu.returncode})", flush=True)
        # A guest that powered off, or a stop that was asked for, is not a failure for systemd to restart.
        return 0 if clean or self.stop_signal else 1


def supervise(directory: Path, status_dir: Path) -> int:
    return Supervisor(directory, status_dir).run()
