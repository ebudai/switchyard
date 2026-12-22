"""The plan gate as a choice made when a project is created (SYRD-843, SYRD-1030).

Optional and off by default, like the research stage (research_onboarding) and the documentation gate, so `switchyard
new` offers it as one menu choice after them: off, an existing role that owns the plan (the project's designer when it
has one, or one of its implementers, with no extra session), or a dedicated **Planner** whose runtime, model and
effort are chosen through the same guided path as every other role's, inside the role plan's owner-catalog guard.

* **Recorded** in the project design artifact as `project.plan = {"owner": <role>}` for an existing role, or
  `{"owner": "planner", "runtime", "model", "effort"}` for a dedicated Planner; no field, or `{"owner": "off"}`, is
  off. Preview, apply and a retry from the artifact read this record.
* **Applied** by `new_project_command`, after Router, the documentation gate and the research stage, on the plan's
  own declared document or the one its rows describe, with `plan_gate.with_plan_gate` (the default plan file,
  decision log and size limit; `switchyard plan-gate` changes them later). A Planner takes the window's next free
  display slot -- the User's rule: shown whenever there is room (SYRD-781) -- and runs in the background only when
  all six are taken. Its launcher entry is given its own model and effort rather than its template's, and ephemeral
  benches neither copy nor deactivate it.

An upgrade never reads the design artifact; `switchyard plan-gate <project> enable` is how an existing project
chooses it. Inside the guided role plan the choice travels as one `RoleSelection`: the Planner as its own role, or
`GATE_MARKER` with an existing owner's name in place of a runtime, which `split_role_plan` takes out before any role
is created.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, Callable, Sequence

PLANNER_ROLE = "planner"
GATE_MARKER = "plan-gate"
PLANNER_KEYS = ("runtime", "model", "effort")
_RECORD_KEYS = frozenset({"owner", *PLANNER_KEYS})
#: The runtime the menu offers first for a Planner: planning and prose, like the Librarian.
PLANNER_DEFAULT_CLI = "claude"


def _entry_cli(entry: dict[str, Any] | None) -> str:
    cli = (entry or {}).get("cli") or []
    return Path(str(cli[0])).name if cli else ""


def planner_entry_settings(runtime: str, *, model: str = "", effort: str = "",
                           retired: dict[str, Any] | None = None,
                           template: dict[str, Any] | None = None) -> dict[str, str]:
    """What `enable-plan-gate --owner planner --runtime <cli>` writes on a Planner's projected launcher entry.

    Copies the `template` role's model and effort ONLY when the template runs the same CLI as `runtime`; otherwise
    clears them so `runtime`'s own default applies (never leaving another CLI's model on the Planner). When a retired
    Planner is re-enabled on the same runtime it ran before, its own retired model/effort are kept unless overridden.
    Explicit `model` / `effort` apply on top, and effort is always cleared on runtimes that take none.
    """
    from scripts.ticket_board.runtime_catalog import retired_model_refusal, runtime_takes_effort

    chosen_model = model.strip()
    chosen_effort = effort.strip()
    if chosen_model:
        refusal = retired_model_refusal(runtime, chosen_model)
        if refusal:
            raise ValueError(refusal)
    if chosen_effort and not runtime_takes_effort(runtime):
        raise ValueError(f"{runtime} takes no effort level")
    base: dict[str, str] = {}
    if retired is None or _entry_cli(retired) != runtime:
        if template is not None and _entry_cli(template) == runtime:
            base = {"model": str(template.get("model") or ""), "effort": str(template.get("effort") or "")}
        else:
            base = {"model": "", "effort": ""}
    overrides: dict[str, str] = {}
    if chosen_model:
        overrides["model"] = chosen_model
    if chosen_effort:
        overrides["effort"] = chosen_effort
    elif not runtime_takes_effort(runtime):
        overrides["effort"] = ""
    return {**base, **overrides}


def plan_field(owners: Sequence[str]) -> Any:
    from scripts import team_launcher as launcher

    return launcher.Field(
        name="plan",
        kind=launcher.KIND_SINGLE,
        title="Plan gate (optional)",
        description=(
            "Gives the project's implementation plan one owner: milestones, deliverables, tickets, changed only "
            "through plan tickets that Audit reviews and the User approves. The Director scopes every ticket from "
            "it and never edits it. A dedicated Planner runs as one more model session (additional cost) and works "
            "with ephemeral benches; an existing role uses no extra session."
        ),
        choices=(
            launcher.Choice("off", "off", "no plan gate"),
            *(launcher.Choice(f"owner:{name}", name, f"the plan owned by {name}") for name in owners),
            launcher.Choice(PLANNER_ROLE, PLANNER_ROLE,
                            "the plan owned by a dedicated Planner, as one more model session"),
        ),
        default="off",
    )


def prompt_plan(
    owners: Sequence[str],
    *,
    runner: Callable[..., Any] | None = None,
    owner_args: Sequence[str] = (),
    unverified_because: str = "",
    input_func: Callable[[str], str],
    print_func: Callable[[str], None],
) -> Any:
    """The gate's selection for the role plan, or None for off. Called inside the owner-catalog guard."""
    from scripts import team_launcher as launcher

    try:
        answer = launcher.terminal_select.select_one(plan_field(owners), input_func=input_func, print_func=print_func)
    except launcher.terminal_select.Cancelled as exc:  # SYRD-931: a cancel says so
        raise SystemExit(exc.refusal("the plan gate")) from None
    if isinstance(answer, str) and answer.startswith("owner:"):
        return launcher.RoleSelection(GATE_MARKER, answer.split(":", 1)[1])
    if answer != PLANNER_ROLE:
        return None
    if PLANNER_ROLE in owners:
        raise SystemExit(f"switchyard: a role is named {PLANNER_ROLE!r}, which the Planner needs; "
                         "rename it, or let that role own the plan")
    try:
        return launcher._prompt_role_runtime_plan(
            PLANNER_ROLE, default_cli=PLANNER_DEFAULT_CLI, configured=launcher.RoleSelection(PLANNER_ROLE, ""),
            runner=runner, owner_args=owner_args,
            unverified_because=unverified_because, input_func=input_func, print_func=print_func,
        )
    except launcher.terminal_select.Cancelled as exc:  # SYRD-931: a cancel says so
        raise SystemExit(exc.refusal("the Planner")) from None


