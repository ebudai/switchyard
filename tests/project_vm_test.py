#!/usr/bin/env python3
"""SYRD-905: the project VM runner, with stand-ins for qemu, ssh and systemctl (no KVM, no user manager touched).

What a real VM proves (the VM proof in docs/project-vm-runner.md) this suite pins with real processes:
- qemu runs with virtio-balloon free-page reporting, its ssh on the host's 127.0.0.1 only, and the board forwarded
  through ssh at the same port number on both sides, with the guest's seeded host key pinned;
- the limits qemu really runs with, read from `/proc/<qemu>/limits`: RLIMIT_MEMLOCK as the VM records, no real-time
  priority, no negative nice; a memlock above what the account may lock is refused, with the reason, before qemu;
- the unit: started at boot (default.target), SIGTERM to the supervisor alone, a stop timeout longer than the
  guest's power-off wait, the cgroup's memory and CPU limits;
- stopping asks the guest to power off and records how it ended: powered off when asked, not within the wait, or no
  monitor to ask; a guest that powers off by itself is not restarted, a qemu that fails is;
- the status record: rewritten while the VM runs, mode 0644, atomically replaced, with memory, CPU, last start, last
  stop, the board's answer through the forward; a reader believes it only when current, from this boot, and its
  supervisor is alive; a supervisor killed outright takes its qemu;
- `create` makes the disk, keys, pinned known_hosts, seed and unit, enables the unit, and leaves nothing on failure.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))
import project_vm  # noqa: E402
import project_vm_status as status  # noqa: E402
import project_vm_supervisor as supervisor  # noqa: E402

CHECKS = 0
#: Every supervisor a case starts runs in its own session; qemu and the forward share it. After each case nothing
#: of any of them may be left (`main`).
SESSIONS: list[int] = []
MEMLOCK_MIB = 4  # within this account's own hard limit, so the supervisor may set it


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


# --- stand-ins ---------------------------------------------------------------------------------------------------

FAKE_QEMU = r'''
import json, os, signal, socket, sys, threading, time
argv = sys.argv[1:]
qmp = next(argv[i + 1] for i, w in enumerate(argv) if w == "-qmp").split(",")[0].removeprefix("unix:")
log = os.environ["FAKE_LOG"]
def note(text):
    with open(log, "a") as out:
        out.write(text + "\n")
note("qemu " + json.dumps(argv))
if os.environ.get("FAKE_QEMU_EXIT"):
    time.sleep(float(os.environ.get("FAKE_QEMU_AFTER", "1")))
    sys.exit(int(os.environ["FAKE_QEMU_EXIT"]))
def serve():
    server = socket.socket(socket.AF_UNIX)
    server.bind(qmp)
    server.listen(4)
    while True:
        conn, _ = server.accept()
        conn.sendall(b'{"QMP": {}}\n')
        for line in conn.makefile():
            command = json.loads(line)["execute"]
            conn.sendall(b'{"return": {}}\n')
            note("qmp " + command)
            if command == "system_powerdown" and not os.environ.get("FAKE_IGNORE_POWERDOWN"):
                time.sleep(0.3)
                os._exit(0)
        conn.close()
if not os.environ.get("FAKE_NO_QMP"):
    threading.Thread(target=serve, daemon=True).start()
signal.signal(signal.SIGTERM, lambda *_: (note("qemu SIGTERM"), os._exit(143)))
while True:
    time.sleep(0.2)
'''

FAKE_SSH = r'''
import http.server, json, os, signal, socketserver, sys
argv = sys.argv[1:]
log = os.environ["FAKE_LOG"]
def ended(*_):  # a forward ended on purpose; one killed by the parent-death signal (SIGKILL) says nothing
    with open(log, "a") as out:
        out.write("ssh SIGTERM\n")
    os._exit(143)
signal.signal(signal.SIGTERM, ended)
with open(log, "a") as out:
    out.write("ssh " + json.dumps(argv) + "\n")
counter = os.environ.get("FAKE_SSH_COUNTER")
if counter:
    tries = int(open(counter).read() or 0) if os.path.exists(counter) else 0
    open(counter, "w").write(str(tries + 1))
    if tries < int(os.environ.get("FAKE_SSH_FAILS", "0")):
        sys.stderr.write("ssh: connect to host 127.0.0.1 port 2222: Connection refused\n")
        sys.exit(255)
if argv[-4:] == ["sudo", "-n", "bash", "-s"]:  # the guest's side of the lanes (SYRD-907)
    with open(log, "a") as out:
        out.write("guest-setup " + json.dumps(sys.stdin.read()) + "\n")
    sys.exit(int(os.environ.get("FAKE_SETUP_EXIT", "0")))
login = argv[-1]
if login.split("@")[0] in os.environ.get("FAKE_LANE_FAILS", "").split(","):
    sys.stderr.write(login + ": Permission denied (publickey).\n")
    sys.exit(255)
local = next(argv[i + 1] for i, w in enumerate(argv) if w == "-L")
answers = {"/api/build": {"build_id": "fake-build"}, "/api/diagnostics": {"ticket_prefix": "VMP"},
           "/api/whoami": {"login": login}}  # whoami: which lane carried the request, for the routing cases
class Board(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(answers.get(self.path, {})).encode()
        self.send_response(200 if self.path in answers else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_):
        pass
if local.startswith("/"):  # a lane: the board, over the lane's unix socket
    path = local.split(":")[0]
    if os.path.exists(path):
        os.unlink(path)
    class Lane(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
    Lane(path, Board).serve_forever()
host, port = local.split(":")[:2]
http.server.HTTPServer((host, int(port)), Board).serve_forever()
'''

FAKE_SYSTEMCTL = r'''#!/bin/sh
echo "systemctl $*" >>"$FAKE_LOG"
case " $* " in
  *" is-active "*) exit "${FAKE_ACTIVE:-3}" ;;
  *" enable "*) [ -n "$FAKE_ENABLE_FAILS" ] && { echo "Failed to enable unit" >&2; exit 1; } ;;
esac
exit 0
'''

FAKE_PASST = r'''
import json, os, socket, sys, time
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as out:
    out.write("passt " + json.dumps(argv) + "\n")
if os.environ.get("FAKE_PASST_NOSOCK"):
    sys.stderr.write("passt: cannot open the tap device\n")
    sys.exit(1)
server = socket.socket(socket.AF_UNIX)
server.bind(argv[argv.index("--socket") + 1])
server.listen(1)
if os.environ.get("FAKE_PASST_EXIT_WHEN"):  # the case says when the guest's network ends
    while not os.path.exists(os.environ["FAKE_PASST_EXIT_WHEN"]):
        time.sleep(0.1)
    sys.exit(0)
while True:
    time.sleep(0.2)
'''

#: The host as each case's supervisor sees it: a default route through enp9s0 (and a worse one through tailscale0),
#: and resolved's upstream list holding the stub, the tailnet's resolver and a link-local one beside two real ones.
ROUTES = ("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
          "tailscale0\t00000000\t00000000\t0001\t0\t0\t5\t00000000\t0\t0\t0\n"
          "enp9s0\t00000000\t0102A8C0\t0003\t0\t0\t1\t00000000\t0\t0\t0\n"
          "enp9s0\t0002A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n")
RESOLV = ("nameserver 127.0.0.53\nnameserver 100.100.100.100\nnameserver fe80::1%enp9s0\n"
          "nameserver 192.0.2.53\nnameserver 2001:db8::53\nsearch home\n")

#: Runs the real runner's `_supervise`, with a short power-off wait for the cases that wait it out, and the host's
#: routes and resolver files pointed at the case's own.
WRAPPER = r'''
import sys
sys.path.insert(0, {scripts!r})
sys.dont_write_bytecode = True
import project_vm, project_vm_supervisor, tenant_limits
project_vm_supervisor.POWERDOWN_WAIT = {wait}
real_drop = tenant_limits.drop_inherited_scheduling
def drop():  # the effect is tenant_limits_test's; here, that the supervisor drops before qemu inherits
    with open({log!r}, "a") as out:
        out.write("dropped inherited scheduling\n")
    return real_drop()
tenant_limits.drop_inherited_scheduling = drop
project_vm_supervisor.BOARD_PROBE_EVERY = 1.0
from pathlib import Path
project_vm_supervisor.ROUTE_TABLE = Path({routes!r})
project_vm_supervisor.RESOLV_FILES = (Path({resolv!r}),)
raise SystemExit(project_vm.main(sys.argv[1:]))
'''


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Rig:
    """A state dir with one VM as `create` leaves it, a status dir, and the stand-ins on PATH."""

    def __init__(self, tmp: Path, slug: str = "vmp", *, memlock_mib: int = MEMLOCK_MIB, wait: float = 2,
                 routes: str = ROUTES, resolv: str = RESOLV, forward_ports: tuple = (),
                 board_ui_users: list | None = None) -> None:
        self.tmp, self.slug = tmp, slug
        self.state, self.status_dir, self.bin = tmp / "s", tmp / "st", tmp / "bin"
        for path in (self.state, self.status_dir, self.bin):
            path.mkdir()
        self.log = tmp / "log"
        self.log.write_text("")
        self.directory = self.state / "vms" / slug
        self.directory.mkdir(parents=True)
        self.info = {"slug": slug, "cpus": 2, "mem_mib": 2048, "disk_gib": 8, "memlock_mib": memlock_mib,
                     "board_port": free_port(), "ssh_port": free_port(), "image": "none", "created_at": 0,
                     "forward_ports": [free_port() for _ in forward_ports],
                     "board_ui_users": board_ui_users or []}
        (self.directory / "vm.json").write_text(json.dumps(self.info))
        (self.directory / "key.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTheLanesOnly vmp\n")
        (tmp / "route").write_text(routes)
        (tmp / "resolv.conf").write_text(resolv)
        for name, text in (("qemu-system-x86_64", FAKE_QEMU), ("ssh", FAKE_SSH), ("passt", FAKE_PASST)):
            (self.bin / name).write_text(f"#!{sys.executable}\n{text}")
            (self.bin / name).chmod(0o755)
        (self.bin / "systemctl").write_text(FAKE_SYSTEMCTL)
        (self.bin / "systemctl").chmod(0o755)
        self.wrapper = tmp / "wrap.py"
        self.wrapper.write_text(WRAPPER.format(scripts=str(SCRIPTS), wait=wait, log=str(self.log),
                                               routes=str(tmp / "route"), resolv=str(tmp / "resolv.conf")))
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(tmp), "FAKE_LOG": str(self.log),
                    "LANG": "C.UTF-8", "TMPDIR": str(tmp)}

    def supervise(self, **env: str) -> subprocess.Popen:
        process = self._supervise(env)
        SESSIONS.append(process.pid)
        return process

    def _supervise(self, env: dict) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-s", "-B", str(self.wrapper), "--state-dir", str(self.state),
                                 "--status-dir", str(self.status_dir), "_supervise", self.slug],
                                env={**self.env, **env}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)

    def record(self) -> dict:
        return status.read(self.status_dir, self.slug)

    def wait_for(self, predicate, what: str, timeout: float = 30) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            record = self.record()
            if record and predicate(record):
                return record
            time.sleep(0.1)
        raise AssertionError(f"FAILED CHECK: {what} within {timeout}s; record: {self.record()}")

    def lines(self, prefix: str) -> list[str]:
        return [line for line in self.log.read_text().splitlines() if line.startswith(prefix)]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def gone(pid: int, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not alive(pid)


def finish(process: subprocess.Popen, timeout: float = 60) -> tuple[int, str]:
    """The supervisor's end. One that does not end is a failed check, never a crash, and leaves nothing running."""
    try:
        out, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)  # its own session: the supervisor and its qemu and forward
        process.communicate()
        raise AssertionError(f"FAILED CHECK: the supervisor should have ended within {timeout:.0f}s") from None
    return process.returncode, out.decode("utf-8", "replace")


