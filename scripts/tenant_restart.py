"""`switchyard restart <project>`: stop it, then start it again (SYRD-999).

For a tenant moved into its project VM (`tenant_placement.moved_to`), both happen there, by its own control helper,
through the route `switchyard start` and `stop` take for it (`project_vm_panes.lifecycle`). For a tenant on this host,
`switchyard stop <slug>` and then, only if that succeeded, `switchyard start <slug>`: two runs of this launcher, each
crossing to the owner, or through the tenant's control bridge, as it would typed.

Before the stop, `switchyard start <slug> --check` asks whether that start would be refused over a role's model; if so
nothing is stopped (SYRD-1094). A check that could not be made is said, and the restart goes on as it did before. In a
VM the runner asks the same before it stops anything there.

This module imports `team_launcher` only inside the function, when it runs.
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Callable, Sequence


def restart_command(argv: Sequence[str], *, run: Callable = subprocess.run) -> int:
    from scripts import project_vm_panes, team_launcher as launcher, tenant_placement
    from scripts.role_model_selection import START_REFUSED

    parser = argparse.ArgumentParser(prog="switchyard restart", description="Stop a Switchyard project, then start it "
                                     "again; in its VM for a tenant moved there.")
    parser.add_argument("project", nargs="+", help="project name or slug")
    args = parser.parse_args(list(argv))
    entry = launcher._resolve_switchyard_project(" ".join(args.project))
    if tenant_placement.moved_to(entry.slug) == "vm":
        return project_vm_panes.lifecycle(entry.slug, "restart", run=run)
    program = str(Path(launcher.__file__).resolve().parents[1] / "switchyard")
    checked = run([program, "start", entry.slug, "--check"]).returncode
    if checked == START_REFUSED:
        return checked
    if checked != 0:
        print(f"switchyard: could not check first whether {entry.slug} would start again (status {checked}); going on")
    stopped = run([program, "stop", entry.slug]).returncode
    if stopped != 0:
        print(f"switchyard: {entry.slug} did not stop (status {stopped}), so it was not started again")
        return stopped
    return run([program, "start", entry.slug]).returncode