def split_role_plan(role_plan: Sequence[Any]) -> tuple[tuple[Any, ...], tuple[tuple[str, str], ...]]:
    """The roles to create, and the gate's record, out of one guided plan."""
    roles = tuple(entry for entry in role_plan if entry.role not in (GATE_MARKER, PLANNER_ROLE))
    chosen = next((entry for entry in role_plan if entry.role in (GATE_MARKER, PLANNER_ROLE)), None)
    if chosen is None:
        return roles, ()
    if chosen.role == GATE_MARKER:
        return roles, (("owner", chosen.cli),)
    values = {"runtime": chosen.cli, "model": chosen.model, "effort": chosen.effort}
    return roles, (("owner", PLANNER_ROLE), *((key, values[key]) for key in PLANNER_KEYS if values[key]))


def owner(plan: Sequence[tuple[str, str]]) -> str:
    return dict(plan).get("owner", "off")


def is_planner(plan: Sequence[tuple[str, str]]) -> bool:
    """Whether `plan` declares a dedicated Planner (with its own runtime), rather than an existing owner."""
    chosen = dict(plan)
    return chosen.get("owner") == PLANNER_ROLE and bool(chosen.get("runtime"))


def with_planner_cli(role_clis: Sequence[tuple[str, str]],
                     plan: Sequence[tuple[str, str]]) -> Sequence[tuple[str, str]]:
    """The role/CLI pairs with a Planner's runtime among them, for the checks every runtime goes through."""
    if not is_planner(plan):
        return role_clis
    return (*role_clis, (PLANNER_ROLE, dict(plan)["runtime"]))


def settled(role_clis: Sequence[tuple[str, str]], plan: Sequence[tuple[str, str]], *,
            print_func: Callable[[str], None] = print) -> tuple[Sequence[tuple[str, str]], tuple[tuple[str, str], ...]]:
    """Split the CLI gate's answer back into the roles to create and the gate's record (as the Librarian's is)."""
    from scripts import team_launcher as launcher

    if not is_planner(plan):
        return role_clis, tuple(plan)
    roles = tuple(pair for pair in role_clis if pair[0] != PLANNER_ROLE)
    runtime = next(cli for role, cli in role_clis if role == PLANNER_ROLE)
    chosen = dict(plan)
    if runtime == chosen["runtime"]:
        return roles, tuple(plan)
    effort = chosen.get("effort", "") if launcher.runtime_catalog.runtime_takes_effort(runtime) else ""
    print_func(f"switchyard: the Planner now runs on {runtime} instead of {chosen['runtime']}; its model is "
               f"{runtime}'s default until `switchyard set-role-runtime <project> {PLANNER_ROLE}` chooses one")
    return roles, (("owner", PLANNER_ROLE), *((k, v) for k, v in (("runtime", runtime), ("effort", effort)) if v))


