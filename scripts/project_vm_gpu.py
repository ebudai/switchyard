"""The RTX 4070 lease (SYRD-913): one project VM at a time runs with the card passed through.

The card is IOMMU group 13: `0000:01:00.0` (VGA) and `0000:01:00.1` (its audio). The User gives it to vfio-pci with
`switchyard-project-vm-gpu-bind` (root, then a reboot), which also gives `/dev/vfio/13` to the VM account alone.
From then on the runner, as that account, leases it:

    switchyard-project-vm gpu SLUG lease      # from the VM's next start
    switchyard-project-vm gpu SLUG release

- **At most one VM holds it.** A lease is refused while another VM of this account records one; the kernel would
  refuse a second qemu the group anyway, but only once the first had it.
- **A leased VM boots OVMF on q35,** with its own copy of the firmware's variable store, and both functions behind
  one PCIe root port, as one multifunction device, as on the host. The Arch cloud image boots either way (GRUB is
  installed for BIOS and EFI), so firmware follows the lease.
- **Its memory is pinned:** vfio pins all of the guest's memory, so the VM's RLIMIT_MEMLOCK must cover it (the VM's
  `memlock_mib`, set by the supervisor, within the account's LimitMEMLOCK from host-setup). Free-page reporting is
  off: pinned pages cannot go back to the host, so the balloon is left out.
- **Streaming on demand** (decision 3): Sunshine in the leased guest, Moonlight on the host's desktop. passt forwards
  Sunshine's ports from the host's 127.0.0.1 only (`stream_args`): TCP 47984, 47989, 47990, 48010 and UDP 47998-48000,
  Moonlight's defaults, so it connects to 127.0.0.1. Any host account reaches them; pairing takes Sunshine's PIN, which
  the User types. Only the VM holding the lease has them, so there is one set.
- **The supervisor checks before qemu starts** (`readiness`): both functions on vfio-pci, the group device present
  and the account's to open, the memlock, the firmware, and that no host socket already holds a stream port where
  passt binds it (SYRD-1004): a listening TCP socket or a bound UDP one on 127.0.0.1, the wildcard address, or their
  IPv6 forms. The refusal names the port and the account holding it (`/proc/net` shows every socket's uid), instead
  of passt failing to bind. A refusal is the VM's status, with the reason, as for every other start refusal.
- **Lease and release hold a lock** (`lease.lock` in the state directory, SYRD-1004) from reading the VM's record to
  writing it, so two VMs leasing at once cannot both record the card: the second waits, then sees the first.
"""

from __future__ import annotations

import ipaddress
import json
import os
import pwd
import shutil
from pathlib import Path

#: The card's two functions, in the order qemu gets them: the VGA function first, as function 0.
FUNCTIONS = ("0000:01:00.0", "0000:01:00.1")
DEVICES = Path("/sys/bus/pci/devices")
PROC_NET = Path("/proc/net")
VFIO = Path("/dev/vfio")
OVMF_CODE = Path("/usr/share/edk2/x64/OVMF_CODE.4m.fd")
OVMF_VARS = Path("/usr/share/edk2/x64/OVMF_VARS.4m.fd")
#: The VM's own copy of the variable store (boot entries persist across starts and leases).
VARS_NAME = "ovmf_vars.fd"
#: In the state directory: held by every lease and release, from reading the records to writing one.
LOCK_NAME = "lease.lock"
BIND_SCRIPT = "switchyard-project-vm-gpu-bind"
#: Sunshine's ports (Moonlight's defaults): HTTPS, HTTP, its web UI, RTSP; then video, control and audio.
STREAM_TCP = (47984, 47989, 47990, 48010)
STREAM_UDP = "47998-48000"
#: The host addresses a socket on which stops passt binding a stream port to 127.0.0.1.
CLASHING = frozenset(ipaddress.ip_address(a) for a in ("127.0.0.1", "0.0.0.0", "::", "::ffff:127.0.0.1"))
LISTEN, UNCONNECTED = "0A", "07"  # /proc/net/tcp's TCP_LISTEN; a bound, unconnected UDP socket


