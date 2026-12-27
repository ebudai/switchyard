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

from scripts.ticket_board.peer_identity import PROC_ROOT, session_identity


def role_pane(*, proc_root: Path = PROC_ROOT) -> bool:
    """A tmux pane is above this sweep, so above every suite it starts on the host."""
    return session_identity(os.getpid(), proc_root=proc_root) is not None


def cpu_controller(*, own: Path = Path("/proc/self/cgroup"), fs: Path = Path("/sys/fs/cgroup")) -> bool:
    """This sweep's cgroup, and so each suite's, has a cpu.max."""
    try:
        lines = own.read_text().splitlines()
    except OSError:
        return False
    return any((fs / line[3:].lstrip("/") / "cpu.max").is_file() for line in lines if line.startswith("0::"))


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
