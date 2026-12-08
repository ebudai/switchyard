#!/usr/bin/env python3
"""SYRD-913: the RTX 4070 lease in the project VM runner (`switchyard-project-vm gpu SLUG lease|release`), over a
fake PCI sysfs, /dev/vfio and firmware, with project_vm_test's stand-ins for qemu, passt and ssh.

Pinned:
- a leased VM's qemu boots OVMF on q35 with the VM's own variable store, and gets both functions behind one PCIe
  root port (the VGA function as function 0, multifunction), and no balloon (vfio pins every page); a VM without the
  lease runs exactly as before;
- the lease goes to at most one VM: a second is refused, naming the holder, until the first releases it;
- a lease is refused, and nothing recorded, while the card is not on vfio-pci (naming the bind script), its group
  device is not this account's to open, its group holds anything else, the VM's memlock does not cover its memory,
  or the firmware is missing;
- the supervisor starts a leased VM with the card, records the lease in the status record, and `status` says so;
  and it refuses, before qemu, a leased VM whose card is no longer the account's to pass through;
- a stream port already held on the host where passt binds it (a listening TCP or bound UDP socket on 127.0.0.1, the
  wildcard, or their IPv6 forms) refuses the leased start before the network, naming the port and its holder; other
  addresses, other states and other ports do not (SYRD-1004);
- a lease waits for the lock another lease or release holds, then sees what that one recorded (SYRD-1004).
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import time
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import project_vm_test as base  # noqa: E402  (its rig, stand-ins and checks)

import project_vm_gpu as gpu  # noqa: E402  (on the path project_vm_test set)
import project_vm_status as status  # noqa: E402
import project_vm_supervisor as supervisor  # noqa: E402

check = base.check
VGA, AUDIO = gpu.FUNCTIONS

GPU_WRAPPER = r'''
import runpy, sys
sys.path.insert(0, {scripts!r})
sys.dont_write_bytecode = True
from pathlib import Path
import project_vm_gpu
project_vm_gpu.DEVICES, project_vm_gpu.VFIO = Path({devices!r}), Path({vfio!r})
project_vm_gpu.OVMF_CODE, project_vm_gpu.OVMF_VARS = Path({code!r}), Path({vars!r})
project_vm_gpu.PROC_NET = Path({net!r})
sys.argv[0] = {inner!r}
runpy.run_path({inner!r}, run_name="__main__")
'''


NET_HEADER = ("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n")
LOOPBACK4, ANY4, OTHER4 = "0100007F", "00000000", "0102000A"  # 127.0.0.1, 0.0.0.0, 10.0.2.1
ANY6, MAPPED_LOOPBACK6, LOOPBACK6 = "0" * 32, "0000000000000000FFFF00000100007F", "00000000000000000000000001000000"


class Host:
    """The card as the bind leaves it: both functions on vfio-pci, alone in group 13, /dev/vfio/13 ours."""

    def __init__(self, tmp: Path) -> None:
        self.devices, self.vfio, self.ovmf = tmp / "devices", tmp / "vfio", tmp / "ovmf"
        members = self.devices / "groups" / "13" / "devices"
        members.mkdir(parents=True)
        (self.devices / "drivers" / "vfio-pci").mkdir(parents=True)
        (self.devices / "drivers" / "nvidia").mkdir(parents=True)
        for function in gpu.FUNCTIONS:
            (self.devices / function).mkdir()
            os.symlink("../groups/13", self.devices / function / "iommu_group")
            os.symlink("../drivers/vfio-pci", self.devices / function / "driver")
            (members / function).touch()
        self.vfio.mkdir()
        (self.vfio / "13").touch()
        (self.vfio / "13").chmod(0o600)
        self.net = tmp / "net"
        self.net.mkdir()
        for name in ("tcp", "tcp6", "udp", "udp6"):
            (self.net / name).write_text(NET_HEADER)
        self.ovmf.mkdir()
        (self.ovmf / "OVMF_CODE.4m.fd").write_bytes(b"code")
        (self.ovmf / "OVMF_VARS.4m.fd").write_bytes(b"pristine variables")

    def socket(self, name: str, address: str, port: int, state: str, uid: int) -> None:
        """A row of /proc/net/NAME: ADDRESS in the kernel's form (32-bit words in host byte order)."""
        with open(self.net / name, "a") as rows:
            rows.write(f"   9: {address}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000 "
                       f"{uid:5d}        0 4242 1 0000000000000000 100 0 0 10 0\n")

    def driver(self, function: str, name: str) -> None:
        link = self.devices / function / "driver"
        link.unlink()
        os.symlink(f"../drivers/{name}", link)

    def wrap(self, rig: base.Rig, inner: Path) -> Path:
        wrapper = rig.tmp / f"gpu_{inner.name}"
        wrapper.write_text(GPU_WRAPPER.format(scripts=str(base.SCRIPTS), devices=str(self.devices),
                                              vfio=str(self.vfio), code=str(self.ovmf / "OVMF_CODE.4m.fd"),
                                              vars=str(self.ovmf / "OVMF_VARS.4m.fd"), net=str(self.net),
                                              inner=str(inner)))
        return wrapper

    def runner(self, rig: base.Rig, *words: str):
        """`switchyard-project-vm WORDS` as the VM account, against this host's card."""
        base.runner(rig, "status")  # writes the runner's own wrapper
        wrapper = self.wrap(rig, rig.tmp / "create_wrap.py")
        import subprocess
        return subprocess.run([sys.executable, "-s", "-B", str(wrapper), "--state-dir", str(rig.state),
                               "--status-dir", str(rig.status_dir), *words],
                              env={**rig.env, "XDG_RUNTIME_DIR": str(rig.tmp / "run")}, capture_output=True,
                              text=True)


