"""The interactive role plan `switchyard new` asks for, and what it turns the answers into.

`_prompt_switchyard_role_plan` asks whether to include the designer role and
whether to use ephemeral benches (SYRD-1259). When ephemeral benches are chosen
(interactively or via `--ephemeral`), it skips the audit and implementer-list
questions, uses the default template roles underneath, asks one model
and effort for all auditors and one for all implementers, skips Router, and
offers no implementer owners for research or the plan gate. Otherwise it asks
whether to include the audit role, lets the operator pick implementer roles
from the conventional list (`NEW_PROJECT_CONVENTIONAL_IMPLEMENTER_ROLES`,
defaulting to `NEW_PROJECT_DEFAULT_IMPLEMENTER_ROLES`, through
`_implementer_roles_field`) or name their own, adds `ops`, which every new
project has as it has a Director (SYRD-929), and walks every role through its
model, which decides its runtime, and effort (`_prompt_role_runtime_plan`,
SYRD-1096). Model lists are read as
the owner account only when that account exists (`_owner_account_exists`);
otherwise nobody is asked and the operator is told the choice is confirmed
later. `_prompt_switchyard_role_choices` returns just the role/runtime pairs.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-422), in their original
order. The launcher imports this module and re-exports all seven names;
`scripts/new_project_phases.py` still reaches the prompt through the launcher.
Everything the seven read -- each other included, and the launcher's prompt
helpers, field builders, role selection type, CLI defaults, owner command
prefix, the prompt schema and the runtime catalog and terminal selector -- is
read through the launcher at call time, so a suite that rebinds one there still
intercepts it. The only definition-time defaults are the `input` and `print`
builtins. `pwd` is the shared module, so a `team_launcher.pwd.getpwnam` patch
reaches `_owner_account_exists`. The two annotation-only types are imported
under TYPE_CHECKING. This module imports `team_launcher` only inside the
functions, when they run.
"""

from __future__ import annotations

import pwd
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

if TYPE_CHECKING:
    from scripts.team_launcher import RoleSelection
    from scripts.ticket_board.prompt_schema import Field


#: `ops` is in neither: every new project has it, as it has a Director, so it is not offered (SYRD-929).
NEW_PROJECT_DEFAULT_IMPLEMENTER_ROLES = ("main",)
NEW_PROJECT_CONVENTIONAL_IMPLEMENTER_ROLES = (
    ("main", "core/domain implementation and integration"),
    ("app", "application/UI work"),
    ("research", "investigation, design support, and unknowns"),
    ("perf", "measurement and performance work"),
)


def _implementer_roles_field() -> Field:
    """The conventional roles as things to pick, not a string to compose.

    The list was already printed -- and then the answer was read as one
    comma-separated line, so a typo in the middle of it was a role nobody asked
    for and a role nobody noticed was missing. The same names, selectable, with
    `main` as the default and a deliberate path to a role of
    one's own (SYRD-115). Those take a list, and a name that is not one is
    refused by name and in words, not by its pattern (SYRD-929).
    """
    from scripts import team_launcher as launcher

    def validate(value: str) -> str:
        if value.strip().lower() == "cancel":
            # The word that cancels a question is never a role, wherever it is typed (SYRD-931).
            raise ValueError(f"{value.strip()!r} is not a role name: it is the word that cancels a question")
        if not launcher.ROLE_RE.fullmatch(value.strip().lower()):
            raise ValueError(f"{value.strip()!r} is not a role name: lower-case letters, digits, - and _, "
                             "starting with a letter (64 at most)")
        return launcher._validate_new_project_implementer_role(value, context="implementer role")

    # ops typed on the numbered line is accepted, as every new project has it; the role plan keeps one (SYRD-930).
    validate.always_included = ("ops",)  # type: ignore[attr-defined]
    return launcher.Field(
        name="roles",
        kind=launcher.KIND_MULTI,
        title="Implementer roles",
        description="ops and the Director are always included; choose any others",
        choices=tuple(
            launcher.Choice(role, role, description)
            for role, description in launcher.NEW_PROJECT_CONVENTIONAL_IMPLEMENTER_ROLES
        ),
        default=tuple(launcher.NEW_PROJECT_DEFAULT_IMPLEMENTER_ROLES),
        allow_custom=True,
        custom_title="Your roles",
        validate=validate,
    )


