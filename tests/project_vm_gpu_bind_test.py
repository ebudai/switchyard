#!/usr/bin/env python3
"""SYRD-913: `switchyard-project-vm-gpu-bind`, the User's root script that gives the RTX 4070 to vfio-pci at the next
boot, run for real as root of a user namespace (bwrap) over a fake /etc, /boot and PCI sysfs. mkinitcpio,
grub-mkconfig and udevadm are stand-ins that record how they were called. Nothing of the host is touched.

Pinned:
- by default every gpu_unlock.* parameter leaves GRUB_CMDLINE_LINUX_DEFAULT, the rest of the line and of the file
  untouched, and grub-mkconfig, mkinitcpio and udev run after the files are written;
- /dev/vfio/13 goes to the project VM account (switchyard-vm, the one host-setup makes), not to any other account;
  the bind writes no limits.d memlock (the account's user manager's LimitMEMLOCK is host-setup's);
- vfio-pci comes first in the initramfs, ahead of what zz-gpu-unlock.conf leaves;
- --undo restores the GRUB line byte for byte, or, if the line changed since, adds back only what the bind took out;
  it removes every file the bind wrote; a second --undo has nothing to do;
- --keep-gpu-unlock leaves GRUB alone;
- every refusal comes before anything is written: not root, another card, a shared IOMMU group, no VM account, an
  account that is not host-setup's, a bound card, a GRUB line it cannot read safely, gpu_unlock outside the line,
  no grub.cfg;
- a bind that stops part-way says so, and --undo still puts everything back;
- an --undo that stops part-way (mkinitcpio, udevadm or grub-mkconfig failing) says so and how to finish it, a bind
  refuses meanwhile, and --undo run again redoes the rebuild that failed, leaving nothing behind (SYRD-1004).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "switchyard-project-vm-gpu-bind"
#: Where the script is inside the sandbox, whose /tmp is its own (the tree may live under the host's /tmp).
INSIDE = "/tmp/script/switchyard-project-vm-gpu-bind"
sys.dont_write_bytecode = True

CHECKS = 0

#: The host's own line on 2026-12-07 (SYRD-913), so the restore is checked on the real thing.
HOST_LINE = ("GRUB_CMDLINE_LINUX_DEFAULT='nmi_watchdog=panic softlockup_panic=1 panic=10 efi_pstore.pstore_disable=0 "
             "nvme_load=YES splash loglevel=3 acpi_backlight=vendor gpu_unlock.targets=0000:01:00.0 "
             "gpu_unlock.ad103_experimental=1 amdgpu.iommu_perfopt=0'")
UNLOCKED_LINE = ("GRUB_CMDLINE_LINUX_DEFAULT='nmi_watchdog=panic softlockup_panic=1 panic=10 efi_pstore.pstore_disable=0 "
                 "nvme_load=YES splash loglevel=3 acpi_backlight=vendor amdgpu.iommu_perfopt=0'")
GRUB_TEMPLATE = """# GRUB boot loader configuration
# a comment naming gpu_unlock.targets=0000:01:00.0 is not a parameter