class GpuRefusal(Exception):
    """Why the card cannot be leased, or a leased VM cannot start with it."""


def _link_name(path: Path) -> str:
    try:
        return os.path.basename(os.readlink(path))
    except OSError:
        return ""


def group() -> str:
    """The card's IOMMU group, as both functions say; refuses a card that is not alone in one group."""
    groups = {_link_name(DEVICES / function / "iommu_group") for function in FUNCTIONS}
    if "" in groups:
        raise GpuRefusal(f"the card ({', '.join(FUNCTIONS)}) is not in an IOMMU group here")
    if len(groups) != 1:
        raise GpuRefusal(f"the card's functions are in different IOMMU groups ({', '.join(sorted(groups))})")
    (only,) = groups
    members = sorted(p.name for p in (DEVICES / FUNCTIONS[0] / "iommu_group" / "devices").iterdir())
    if members != sorted(FUNCTIONS):
        raise GpuRefusal(f"IOMMU group {only} holds {members}, not just the card")
    return only


def card_ready() -> str:
    """The card is the VM account's to pass through now: on vfio-pci, its group device openable. Returns the group."""
    held = {function: _link_name(DEVICES / function / "driver") for function in FUNCTIONS}
    wrong = {function: driver or "no driver" for function, driver in held.items() if driver != "vfio-pci"}
    if wrong:
        named = ", ".join(f"{function} on {driver}" for function, driver in wrong.items())
        raise GpuRefusal(f"the card is not on vfio-pci ({named}): the User runs {BIND_SCRIPT} and reboots first")
    number = group()
    device = VFIO / number
    if not device.exists():
        raise GpuRefusal(f"{device} is missing, though the card is on vfio-pci")
    if not os.access(device, os.R_OK | os.W_OK):
        raise GpuRefusal(f"{device} is not this account's to open ({BIND_SCRIPT} gives it to the VM account)")
    return number


def readiness(directory: Path, info: dict) -> str:
    """Why a VM holding the lease cannot start with the card now, or ''. A VM without the lease is always ready."""
    lease = info.get("gpu")
    if not lease:
        return ""
    try:
        number = card_ready()
    except GpuRefusal as refusal:
        return f"the GPU lease cannot start: {refusal}"
    if number != str(lease.get("group")):
        return f"the GPU lease cannot start: the card is in IOMMU group {number} now, the lease names {lease.get('group')}"
    if int(info["memlock_mib"]) < int(info["mem_mib"]):
        return (f"the GPU lease cannot start: vfio pins all {info['mem_mib']} MiB of the guest's memory, above its "
                f"RLIMIT_MEMLOCK of {info['memlock_mib']} MiB")
    for needed in (OVMF_CODE, directory / VARS_NAME):
        if not needed.is_file():
            return f"the GPU lease cannot start: no firmware file {needed}"
    taken = squatted()
    return f"the GPU lease cannot start: {taken}" if taken else ""


def stream_ports() -> list[tuple[str, int]]:
    """Every port passt binds on the host's 127.0.0.1 for the VM holding the lease, as (protocol, port)."""
    low, high = map(int, STREAM_UDP.split("-"))
    return [("tcp", port) for port in STREAM_TCP] + [("udp", port) for port in range(low, high + 1)]


def _address(field: str) -> tuple[ipaddress._BaseAddress, int]:
    """A /proc/net local address ("0100007F:BB80"): the address's 32-bit words are in host byte order."""
    raw, port = field.split(":")
    packed = b"".join(bytes.fromhex(raw[i:i + 8])[::-1] for i in range(0, len(raw), 8))
    return ipaddress.ip_address(packed), int(port, 16)