def _prompt_role_runtime_plan(
    role: str,
    *,
    default_cli: str,
    configured: RoleSelection | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    owner_args: Sequence[str] = (),
    unverified_because: str = "",
    interactive: bool = True,
    input_func: Callable[[str], str] = input,
    print_func: Callable[[str], None] = print,
    label: str = "",
    #: '' when no question comes before this one; else going back raises `terminal_select.Back`.
    back_label: str = "",
    #: The model and effort Enter takes on a runtime, for a role with recommendations of its own.
    recommended: Callable[[str], str] | None = None,
    effort_default: Callable[[str], str] | None = None,
) -> RoleSelection:
    """One role: its model, which decides its runtime, then its effort.

    The model is chosen from one list of every CLI's models (`model_rows`,
    SYRD-1096), `default_cli`'s recommended one taken by Enter. The effort
    question is not asked at all for a runtime that discards it -- `agy` drops
    an effort level before it reaches the command line, and a question whose
    answer is thrown away should not be asked (SYRD-115).
    """
    from scripts import team_launcher as launcher
    from scripts import model_rows

    held = configured or launcher.RoleSelection(role=role, cli="")
    default_runtime = held.cli or default_cli
    runtimes = tuple(choice.value for choice in launcher._runtime_choices())
    if default_runtime not in runtimes:
        runtimes = (*runtimes, default_runtime)
    runtime, model = model_rows.ask(
        role, runtimes=runtimes, default_runtime=default_runtime,
        recommended=held.model or (recommended(default_runtime) if recommended else None),
        current=(default_runtime, held.model) if held.model else None,
        runner=runner, owner_args=owner_args, unverified_because=unverified_because, label=label,
        back_label=back_label, interactive=interactive, input_func=input_func, print_func=print_func,
    )
    effort = ""
    if launcher.runtime_catalog.runtime_takes_effort(runtime):
        field = launcher._effort_field(
            role, configured=held.effort or (effort_default(runtime) if effort_default else ""),
            **({"label": label} if label else {}))
        effort = launcher.terminal_select.select_one(
            field, {"runtime": runtime}, interactive=interactive,
            input_func=input_func, print_func=print_func,
        )
    return launcher.RoleSelection(role=role, cli=runtime, model=model, effort=effort)


