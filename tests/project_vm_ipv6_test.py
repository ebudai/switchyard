#!/usr/bin/env python3
"""SYRD-980: a project VM's network on a host whose outside interface has no usable IPv6.

passt before `2026_12_23.4f22a85` refuses `--outbound-if6` there ("External interface not usable"), so the VM never
started (from `2026_12_23.4f22a85`, passt accepts it and logs "No IPv6 nameserver available for NDP/DHCPv6" without
an IPv6 nameserver; the rule stays because older passt still needs it, SYRD-1337). The supervisor reads the
interface's IPv6 at each start and runs passt bound to both families where it is usable, and IPv4 only
(`--ipv4-only --outbound-if4`) where it is not: never IPv6 on and unbound, which would reach the host's own addresses
(SYRD-919).
- **The rule:** `outbound_ipv6` against `/proc/net/if_inet6` lines for each case measured with real passt.
- **Real passt:** the supervisor's own rule and argv in a network namespace with a link-local address alone, and in
  one with a global address; the old form refused on passt through `2026_12_04.a39d958` and accepted from
  `2026_12_23.4f22a85`.
- **A supervised start** on project_vm_test's rig (stand-in qemu, ssh and passt) with a link-local address alone:
  the VM runs, passt is IPv4 only and bound, and the record says `ipv6: false`.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import live_boundary  # noqa: E402

live_boundary.isolate()  # the real-passt case maps root in a network namespace: nothing live, here or in a child

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
_spec = importlib.util.spec_from_file_location("project_vm_rig", Path(__file__).with_name("project_vm_test.py"))
rig_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rig_module)
import project_vm_supervisor as supervisor  # noqa: E402

CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def test_the_outside_interface_has_ipv6_only_where_passt_will_bind_it() -> None:
    """passt 2026_10_02.cba3570 and 2026_12_04.a39d958 measured in network namespaces (SYRD-980, SYRD-1337):
    `--outbound-if6` runs with a global or ULA address on the interface, default route or not, and exits 1 with a
    link-local one alone or a deprecated one. From passt 2026_12_23.4f22a85, `--outbound-if6` starts in those cases
    too; the rule stays for older passt."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        inet6 = Path(tmp) / "if_inet6"
        saved = supervisor.IF_INET6
        supervisor.IF_INET6 = inet6
        link_local = "fe800000000000000000000000000010 02 40 20 80   enp9s0\n"
        try:
            for lines, usable, what in (
                    (rig_module.INET6, True, "a global address beside the link-local one"),
                    (rig_module.LINK_LOCAL_ONLY, False, "a link-local address alone (this host)"),
                    (link_local + "fd120000000000000000000000000010 02 40 00 80   enp9s0\n", True, "a ULA"),
                    (link_local + "20010db8000000000000000000000010 02 40 00 a0   enp9s0\n", False, "deprecated"),
                    (link_local + "20010db8000000000000000000000010 02 40 00 c0   enp9s0\n", False, "tentative"),
                    (link_local + "20010db8000000000000000000000010 02 40 00 88   enp9s0\n", False, "failed DAD"),
                    (link_local + "20010db8000000000000000000000010 03 40 00 80  enp9s0x\n", False,
                     "a global address on an interface whose name begins the same"),
                    ("", False, "no IPv6 address at all")):
                inet6.write_text(lines)
                check(supervisor.outbound_ipv6("enp9s0") is usable, f"{what}: IPv6 usable is {usable}")
            inet6.unlink()
            check(supervisor.outbound_ipv6("enp9s0") is False, "IPv6 off in the kernel (no if_inet6): none")
        finally:
            supervisor.IF_INET6 = saved
    check(supervisor.guest_dns(["192.0.2.53", "2001:db8::53"], True) == ["192.0.2.53", "2001:db8::53"]
          and supervisor.guest_dns(["192.0.2.53", "2001:db8::53"], False) == ["192.0.2.53"],
          "an IPv4-only guest is handed only the IPv4 upstream servers")


PASST_NETNS = r'''
set -e
ip link set lo up
ip link add enp9s0 type dummy
ip addr add 192.0.2.10/24 dev enp9s0
ip link set enp9s0 up
ip route add default via 192.0.2.1 dev enp9s0
ip -6 addr add fe80::10/64 dev enp9s0 nodad
[ "$1" = global ] && ip -6 addr add 2001:db8::10/64 dev enp9s0 nodad
python3 -I -B - "$2" "$3" <<'RUN'
import subprocess, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import project_vm_supervisor as supervisor
interface = supervisor.outbound_interface()
ipv6 = supervisor.outbound_ipv6(interface)
directory = Path(sys.argv[2])
info = {"ssh_port": 40099}
for form, argv in (("chosen", supervisor.passt_argv(directory, info, interface, ["192.0.2.53"], ipv6)),
                   ("both", supervisor.passt_argv(directory, info, interface, ["192.0.2.53"], True))):
    (directory / "passt.sock").unlink(missing_ok=True)
    argv = argv[:1] + ["--runas", "0:0"] + argv[1:]
    process = subprocess.Popen(argv, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while not (directory / "passt.sock").exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    up = (directory / "passt.sock").exists() and process.poll() is None
    process.kill()
    said = process.communicate()[1].decode(errors="replace").strip().replace("\n", " ")[-120:]
    print(f"{form} ipv6={ipv6} {'up' if up else 'refused'} {' '.join(argv[5:])} :: {said}")
RUN
'''