def artifact_record(plan: Sequence[tuple[str, str]]) -> dict[str, str] | None:
    """`project.plan` as the design artifact holds it; None is off, written as no field at all."""
    return dict(plan) if owner(plan) != "off" else None


def record_plan_choice(artifact_path: Path, plan: Sequence[tuple[str, str]], *, owner_user: str = "") -> None:
    """Write a settled plan choice back into an existing design artifact, if it changed."""
    from scripts.router_onboarding import _read, _rewrite

    artifact = _read(artifact_path, owner_user)
    project = artifact.get("project") or {}
    wanted = artifact_record(plan)
    if project.get("plan") == wanted or (wanted is None and owner(
            tuple((project.get("plan") or {}).items())) == "off"):
        return
    if wanted is None:
        project.pop("plan", None)
    else:
        project["plan"] = wanted
    _rewrite(artifact_path, artifact, owner_user=owner_user)


def planner_slot(role_clis: Sequence[tuple[str, str]], documentation: Sequence[tuple[str, str]] = (),
                 research: Sequence[tuple[str, str]] = ()) -> int | None:
    """The display slot a Planner takes: the next one after the roles, Librarian and Researcher, or None when all
    six are taken (SYRD-781)."""
    from scripts.ticket_board.documentation_gate import VISIBLE_SLOTS

    roles = len(dict.fromkeys(role for role, _cli in role_clis))
    roles += 1 if dict(documentation).get("gate") == "librarian" else 0
    roles += 1 if dict(research).get("stage") == "researcher" else 0
    return roles if roles < VISIBLE_SLOTS else None


def summary_line(plan: Sequence[tuple[str, str]], *, slot: int | None = None, project: str = "<project>") -> str:
    if owner(plan) == "off":
        return "switchyard: Plan gate: off -- no plan owner; the Director keeps any plan by hand"
    if not is_planner(plan):
        return (f"switchyard: Plan gate: on, the plan owned by {owner(plan)} -- changed only through plan tickets Audit "
                "reviews and the User approves; no extra session")
    chosen = dict(plan)
    parts = [chosen["runtime"], *([chosen["model"]] if chosen.get("model") else []),
             *([f"effort {chosen['effort']}"] if chosen.get("effort") else [])]
    where = (f"it has a pane of its own, display slot {slot}" if slot is not None else
             f"all six display slots are taken, so it runs in the background (`switchyard attach {project} "
             f"{PLANNER_ROLE}` shows it, or `switchyard present {project} show {PLANNER_ROLE} --slot <n>` "
             "puts it in a slot)")
    return (f"switchyard: Plan gate: on, the plan owned by a Planner ({' -> '.join(parts)}) -- one more model "
            f"session, changed only through plan tickets Audit reviews and the User approves; {where}")


