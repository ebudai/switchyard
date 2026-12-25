"""What `restart-role` says when the replacement runs another model or effort than the role last ran (SYRD-1136).

A restart starts the configured model, so it replaces one picked in the pane. A project start refuses over that
(`role_model_selection`); a restart the Director asked for says it in one line, with the command that keeps the old one.
It asks the check a start asks, so a model the board applied for a ticket, and a pane already started on its
configuration since its last turn, are no pick here either.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable


def say_replaced_pick(config: Any, *, config_path: Path, role: Any, opener: Callable[..., Any],
                      print_func: Callable[[str], None]) -> None:
    """One line when `role`'s replacement drops the model or effort its session last ran; never refuses."""
    from scripts import board_applied_models, role_model_selection as selection

    unverified: list[selection.RoleDrift] = []
    try:
        drifts = selection.role_model_drift(
            config, config_path=config_path, roles=[role], fresh_too=True, unverified=unverified,
            board_opener=lambda url: opener(url, timeout=board_applied_models.BOARD_TIMEOUT_SECONDS))
        selection._note_unverified(config.project, "switchyard:", unverified, print_func)
        for drift in drifts:
            print_func(f"switchyard: {_line(config.project, drift)}")
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a note that cannot be worked out stops no restart
        print_func(f"switchyard: whether {role.role}'s replacement drops a model picked in its pane could not be "
                   f"checked ({type(exc).__name__}: {exc})")


def _line(project: str, drift: Any) -> str:
    """The old, the new, and the command that keeps the old.

    The command names what to keep: after the restart, `--keep running` finds nothing to record, the pane having been
    started on its configuration since that turn. Only `set-role-runtime` sets an effort, and only for the Director:
    root is refused one (SYRD-593), so that command is never wrapped in `sudo` or `switchyard vm`."""
    from scripts import role_model_selection as selection
    from scripts.ticket_board import runtime_catalog

    old_model = drift.running.model if drift.model_differs else ""
    old_effort = drift.running.effort if drift.effort_differs else ""
    new = [f"model {drift.configured_model}"] if old_model else []
    new += [f"effort {drift.configured_effort}"] if old_effort else []
    old = [part for part in (old_model, old_effort) if part]
    said = (f"{drift.role}'s replacement starts on {' and '.join(new)}, not the {' and '.join(old)} its session last "
            "ran")
    if old_model and runtime_catalog.retired_model_refusal("claude", old_model):
        said += f"; {old_model} is retired, so it cannot be kept"
        old_model = ""
    kept = [part for part in (old_model, old_effort) if part]
    if kept:
        if old_effort:
            command = f"switchyard set-role-runtime {project} {drift.role} --cli claude"
            command += (f" --model {old_model}" if old_model else "") + f" --effort {old_effort}"
            how = ", the Director runs from its own pane"
        else:
            command, how = selection._typed(
                project, f"switchyard reconcile-role-models {project} --role {drift.role} --model {old_model}")
        said += f"; to keep {' and '.join(kept)}{how}: `{command}`"
        if old_model:
            said += " (a model picked since that turn goes in --model instead)"
    if drift.default_changed:
        said += ("; the account's saved default changed since this role started, and another role's pick can be "
                 "the reason")
    return said