def test_real_passt_starts_with_ipv6_or_without() -> None:
    """The supervisor's own rule and argv, on a host with a link-local IPv6 address alone and on one with a global
    address, each a network namespace of its own: real passt starts either way; the old form is refused on the first
    through passt 2026_12_04.a39d958 (SYRD-980) and starts from passt 2026_12_23.4f22a85 (SYRD-1337)."""
    if subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode != 0 or not shutil.which("passt"):
        check(True, "no user namespaces or no passt here: measured where there are")
        return
    version_run = subprocess.run(["passt", "--version"], capture_output=True, text=True, check=False)
    version_match = re.search(r"^passt (\d{4}_\d{2}_\d{2})\b", version_run.stdout, re.MULTILINE)
    version = version_match.group(1) if version_match else None
    seen = {}
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        for host in ("link-local", "global"):
            done = subprocess.run(["unshare", "-rn", "bash", "-c", PASST_NETNS, "probe", host, str(SCRIPTS), tmp],
                                  capture_output=True, text=True, timeout=120)
            seen[host] = done.stdout + done.stderr
    chosen = {host: next((line for line in text.splitlines() if line.startswith("chosen ")), text)
              for host, text in seen.items()}
    check(chosen["link-local"].startswith("chosen ipv6=False up ")
          and "--ipv4-only --outbound-if4 enp9s0" in chosen["link-local"]
          and "--outbound-if6" not in chosen["link-local"],
          f"a link-local address alone: passt runs IPv4 only, bound: {seen['link-local']}")
    both_ll = next((line for line in seen["link-local"].splitlines() if line.startswith("both ")),
                   seen["link-local"])
    if version is not None and version <= "2026_12_04":
        check(both_ll.startswith("both ipv6=False refused ") and "External interface not usable" in both_ll,
              f"passt {version} refuses the form bound to both families here: {seen['link-local']}")
    elif version is not None and version >= "2026_12_23":
        check(both_ll.startswith("both ipv6=False up "),
              f"passt {version} starts with the form bound to both families here: {seen['link-local']}")
    else:
        check((both_ll.startswith("both ipv6=False refused ") and "External interface not usable" in both_ll)
              or both_ll.startswith("both ipv6=False up "),
              f"passt {version or 'unknown'} neither starts nor refuses for the known reason: {seen['link-local']}")
    check(chosen["global"].startswith("chosen ipv6=True up ")
          and "--outbound-if4 enp9s0 --outbound-if6 enp9s0" in chosen["global"]
          and "--ipv4-only" not in chosen["global"],
          f"a global address: passt runs bound to both families: {seen['global']}")


def test_a_host_with_no_usable_ipv6_still_runs_its_vm() -> None:
    """This host at the first real run (SYRD-980): an IPv4 default route, and a link-local IPv6 address alone on its
    interface. The VM runs, its passt IPv4 only and bound, and the record says so."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = rig_module.Rig(Path(tmp), inet6=rig_module.LINK_LOCAL_ONLY)
        process = rig.supervise()
        try:
            record = rig_module.running(rig, process)
            passt = json.loads(rig.lines("passt ")[0][6:])
            check("--ipv4-only" in passt and "--outbound-if6" not in passt
                  and passt[passt.index("--outbound-if4") + 1] == "enp9s0"
                  and [passt[i + 1] for i, w in enumerate(passt) if w == "--dns"] == ["192.0.2.53"],
                  f"passt IPv4 only, bound to the outside interface, with the IPv4 upstream server: {passt}")
            check(record["network"] == {"via": "passt", "outbound": "enp9s0", "ipv6": False, "dns": ["192.0.2.53"],
                                        "host_loopback": "none"}, f"the record says IPv4 only: {record['network']}")
        finally:
            process.send_signal(signal.SIGTERM)
            rig_module.finish(process)


def main() -> int:
    try:
        for name, case in sorted(globals().items()):
            if name.startswith("test_") and callable(case):
                case()
    finally:
        left = rig_module.leftovers()
    check(not left, f"no supervisor session of this suite is left: {left}")
    print(f"project_vm_ipv6_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