def running(rig: Rig, process: subprocess.Popen) -> dict:
    return rig.wait_for(lambda r: r.get("state") == "running" and r.get("board", {}).get("answers")
                        and r.get("forward", {}).get("state") == "up", "the VM running, its board answering")


# --- what qemu and ssh are asked to do ---------------------------------------------------------------------------


def test_qemu_gives_the_guest_nothing_of_the_host() -> None:
    """Every role is root in the guest (SYRD-906), so a host share would hand that root the host: qemu's argv is an
    allow-list of options, its only disks are the VM's own and the read-only seed, and nothing else crosses over."""
    directory = Path("/v/vms/x")
    argv = supervisor.qemu_argv(directory, {"slug": "x", "cpus": 3, "mem_mib": 6144, "ssh_port": 40022,
                                            "board_port": 21527})
    flags, pairs, i = {"-enable-kvm"}, [], 1
    while i < len(argv):
        option = argv[i]
        check(option.startswith("-"), f"qemu's argv is options and their values only: {argv[i:]}")
        if option in flags:
            pairs.append((option, None))
            i += 1
        else:
            pairs.append((option, argv[i + 1]))
            i += 2
    allowed = {"-enable-kvm", "-cpu", "-smp", "-m", "-name", "-drive", "-netdev", "-device", "-display", "-serial",
               "-qmp"}
    check(argv[0] == "qemu-system-x86_64" and {option for option, _ in pairs} <= allowed,
          f"qemu gets only the options it needs, none that shares anything of the host: {pairs}")
    values = lambda name: [value for option, value in pairs if option == name]  # noqa: E731
    check(values("-drive") == [f"file={directory / 'disk.qcow2'},if=virtio,discard=unmap",
                               f"file={directory / 'seed.iso'},media=cdrom,readonly=on"],
          f"its only disks are the VM's own and the read-only seed: {values('-drive')}")
    check(values("-device") == ["virtio-net-pci,netdev=n0", "virtio-balloon-pci,free-page-reporting=on"],
          f"its only devices are passt's network and the balloon (no 9p, virtiofs or vhost-user): {values('-device')}")
    check(values("-qmp") == [f"unix:{directory / 'qmp.sock'},server=on,wait=off"]
          and values("-serial") == [f"file:{directory / 'serial.log'}"] and values("-display") == ["none"],
          "its only sockets are the QMP monitor and passt's, its serial a file in the VM's directory, no display")
    check(not [w for w in argv if any(word in w for word in ("virtfs", "fsdev", "9p", "vhost-user", "chardev",
                                                              "vfio", "usb-host", "/dev/"))],
          f"no host share, passthrough or host device appears anywhere: {argv}")


