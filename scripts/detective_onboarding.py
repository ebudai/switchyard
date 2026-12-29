"""The Detective as a choice made when a project is created (SYRD-1231).

The Detective judges what a test batch left over (`batch_detective`). It is optional and is one more model session, so
`switchyard new` offers it as one menu choice, default **off**, as it offers Router (`router_onboarding`):

* **Asked** after Router. Every new project tests in batches (SYRD-1223), so there is always something it could judge. Its
  model, which decides its runtime, and effort follow, as every role's are asked; Enter takes claude's Sonnet 5.6 at high.
* **Recorded** in the project design artifact as `project.detective`:
  `{"enabled": true, "runtime": ..., "model": ..., "effort": ...}`. Absent, or `"enabled": false`, is off. What a
  hand-written record leaves out is the Detective's default.
* **Applied** by `new_project_workflow.compose`, after the plan gate and before the ephemeral benches, with
  `detective_setup.with_detective`. Its launcher entry gets its own model and effort, not its template's.

An existing project turns it on with `switchyard detective-role <project> enable`; an upgrade never does.
"""

from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path
from typing import Any, Callable, Sequence

from scripts import router_onboarding
from scripts.ticket_board.batch_detective import ROLE
from scripts.ticket_board.detective_setup import DETECTIVE_DEFAULT_RUNTIME, detective_defaults, detective_launcher_settings

LABEL = "Detective"
KEYS = ("runtime", "model", "effort")
_RECORD_KEYS = frozenset({"enabled", *KEYS})


def detective_field() -> Any:
    from scripts import team_launcher as launcher

    return launcher.Field(
        name=ROLE,
        kind=launcher.KIND_SINGLE,
        title="Detective (optional)",
        description=(
            "This project tests in batches: main is tested whole once per few tickets. When a batch leaves failures over, "
            "the Detective decides what broke and files the repair for the implementer whose commit did it. It runs only "
            "then, as one more model session: on claude it starts on Sonnet 5.6 at high effort, and on another runtime on "
            "that runtime's own default model. You can choose others next."
        ),
        choices=(
            launcher.Choice("off", "off", "the Director judges what a batch leaves over; no Detective session, no extra cost"),
            launcher.Choice("on", "on", "the Detective judges it and files the repairs, as one more model session"),
        ),
        default="off",
    )


def prompt_detective(
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None,
    owner_args: Sequence[str],
    unverified_because: str,
    input_func: Callable[[str], str],
    print_func: Callable[[str], None],
) -> Any:
    """The Detective's selection, or None for off. Called by the role plan, inside its owner-catalog guard."""
    from scripts import team_launcher as launcher

    from scripts import model_rows

    def gate() -> str:
        try:
            return launcher.terminal_select.select_one(detective_field(), input_func=input_func, print_func=print_func)
        except launcher.terminal_select.Cancelled as exc:
            raise SystemExit(exc.refusal(LABEL)) from None

    return model_rows.after_gate(gate, lambda answer: router_onboarding.prompt_router_runtime(
        runner=runner, owner_args=owner_args, unverified_because=unverified_because, input_func=input_func,
        print_func=print_func, role=ROLE, label=LABEL, defaults=detective_defaults,
        default_cli=DETECTIVE_DEFAULT_RUNTIME) if answer == "on" else None)


def split_role_plan(role_plan: Sequence[Any]) -> tuple[tuple[Any, ...], tuple[tuple[str, str], ...]]:
    """The roles to create, and the Detective's record, out of one guided plan."""
    roles = tuple(entry for entry in role_plan if entry.role != ROLE)
    return roles, router_onboarding.router_pairs(next((entry for entry in role_plan if entry.role == ROLE), None))


def with_detective_cli(role_clis: Sequence[tuple[str, str]], detective: Sequence[tuple[str, str]]) -> Sequence[tuple[str, str]]:
    """The role/CLI pairs with the Detective's runtime among them, for the CLI checks every runtime goes through."""
    return (*role_clis, (ROLE, dict(detective)["runtime"])) if detective else role_clis


