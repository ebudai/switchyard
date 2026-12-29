"""Ephemeral benches as a choice made when a project is created (SYRD-915).

"Default ephemeral" is off by default. When it is on, the project gets a concurrency N (default 1): N ephemeral
implementers and N ephemeral auditors (`ephemeral_benches.py`) in place of persistent ones. The persistent Director
stays, and so does every other role the project has.

* **Chosen** by `switchyard new --ephemeral [--concurrency N]`, or by the interactive question right after the
  designer role, whose default is off (SYRD-1259).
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
            launcher.Choice("off", "off", "persistent implementers and auditor"),
            *(launcher.Choice(f"n:{n}", f"ephemeral, concurrency {n}", f"{n} implementer(s) and {n} auditor(s)")
              for n in CHOICES),
        ),
        default="off",
    )


MARKER = "ephemeral-benches"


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


def reviewed_role_plan(
    reviewed: Sequence[Any],
    benches: Sequence[tuple[str, str]],
    *,
    template_roles: Sequence[Any] = (),
) -> tuple[Any, ...]:
    """The role plan shown before confirmation: with benches on, show the benches instead of their template roles.

    Replaces `audit` with `ephemeral auditors (N)` and collapses the template
    implementer roles (e.g. `main`, `ops`) into one `ephemeral implementers (N)`
    entry keeping their runtime, model and effort (SYRD-1278).
    """
    from scripts import team_launcher as launcher

    n = concurrency(benches)
    if not n:
        return tuple(reviewed)
    implementer_templates = frozenset(
        entry.role for entry in template_roles if entry.role not in launcher.NEW_PROJECT_RESERVED_ROLE_NAMES
    )
    out: list[Any] = []
    emitted_implementers = False
    for entry in reviewed:
        if entry.role == "audit":
            out.append(launcher.RoleSelection(f"ephemeral auditors ({n})", entry.cli, entry.model, entry.effort))
        elif entry.role in implementer_templates:
            if not emitted_implementers:
                out.append(launcher.RoleSelection(f"ephemeral implementers ({n})", entry.cli, entry.model, entry.effort))
                emitted_implementers = True
        else:
            out.append(entry)
    return tuple(out)


NEEDS_AUDIT = ("switchyard: ephemeral benches need Audit: the auditor bench is modelled on the project's "
               "auditor. Include audit in the role plan, or leave the benches off")


def require_audit(benches: Sequence[tuple[str, str]], *, include_audit: bool) -> None:
    if benches and not include_audit:
        raise SystemExit(NEEDS_AUDIT)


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