def after(argv: list[str], flag: str) -> str:
    """The word after FLAG in ARGV, or '' when FLAG is not there (a missing flag fails a check, not the suite)."""
    return argv[argv.index(flag) + 1] if flag in argv[:-1] else ""


def small(rig: base.Rig, slug: str | None = None) -> dict:
    """A VM whose memlock covers its memory, within this account's own limit (vfio pins every page)."""
    directory = rig.directory if slug is None else rig.state / "vms" / slug
    directory.mkdir(parents=True, exist_ok=True)
    info = {**rig.info, "slug": slug or rig.slug, "mem_mib": base.MEMLOCK_MIB, "memlock_mib": base.MEMLOCK_MIB}
    (directory / "vm.json").write_text(json.dumps(info))
    if directory == rig.directory:
        rig.info = info
    return info


def vm(rig: base.Rig, slug: str | None = None) -> dict:
    return json.loads(((rig.state / "vms" / slug) if slug else rig.directory).joinpath("vm.json").read_text())


def test_a_leased_vm_boots_ovmf_on_q35_with_the_card() -> None:
    directory = Path("/v/vms/x")
    info = {"slug": "x", "cpus": 4, "mem_mib": 8192, "ssh_port": 40022, "board_port": 21527}
    plain = supervisor.qemu_argv(directory, info)
    leased = supervisor.qemu_argv(directory, {**info, "gpu": {"functions": [VGA, AUDIO], "group": "13"}})
    devices = [leased[i + 1] for i, w in enumerate(leased) if w == "-device"]
    drives = [leased[i + 1] for i, w in enumerate(leased) if w == "-drive"]
    check(after(leased, "-machine") == "q35", f"a leased VM runs on q35: {leased}")
    check(f"if=pflash,format=raw,unit=0,readonly=on,file={gpu.OVMF_CODE}" in drives
          and f"if=pflash,format=raw,unit=1,file={directory / gpu.VARS_NAME}" in drives,
          f"it boots OVMF, the code read-only and the variables its own: {drives}")
    check("pcie-root-port,id=gpu-port,chassis=1,bus=pcie.0" in devices
          and f"vfio-pci,host={VGA},bus=gpu-port,addr=00.0,multifunction=on" in devices
          and f"vfio-pci,host={AUDIO},bus=gpu-port,addr=00.1" in devices,
          f"both functions behind one root port, the VGA function as function 0 of one multifunction device: {devices}")
    check(not [d for d in devices if "balloon" in d], f"no balloon: vfio pins every page of the guest: {devices}")
    check("-machine" not in plain and not [w for w in plain if "pflash" in w or "vfio" in w]
          and "virtio-balloon-pci,free-page-reporting=on" in plain,
          f"a VM without the lease runs as before: no q35, no OVMF, no card, its balloon kept: {plain}")
    at = plain.index("virtio-balloon-pci,free-page-reporting=on") - 1
    added = gpu.qemu_args(directory, {**info, "gpu": {"functions": [VGA, AUDIO], "group": "13"}})
    check(leased == plain[:at] + added + plain[at + 2:],
          f"the lease changes nothing else: the balloon gives way to the machine, firmware and card: {leased}")