def settled(role_clis: Sequence[tuple[str, str]], detective: Sequence[tuple[str, str]], *,
            print_func: Callable[[str], None] = print) -> tuple[Sequence[tuple[str, str]], tuple[tuple[str, str], ...]]:
    """The CLI gate's answer split into the roles to create and the Detective's record (`router_onboarding.settled`)."""
    return router_onboarding.settled(role_clis, detective, print_func=print_func, role=ROLE, label=LABEL)


def record_detective_choice(artifact_path: Path, detective: Sequence[tuple[str, str]], *, owner_user: str = "") -> None:
    """Write a settled Detective back into an existing design artifact, if it changed."""
    router_onboarding.record_router_choice(artifact_path, detective, owner_user=owner_user, key=ROLE)


def summary_line(detective: Sequence[tuple[str, str]], *, project: str = "<project>") -> str:
    """What `switchyard new` says about the Detective before it creates anything."""
    if not detective:
        return "switchyard: Detective: off -- the Director judges what a test batch leaves over; no Detective session or cost"
    chosen = dict(detective)
    parts = [chosen["runtime"], *([chosen["model"]] if chosen.get("model") else []),
             *([f"effort {chosen['effort']}"] if chosen.get("effort") else [])]
    return (f"switchyard: Detective: on ({' -> '.join(parts)}) -- judges what a test batch leaves over and files the repairs; "
            f"it runs in the background with no pane (`switchyard attach {project} {ROLE}` shows it)")


def artifact_detective(raw: object, *, path: Path, role_names: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """`project.detective` out of a design artifact. Absent, null or disabled is off."""
    from scripts import team_launcher as launcher

    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise SystemExit(f"{path} field 'project.detective' must be a JSON object such as {{\"enabled\": false}}")
    unknown = sorted(set(raw) - _RECORD_KEYS)
    if unknown:
        raise SystemExit(f"{path} field 'project.detective' contains unknown key {unknown[0]!r}")
    if not isinstance(raw.get("enabled"), bool):
        raise SystemExit(f"{path} field 'project.detective.enabled' must be a JSON boolean")
    for key in KEYS:
        if key in raw and not isinstance(raw[key], str):
            raise SystemExit(f"{path} field 'project.detective.{key}' must be a JSON string")
    if not raw["enabled"]:
        return ()
    if ROLE in role_names:
        raise SystemExit(f"{path} names a role {ROLE!r}, which the Detective needs; rename it or leave the Detective off")
    runtime = launcher._validate_new_project_cli(str(raw.get("runtime") or ""), context=f"{path} project.detective.runtime")
    effort = str(raw.get("effort") or "").strip()
    if effort and not launcher.runtime_catalog.runtime_takes_effort(runtime):
        raise SystemExit(f"{path} gives the Detective an effort, which {runtime} does not take")
    try:
        values = {"runtime": runtime, **detective_launcher_settings(runtime, model=str(raw.get("model") or ""), effort=effort)}
    except ValueError as exc:
        raise SystemExit(f"{path}: {exc}") from None
    return tuple((key, values[key]) for key in KEYS if values[key])


def plan_with_detective(plan: Any, *, detective: Sequence[tuple[str, str]]) -> Any:
    """`plan`, which declares a workflow that tests in batches, with the Detective."""
    from scripts.ticket_board.detective_setup import with_detective
    from scripts.ticket_board.workflow_config import validate

    try:
        document = with_detective(plan.workflow, runtime=dict(detective)["runtime"], template_role=plan.implementer_roles[0])
    except ValueError as exc:
        raise SystemExit(f"switchyard: {exc}") from None
    return dataclasses.replace(plan, workflow=validate(document, project=plan.project))


def record_detective_runtime(config_path: Path, *, detective: Sequence[tuple[str, str]], owner_user: str = "") -> None:
    """The Detective's own model and effort on its projected launcher entry, not its template's."""
    router_onboarding.record_router_runtime(config_path, None, router=detective, owner_user=owner_user, role=ROLE)