def test_qemu_runs_with_free_page_reporting_and_its_network_through_passt() -> None:
    directory = Path("/v/vms/x")
    info = {"slug": "x", "cpus": 3, "mem_mib": 6144, "ssh_port": 40022, "board_port": 21527}
    argv = supervisor.qemu_argv(directory, info)
    devices = [argv[i + 1] for i, w in enumerate(argv) if w == "-device"]
    check("virtio-balloon-pci,free-page-reporting=on" in devices, f"qemu has free-page reporting: {devices}")
    check(argv[argv.index("-smp") + 1] == "3" and argv[argv.index("-m") + 1] == "6144",
          "qemu gets the VM's vCPUs and memory")
    netdevs = [argv[i + 1] for i, w in enumerate(argv) if w == "-netdev"]
    check(netdevs == [f"stream,id=n0,server=off,addr.type=unix,addr.path={directory / 'passt.sock'}"],
          f"the guest's one network is passt's socket, never slirp (which hands it the host's loopback): {netdevs}")
    check(not [w for w in argv if "hostfwd" in w or w.startswith("user,")], "no slirp anywhere in qemu's argv")
    passt = supervisor.passt_argv(directory, info, "enp9s0", ["192.0.2.53", "2001:db8::53"])
    pairs = {passt[i]: passt[i + 1] for i in range(len(passt) - 1) if passt[i].startswith("-")}
    check(pairs.get("--map-host-loopback") == "none", "passt maps nothing to the host's loopback")
    check(pairs.get("--outbound-if4") == "enp9s0" and pairs.get("--outbound-if6") == "enp9s0",
          "every connection passt makes for the guest is bound to the outside interface (no host loopback, no tailnet)")
    check(pairs.get("-t") == "127.0.0.1/40022:22" and passt.count("-t") == 1 and "-u" not in passt,
          "the guest's ssh, and nothing else, is forwarded in, on the host's 127.0.0.1 only")
    check([passt[i + 1] for i, w in enumerate(passt) if w == "--dns"] == ["192.0.2.53", "2001:db8::53"]
          and pairs.get("--socket") == str(directory / "passt.sock") and "--foreground" in passt,
          f"the guest's DNS is the host's upstream servers; passt runs in the foreground at qemu's socket: {passt}")
    check("-enable-kvm" in argv and "-snapshot" not in argv and f"file={directory / 'disk.qcow2'},if=virtio,"
          "discard=unmap" in argv, "the VM's own disk, kept (no snapshot), on KVM")
    forward = supervisor.forward_argv(directory, info)
    check(forward[forward.index("-L") + 1] == f"{directory / 'lane-admin.sock'}:127.0.0.1:21527"
          and "StreamLocalBindMask=0177" in forward,
          "the admin lane carries the board from a socket only the VM account may use to the guest's loopback port")
    for option in ("StrictHostKeyChecking=yes", f"UserKnownHostsFile={directory / 'known_hosts'}",
                   "HostKeyAlias=switchyard-project-vm-x", "ExitOnForwardFailure=yes", "BatchMode=yes",
                   "GlobalKnownHostsFile=/dev/null"):
        check(option in forward, f"the forward's ssh has {option}")
    check(forward[:3] == ["ssh", "-F", "/dev/null"] and forward[-1] == "switchyard-vm@127.0.0.1"
          and forward[forward.index("-p") + 1] == "40022", f"the forward reads no ssh config: {forward}")