def test_only_the_leased_vm_streams_and_only_to_the_hosts_loopback() -> None:
    directory = Path("/v/vms/x")
    info = {"slug": "x", "cpus": 4, "mem_mib": 8192, "ssh_port": 40022, "board_port": 21527}
    plain = supervisor.passt_argv(directory, info, "enp9s0", ["192.0.2.53"], False)
    leased = supervisor.passt_argv(directory, {**info, "gpu": {"functions": [VGA, AUDIO], "group": "13"}},
                                   "enp9s0", ["192.0.2.53"], False)
    check(leased == plain + ["-t", "127.0.0.1/47984,47989,47990,48010", "-u", "127.0.0.1/47998-48000"],
          f"the leased VM's passt forwards Sunshine's ports (Moonlight's defaults) from the host's 127.0.0.1, and only "
          f"those: {leased}")
    check([w for w in plain if w in ("-t", "-u")] == ["-t"], f"a VM without the lease forwards its ssh alone: {plain}")
    forwards = [leased[i + 1] for i, w in enumerate(leased) if w in ("-t", "-u")]
    check(all(spec.startswith("127.0.0.1/") for spec in forwards),
          f"every forward is bound to the host's loopback, never every address: {forwards}")


def test_the_lease_goes_to_one_vm_at_a_time() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = base.Rig(Path(tmp))
        host = Host(Path(tmp))
        small(rig)
        small(rig, "other")
        done = host.runner(rig, "gpu", rig.slug, "lease")
        check(done.returncode == 0, f"the lease is taken: {done.stderr}")
        check(vm(rig).get("gpu") == {"functions": [VGA, AUDIO], "group": "13"},
              f"the VM records the card's functions and group: {vm(rig)}")
        variables = rig.directory / gpu.VARS_NAME
        check(variables.read_bytes() == b"pristine variables" and variables.stat().st_mode & 0o777 == 0o600,
              "the VM gets its own copy of the firmware's variable store, 0600")
        check("from its next start" in done.stderr + done.stdout, f"it says from when: {done.stderr}")
        second = host.runner(rig, "gpu", "other", "lease")
        check(second.returncode != 0 and f"leased to {rig.slug}" in second.stderr and not vm(rig, "other").get("gpu"),
              f"a second VM is refused, naming the holder, and records nothing: {second.stderr}")
        again = host.runner(rig, "gpu", rig.slug, "lease")
        check(again.returncode == 0 and vm(rig).get("gpu"), f"the holder may lease again: {again.stderr}")
        variables.write_bytes(b"boot entries the guest wrote")
        released = host.runner(rig, "gpu", rig.slug, "release")
        check(released.returncode == 0 and "gpu" not in vm(rig), f"release clears the lease: {released.stderr}")
        check(variables.read_bytes() == b"boot entries the guest wrote", "the VM's variables are kept for next time")
        moved = host.runner(rig, "gpu", "other", "lease")
        check(moved.returncode == 0 and vm(rig, "other").get("gpu"), f"then the other VM may lease it: {moved.stderr}")
        relet = host.runner(rig, "gpu", rig.slug, "lease")
        check(relet.returncode != 0 and "leased to other" in relet.stderr, f"and the first is refused: {relet.stderr}")
        check(host.runner(rig, "gpu", "other", "release").returncode == 0, "the other VM releases it")
        back = host.runner(rig, "gpu", rig.slug, "lease")
        check(back.returncode == 0 and variables.read_bytes() == b"boot entries the guest wrote",
              f"a VM leasing it again keeps the variables its guest wrote, never a fresh copy: {back.stderr}")


def test_a_lease_is_refused_unless_the_card_is_ours_to_pass_through() -> None:
    def refused(change, expect: str, detail: str) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            rig = base.Rig(Path(tmp))
            host = Host(Path(tmp))
            small(rig)
            change(rig, host)
            before = vm(rig)
            done = host.runner(rig, "gpu", rig.slug, "lease")
            check(done.returncode != 0 and expect in done.stderr, f"{detail}: refused, saying {expect!r}: {done.stderr}")
            check(vm(rig) == before and not (rig.directory / gpu.VARS_NAME).exists(),
                  f"{detail}: nothing recorded, no firmware copied")

    refused(lambda rig, host: host.driver(VGA, "nvidia"), "switchyard-project-vm-gpu-bind and reboots first",
            "the card still on nvidia")
    refused(lambda rig, host: host.driver(AUDIO, "nvidia"), f"{AUDIO} on nvidia", "its audio not on vfio-pci")
    refused(lambda rig, host: (host.devices / VGA / "driver").unlink(), "no driver", "no driver at all")
    refused(lambda rig, host: (host.vfio / "13").unlink(), "/13 is missing", "no group device")
    if os.getuid() != 0:
        refused(lambda rig, host: (host.vfio / "13").chmod(0o400), "not this account's to open",
                "a group device this account cannot open")
    refused(lambda rig, host: (host.devices / "groups" / "13" / "devices" / "0000:00:01.1").touch(),
            "not just the card", "a group holding something else")
    refused(lambda rig, host: (rig.directory / "vm.json").write_text(json.dumps({**rig.info, "memlock_mib": 2})),
            "above its RLIMIT_MEMLOCK", "a memlock below the guest's memory")
    refused(lambda rig, host: (host.ovmf / "OVMF_CODE.4m.fd").unlink(), "edk2-ovmf", "no OVMF")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = base.Rig(Path(tmp))
        done = Host(Path(tmp)).runner(rig, "gpu", "nosuch", "lease")
        check(done.returncode != 0 and "no project VM here" in done.stderr, f"no such VM: {done.stderr}")