def _account(uid: int) -> str:
    try:
        return f"{pwd.getpwuid(uid).pw_name} (uid {uid})"
    except KeyError:
        return f"uid {uid}"


def squatted() -> str:
    """The first stream port a host socket already holds where passt binds it, said with its holder; '' when none."""
    wanted = set(stream_ports())
    for protocol, state in (("tcp", LISTEN), ("udp", UNCONNECTED)):
        for name in (protocol, protocol + "6"):
            try:
                rows = (PROC_NET / name).read_text().splitlines()[1:]
            except OSError:
                continue  # no IPv6 here, say
            for row in rows:
                fields = row.split()
                if len(fields) < 8 or fields[3] != state:
                    continue
                address, port = _address(fields[1])
                if (protocol, port) in wanted and address in CLASHING:
                    shown = f"[{address}]" if address.version == 6 else str(address)
                    return (f"Sunshine's stream port {port}/{protocol} is already held on the host, at "
                            f"{shown}:{port}, by {_account(int(fields[7]))}; passt forwards it from 127.0.0.1 for "
                            f"the VM holding the card, so whatever holds it has to let it go")
    return ""


def qemu_args(directory: Path, info: dict) -> list[str]:
    """What a leased VM's qemu adds: q35, OVMF with the VM's own variables, the card behind one root port."""
    lease = info.get("gpu")
    if not lease:
        return []
    vga, audio = lease["functions"]
    return ["-machine", "q35",
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={OVMF_CODE}",
            "-drive", f"if=pflash,format=raw,unit=1,file={directory / VARS_NAME}",
            "-device", "pcie-root-port,id=gpu-port,chassis=1,bus=pcie.0",
            "-device", f"vfio-pci,host={vga},bus=gpu-port,addr=00.0,multifunction=on",
            "-device", f"vfio-pci,host={audio},bus=gpu-port,addr=00.1"]


def stream_args(info: dict) -> list[str]:
    """passt's forwards of Sunshine's ports for the VM holding the lease, from the host's 127.0.0.1 only."""
    if not info.get("gpu"):
        return []
    return ["-t", "127.0.0.1/" + ",".join(map(str, STREAM_TCP)), "-u", f"127.0.0.1/{STREAM_UDP}"]


def holder(vms: Path, *, other_than: str = "") -> str:
    """The VM of this account that records the lease, other than OTHER_THAN; '' when none does."""
    for config in sorted(vms.glob("*/vm.json")):
        try:
            info = json.loads(config.read_text())
        except (OSError, ValueError):
            continue
        if info.get("gpu") and info.get("slug") != other_than:
            return str(info.get("slug") or config.parent.name)
    return ""


def lease(directory: Path, info: dict, vms: Path) -> dict:
    """INFO with the lease recorded; the VM's own firmware variables made. Refuses while another VM holds it, or
    while the card is not this account's to pass through."""
    slug = info["slug"]
    other = holder(vms, other_than=slug)
    if other:
        raise GpuRefusal(f"the card is leased to {other}: `switchyard-project-vm gpu {other} release` first")
    number = card_ready()
    if int(info["memlock_mib"]) < int(info["mem_mib"]):
        raise GpuRefusal(f"vfio pins all {info['mem_mib']} MiB of {slug}'s memory, above its RLIMIT_MEMLOCK of "
                         f"{info['memlock_mib']} MiB (`create` sets it; at least the guest's memory)")
    if not OVMF_CODE.is_file() or not OVMF_VARS.is_file():
        raise GpuRefusal(f"a leased VM boots OVMF, and {OVMF_CODE} or {OVMF_VARS} is missing (edk2-ovmf)")
    variables = directory / VARS_NAME
    if not variables.exists():
        partial = directory / f".{VARS_NAME}.new"
        shutil.copyfile(OVMF_VARS, partial)
        partial.chmod(0o600)
        partial.replace(variables)
    return {**info, "gpu": {"functions": list(FUNCTIONS), "group": number}}