def artifact_plan(raw: object, *, path: Path, owners: Sequence[str],
                  role_names: Sequence[str] = ()) -> tuple[tuple[str, str], ...]:
    """`project.plan` out of a design artifact. Absent, null or `{"owner": "off"}` is off."""
    from scripts import team_launcher as launcher

    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise SystemExit(f'{path} field \'project.plan\' must be {{"owner": <role>}}, '
                         f'{{"owner": "{PLANNER_ROLE}", "runtime": <cli>}}, or {{"owner": "off"}}')
    unknown = sorted(set(raw) - _RECORD_KEYS)
    if unknown:
        raise SystemExit(f"{path} field 'project.plan' must be {{\"owner\": <role>}}, "
                         f"{{\"owner\": \"{PLANNER_ROLE}\", \"runtime\": <cli>}}, or {{\"owner\": \"off\"}} "
                         f"(unknown key {unknown[0]!r})")
    for key in _RECORD_KEYS:
        if key in raw and not isinstance(raw[key], str):
            raise SystemExit(f"{path} field 'project.plan.{key}' must be a JSON string")
    chosen = raw.get("owner")
    if not isinstance(chosen, str):
        raise SystemExit(f'{path} field \'project.plan\' must be {{"owner": <role>}}, '
                         f'{{"owner": "{PLANNER_ROLE}", "runtime": <cli>}}, or {{"owner": "off"}}')
    if chosen == "off":
        if set(raw) - {"owner"}:
            raise SystemExit(f"{path} gives an off plan gate a runtime, model or effort; remove them")
        return ()
    if chosen == PLANNER_ROLE and ("runtime" in raw or chosen not in owners):
        if "runtime" not in raw:
            raise SystemExit(f"{path} field 'project.plan' declares a Planner, which needs a runtime: "
                             f'{{"owner": "{PLANNER_ROLE}", "runtime": <cli>}}')
        runtime = launcher._validate_new_project_cli(str(raw.get("runtime") or ""),
                                                     context=f"{path} project.plan.runtime")
        taken = set(role_names) | set(owners)
        if PLANNER_ROLE in taken:
            raise SystemExit(f"{path} names a role {PLANNER_ROLE!r}, which the Planner needs; rename it or let that "
                             "role own the plan without a runtime")
        values = {"runtime": runtime, "model": str(raw.get("model") or "").strip(),
                  "effort": str(raw.get("effort") or "").strip()}
        if values["model"]:
            refusal = launcher.runtime_catalog.retired_model_refusal(runtime, values["model"])
            if refusal:
                raise SystemExit(f"{path}: {refusal}")
        if values["effort"] and not launcher.runtime_catalog.runtime_takes_effort(runtime):
            raise SystemExit(f"{path} gives the Planner an effort, which {runtime} does not take")
        return (("owner", PLANNER_ROLE), *((key, values[key]) for key in PLANNER_KEYS if values[key]))
    if set(raw) - {"owner"}:
        raise SystemExit(f"{path} gives the plan gate a runtime, model or effort, which only a Planner takes; "
                         f"set project.plan.owner to {PLANNER_ROLE}, or remove them")
    if chosen not in owners:
        raise SystemExit(f"{path} field 'project.plan.owner' names the role that owns the plan: one of "
                         f"{', '.join(owners) or 'none'}, {PLANNER_ROLE}, or off")
    return (("owner", chosen),)


def plan_with_plan_gate(plan: Any, *, gate: Sequence[tuple[str, str]], role_clis: Sequence[tuple[str, str]],
                        repository: Path, print_func: Callable[[str], None] = print) -> Any:
    """`plan` declaring the plan gate: its own workflow (every other optional stage's included), or its rows'."""
    from scripts.router_onboarding import plan_document
    from scripts.ticket_board.documentation_gate import free_visible_slot
    from scripts.ticket_board.plan_gate import with_plan_gate
    from scripts.ticket_board.workflow_config import validate

    document = plan.workflow if plan.workflow is not None else plan_document(
        plan, role_clis=role_clis, repository=repository, label="Plan gate", print_func=print_func)
    chosen = dict(gate)
    planner = ({"runtime": chosen["runtime"], "template_role": plan.implementer_roles[0],
                "slot": free_visible_slot(document)} if is_planner(gate) else None)
    if planner is not None:
        print_func(f"switchyard: the Planner takes display slot {planner['slot']}"
                   if planner["slot"] is not None
                   else "switchyard: all six display slots are taken, so the Planner runs in the background")
    try:
        document = with_plan_gate(document, owner=None if planner is not None else owner(gate), planner=planner)
    except ValueError as exc:
        raise SystemExit(f"switchyard: {exc}") from None
    return dataclasses.replace(plan, workflow=validate(document, project=plan.project))


def record_planner_runtime(config_path: Path, *, plan: Sequence[tuple[str, str]], owner_user: str = "") -> None:
    """A Planner's own model and effort on its projected launcher entry, not its template's."""
    from scripts.router_onboarding import _read, _rewrite

    if not is_planner(plan):
        return
    chosen = dict(plan)
    payload = _read(config_path, owner_user)
    entry = next((role for role in payload.get("roles", []) if role.get("role") == PLANNER_ROLE), None)
    if entry is None:
        raise SystemExit(f"switchyard: {config_path} has no projected {PLANNER_ROLE} role; nothing was started")
    for key in ("model", "effort"):
        entry.pop(key, None)
        if chosen.get(key):
            entry[key] = chosen[key]
    _rewrite(config_path, payload, owner_user=owner_user)