def test_the_supervisor_runs_a_leased_vm_with_the_card() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = base.Rig(Path(tmp))
        host = Host(Path(tmp))
        small(rig)
        check(host.runner(rig, "gpu", rig.slug, "lease").returncode == 0, "the lease is taken")
        rig.wrapper = host.wrap(rig, rig.wrapper)
        process = rig.supervise()
        record = base.running(rig, process)
        started = rig.lines("qemu [")
        check(len(started) == 1, f"qemu started once: {started}")
        qemu = json.loads(started[0][5:])
        devices = [qemu[i + 1] for i, w in enumerate(qemu) if w == "-device"]
        check(after(qemu, "-machine") == "q35" and f"vfio-pci,host={VGA},bus=gpu-port,addr=00.0,"
              "multifunction=on" in devices and f"vfio-pci,host={AUDIO},bus=gpu-port,addr=00.1" in devices
              and f"if=pflash,format=raw,unit=1,file={rig.directory / gpu.VARS_NAME}" in qemu,
              f"qemu starts with the card and the VM's own firmware variables: {qemu}")
        passt = json.loads(rig.lines("passt ")[0][6:]) if rig.lines("passt ") else []
        check(passt[-4:] == ["-t", "127.0.0.1/47984,47989,47990,48010", "-u", "127.0.0.1/47998-48000"],
              f"its passt forwards Sunshine's ports from the host's 127.0.0.1: {passt}")
        check(record.get("gpu") == {"functions": [VGA, AUDIO], "group": "13"},
              f"the status record says the VM holds the card: {record}")
        said = status.describe(record, status.judge(record))
        check(f"gpu: IOMMU group 13 ({VGA}, {AUDIO}), passed through, its memory pinned" in said,
              f"and `status` says so: {said}")
        process.send_signal(signal.SIGTERM)
        code, out = base.finish(process)
        check(code == 0, f"it stops as any VM does: {out}")


def test_the_supervisor_refuses_a_lease_whose_card_is_gone_before_qemu() -> None:
    def refused(change, expect: str, detail: str) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            rig = base.Rig(Path(tmp))
            host = Host(Path(tmp))
            small(rig)
            check(host.runner(rig, "gpu", rig.slug, "lease").returncode == 0, "the lease is taken")
            change(rig, host)
            rig.wrapper = host.wrap(rig, rig.wrapper)
            code, out = base.finish(rig.supervise())
            record = rig.record()
            check(code == 1 and record["state"] == "failed" and expect in record.get("why", "")
                  and not rig.lines("qemu ") and not rig.lines("passt "),
                  f"{detail}: refused with the reason, before the network or qemu: {record} {out}")

    refused(lambda rig, host: host.driver(VGA, "nvidia"), "the GPU lease cannot start: the card is not on vfio-pci",
            "the card back on nvidia (an --undo and a reboot)")
    refused(lambda rig, host: (host.vfio / "13").unlink(), "the GPU lease cannot start", "no group device")
    refused(lambda rig, host: (rig.directory / gpu.VARS_NAME).unlink(), "no firmware file", "its variables gone")
    refused(lambda rig, host: (rig.directory / "vm.json").write_text(json.dumps({**vm(rig), "mem_mib": 4096})),
            "vfio pins all 4096 MiB", "memory grown past its memlock")
    refused(lambda rig, host: (rig.directory / "vm.json").write_text(json.dumps(
        {**vm(rig), "gpu": {"functions": [VGA, AUDIO], "group": "14"}})), "the lease names 14",
        "a lease naming another group")


