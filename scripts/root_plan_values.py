"""What root re-renders a project's units from in `add-role` and `set-vcs-close-role` (SYRD-1143).

Both commands build the project's plan again with one role more, or another closing role, and install what they render
from it as root. The plan beside the project's configuration is the project's own to write, so as root every value but
the roles comes from root's own record of the project, as an upgrade's does (`_privileged_baseline_plan`):

- `root_plan_data` is the plan data the commands build from. As root its paths, database, port, accounts, release and
  display fields are root's record's. The role lists and the closing role stay the project's: they are what these
  commands extend, each is held to a role name, and none of them names an account, a path or a program.
- Without a record there is nothing to render from, so both commands refuse and name the command that makes one.
- `declared_workflow_known_to_root` is whether the project runs a declared workflow by root's record or by the board
  itself, so that a project cannot take that answer out of its own files.

Anybody but root is given the project's plan as it is. The launcher facilities these use are read from
`team_launcher` when they run; this module never imports it at its top.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

#: Everything `build_plan` is given by the two commands, but the roles.
ROOT_FIELDS = (
    "owner_user", "owner_home", "port", "database", "source_repo", "commit_git_dir", "ticket_prefix", "board_root",
    "asset_dir", "frame_dir", "board_service_traversal",
)


def _root_plan(project: str, command: str) -> Any:
    from scripts import team_launcher as launcher

    path = launcher.privileged_baseline_plan_path(project)
    upgrade = f"`sudo switchyard upgrade {project}`"
    if not os.path.lexists(path):
        raise SystemExit(f"switchyard: root holds no plan of its own for {project}, and {command} renders what root "
                         f"installs from nothing else. {upgrade} makes one; then run {command} again. Nothing was "
                         "changed.")
    document, problem = launcher.read_plan_no_follow(path, require_root_owned=True)
    if document is None:
        raise SystemExit(f"switchyard: root's own plan for {project} cannot be used: {problem}. Nothing was changed.")
    return launcher._project_board_provision_from_json(path, document=document.data)


def root_plan_data(project: str, plan_data: dict[str, Any], command: str) -> dict[str, Any]:
    """`plan_data`, the project's own, with every value but the roles root's record's when root is asking."""
    if os.geteuid() != 0:
        return plan_data
    plan = _root_plan(project, command)
    return {**plan_data, **{name: getattr(plan, name) for name in ROOT_FIELDS}}


def declared_workflow_known_to_root(config: Any, command: str) -> bool:
    """Whether root's record, or the running board, says `config`'s project declares its workflow; False unasked."""
    if os.geteuid() != 0:
        return False
    from scripts import team_launcher as launcher
    from scripts.ticket_board.project_provision import UNVERIFIED_DECLARED_WORKFLOW

    project = str(config.project)
    document, problem = launcher.recorded_declared_workflow(project)
    if document is not None:
        return True
    if "holds no recorded workflow" not in problem:
        raise SystemExit(f"switchyard: {problem}. Nothing was changed.")
    plan = _root_plan(project, command)
    if plan.workflow or plan.workflow_seed == UNVERIFIED_DECLARED_WORKFLOW:
        return True
    _revision, live, unread = launcher.read_board_workflow_state(config)
    if unread:
        raise SystemExit(f"switchyard: root records no workflow for {project}, and {command} asks the board whether it "
                         f"runs one: {unread}. Start the board and run {command} again. Nothing was changed.")
    return live is not None
