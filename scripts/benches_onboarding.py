"""Ephemeral benches as a choice made when a project is created (SYRD-915).

"Default ephemeral" is off by default. When it is on, the project gets a concurrency N (default 1): N ephemeral
implementers and N ephemeral auditors (`ephemeral_benches.py`) in place of persistent ones. The persistent Director
stays, and so does every other role the project has.

* **Chosen** by `switchyard new --ephemeral [--concurrency N]`, or by the interactive question after the role plan,
  whose default is off.
* **Recorded** in the project design artifact as `project.benches = {"ephemeral": true, "concurrency": N}`. No
  field, or `{"ephemeral": false}`, is off. Preview, apply and a retry from the artifact all read this record.
* **Applied** by `new_project_command` last, after the other optional stages. The project's persistent implementer
  and auditor, which the role plan still names (one of each at least), become the benches' templates and are left
  inactive. `ephemeral_benches.enable` composes it, and the launcher config records the concurrency and what
  `switchyard ephemeral <project> disable` would restore.

An existing project chooses it, or resizes, with `switchyard ephemeral <project>` from its Director's pane. An upgrade
never reads this record.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, Callable, Sequence

from scripts import ephemeral_benches

CHOICES = (1, 2, 3, 4, 6, 8)


def benches_field() -> Any:
    from scripts import team_launcher as launcher

    return launcher.Field(
        name="benches",
        kind=launcher.KIND_SINGLE,
        title="Ephemeral benches (optional)",
        description=(
            "Default ephemeral: instead of persistent implementers and an auditor, the project runs N interchangeable "
            "implementers and N auditors, each ticket in a fresh session. Any free implementer takes the next "
            "admitted ticket, so no implementer is chosen by hand. The Director stays as it is. A Director can switch "
            "to it, resize it or switch back later with `switchyard ephemeral`."
        ),
        choices=(
            launcher.Choice("off", "off", "persistent implementers and auditor, as chosen above"),
            *(launcher.Choice(f"n:{n}", f"ephemeral, concurrency {n}", f"{n} implementer(s) and {n} auditor(s)")
              for n in CHOICES),
        ),
        default="off",
    )


MARKER = "ephemeral-benches"


def prompt_selection(
    *,
    implementers: Sequence[str] = (),
    research: Any = None,
    plan_gate: Any = None,
    ask_research: Callable[[], Any],
    ask_plan: Callable[[], Any],
    ask_audit: Callable[[], None] | None = None,
    input_func: Callable[[str], str],
    print_func: Callable[[str], None],
) -> tuple[Any, Any, Any]:
    """(research, plan gate, benches) as the guided role plan settles them. The benches' selection is one
    `RoleSelection`, `MARKER` with the concurrency in place of a runtime, which `split_role_plan` takes out before any
    role is created; None is off.

    Benches that cannot compose with the audit, research or plan answer are refused and asked about again, never
    ending the wizard (SYRD-1077, SYRD-1088): the person asks the benches question again, or changes the answer in
    the way first. `ask_research` and `ask_plan` may replace theirs; `ask_audit`, given only when the role plan has
    no audit role, adds it."""
    from scripts import team_launcher as launcher

    while True:
        chosen = prompt_benches(input_func=input_func, print_func=print_func)
        if not chosen:
            return research, plan_gate, None
        conflict = _wizard_conflict(chosen, include_audit=ask_audit is None, implementers=implementers,
                                    research=research, plan_gate=plan_gate)
        if conflict is None:
            return research, plan_gate, launcher.RoleSelection(MARKER, str(concurrency(chosen)))
        answer, why = conflict
        print_func(why)
        try:
            change = launcher.terminal_select.select_one(
                change_field(answer), input_func=input_func, print_func=print_func)
        except launcher.terminal_select.Cancelled as exc:  # SYRD-931: a cancel says so
            raise SystemExit(exc.refusal("the ephemeral benches")) from None
        if change == "research":
            research = ask_research()
        elif change == "plan":
            plan_gate = ask_plan()
        elif change == "audit":
            ask_audit()
            ask_audit = None


def _wizard_conflict(benches: Sequence[tuple[str, str]], *, include_audit: bool, implementers: Sequence[str],
                     research: Any, plan_gate: Any) -> tuple[str, str] | None:
    from scripts import plan_onboarding, research_onboarding

    if not include_audit:
        return "audit", NEEDS_AUDIT
    _, plan_record = plan_onboarding.split_role_plan((plan_gate,) if plan_gate is not None else ())
    _, research_record = research_onboarding.split_role_plan((research,) if research is not None else ())
    return owner_conflict(benches, implementer_roles=implementers, plan=plan_record, research=research_record)


def change_field(answer: str) -> Any:
    """What to change after a refusal: the benches, or the `audit`, `research` or `plan` answer in their way."""
    from scripts import team_launcher as launcher

    named, kept, again = {
        "audit": ("the audit role", "the role plan without audit",
                  "include it: choose its runtime, model and effort, then the benches"),
        "research": ("the research stage", "the research stage as chosen",
                     "answer the research stage again, then the benches"),
        "plan": ("the plan gate", "the plan gate as chosen", "answer the plan gate again, then the benches"),
    }[answer]
    return launcher.Field(
        name="benches-conflict",
        kind=launcher.KIND_SINGLE,
        title="Which answer to change",
        description="Your other answers are kept.",
        choices=(
            launcher.Choice("benches", "the benches", f"ask about them again; off keeps {kept}"),
            launcher.Choice(answer, named, again),
        ),
        default="benches",
    )


def split_role_plan(role_plan: Sequence[Any]) -> tuple[tuple[Any, ...], tuple[tuple[str, str], ...]]:
    """The roles to create, and the benches' record, out of one guided plan."""
    roles = tuple(entry for entry in role_plan if entry.role != MARKER)
    chosen = next((entry for entry in role_plan if entry.role == MARKER), None)
    return roles, (record(int(chosen.cli)) if chosen is not None else ())