def test_a_squatted_stream_port_refuses_the_leased_start_naming_its_holder() -> None:
    def started(change) -> tuple[int, dict, str]:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            rig = base.Rig(Path(tmp))
            host = Host(Path(tmp))
            small(rig)
            check(host.runner(rig, "gpu", rig.slug, "lease").returncode == 0, "the lease is taken")
            change(host)
            rig.wrapper = host.wrap(rig, rig.wrapper)
            process = rig.supervise()
            if not change.__doc__:
                code, out = base.finish(process)
                return code, rig.record(), out + ("" if not (rig.lines("qemu ") or rig.lines("passt ")) else
                                                  " STARTED: " + " ".join(rig.lines("qemu ") + rig.lines("passt ")))
            record = base.running(rig, process)
            process.send_signal(signal.SIGTERM)
            code, out = base.finish(process)
            return code, record, out

    me = os.getuid()
    for name, address, port, state, shown in (
            ("tcp", LOOPBACK4, 47990, "0A", "127.0.0.1:47990"),
            ("tcp", ANY4, 47984, "0A", "0.0.0.0:47984"),
            ("tcp6", ANY6, 48010, "0A", "[::]:48010"),
            ("tcp6", MAPPED_LOOPBACK6, 47989, "0A", "[::ffff:127.0.0.1]:47989"),
            ("udp", LOOPBACK4, 47999, "07", "127.0.0.1:47999"),
            ("udp6", ANY6, 48000, "07", "[::]:48000")):
        protocol = name.rstrip("6")
        code, record, out = started(lambda host: host.socket(name, address, port, state, me))
        why = record.get("why", "")
        check(code == 1 and record.get("state") == "failed"
              and f"the GPU lease cannot start: Sunshine's stream port {port}/{protocol} is already held on the host, "
                  f"at {shown}, by " in why and f"(uid {me})" in why and " STARTED: " not in out,
              f"a {protocol} socket at {shown} refuses the leased start before the network, naming the port and "
              f"its holder: {record} {out}")

    def harmless(host: Host) -> None:
        """Sockets that do not stop passt binding 127.0.0.1: other addresses, states and ports, and ::1."""
        host.socket("tcp", OTHER4, 47990, "0A", 0)        # another address
        host.socket("tcp", LOOPBACK4, 47990, "01", 0)     # an established connection, not a listener
        host.socket("tcp", LOOPBACK4, 47991, "0A", 0)     # not a stream port
        host.socket("tcp6", LOOPBACK6, 47984, "0A", 0)    # ::1 is not 127.0.0.1
        host.socket("udp", LOOPBACK4, 47984, "07", 0)     # a TCP stream port, over UDP
        host.socket("udp", LOOPBACK4, 48001, "07", 0)     # just past the UDP range

    code, record, out = started(harmless)
    check(code == 0 and record.get("state") == "running" and record.get("gpu"),
          f"sockets that do not clash leave the leased start alone: {record} {out}")


def test_a_lease_waits_for_the_lock_then_sees_what_the_holder_recorded() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = base.Rig(Path(tmp))
        host = Host(Path(tmp))
        small(rig)
        small(rig, "other")
        base.runner(rig, "status")
        wrapper = host.wrap(rig, rig.tmp / "create_wrap.py")
        with open(rig.state / gpu.LOCK_NAME, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            waiting = subprocess.Popen([sys.executable, "-s", "-B", str(wrapper), "--state-dir", str(rig.state),
                                        "--status-dir", str(rig.status_dir), "gpu", "other", "lease"],
                                       env={**rig.env, "XDG_RUNTIME_DIR": str(rig.tmp / "run")},
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(1.5)
            check(waiting.poll() is None and not vm(rig, "other").get("gpu"),
                  "a lease waits while another lease or release holds the lock, recording nothing")
            # What the lock's holder records meanwhile: the card leased to the rig's VM.
            (rig.directory / "vm.json").write_text(json.dumps({**vm(rig), "gpu": {"functions": [VGA, AUDIO],
                                                                                  "group": "13"}}))
        try:
            out, err = waiting.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            waiting.kill()
            out, err = waiting.communicate()
        check(waiting.returncode != 0 and f"leased to {rig.slug}" in err and not vm(rig, "other").get("gpu"),
              f"once the lock is free it sees the holder's lease and is refused, recording nothing: {err}")
        released = host.runner(rig, "gpu", rig.slug, "release")
        check(released.returncode == 0 and (rig.state / gpu.LOCK_NAME).exists(),
              f"release takes the same lock, in the state directory: {released.stderr}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            try:
                case()
            finally:
                left = base.leftovers()
            check(not left, f"{name} left processes of its VM running (sessions {left}; now killed)")
    print(f"project_vm_gpu_test: {base.CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
