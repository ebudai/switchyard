"""A new project's declared workflow: composed once for real, and once before anything exists (SYRD-934).

`compose` is the chain `new_project_command` runs on its plan: the workflow the plan describes (or the one it was
given), then each option the design chose -- Router, the documentation gate, the research stage, the plan gate, the
Detective and the ephemeral benches, in that order; and batch testing, which every new project has on (SYRD-1223). Each step refuses with
SystemExit when it cannot compose.

`preflight` runs that same chain on the same choices before `switchyard new` asks "Proceed?". It builds the plan as
`new_project_command` will -- `build_plan` only computes names and paths -- and prints nothing. Without it, a plan
that cannot be composed was refused in phase 3, after phase 2 had made the owner account, the repository and the
onboarding docs, as rlg's was.

`compose` reads every composer from its module when it runs, so a suite that stands one in still intercepts it.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Sequence


def compose(
    plan: Any,
    *,
    router: Sequence[tuple[str, str]] = (),
    documentation: Any = (),
    research: Any = (),
    plan_gate: Any = (),
    detective: Any = (),
    benches: Any = (),
    role_clis: Sequence[tuple[str, str]],
    repository: Path,
    print_func: Callable[[str], None] = print,
) -> tuple[Any, dict]:
    """`plan` declaring its workflow with every chosen option; and the benches' launcher record (empty without them)."""
    from scripts import router_onboarding

    # Every new tenant declares a workflow (SYRD-860): the one its plan describes, composed as adopt-workflow composes
    # one for an older tenant, so the composers work on it at once; a workflow given to it is used instead.
    plan = router_onboarding.declared_by_default(plan, role_clis=role_clis, repository=repository,
                                                 print_func=print_func)
    wf = getattr(plan, "workflow", None)
    if isinstance(wf, dict):
        from scripts.ticket_board.provider_fallback import refuse_retired_role_fallbacks

        try:
            refuse_retired_role_fallbacks(wf)
        except ValueError as exc:
            raise SystemExit(f"switchyard: {exc}") from None
    # Router before anything is rendered, so the packet, root's record and the launcher config all carry it (SYRD-599).
    if router:
        plan = router_onboarding.plan_with_router(plan, router=router, role_clis=role_clis, repository=repository,
                                                  print_func=print_func)
    # The documentation gate after Router, so both are in one document (SYRD-624).
    if documentation:
        from scripts import documentation_onboarding

        plan = documentation_onboarding.plan_with_documentation_gate(
            plan, documentation=documentation, role_clis=role_clis, repository=repository, print_func=print_func)
    # The research stage after both (SYRD-842).
    if research:
        from scripts import research_onboarding

        plan = research_onboarding.plan_with_research_stage(
            plan, research=research, role_clis=role_clis, repository=repository, print_func=print_func)
    # The plan gate after them all (SYRD-843).
    if plan_gate:
        from scripts import plan_onboarding

        plan = plan_onboarding.plan_with_plan_gate(
            plan, gate=plan_gate, role_clis=role_clis, repository=repository, print_func=print_func)
    # The Detective judges what test batches leave over, so the plan says first that it tests in batches (SYRD-1231).
    if detective:
        from scripts import detective_onboarding

        plan = detective_onboarding.plan_with_detective(tested_in_batches(plan, print_func=print_func), detective=detective)
    # The ephemeral benches last: they replace the persistent implementer and auditor every stage above may name
    # (SYRD-915). Their record goes to the launcher config beside the projection.
    bench_record: dict = {}
    if benches:
        from scripts import benches_onboarding

        plan, bench_record = benches_onboarding.plan_with_benches(
            plan, benches=benches, role_clis=role_clis, repository=repository, print_func=print_func)
    return tested_in_batches(plan, print_func=print_func), bench_record


def tested_in_batches(plan: Any, *, print_func: Callable[[str], None] = print) -> Any:
    """`plan` declaring that the project tests in batches (SYRD-1223), as every new project does; a workflow that says how
    already is left as it is. The hand-offs then carry the rule, and the Director is told when a batch is due."""
    from scripts.ticket_board.batch_testing import DECLARED_KEY, DEFAULT_EVERY

    workflow = getattr(plan, "workflow", None)
    if not isinstance(workflow, dict) or DECLARED_KEY in workflow:
        return plan
    print_func(f"switchyard: tests run in batches: a ticket runs only the tests it touches, and main is tested whole once per "
               f"{DEFAULT_EVERY} tickets (`ticket-board-write batch-testing off` from the Director's pane turns it off)")
    return replace(plan, workflow={**workflow, DECLARED_KEY: {"every": DEFAULT_EVERY}})


def preflight(
    *,
    project: str,
    project_name: str,
    owner_user: str,
    repository: Path,
    implementer_roles: Sequence[str],
    include_designer: bool,
    include_audit: bool,
    audit_roles: Sequence[str],
    role_clis: Sequence[tuple[str, str]],
    router: Sequence[tuple[str, str]] = (),
    documentation: Any = (),
    research: Any = (),
    plan_gate: Any = (),
    detective: Any = (),
    benches: Any = (),
    workflow_config: Path | None = None,
) -> Any:
    """Compose the project's workflow from the choices, silently, before anything is created; SystemExit if it cannot.

    The workflow is the one phase 3 will start from: `--workflow-config`, else the one the plan describes. (A design
    artifact carrying a workflow of its own is refused as it is loaded, before this runs.) The refusal is the one phase 3 would give, so it says what is wrong. Returns the
    composed plan."""
    from scripts import team_launcher as launcher
    # From their own modules: the same functions the launcher re-exports, so a suite that stands in the launcher's
    # `build_plan` to observe phase 3 is not answered by this earlier, silent build.
    from scripts.project_onboarding import seed_director_onboarding
    from scripts.ticket_board.project_provision import build_plan

    workflow = launcher._load_json(workflow_config) if workflow_config else None
    plan = build_plan(
        project=project,
        project_name=project_name,
        workflow=seed_director_onboarding(workflow, repository)[0] if workflow else None,
        owner_user=owner_user,
        project_repository=repository,
        implementer_roles=implementer_roles,
        include_designer=include_designer,
        include_audit=include_audit,
        audit_roles=audit_roles,
    )
    composed, _record = compose(plan, router=router, documentation=documentation, research=research,
                                plan_gate=plan_gate, detective=detective, benches=benches, role_clis=role_clis, repository=repository,
                                print_func=lambda _line: None)
    return composed