GRUB_DEFAULT='0'
GRUB_TIMEOUT='5'
GRUB_DISTRIBUTOR='CachyOS'
{line}
GRUB_CMDLINE_LINUX=""
GRUB_DISABLE_OS_PROBER='false'
"""
WRITTEN = ("etc/modprobe.d/vfio-4070.conf", "etc/mkinitcpio.conf.d/zz-vfio-4070.conf",
           "etc/udev/rules.d/60-vfio-4070.rules", "etc/default/grub.vfio-4070")
STUB = """#!/bin/bash
echo "$(basename "$0") $*" >>/tmp/case/calls
[[ -e /tmp/case/fail-$(basename "$0") ]] && { echo "$(basename "$0"): failing as asked" >&2; exit 1; }
exit 0
"""


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Case:
    """A fake host: /etc, /boot/grub and the PCI devices, with the 4070 alone in IOMMU group 13."""

    def __init__(self, base: Path, *, line: str = HOST_LINE, home: str = "/var/lib/switchyard-vm") -> None:
        self.dir = Path(tempfile.mkdtemp(dir=base))
        etc = self.dir / "etc"
        for sub in ("default", "modprobe.d", "mkinitcpio.conf.d", "udev/rules.d"):
            (etc / sub).mkdir(parents=True)
        for name in ("nsswitch.conf", "ld.so.cache"):
            if Path("/etc", name).is_file():
                shutil.copy(Path("/etc", name), etc / name)
        (etc / "passwd").write_text("root:x:0:0::/root:/bin/bash\n"
                                    f"switchyard-vm:x:1023:1023::{home}:/usr/bin/nologin\n"
                                    "switchyard-agent:x:1006:1006::/home/switchyard-agent:/bin/zsh\n")
        (etc / "group").write_text("root:x:0:\nswitchyard-vm:x:1023:\nkvm:x:990:switchyard-vm\n"
                                   "switchyard-agent:x:1006:\n")
        (etc / "default" / "grub").write_text(GRUB_TEMPLATE.format(line=line))
        (etc / "default" / "grub").chmod(0o644)
        (self.dir / "grub").mkdir()
        (self.dir / "grub" / "grub.cfg").write_text("# grub.cfg\n")
        devices = self.dir / "devices"
        group = devices / "groups" / "13" / "devices"
        group.mkdir(parents=True)
        for address, device in (("0000:01:00.0", "0x2786"), ("0000:01:00.1", "0x22bc")):
            (devices / address).mkdir()
            (devices / address / "vendor").write_text("0x10de\n")
            (devices / address / "device").write_text(device + "\n")
            os.symlink("../groups/13", devices / address / "iommu_group")
            (group / address).touch()
        bin_ = self.dir / "bin"
        bin_.mkdir()
        for name in ("mkinitcpio", "grub-mkconfig", "udevadm"):
            (bin_ / name).write_text(STUB)
            (bin_ / name).chmod(0o755)
        self.grub_before = self.grub()

    def path(self, relative: str) -> Path:
        return self.dir / relative

    def grub(self) -> str:
        return self.path("etc/default/grub").read_text()

    def calls(self) -> list[str]:
        calls = self.path("calls")
        lines = calls.read_text().splitlines() if calls.exists() else []
        calls.unlink(missing_ok=True)
        return lines

    def written(self) -> list[str]:
        return [name for name in WRITTEN if self.path(name).exists()]

    def run(self, *args: str, root: bool = True) -> subprocess.CompletedProcess:
        user = ["--unshare-user", "--uid", "0", "--gid", "0"] if root else []
        argv = ["bwrap", *user, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run",
                "--tmpfs", "/tmp", "--bind", str(self.dir), "/tmp/case", "--ro-bind", str(SCRIPT), INSIDE, "--bind", str(self.dir / "etc"), "/etc",
                "--tmpfs", "/boot", "--bind", str(self.dir / "grub"), "/boot/grub",
                "--tmpfs", "/sys", "--bind", str(self.dir / "devices"), "/sys/bus/pci/devices",
                "--unshare-net", "--die-with-parent", "--new-session",
                "--setenv", "PATH", "/tmp/case/bin:/usr/bin:/bin", "--", "/bin/bash", INSIDE, *args]
        return subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)


def test_the_bind_drops_gpu_unlock_by_default(base: Path) -> None:
    case = Case(base)
    done = case.run()
    check(done.returncode == 0, f"the bind succeeds on the 4070 alone in group 13: {done.stderr}")
    grub = case.grub()
    check(UNLOCKED_LINE in grub and "gpu_unlock.targets=0000:01:00.0 gpu_unlock.ad103" not in grub.split("\n", 3)[3],
          f"every gpu_unlock.* parameter leaves GRUB_CMDLINE_LINUX_DEFAULT, the rest of it as it was: {grub}")
    check(grub == case.grub_before.replace(HOST_LINE, UNLOCKED_LINE),
          "nothing else in /etc/default/grub changes, its comment naming gpu_unlock included")
    check(case.path("etc/default/grub").stat().st_mode & 0o777 == 0o644, "/etc/default/grub keeps its mode")
    check(not list(case.path("etc/default").glob("grub.?*.*")) and not list(case.path("etc/default").glob("grub.??????")),
          "no staged copy of the GRUB file is left behind")
    state = case.path("etc/default/grub.vfio-4070").read_text().splitlines()
    check(f"before {HOST_LINE}" in state and f"after {UNLOCKED_LINE}" in state
          and "removed gpu_unlock.targets=0000:01:00.0" in state and "removed gpu_unlock.ad103_experimental=1" in state,
          f"the bind records the line before and after, and what it took out: {state}")
    calls = case.calls()
    check(calls == ["grub-mkconfig -o /boot/grub/grub.cfg", "mkinitcpio -P", "udevadm control --reload"],
          f"GRUB's config, the initramfs and udev are rebuilt, after the files are written: {calls}")
    check("took gpu_unlock.targets=0000:01:00.0 gpu_unlock.ad103_experimental=1 out" in done.stdout,
          f"and it says what it took out: {done.stdout}")

    modprobe = case.path("etc/modprobe.d/vfio-4070.conf").read_text()
    check("options vfio-pci ids=10de:2786,10de:22bc disable_vga=1" in modprobe
          and all(f"softdep {m} pre: vfio-pci" in modprobe for m in ("nvidia", "gpu_unlock", "snd_hda_intel")),
          f"vfio-pci claims both functions by id, before nvidia, gpu_unlock and snd_hda_intel: {modprobe}")
    udev = case.path("etc/udev/rules.d/60-vfio-4070.rules").read_text()
    check('SUBSYSTEM=="vfio", KERNEL=="13", OWNER="switchyard-vm", GROUP="switchyard-vm", MODE="0600"' in udev,
          f"/dev/vfio/13 is the project VM account's alone: {udev}")
    check(not list(case.path("etc").rglob("*limits*")) and "memlock" not in modprobe + udev,
          "no limits.d memlock: what a guest may pin is the VM account's user manager's LimitMEMLOCK (host-setup)")
    order = subprocess.run(["bash", "-c", 'MODULES=(gpu_unlock nvidia nvidia_drm); source "$1"; echo "${MODULES[*]}"',
                            "order", str(case.path("etc/mkinitcpio.conf.d/zz-vfio-4070.conf"))],
                           capture_output=True, text=True)
    check(order.stdout.strip() == "vfio_pci vfio vfio_iommu_type1 gpu_unlock nvidia nvidia_drm",
          f"vfio-pci loads first in the initramfs, ahead of gpu_unlock and nvidia: {order.stdout!r} {order.stderr}")
    for name in WRITTEN:
        check(case.path(name).stat().st_mode & 0o777 == 0o644, f"{name} is 0644")

    again = case.run()
    check(again.returncode != 0 and "already here" in again.stderr and case.calls() == [],
          f"a second bind refuses, and runs nothing: {again.stderr}")
    check(case.grub() == grub, "and leaves GRUB as the first bind left it")

    undo = case.run("--undo")
    check(undo.returncode == 0, f"--undo succeeds: {undo.stderr}")
    check(case.grub() == case.grub_before, "--undo puts /etc/default/grub back byte for byte")
    check(case.written() == [], f"--undo removes every file the bind wrote: {case.written()}")
    calls = case.calls()
    check(calls == ["grub-mkconfig -o /boot/grub/grub.cfg", "mkinitcpio -P", "udevadm control --reload"],
          f"--undo rebuilds GRUB's config, the initramfs and udev: {calls}")
    again = case.run("--undo")
    check(again.returncode == 0 and "nothing to undo" in again.stdout and case.calls() == [],
          f"a second --undo has nothing to do and runs nothing: {again.stdout} {again.stderr}")


def test_undo_after_the_line_changed_adds_back_only_what_it_took(base: Path) -> None:
    case = Case(base)
    check(case.run().returncode == 0, "the bind succeeds")
    changed = UNLOCKED_LINE.replace("splash", "quiet splash")
    grub = case.path("etc/default/grub")
    grub.write_text(grub.read_text().replace(UNLOCKED_LINE, changed))
    case.calls()
    undo = case.run("--undo")
    check(undo.returncode == 0, f"--undo succeeds: {undo.stderr}")
    expect = changed[:-1] + " gpu_unlock.targets=0000:01:00.0 gpu_unlock.ad103_experimental=1'"
    check(expect in case.grub(),
          f"a line changed after the bind keeps the change and gets back only what the bind took out: {case.grub()}")
    check("only what the bind took out is added back" in undo.stdout, f"and it says so: {undo.stdout}")
    check(case.written() == [], "every file the bind wrote is gone")

    case = Case(base)
    check(case.run().returncode == 0, "the bind succeeds")
    grub = case.path("etc/default/grub")
    grub.write_text(grub.read_text().replace(UNLOCKED_LINE, HOST_LINE.replace("splash", "quiet splash")))
    undo = case.run("--undo")
    check(undo.returncode == 0 and case.grub().count("gpu_unlock.targets") == 2,  # the comment, and the line
          f"a parameter already back is not added twice: {case.grub()}")


def test_double_quoted_line(base: Path) -> None:
    line = HOST_LINE.replace("'", '"')
    case = Case(base, line=line)
    done = case.run()
    check(done.returncode == 0 and UNLOCKED_LINE.replace("'", '"') in case.grub(),
          f"a double-quoted line keeps its quotes: {done.stderr} {case.grub()}")
    check(case.run("--undo").returncode == 0 and case.grub() == case.grub_before, "and --undo restores it exactly")


def test_keep_gpu_unlock_leaves_grub_alone(base: Path) -> None:
    case = Case(base)
    case.path("grub/grub.cfg").unlink()
    done = case.run("--keep-gpu-unlock")
    check(done.returncode == 0, f"--keep-gpu-unlock binds without a grub.cfg to rewrite: {done.stderr}")
    check(case.grub() == case.grub_before and not case.path("etc/default/grub.vfio-4070").exists(),
          "--keep-gpu-unlock leaves GRUB as it is, and records no GRUB change")
    check(case.calls() == ["mkinitcpio -P", "udevadm control --reload"], "grub-mkconfig is not run")
    check("GRUB still passes" in done.stdout, f"and it says GRUB still passes gpu_unlock: {done.stdout}")
    undo = case.run("--undo")
    check(undo.returncode == 0 and case.grub() == case.grub_before and case.written() == []
          and case.calls() == ["mkinitcpio -P", "udevadm control --reload"],
          f"its --undo removes the files and leaves GRUB alone: {undo.stderr}")


def test_refusals_write_nothing(base: Path) -> None:
    def refused(case: Case, expect: str, detail: str, *args: str, root: bool = True) -> None:
        done = case.run(*args, root=root)
        check(done.returncode != 0 and expect in done.stderr, f"{detail}: refused, saying {expect!r}: {done.stderr}")
        check(case.written() == [] and case.grub() == case.grub_before and case.calls() == [],
              f"{detail}: nothing written and nothing run")

    refused(Case(base), "run it as root", "not root", root=False)
    case = Case(base)
    case.path("devices/0000:01:00.0/device").write_text("0x2684\n")
    refused(case, "is not the RTX 4070", "another card at 01:00.0")
    case = Case(base)
    case.path("devices/0000:01:00.1/device").write_text("0x1aef\n")
    refused(case, "audio function", "another device at 01:00.1")
    case = Case(base)
    case.path("devices/groups/13/devices/0000:00:01.1").touch()
    refused(case, "not just the 4070", "a third device in group 13")
    refused(Case(base), "no account nobody-here", "no such account", "--account", "nobody-here")
    refused(Case(base), "not a project VM account", "an account host-setup did not make", "--account", "switchyard-agent")
    refused(Case(base, home="/home/switchyard-vm"), "not a project VM account", "switchyard-vm with another home")
    refused(Case(base), "cannot be root", "root as the VM account", "--account", "root")
    case = Case(base)
    case.path("etc/udev/rules.d/60-vfio-4070.rules").write_text("# left from before\n")
    done = case.run()
    check(done.returncode != 0 and "already here" in done.stderr and case.calls() == []
          and case.grub() == case.grub_before, f"a file of an earlier bind: refused, nothing run: {done.stderr}")
    refused(Case(base, line='GRUB_CMDLINE_LINUX_DEFAULT="splash $EXTRA gpu_unlock.targets=0000:01:00.0"'),
            "edit it by hand", "a line the shell would expand")
    refused(Case(base, line="GRUB_CMDLINE_LINUX_DEFAULT=splash"), "edit it by hand", "an unquoted line")
    case = Case(base)
    grub = case.path("etc/default/grub")
    grub.write_text(grub.read_text().replace('GRUB_CMDLINE_LINUX=""', 'GRUB_CMDLINE_LINUX="gpu_unlock.targets=x"'))
    case.grub_before = case.grub()
    refused(case, "outside GRUB_CMDLINE_LINUX_DEFAULT", "gpu_unlock in GRUB_CMDLINE_LINUX")
    case = Case(base)
    case.path("etc/default/grub").write_text(case.grub() + HOST_LINE + "\n")
    case.grub_before = case.grub()
    refused(case, "more than once", "the line set twice")
    case = Case(base)
    case.path("grub/grub.cfg").unlink()
    refused(case, "does not boot through /boot/grub/grub.cfg", "no grub.cfg")
    refused(Case(base), "unknown argument", "an unknown option", "--now")


def test_a_bind_that_stops_part_way_can_be_undone(base: Path) -> None:
    case = Case(base)
    case.path("fail-mkinitcpio").touch()
    done = case.run()
    check(done.returncode != 0 and "--undo removes what it wrote" in done.stderr,
          f"a bind whose mkinitcpio fails says so, and how to undo it: {done.stderr}")
    case.path("fail-mkinitcpio").unlink()
    case.calls()
    undo = case.run("--undo")
    check(undo.returncode == 0 and case.grub() == case.grub_before and case.written() == [],
          f"--undo then puts everything back: {undo.stderr} {case.written()}")


def test_an_undo_that_stops_part_way_is_finished_by_running_it_again(base: Path) -> None:
    pending = "etc/default/vfio-4070.undo-pending"
    for failing in ("mkinitcpio", "udevadm"):
        case = Case(base)
        check(case.run().returncode == 0, "the bind")
        case.calls()
        case.path(f"fail-{failing}").touch()
        undo = case.run("--undo")
        check(undo.returncode != 0 and "run --undo again to finish it" in undo.stderr
              and "still vfio-pci's at the next boot" in undo.stderr,
              f"an --undo whose {failing} fails says the card is still vfio-pci's, and how to finish: {undo.stderr}")
        check(case.path(pending).exists() and case.written() == [],
              f"its files are gone, and it records that the initramfs is not rebuilt yet: {case.written()}")
        case.calls()
        bind = case.run()
        check(bind.returncode != 0 and "an --undo stopped part-way" in bind.stderr and case.calls() == [],
              f"a bind refuses meanwhile, and runs nothing: {bind.stderr}")
        case.path(f"fail-{failing}").unlink()
        again = case.run("--undo")
        calls = case.calls()
        check(again.returncode == 0 and "nothing to undo" not in again.stdout
              and calls == ["mkinitcpio -P", "udevadm control --reload"],
              f"--undo run again (after {failing} failed) redoes the rebuild: {calls} {again.stdout} {again.stderr}")
        check(not case.path(pending).exists() and case.grub() == case.grub_before and case.written() == [],
              "and leaves nothing behind: GRUB as before the bind, no file of the bind, no record")
        last = case.run("--undo")
        check(last.returncode == 0 and "nothing to undo" in last.stdout and case.calls() == [],
              f"then a further --undo has nothing to do: {last.stdout}")

    case = Case(base)
    check(case.run().returncode == 0, "the bind")
    case.calls()
    case.path("fail-grub-mkconfig").touch()
    undo = case.run("--undo")
    check(undo.returncode != 0 and "run --undo again to finish it" in undo.stderr
          and case.path("etc/default/grub.vfio-4070").exists(),
          f"an --undo whose grub-mkconfig fails keeps the GRUB record and says how to finish: {undo.stderr}")
    case.path("fail-grub-mkconfig").unlink()
    case.calls()
    again = case.run("--undo")
    check(again.returncode == 0 and case.calls() == ["grub-mkconfig -o /boot/grub/grub.cfg", "mkinitcpio -P",
                                                     "udevadm control --reload"]
          and case.grub() == case.grub_before and case.written() == [] and not case.path(pending).exists()
          and not case.path("etc/default/grub.vfio-4070").exists(),
          f"--undo run again rebuilds grub.cfg and the initramfs and leaves nothing: {again.stdout} {again.stderr}")


def test_a_line_with_no_gpu_unlock_is_left_alone(base: Path) -> None:
    case = Case(base, line=UNLOCKED_LINE)
    done = case.run()
    check(done.returncode == 0 and case.grub() == case.grub_before
          and not case.path("etc/default/grub.vfio-4070").exists() and "names no gpu_unlock" in done.stdout,
          f"with no gpu_unlock parameter, GRUB is left as it is and said so: {done.stdout} {done.stderr}")
    check(case.calls() == ["mkinitcpio -P", "udevadm control --reload"], "and grub-mkconfig is not run")


def main() -> int:
    if shutil.which("bwrap") is None:
        print("project_vm_gpu_bind_test: needs bwrap", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory(prefix="gpu-bind-") as base:
        for name, case in sorted(globals().items()):
            if name.startswith("test_") and callable(case):
                case(Path(base))
    print(f"project_vm_gpu_bind_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