def _prompt_switchyard_role_plan(
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    #: Whose CLI context the model lists come from. A catalog is a property of
    #: an ACCOUNT, not of a host: `agy models` on the operator's login and on
    #: the tenant owner's are different lists, and the one that matters is the
    #: owner's, because that is the account the role will run as. Asking the
    #: wrong one is how `test2` was configured with a slug its own owner does
    #: not recognise (SYRD-250).
    owner_user: str = "",
    owner_home: Path | None = None,
    input_func: Callable[[str], str] = input,
    print_func: Callable[[str], None] = print,
    #: SYRD-915: False when `--ephemeral [--concurrency N]` already chose the benches.
    ask_benches: bool = True,
    #: SYRD-1092: whether the project could make money, which decides what a role may be given.
    commercial: bool = True,
) -> tuple[RoleSelection, ...]:
    """Every role of a new project, chosen rather than typed."""
    from scripts import team_launcher as launcher
    from scripts import model_menu
    from scripts.ticket_board import model_policy

    # The account usually does not exist yet: `switchyard new` chooses its
    # roles before it creates anybody, and it must keep choosing before it
    # creates anybody -- nothing may be mutated before the plan review. So the
    # owner-scoped list is simply not available here, and the honest thing is
    # to say which account could not be asked and that the choice will be
    # confirmed once it can be. Pretending otherwise is what shipped the first
    # time: the recorded fallback offered `gemini-3.7-flash-high`, the very
    # slug test2 was misconfigured with (SYRD-250 DAT).
    owner_exists = launcher._owner_account_exists(owner_user)
    owner_args = (
        launcher._owner_command_env_args(owner_user, owner_home, [])
        if owner_user and owner_home is not None
        else ()
    )
    # One guard, and it is this one. When the owner cannot be asked, NOBODY is
    # asked: leaving the runner in place would enumerate whoever is TYPING and
    # label their models "listed in this account" -- the original defect, moved
    # into the code meant to fix it. Withholding the runner is what makes that
    # impossible; withholding the prefix as well would only look careful.
    catalog_runner = runner if owner_exists else None
    # Why the lists are only recorded ones is said once, before the first model question, and each list is then
    # just marked "recorded" -- not the whole sentence again for every role (SYRD-783).
    unverified_because = launcher.runtime_catalog.SAID_ONCE if owner_user and not owner_exists else ""
    include_designer = launcher._prompt_bool("Include designer role", default=True, input_func=input_func)
    from scripts import benches_onboarding

    # SYRD-1259: ask about ephemeral workers before audit and the implementer list, so choosing them skips both.
    benches = None
    if ask_benches:
        chosen_benches = benches_onboarding.prompt_benches(input_func=input_func, print_func=print_func)
        if chosen_benches:
            benches = launcher.RoleSelection(benches_onboarding.MARKER, str(benches_onboarding.concurrency(chosen_benches)))
    ephemeral = not ask_benches or benches is not None
    if ephemeral:
        include_audit = True
        implementers: tuple[str, ...] = (*launcher.NEW_PROJECT_DEFAULT_IMPLEMENTER_ROLES, "ops")
    else:
        include_audit = launcher._prompt_bool("Include audit role", default=True, input_func=input_func)
    fixed: list[str] = []
    if include_designer:
        fixed.append("designer")
    fixed.append("director")
    if include_audit:
        fixed.append("audit")

    if not ephemeral:
        try:
            implementers = launcher.terminal_select.select_many(
                launcher._implementer_roles_field(), input_func=input_func, print_func=print_func
            )
        except launcher.terminal_select.Cancelled as exc:  # SYRD-931: a cancel says so
            raise SystemExit(exc.refusal("implementer roles")) from None
        if not implementers:
            raise SystemExit("switchyard: at least one implementer role is required")
        # Every new project has ops, as it has a Director: added after the others, once, however it was also named (SYRD-929).
        implementers = (*(role for role in implementers if role != "ops"), "ops")

    # Every model question below lists only what this project may use (SYRD-1096).
    with model_menu.project_policy(model_policy.Policy(commercial=commercial, declared=True)):
        if unverified_because:
            print_func(launcher.runtime_catalog.recorded_catalog_note(owner_user))
        plan: list[Any] = []

        def ask_role(role: str, default_cli: str, *, label: str = "", back_label: str = "") -> Any:
            policy = model_policy.Policy(commercial=commercial, declared=True)
            who = label or role
            while True:
                try:
                    chosen = launcher._prompt_role_runtime_plan(
                        role, default_cli=default_cli, runner=catalog_runner, owner_args=owner_args,
                        unverified_because=unverified_because,
                        input_func=input_func, print_func=print_func,
                        **({"label": label} if label else {}), **({"back_label": back_label} if back_label else {}),
                    )
                except launcher.terminal_select.Back:
                    raise
                except launcher.terminal_select.Cancelled as exc:
                    # A cancel at a model or effort question used to escape as a traceback (SYRD-931).
                    raise SystemExit(exc.refusal(f"{who} {exc}")) from None
                refused = model_policy.refusal(policy, chosen.cli, chosen.model, where=f"role {who}")
                if not refused:
                    return chosen
                print_func(f"switchyard: {refused}")  # SYRD-1092: asked again, rather than refused at the end

        # The questions in order, so going back asks the one before (SYRD-1096).
        questions = [(role, launcher.NEW_PROJECT_ROLE_CLI_DEFAULTS.get(role, "claude"),
                      "ephemeral auditors" if ephemeral and role == "audit" else "") for role in fixed]
        questions += ([(implementers[0], "codex", "ephemeral implementers")] if ephemeral
                      else [(role, "codex", "") for role in implementers])
        answered: list[Any] = []
        while len(answered) < len(questions):
            role, default_cli, label = questions[len(answered)]
            try:
                answered.append(ask_role(role, default_cli, label=label,
                                         back_label="Go back to the role before" if answered else ""))
            except launcher.terminal_select.Back:
                answered.pop()
        if ephemeral:
            shared = answered.pop()
            answered += [launcher.RoleSelection(role=role, cli=shared.cli, model=shared.model, effort=shared.effort)
                         for role in implementers]
        plan.extend(answered)

        # Optional and off by default; inside the same owner-catalog guard (SYRD-599).
        # With ephemeral benches, any free implementer takes the next admitted ticket, so Router is not offered.
        if not ephemeral:
            from scripts import router_onboarding

            router = router_onboarding.prompt_router(
                implementers, runner=catalog_runner, owner_args=owner_args, unverified_because=unverified_because,
                input_func=input_func, print_func=print_func,
            )
            if router is not None:
                plan.append(router)
        # The Detective, likewise (SYRD-1231).
        from scripts import detective_onboarding

        detective = detective_onboarding.prompt_detective(
            runner=catalog_runner, owner_args=owner_args, unverified_because=unverified_because,
            input_func=input_func, print_func=print_func,
        )
        if detective is not None:
            plan.append(detective)
        # The documentation gate, likewise optional and off by default (SYRD-624).
        from scripts import documentation_onboarding

        documentation = documentation_onboarding.prompt_documentation(
            implementers, runner=catalog_runner, owner_args=owner_args, unverified_because=unverified_because,
            input_func=input_func, print_func=print_func,
        )
        if documentation is not None:
            plan.append(documentation)
        # The research stage, likewise optional and off by default (SYRD-842).
        # With ephemeral benches, only off or a dedicated Researcher is offered (SYRD-1259).
        from scripts import research_onboarding

        research = research_onboarding.prompt_research(
            () if ephemeral else implementers, runner=catalog_runner, owner_args=owner_args,
            unverified_because=unverified_because, input_func=input_func, print_func=print_func,
        )
        # The plan gate, likewise optional and off by default: owned by the designer, an implementer, or a Planner (SYRD-843, SYRD-1030).
        # With ephemeral benches, implementers are not offered (SYRD-1259).
        from scripts import plan_onboarding

        gate = plan_onboarding.prompt_plan(
            [entry.role for entry in plan if entry.role == "designer"] + ([] if ephemeral else list(implementers)),
            runner=catalog_runner, owner_args=owner_args, unverified_because=unverified_because,
            input_func=input_func, print_func=print_func,
        )
        plan.extend(entry for entry in (research, gate, benches) if entry is not None)
    return tuple(plan)


def _prompt_switchyard_role_choices(
    *,
    input_func: Callable[[str], str] = input,
    print_func: Callable[[str], None] = print,
) -> tuple[tuple[str, str], ...]:
    """The role/runtime pairs, for callers that want only those."""
    from scripts import team_launcher as launcher

    return tuple(
        (selection.role, selection.cli)
        for selection in launcher._prompt_switchyard_role_plan(
            input_func=input_func, print_func=print_func
        )
        if selection.role not in ("router", "detective", "librarian", "documentation-gate", "researcher", "research-stage",
                                  "plan-gate", "planner")
    )


def _owner_account_exists(owner_user: str) -> bool:
    """Whether there is an account to ask anything of yet.

    A `switchyard new` chooses its roles' models before it creates the owner,
    so "cannot enumerate" and "does not exist yet" are different answers that
    used to look identical (SYRD-250 DAT).
    """
    if not owner_user:
        return False
    try:
        pwd.getpwnam(owner_user)
    except KeyError:
        return False
    return True