def prompt_benches(*, input_func: Callable[[str], str], print_func: Callable[[str], None]) -> tuple[tuple[str, str], ...]:
    """The record for the interactive answer: () for off."""
    from scripts import team_launcher as launcher

    try:
        answer = launcher.terminal_select.select_one(benches_field(), input_func=input_func, print_func=print_func)
    except launcher.terminal_select.Cancelled as exc:  # SYRD-931: a cancel says so
        raise SystemExit(exc.refusal("the ephemeral benches")) from None
    if isinstance(answer, str) and answer.startswith("n:"):
        return record(int(answer.split(":", 1)[1]))
    return ()


def record(concurrency: int) -> tuple[tuple[str, str], ...]:
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not (
            1 <= concurrency <= ephemeral_benches.MAX_CONCURRENCY):
        raise SystemExit(f"switchyard: --concurrency must be a whole number from 1 to "
                         f"{ephemeral_benches.MAX_CONCURRENCY}: {concurrency!r}")
    return (("concurrency", str(concurrency)),)


def from_flags(ephemeral: bool, concurrency: int | None) -> tuple[tuple[str, str], ...] | None:
    """`--ephemeral [--concurrency N]`: the record, or None when neither flag was given (ask, or keep the artifact's)."""
    if concurrency is not None and not ephemeral:
        raise SystemExit("switchyard: --concurrency is the ephemeral benches' size; give it with --ephemeral")
    if not ephemeral:
        return None
    return record(ephemeral_benches.DEFAULT_CONCURRENCY if concurrency is None else concurrency)


def concurrency(benches: Sequence[tuple[str, str]]) -> int:
    return int(dict(benches).get("concurrency", "0") or 0)


def summary_line(benches: Sequence[tuple[str, str]]) -> str:
    if not benches:
        return "switchyard: Ephemeral benches: off -- persistent implementers and auditor, as chosen"
    n = concurrency(benches)
    return (f"switchyard: Ephemeral benches: on, concurrency {n} -- {n} implementer(s) (impl-1..) and {n} auditor(s) "
            "(auditor-1..), each ticket in a fresh session; any free implementer takes the next admitted ticket")


NEEDS_AUDIT = ("switchyard: ephemeral benches need Audit: the auditor bench is modelled on the project's "
               "auditor. Include audit in the role plan, or leave the benches off")


def require_audit(benches: Sequence[tuple[str, str]], *, include_audit: bool) -> None:
    if benches and not include_audit:
        raise SystemExit(NEEDS_AUDIT)