def test_the_outside_interface_and_dns_are_chosen_off_the_host() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        route, resolv, other = Path(tmp) / "route", Path(tmp) / "resolv", Path(tmp) / "resolv2"
        saved = supervisor.ROUTE_TABLE, supervisor.RESOLV_FILES
        supervisor.ROUTE_TABLE, supervisor.RESOLV_FILES = route, (resolv, other)
        header = ROUTES.splitlines(True)[0]
        try:
            route.write_text(ROUTES)
            check(supervisor.outbound_interface() == "enp9s0", "the default route with the lowest metric")
            for interface in ("lo", "tailscale0"):
                route.write_text(header + f"{interface}\t00000000\t00000000\t0001\t0\t0\t0\t00000000\t0\t0\t0\n")
                try:
                    supervisor.outbound_interface()
                    check(False, f"a default route through {interface} is refused")
                except supervisor.NetworkRefusal as refusal:
                    check(f"through {interface}" in str(refusal), f"refused, with the reason: {refusal}")
            route.write_text(header + "enp9s0\t0002A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n")
            try:
                supervisor.outbound_interface()
                check(False, "no default route is refused")
            except supervisor.NetworkRefusal as refusal:
                check("no IPv4 default route" in str(refusal), f"no default route: {refusal}")
            resolv.write_text("nameserver 127.0.0.53\n")
            other.write_text("nameserver 198.51.100.1\n")
            check(supervisor.upstream_dns() == ["198.51.100.1"],
                  "a resolver list holding only the stub is passed over for the next one")
            resolv.write_text(RESOLV)
            check(supervisor.upstream_dns() == ["192.0.2.53", "2001:db8::53"], "upstream servers only")
            resolv.write_text("nameserver 127.0.0.53\nnameserver ::1\n")
            other.write_text("nameserver 100.100.100.100\n")
            try:
                supervisor.upstream_dns()
                check(False, "no upstream DNS server is refused")
            except supervisor.NetworkRefusal as refusal:
                check("no upstream DNS server" in str(refusal), f"no upstream DNS: {refusal}")
        finally:
            supervisor.ROUTE_TABLE, supervisor.RESOLV_FILES = saved


def test_no_network_that_keeps_the_guest_off_the_host_means_no_vm() -> None:
    header = ROUTES.splitlines(True)[0]
    cases = (({"routes": header + "tailscale0\t00000000\t00000000\t0001\t0\t0\t0\t00000000\t0\t0\t0\n"}, {},
              "through tailscale0", False),
             ({"resolv": "nameserver 127.0.0.53\n"}, {}, "no upstream DNS server", False),
             ({}, {"FAKE_PASST_NOSOCK": "1"}, "passt, the guest's network, did not start (exit 1): passt: cannot open "
                                              "the tap device", True))
    for options, env, why, passt_ran in cases:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            rig = Rig(Path(tmp), **options)
            code, out = finish(rig.supervise(**env))
            record = rig.record()
            check(code == 1 and record["state"] == "failed" and why in record.get("why", "")
                  and not rig.lines("qemu ") and bool(rig.lines("passt ")) == passt_ran,
                  f"{why}: refused before qemu, with the reason: {record} {out}")


def test_a_lost_network_stops_the_vm_as_a_failure() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp))
        trigger = Path(tmp) / "network-ends"
        process = rig.supervise(FAKE_PASST_EXIT_WHEN=str(trigger))
        qemu = int(running(rig, process)["qemu_pid"])
        trigger.touch()
        code, out = finish(process)
        stop = rig.record()["last_stop"]
        check(code == 1 and rig.record()["state"] == "failed"
              and stop["how"] == "its network (passt) ended with status 0; the guest powered off when asked"
              and "qmp system_powerdown" in rig.log.read_text().splitlines() and gone(qemu),
              f"no network: the guest is asked to power off, and systemd restarts the VM: {stop} {out}")


