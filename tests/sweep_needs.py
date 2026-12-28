"""What only a pane gives a suite (SYRD-1207).

A batch sweep runs as a `systemd-run --user` unit, so no role pane is above it and no cpu controller is on its cgroup.
A suite that declares either need in `sweep_requirements.REQUIRES` is not run where it is missing: the sweep lists it
under "could not run here" and names the command that runs it from a pane.

The probes read the kernel themselves, never the code a suite tests: a fault there must turn the suite red, not leave
it out.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import os
from pathlib import Path
import shlex
import subprocess

from scripts.ticket_board.peer_identity import PROC_ROOT, session_identity


def role_pane(*, proc_root: Path = PROC_ROOT) -> bool:
    """A tmux pane is above this sweep, so above every suite it starts on the host."""
    return session_identity(os.getpid(), proc_root=proc_root) is not None


def _unit_holds_cpu_controller(unit: str, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> bool:
    """Whether a user systemd service unit asked for the CPU controller itself (e.g. CPUWeight=100 in SYRD-1230)."""
    try:
        done = runner(
            ["systemctl", "--user", "show", "-p", "CPUAccounting,CPUWeight,StartupCPUWeight,CPUQuotaPerSecUSec", unit],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        return False
    props: dict[str, str] = {}
    for line in done.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            props[key.strip()] = value.strip()
    if props.get("CPUAccounting") == "yes":
        return True
    for key in ("CPUWeight", "StartupCPUWeight"):
        value = props.get(key, "")
        if value.isdigit() and int(value) > 0:
            return True
    quota = props.get("CPUQuotaPerSecUSec", "")
    return bool(quota and quota not in ("[not set]", "infinity"))


def cpu_controller(
    *,
    own: Path = Path("/proc/self/cgroup"),
    fs: Path = Path("/sys/fs/cgroup"),
    unit_holds_cpu: Callable[[str], bool] = _unit_holds_cpu_controller,
) -> bool:
    """This sweep's cgroup, and so each suite's, has a cpu.max that stays for the run.

    In a `systemd-run --user` service unit that did not ask for the CPU controller, systemd only leaves `cpu.max` on
    the cgroup while some other unit needs it; when that unit ends, `cpu.max` vanishes mid-sweep (SYRD-1236). A batch
    unit that sets `CPUWeight=100` (SYRD-1230) holds its own CPU controller and is accepted.
    """
    try:
        lines = own.read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        if not line.startswith("0::"):
            continue
        rel = line[3:].lstrip("/")
        cpu_max = fs / rel / "cpu.max"
        try:
            if not (cpu_max.is_file() and cpu_max.read_text().strip()):
                continue
        except OSError:
            continue
        if "/user@" in f"/{rel}" and rel.endswith(".service"):
            return unit_holds_cpu(rel.rsplit("/", 1)[-1])
        return True
    return False


#: The needs a suite is not run without. Each name is a key of `sweep_requirements.REQUIRES`.
PROBES: dict[str, Callable[[], bool]] = {
    "a role pane above the run": role_pane,
    "a cpu controller on its cgroup": cpu_controller,
}


def pane_command(tool_root: Path, root: Path, base_commit: str | None, suites: Iterable[str]) -> str:
    """The sweep of `suites` to run from a pane, the same from any directory."""
    words = ["python3", str(tool_root / "tests" / "sweep.py")]
    if root != tool_root:
        words += ["--root", str(root)]
    if base_commit:
        words += ["--against", base_commit]
    return shlex.join([*words, *sorted(suites)])