def owner_conflict(
    benches: Sequence[tuple[str, str]],
    *,
    implementer_roles: Sequence[str],
    plan: Sequence[tuple[str, str]] = (),
    research: Sequence[tuple[str, str]] = (),
) -> tuple[str, str] | None:
    """Which answer, `research` or `plan`, ephemeral benches cannot compose with, and why; None when they can:
    - research owned by the *only* implementer leaves nobody for the implementer bench to replace (pointing to a
      dedicated Researcher); with two or more implementers, the research owner stays active and the bench replaces
      the others;
    - a plan gate owned by an implementer the bench will deactivate (pointing to the dedicated Planner or designer);
      an implementer that also owns research stays active and keeps the plan."""
    if not benches:
        return None
    impls = set(implementer_roles)
    res_choice = dict(research)
    res_owner = res_choice.get("role") if res_choice.get("stage") == "role" and res_choice.get("role") in impls else None
    replaced = impls - ({res_owner} if res_owner else set())
    if res_owner is not None and not replaced:
        return "research", (
            f"switchyard: ephemeral benches cannot run when research is owned by {res_owner!r}, the only implementer: "
            "no implementer is left for the bench to replace. Choose a dedicated Researcher (or add another "
            "implementer), or leave the benches off"
        )
    plan_owner = dict(plan).get("owner", "off")
    if plan_owner in replaced:
        return "plan", (
            f"switchyard: ephemeral benches cannot run with a plan gate owned by implementer {plan_owner!r}: "
            "the benches deactivate persistent implementers. Choose the dedicated Planner (or designer) to own the "
            "plan, or leave the benches off"
        )
    return None


def artifact_benches(raw: object, *, path: Path) -> tuple[tuple[str, str], ...]:
    """`project.benches` out of a design artifact. Absent, null or `{"ephemeral": false}` is off."""
    if raw is None:
        return ()
    if not isinstance(raw, dict) or not set(raw) <= {"ephemeral", "concurrency"} or not isinstance(
            raw.get("ephemeral"), bool):
        raise SystemExit(f"{path} field 'project.benches' must be {{\"ephemeral\": true, \"concurrency\": N}}, or "
                         "{\"ephemeral\": false}")
    if not raw["ephemeral"]:
        return ()
    value = raw.get("concurrency", ephemeral_benches.DEFAULT_CONCURRENCY)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= ephemeral_benches.MAX_CONCURRENCY:
        raise SystemExit(f"{path} field 'project.benches.concurrency' must be a whole number from 1 to "
                         f"{ephemeral_benches.MAX_CONCURRENCY}")
    return record(value)


def artifact_payload(benches: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {"ephemeral": True, "concurrency": concurrency(benches)} if benches else {}


def plan_with_benches(plan: Any, *, benches: Sequence[tuple[str, str]], role_clis: Sequence[tuple[str, str]],
                      repository: Path, worktree_base: Path | None = None,
                      print_func: Callable[[str], None] = print) -> tuple[Any, dict[str, Any]]:
    """`plan` with both benches declared in its workflow, and the record its launcher config keeps."""
    from scripts.router_onboarding import plan_document
    from scripts.ticket_board.workflow_config import validate

    document = plan.workflow if plan.workflow is not None else plan_document(
        plan, role_clis=role_clis, repository=repository, label="Ephemeral benches", print_func=print_func)
    try:
        composed = ephemeral_benches.enable(document, project=plan.project, concurrency=concurrency(benches),
                                            worktree_base=worktree_base)
    except ephemeral_benches.BenchRefusal as refusal:
        raise SystemExit(f"switchyard: ephemeral benches: {refusal}") from None
    try:
        workflow = validate(composed.document, project=plan.project)
    except ValueError as refusal:  # said as `new`'s refusal, never a traceback
        raise SystemExit(f"switchyard: ephemeral benches: the composed workflow is refused: {refusal}") from None
    return dataclasses.replace(plan, workflow=workflow), launcher_record(workflow, composed.snapshot)


def launcher_record(document: Any, snapshot: Any) -> dict[str, Any]:
    """The launcher config's two keys for a project on benches: its implementer bench as the `worker_pool` (so
    `worker-pool` verbs and demand start serve it), and `ephemeral` (the concurrency, and what disable restores)."""
    impl = ephemeral_benches.members(document, ephemeral_benches.IMPLEMENTER_BENCH)
    runtime = next((str(role.get("runtime") or "") for role in document.get("roles") or []
                    if impl and role.get("name") == impl[0]), "")
    return {
        "worker_pool": {"name": ephemeral_benches.IMPLEMENTER_BENCH, "runtime": runtime, "size": len(impl),
                        "kind": ephemeral_benches.IMPLEMENTER, "presentation": "on-demand", "ephemeral": True},
        "ephemeral": {"concurrency": len(impl), "restore": snapshot},
    }