def test_a_child_whose_supervisor_is_already_gone_never_runs() -> None:
    """The fork/prctl race: a supervisor that dies after forking a child but before the child asked to die with it
    leaves a child no signal will reach. The child checks its parent is still the supervisor, and exits if not."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        marker = Path(tmp) / "ran"
        saved = supervisor.SUPERVISOR
        try:
            supervisor.SUPERVISOR = os.getpid()
            kept = subprocess.run(["/bin/sh", "-c", f"touch {marker}"], preexec_fn=supervisor.die_with_supervisor)
            check(kept.returncode == 0 and marker.exists(), "under its supervisor, the child runs")
            marker.unlink()
            supervisor.SUPERVISOR = 1  # as if the supervisor had died and the child been reparented
            orphan = subprocess.run(["/bin/sh", "-c", f"touch {marker}"], preexec_fn=supervisor.die_with_supervisor)
            check(orphan.returncode == 1 and not marker.exists(), "a child whose supervisor is gone exits before exec")
        finally:
            supervisor.SUPERVISOR = saved

def test_other_read_only_services_are_forwarded_like_the_board() -> None:
    directory = Path("/v/vms/x")
    info = {"slug": "x", "ssh_port": 40022, "board_port": 21527, "forward_ports": [9418, 8080]}
    forward = supervisor.forward_argv(directory, info)
    check([forward[i + 1] for i, w in enumerate(forward) if w == "-L"]
          == [f"{directory / 'lane-admin.sock'}:127.0.0.1:21527", "127.0.0.1:9418:127.0.0.1:9418",
              "127.0.0.1:8080:127.0.0.1:8080"]
          and "-R" not in forward, "each from the host's 127.0.0.1 into the guest's loopback, never the other way")


def test_the_seed_is_no_test_vm_and_pins_its_host_key() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        for key in ("key", supervisor.HOST_KEY):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(directory / key)], check=True)
        config = project_vm.cloud_config(directory, "vmp", (directory / "key.pub").read_text().strip())
        text = json.dumps(config)
        check("switchyard-test-vm" not in text,
              "a project VM never carries the review kit's marker, which lets stand-in CLIs run")
        import vm_placement
        check(config["write_files"] == [{"path": "/etc/switchyard/project-vm.json", "permissions": "0644",
                                         "owner": "root:root", "content": vm_placement.marker_text("vmp")}]
              and json.loads(vm_placement.marker_text("vmp")) == {"schema": "switchyard.project-vm.v1", "slug": "vmp"},
              "the seed writes one file: root's declaration that this is vmp's own VM, so its tenant is root there "
              "(SYRD-906)")
        user = config["users"][0]
        check(user["name"] == "switchyard-vm" and user["sudo"] == "ALL=(ALL) NOPASSWD:ALL" and user["lock_passwd"],
              "the guest's admin account: passwordless sudo, no password (decision 6), only this VM's key")
        check(config["ssh_genkeytypes"] == [] and config["ssh_deletekeys"] is True
              and config["ssh_keys"]["ed25519_public"] == (directory / f"{supervisor.HOST_KEY}.pub").read_text().strip(),
              "the guest answers with the host key made on the host, and no other")
        project_vm.pin_host_key(directory, "vmp")
        pinned = (directory / "known_hosts").read_text().split()
        check(pinned[0] == "switchyard-project-vm-vmp" and pinned[2] == (directory / f"{supervisor.HOST_KEY}.pub")
              .read_text().split()[1], "known_hosts pins that key under the VM's own alias")


def test_the_unit_starts_at_boot_and_stops_through_the_guest() -> None:
    info = {"slug": "vmp", "cpus": 4, "mem_mib": 8192}
    text = project_vm.unit_text(Path("/var/lib/switchyard-vm"), Path("/var/lib/switchyard-vm-status"), info)
    lines = set(text.splitlines())
    check("WantedBy=default.target" in lines, "enabled, it starts with the lingering user manager, at boot")
    check("KillMode=mixed" in lines, "a stop sends SIGTERM to the supervisor alone, never to qemu first")
    timeout = int(next(line for line in lines if line.startswith("TimeoutStopSec=")).split("=")[1])
    check(timeout > supervisor.POWERDOWN_WAIT + 15,
          f"the unit waits longer ({timeout}s) than the guest's power-off wait and qemu's stop after it")
    check("Restart=on-failure" in lines, "a failed qemu is restarted; a guest powered off on purpose is not")
    check(f"MemoryMax={8192 + 1024}M" in lines and "CPUQuota=400%" in lines,
          "the cgroup limits qemu's memory (guest + qemu's own) and CPU (one thread per vCPU)")
    start = next(line for line in lines if line.startswith("ExecStart="))
    check(start.endswith("--state-dir /var/lib/switchyard-vm --status-dir /var/lib/switchyard-vm-status "
                         "_supervise vmp"), f"the unit runs the supervisor for this VM: {start}")
    check(project_vm.memory_max_mib(32768) == 32768 + 4096, "a big guest gets an eighth more for qemu")


def test_the_board_port_is_the_launchers() -> None:
    sys.path.insert(0, str(ROOT))
    from scripts import team_launcher
    for slug in ("pgu", "syrd", "sapi", "ocstab", "mig", "vmp", "a", "x_9", "longer_slug_name_0123456789"):
        check(project_vm.allocated_board_port(slug) == team_launcher._allocated_board_port(slug),
              f"{slug}: the VM forwards the port the launcher gives its board")


# --- the supervisor ----------------------------------------------------------------------------------------------


def test_a_running_vm_reports_and_stops_when_the_guest_powers_off() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp))
        process = rig.supervise()
        record = running(rig, process)
        qemu = int(record["qemu_pid"])
        check(qemu and alive(qemu) and rig.lines("qemu "), "qemu runs under the supervisor")
        check(record["board"]["build_id"] == "fake-build" and record["board"]["status"] == 200,
              "the record says the board answers through the forward on the host's 127.0.0.1")
        check(record["boot_id"] == status.boot_id() and record["supervisor_pid"] == process.pid
              and abs(record["last_start"] - time.time()) < 60, "the record carries this boot, its supervisor, the start")
        mode = os.stat(status.record_path(rig.status_dir, rig.slug)).st_mode & 0o777
        check(mode == 0o644, f"any account may read the record (mode {oct(mode)})")
        check(not [p for p in rig.status_dir.iterdir() if p.name.startswith(".")],
              "records are replaced atomically: no partial file is left beside them")
        check(record["memory"]["guest_mib"] == 2048 and isinstance(record["memory"]["rss_mib"], int)
              and record["cpu"]["cpus"] == 2, f"memory and CPU are reported: {record['memory']} {record['cpu']}")
        check(record["cgroup"].get("memory.max") and record["cgroup"].get("cpu.max"),
              f"the cgroup limits qemu runs under are reported: {record['cgroup']}")
        # The limits, read where they really are: /proc/<qemu>/limits.
        limits = supervisor.proc_limits(qemu)
        check(limits.get("Max locked memory") == [str(MEMLOCK_MIB << 20)] * 2,
              f"qemu runs with RLIMIT_MEMLOCK as the VM records: {limits.get('Max locked memory')}")
        check(limits.get("Max realtime priority") == ["0", "0"] and limits.get("Max nice priority") == ["0", "0"],
              "qemu can claim no real-time priority and no negative nice (SYRD-895)")
        check(record["limits"]["Max locked memory"] == limits["Max locked memory"],
              "the record reports the limits /proc shows, so syrd checks them without root")
        verdict = status.judge(record)
        check(verdict == {"up": True, "state": "running", "why": ""}, f"a reader believes it: {verdict}")
        log = rig.log.read_text().splitlines()
        passt_at = next(i for i, line in enumerate(log) if line.startswith("passt "))
        check(passt_at < next(i for i, line in enumerate(log) if line.startswith("qemu ")),
              "the guest's network is up before qemu starts")
        passt = json.loads(log[passt_at][6:])
        bound = {passt[i]: passt[i + 1] for i in range(len(passt) - 1)}
        check(bound.get("--outbound-if4") == "enp9s0"
              and [passt[i + 1] for i, w in enumerate(passt) if w == "--dns"] == ["192.0.2.53", "2001:db8::53"],
              f"passt is bound to the default route's interface (lowest metric, not tailscale0) with the upstream "
              f"DNS servers (not the stub, the tailnet's or a link-local one): {passt}")
        check(record["network"] == {"via": "passt", "outbound": "enp9s0", "dns": ["192.0.2.53", "2001:db8::53"],
                                    "host_loopback": "none"}, f"the record says how the guest is networked: "
                                                             f"{record.get('network')}")
        forward = [json.loads(line[4:]) for line in rig.lines("ssh ")]
        process.send_signal(signal.SIGTERM)
        code, out = finish(process)
        record = rig.record()
        check(code == 0 and "qmp system_powerdown" in rig.log.read_text().splitlines(),
              f"a stop asks the guest to power off, then ends cleanly: {code} {out}")
        check(record["state"] == "stopped" and record["last_stop"]["how"] == "the guest powered off when asked"
              and record["last_stop"]["clean"] is True and record["qemu_pid"] == 0,
              f"the record says how it stopped: {record['last_stop']}")
        check(not rig.lines("qemu SIGTERM"), "qemu was never signalled: the guest powered off")
        log_lines = rig.log.read_text().splitlines()
        check("ssh SIGTERM" in log_lines and log_lines.index("ssh SIGTERM") < log_lines.index("qmp system_powerdown"),
              "the board's forward is ended on purpose, before the guest is asked to power off")
        log = rig.log.read_text().splitlines()
        check("dropped inherited scheduling" in log and log.index("dropped inherited scheduling")
              < next(i for i, line in enumerate(log) if line.startswith("qemu ")),
              "the supervisor dropped inherited real-time scheduling before it started qemu")
        with socket.socket() as probe:
            check(probe.connect_ex(("127.0.0.1", rig.info["board_port"])) != 0,
                  "the board's forward ended with the VM: nothing listens on its port")
        check(gone(qemu) and not (rig.directory / "qmp.sock").exists(), "qemu has ended, its monitor socket removed")
        check(forward and all(w for w in forward), "the forward ran")
        check(status.judge(record)["up"] is False and record["last_start"] > 0, "stopped: down, last start kept")


def test_a_guest_that_does_not_power_off_is_stopped_after_the_wait() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp), wait=1.5)
        process = rig.supervise(FAKE_IGNORE_POWERDOWN="1")
        qemu = int(running(rig, process)["qemu_pid"])
        process.send_signal(signal.SIGTERM)
        code, out = finish(process)
        stop = rig.record()["last_stop"]
        check(code == 0 and stop["how"] == "stopped: the guest had not powered off 1.5s after it was asked"
              and stop["clean"] is False, f"asked, waited, then stopped, and said so: {stop} {out}")
        check(rig.lines("qemu SIGTERM") and gone(qemu), "qemu was stopped only after the guest's wait")


def test_with_no_monitor_qemu_is_stopped_at_once() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp))
        process = rig.supervise(FAKE_NO_QMP="1")
        running(rig, process)
        process.send_signal(signal.SIGTERM)
        code, _ = finish(process)
        stop = rig.record()["last_stop"]
        check(code == 0 and stop["how"].startswith("stopped at once: its monitor did not answer") and not stop["clean"],
              f"no monitor to ask: stopped at once, and said so: {stop}")


def test_a_guest_powering_off_by_itself_is_not_restarted_a_failed_qemu_is() -> None:
    for exit_code, state, supervisor_code, how in ((0, "stopped", 0, "the guest powered off by itself"),
                                                   (3, "failed", 1, "qemu ended with status 3")):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            rig = Rig(Path(tmp))
            code, out = finish(rig.supervise(FAKE_QEMU_EXIT=str(exit_code), FAKE_QEMU_AFTER="2"))
            record = rig.record()
            check(code == supervisor_code and record["state"] == state and record["last_stop"]["how"] == how
                  and record["last_stop"]["qemu_exit"] == exit_code,
                  f"qemu exit {exit_code}: supervisor exit {code} (systemd restarts only on failure), {record}")


def test_a_memlock_the_account_may_not_lock_is_refused_before_qemu() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        import resource
        hard = resource.getrlimit(resource.RLIMIT_MEMLOCK)[1]
        if hard == resource.RLIM_INFINITY:
            return  # nothing above it to ask for on this host
        rig = Rig(Path(tmp), memlock_mib=(hard >> 20) + 64)
        code, out = finish(rig.supervise())
        record = rig.record()
        check(code == 1 and record["state"] == "failed" and "the host setup script grants it" in record["why"]
              and not rig.lines("qemu "), f"refused with the reason, and qemu never started: {record} {out}")


def test_the_forward_is_retried_until_the_guest_answers() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp))
        process = rig.supervise(FAKE_SSH_COUNTER=str(Path(tmp) / "tries"), FAKE_SSH_FAILS="2")
        retrying = rig.wait_for(lambda r: r.get("forward", {}).get("state") == "retrying",
                                "the forward retrying while the guest's ssh refuses")
        check("Connection refused" in retrying["forward"]["error"], f"with ssh's own words: {retrying['forward']}")
        running(rig, process)
        check(len(rig.lines("ssh ")) >= 3, "the forward was started again after each failure")
        process.send_signal(signal.SIGTERM)
        finish(process)


def test_a_killed_supervisor_takes_its_qemu_and_readers_see_it_down() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp))
        process = rig.supervise()
        record = running(rig, process)
        qemu = int(record["qemu_pid"])
        process.kill()
        process.wait()
        check(gone(qemu), "qemu died with its supervisor (PR_SET_PDEATHSIG)")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", rig.info["board_port"])) != 0:
                    break
            time.sleep(0.1)
        with socket.socket() as probe:
            check(probe.connect_ex(("127.0.0.1", rig.info["board_port"])) != 0,
                  "the board's forward died with its supervisor too: nothing keeps the port")
        verdict = status.judge(rig.record())
        check(verdict["up"] is False and verdict["why"] == "its supervisor is no longer running",
              f"the record still says running; a reader is not fooled: {verdict}")


def test_last_start_and_stop_carry_across_a_restart() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp))
        first = rig.supervise()
        running(rig, first)
        first.send_signal(signal.SIGTERM)
        finish(first)
        stopped = rig.record()
        second = rig.supervise()
        record = rig.wait_for(lambda r: r.get("supervisor_pid") == second.pid, "the second run's record")
        check(record["last_stop"] == stopped["last_stop"], "the last stop is kept while the VM runs again")
        check(record["last_start"] >= stopped["last_start"], "and the last start is the new one")
        second.send_signal(signal.SIGTERM)
        finish(second)


# --- reading the record ------------------------------------------------------------------------------------------


def test_a_reader_believes_only_a_current_record() -> None:
    now = time.time()
    base = {"slug": "vmp", "state": "running", "boot_id": "b1", "updated_at": now, "supervisor_pid": 1}
    live = lambda _record: True  # noqa: E731
    check(status.judge(base, now=now, current_boot="b1", alive=live)["up"] is True, "current: up")
    check(status.judge(base, now=now, current_boot="b2", alive=live)
          == {"up": False, "state": "down", "why": "recorded before the host last booted"}, "another boot: down")
    stale = status.judge(base, now=now + status.STALE_AFTER + 1, current_boot="b1", alive=live)
    check(stale["up"] is False and "has not updated it" in stale["why"], f"stale: down ({stale})")
    check(status.judge(base, now=now, current_boot="b1", alive=lambda _r: False)["why"]
          == "its supervisor is no longer running", "dead supervisor: down")
    check(status.judge({**base, "state": "stopped"}, now=now, current_boot="b1", alive=live)
          == {"up": False, "state": "stopped", "why": ""}, "stopped: down, as recorded")
    check(status.judge({}) == {"up": False, "state": "unknown", "why": "no status record"}, "no record: unknown")
    check(status.judge({**base, "state": "starting"}, now=now, current_boot="b1", alive=live)["up"] is False,
          "starting is not up yet")
    check(status.supervisor_alive({"supervisor_pid": os.getpid(), "slug": "vmp"}) is False,
          "a live pid that is not a supervisor of this slug is not taken for one")


def test_status_is_for_any_account_and_says_what_it_read() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp))
        process = rig.supervise()
        running(rig, process)
        shown = subprocess.run([sys.executable, "-s", "-B", str(SCRIPTS / "switchyard-project-vm"), "--status-dir",
                                str(rig.status_dir), "status"], env=rig.env, capture_output=True, text=True)
        as_json = subprocess.run([sys.executable, "-s", "-B", str(SCRIPTS / "switchyard-project-vm"), "--status-dir",
                                  str(rig.status_dir), "status", rig.slug, "--json"], env=rig.env,
                                 capture_output=True, text=True)
        process.send_signal(signal.SIGTERM)
        finish(process)
        check(shown.returncode == 0 and shown.stdout.startswith("vmp: running\n") and "board: 127.0.0.1:" in shown.stdout
              and "answers" in shown.stdout and "last start: " in shown.stdout and "memory: qemu RSS" in shown.stdout,
              f"status, for people: {shown.stdout}{shown.stderr}")
        item = json.loads(as_json.stdout)[0]
        check(item["verdict"]["up"] is True and item["record"]["board_port"] == rig.info["board_port"],
              f"status --json: {as_json.stdout[:400]}")
        after = subprocess.run([sys.executable, "-s", "-B", str(SCRIPTS / "switchyard-project-vm"), "--status-dir",
                                str(rig.status_dir), "status"], env=rig.env, capture_output=True, text=True)
        check("vmp: stopped" in after.stdout and "last stop: " in after.stdout and "when asked" in after.stdout,
              f"after the stop: {after.stdout}")


# --- create, remove ----------------------------------------------------------------------------------------------


#: The real runner, with its KVM device pointed at a file the case chooses, so `create` runs where /dev/kvm is not
#: (a sweep's sandbox) and its refusal where KVM is unusable is pinned.
CREATE_WRAPPER = r'''
import sys
sys.path.insert(0, {scripts!r})
sys.dont_write_bytecode = True
import project_vm
project_vm.KVM_DEVICE = {kvm!r}
raise SystemExit(project_vm.main(sys.argv[1:]))
'''


def runner(rig: Rig, *words: str, kvm: str = "", **env: str) -> subprocess.CompletedProcess:
    runtime = rig.tmp / "run"
    runtime.mkdir(exist_ok=True)
    device = rig.tmp / "kvm"
    device.touch()
    wrapper = rig.tmp / "create_wrap.py"
    wrapper.write_text(CREATE_WRAPPER.format(scripts=str(SCRIPTS), kvm=kvm or str(device)))
    return subprocess.run([sys.executable, "-s", "-B", str(wrapper), "--state-dir",
                           str(rig.state), "--status-dir", str(rig.status_dir), *words],
                          env={**rig.env, "XDG_RUNTIME_DIR": str(runtime), **env}, capture_output=True, text=True)


def tiny_image(tmp: Path) -> Path:
    image = tmp / "base.qcow2"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(image), "64M"], check=True)
    return image


def test_create_makes_a_kept_disk_pinned_keys_and_an_enabled_unit() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp), slug="other")
        image = tiny_image(Path(tmp))
        done = runner(rig, "create", "vmq", "--cpus", "2", "--mem-mib", "3072", "--disk-gib", "9", "--image",
                      str(image))
        check(done.returncode == 0, f"create: {done.stdout}{done.stderr}")
        directory = rig.state / "vms" / "vmq"
        info = json.loads((directory / "vm.json").read_text())
        check(info["board_port"] == project_vm.allocated_board_port("vmq") and info["memlock_mib"] == 3072 + 1024
              and info["ssh_port"] not in (info["board_port"], rig.info["board_port"], rig.info["ssh_port"]),
              f"its ports and memlock: {info}")
        size = json.loads(subprocess.run(["qemu-img", "info", "--output=json", str(directory / "disk.qcow2")],
                                         capture_output=True, text=True, check=True).stdout)
        check(size["virtual-size"] == 9 << 30 and "backing-filename" not in size,
              "a disk of its own at the size asked, backed by nothing (the image may go)")
        check(os.stat(directory).st_mode & 0o777 == 0o700 and os.stat(directory / "key").st_mode & 0o777 == 0o600,
              "its directory and key are the VM account's alone")
        check((directory / "known_hosts").read_text().split()[0] == "switchyard-project-vm-vmq"
              and (directory / "seed.iso").stat().st_size > 0, "the host key is pinned and the seed made")
        unit = rig.state / ".config" / "systemd" / "user" / "switchyard-project-vm-vmq.service"
        check("MemoryMax=4096M" in unit.read_text() and "CPUQuota=200%" in unit.read_text(),
              "the unit carries this VM's limits")
        calls = rig.lines("systemctl ")
        check(calls == ["systemctl --user daemon-reload", "systemctl --user enable switchyard-project-vm-vmq.service"],
              f"the unit is enabled (it starts at boot), not started: {calls}")
        check(status.read(rig.status_dir, "vmq")["state"] == "stopped", "a record exists from the start")
        taken = runner(rig, "create", "vmq", "--image", str(image))
        check(taken.returncode != 0 and "already has a project VM" in taken.stderr, f"one VM per slug: {taken.stderr}")
        extra = runner(rig, "create", "vms", "--image", str(image), "--forward-port", "9418", "--forward-port", "9419")
        extra_info = json.loads((rig.state / "vms" / "vms" / "vm.json").read_text())
        check(extra.returncode == 0 and extra_info["forward_ports"] == [9418, 9419]
              and extra_info["ssh_port"] not in (9418, 9419), f"--forward-port is recorded: {extra.stderr}")
        for words in (("--forward-port", str(project_vm.allocated_board_port("vmt"))), ("--forward-port", "9418"),
                      ("--forward-port", "7", "--forward-port", "7"), ("--forward-port", "70000")):
            bad = runner(rig, "create", "vmt", "--image", str(image), *words)
            check(bad.returncode != 0 and "is not a port of its own" in bad.stderr
                  and not (rig.state / "vms" / "vmt").exists(), f"--forward-port {words} refused: {bad.stderr}")
        clash = runner(rig, "create", "vmr", "--image", str(image), "--board-port", str(info["board_port"]))
        check(clash.returncode != 0 and "already another project VM's" in clash.stderr, f"ports clash: {clash.stderr}")
        # remove: only when asked by name, never while it runs.
        refused = runner(rig, "remove", "vmq")
        check(refused.returncode != 0 and "--confirm vmq" in refused.stderr and directory.exists(),
              f"remove needs the slug again: {refused.stderr}")
        active = runner(rig, "remove", "vmq", "--confirm", "vmq", FAKE_ACTIVE="0")
        check(active.returncode != 0 and "is running" in active.stderr and directory.exists(),
              f"remove refuses a running VM: {active.stderr}")
        removed = runner(rig, "remove", "vmq", "--confirm", "vmq")
        check(removed.returncode == 0 and not directory.exists() and not unit.exists()
              and not status.record_path(rig.status_dir, "vmq").exists(), f"removed: {removed.stderr}")


def test_a_failed_create_leaves_nothing() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp), slug="other")
        image = tiny_image(Path(tmp))
        done = runner(rig, "create", "vmq", "--image", str(image), FAKE_ENABLE_FAILS="1")
        check(done.returncode != 0 and "Failed to enable unit" in done.stderr, f"the failure, in its words: {done.stderr}")
        check(not (rig.state / "vms" / "vmq").exists()
              and not (rig.state / ".config" / "systemd" / "user" / "switchyard-project-vm-vmq.service").exists()
              and not status.record_path(rig.status_dir, "vmq").exists(), "and nothing of it is left")


def test_create_refuses_without_the_host_setup() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = Rig(Path(tmp), slug="other")
        missing = runner(rig, "--status-dir", str(Path(tmp) / "none"), "create", "vmq")
        check(missing.returncode != 0 and "switchyard-project-vm-host-setup first" in missing.stderr,
              f"no status directory: the host setup has not run: {missing.stderr}")
        foreign = runner(rig, "--status-dir", "/usr", "create", "vmq")
        check(foreign.returncode != 0 and "is not this account's" in foreign.stderr,
              f"a status directory of another account's: not the VM account: {foreign.stderr}")
        no_kvm = runner(rig, "create", "vmq", kvm=str(Path(tmp) / "no-kvm"))
        check(no_kvm.returncode != 0 and "no-kvm is not usable by this account" in no_kvm.stderr
              and not (rig.state / "vms" / "vmq").exists(), f"no usable KVM: refused, nothing made: {no_kvm.stderr}")
        for slug in ("Bad", "_x", "a-b", "x" * 41):
            bad = runner(rig, "create", slug)
            check(bad.returncode != 0 and "a project slug is" in bad.stderr, f"{slug!r} refused: {bad.stderr}")
        check(not rig.lines("systemctl "), "nothing reached systemctl")


def test_the_host_setup_refuses_without_root() -> None:
    script = SCRIPTS / "switchyard-project-vm-host-setup"
    if os.geteuid() == 0:
        return
    for words in ([], ["--undo"], ["--account", "vmrunner", "--memlock-gib", "8"]):
        done = subprocess.run(["/bin/bash", str(script), *words], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin"})
        check(done.returncode == 1 and "run it as root" in done.stderr, f"host setup {words}: {done.stderr}")
    # Its options are arguments, read before anything else: pkexec would drop environment variables.
    for words, said in ((["--memlock-gib", "lots"], "--memlock-gib must be a whole number"),
                        (["--account", "Bad Name"], "--account must be a plain account name"),
                        (["--frobnicate"], "unknown argument: --frobnicate"), (["--account"], "--account needs a name")):
        done = subprocess.run(["/bin/bash", str(script), *words], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "MEMLOCK_GIB": "8"})
        check(done.returncode == 1 and said in done.stderr, f"host setup {words}: {done.stderr}")


def leftovers() -> list[int]:
    """The sessions of supervisors this suite started that still hold a process; each is killed."""
    left = []
    for session in SESSIONS:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.killpg(session, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            left.append(session)
            os.killpg(session, signal.SIGKILL)
    SESSIONS.clear()
    return left


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            try:
                case()
            finally:
                left = leftovers()
            check(not left, f"{name} left processes of its VM running (sessions {left}; now killed)")
    print(f"project_vm_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
