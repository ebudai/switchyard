"""Declarative role projection; workflow authorization remains in the board."""

from __future__ import annotations
import copy
import json
from pathlib import Path
from typing import Any

from scripts.ticket_board.workflow_config import role_presentation_label, validate


def _entry_cli(entry: dict[str, Any] | None) -> str:
    cli = (entry or {}).get("cli") or []
    return Path(str(cli[0])).name if cli else ""


def role_entry_settings(
    runtime: str,
    *,
    model: str = "",
    effort: str = "",
    default_model: str = "",
    retired: dict[str, Any] | None = None,
    template: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Model and effort to write onto a newly enabled or re-enabled optional role's projected launcher entry.

    Copies `template`'s model and effort ONLY when `template` runs the same CLI as `runtime`; otherwise clears both
    so `runtime`'s own default applies (never leaving another CLI's model or effort on the role). When a retired role
    is re-enabled on the same CLI it ran before, its own retired model and effort are kept unless overridden — except
    when that model is retired outright (`RETIRED_MODELS`), in which case `default_model` applies if given, else its
    catalog replacement (`retired_model_replacement`). Explicit `model` / `effort` apply on top, `default_model`
    applies when neither an explicit model nor a same-CLI retired entry supplies one, and effort is always cleared on
    runtimes that take none.
    """
    from scripts.ticket_board.runtime_catalog import (
        retired_model_refusal, retired_model_replacement, runtime_takes_effort)

    chosen_model = model.strip()
    chosen_effort = effort.strip()
    if chosen_model:
        refusal = retired_model_refusal(runtime, chosen_model)
        if refusal:
            raise ValueError(refusal)
    if chosen_effort and not runtime_takes_effort(runtime):
        raise ValueError(f"{runtime} takes no effort level")
    same_retired = retired is not None and _entry_cli(retired) == runtime
    base: dict[str, str] = {}
    if not same_retired:
        if template is not None and _entry_cli(template) == runtime:
            base = {"model": str(template.get("model") or ""), "effort": str(template.get("effort") or "")}
        else:
            base = {"model": "", "effort": ""}
    overrides: dict[str, str] = {}
    if chosen_model:
        overrides["model"] = chosen_model
    elif same_retired:
        retired_model = str((retired or {}).get("model") or "").strip()
        replacement = retired_model_replacement(runtime, retired_model) if retired_model else ""
        if replacement:
            if default_model:
                refusal = retired_model_refusal(runtime, default_model)
                if refusal:
                    raise ValueError(refusal)
                overrides["model"] = default_model
            else:
                overrides["model"] = replacement
    elif default_model:
        refusal = retired_model_refusal(runtime, default_model)
        if refusal:
            raise ValueError(refusal)
        overrides["model"] = default_model
    if chosen_effort:
        overrides["effort"] = chosen_effort
    elif not runtime_takes_effort(runtime):
        overrides["effort"] = ""
    return {**base, **overrides}


def project_roles(raw: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
    cfg = validate(document, project=raw["project"])
    result = copy.deepcopy(raw)
    prior = {r["role"]: r for r in raw.get("roles", [])}
    retired = copy.deepcopy(raw.get("retired_workflow_roles", {}))
    prior = {**retired, **prior}
    projected = []
    for spec in cfg["roles"]:
        name = spec["name"]
        if not spec["active"] or spec.get("runtime") is None:
            if name in prior:
                retired[name] = prior[name]
            continue
        existing = prior.get(name)
        template = existing or prior.get(spec.get("template_role", "")) or {}
        role = copy.deepcopy(template)
        # Dedicated role accounts are legacy migration input, never projected
        # runtime state. All role processes use the project account (SYRD-69).
        role.pop("run_as_user", None)
        # Runtime selection is bounded; preserve existing vendor arguments only
        # when the selected runtime matches the trusted local role template.
        if not role.get("cli") or role["cli"][0] != spec["runtime"]:
            role["cli"] = [spec["runtime"]]
        role.update(
            role=name,
            target=spec["target"],
            tmux_session=spec["target"].split(":")[0],
            live_commands=[spec["runtime"]],
        )
        role.pop("slot", None)
        role.pop("detached", None)
        # SYRD-135: popped unconditionally, so turning ephemerality off in the
        # document actually removes it from the generated config instead of
        # leaving the previous answer behind.
        role.pop("ephemeral", None)
        if spec.get("ephemeral"):
            role["ephemeral"] = True
        # SYRD-141: the pane label is computed here, where the document's kind
        # and any explicit override are both in hand, and written out whole.
        # The launcher then reads a label rather than re-deriving one, so the
        # generated file and the window always say the same thing.
        role["presentation_label"] = role_presentation_label(spec)
        if spec.get("slot") is None:
            role["detached"] = True
        else:
            role["slot"] = spec["slot"]
        if raw.get("worktree_base"):
            role["workdir"] = str(Path(raw["worktree_base"]) / name)
        elif raw.get("repository"):
            role["workdir"] = raw["repository"]
        env = role.setdefault("env", {})
        if name != spec.get("template_role", name):
            for key in [
                "SWITCHYARD_DESIGNER_ONBOARDING",
                "SWITCHYARD_PROJECT_ARTIFACT",
                "SWITCHYARD_PROJECT_DESIGN",
            ]:
                env.pop(key, None)
        env.pop("TICKET_BOARD_ROLE_ONBOARDING", None)
        if spec.get("onboarding"):
            env["TICKET_BOARD_ROLE_ONBOARDING"] = spec["onboarding"]
        # Popped unconditionally so clearing a prompt actually removes it from the
        # projected environment rather than leaving the previous one behind.
        env.pop("TICKET_BOARD_ROLE_ONBOARDING_PROMPT", None)
        if spec.get("onboarding_prompt"):
            env["TICKET_BOARD_ROLE_ONBOARDING_PROMPT"] = spec["onboarding_prompt"]
        # The phase-one bridge (SYRD-36) read a projected migration marker to tell an
        # unmigrated director from one who cleared their onboarding. SYRD-40 removed the
        # bridge, so nothing reads the marker; it is only popped, so a projection written
        # before the removal sheds it.
        env.pop("TICKET_BOARD_ROLE_ONBOARDING_MIGRATED", None)
        # SYRD-1032: popped unconditionally so turning api_credits billing off removes it
        # from the projected launch environment; set only when declared api_credits.
        env.pop("SWITCHYARD_ROLE_BILLING", None)
        if spec.get("billing") == "api_credits":
            env["SWITCHYARD_ROLE_BILLING"] = "api_credits"
        env.pop("SWITCHYARD_GLM_ENDPOINT", None)  # SYRD-1081: likewise, where a claude-glm role's requests go
        if spec.get("endpoint"):
            env["SWITCHYARD_GLM_ENDPOINT"] = spec["endpoint"]
        projected.append(role)
        retired.pop(name, None)
    active = {r["role"] for r in projected}
    for name, role in prior.items():
        if name not in active:
            retired[name] = role
    result.update(roles=projected, retired_workflow_roles=retired, workflow=cfg)
    return result


def _tenant_json(path: Path, owner_user: str) -> dict[str, Any] | None:
    """A tenant document projected from, or None when missing: as root for `owner_user`, read by descriptor -- a
    link at it or above it refused, so nothing root can read through one is carried into a tenant file (SYRD-612)."""
    from scripts import owner_writes

    if owner_writes.root_writes_for(owner_user):
        data = owner_writes.read_owner_bytes(owner_user, path)
        return None if data is None else json.loads(data.decode("utf-8"))
    return json.loads(path.read_text()) if path.exists() else None


def projection_files(config_path: Path, document: dict[str, Any], *, raw: dict[str, Any] | None = None,
                     owner_user: str = "") -> dict[Path, str]:
    """Every tenant file the declared workflow is projected into, as it should read for `document`.

    `raw` is the launcher config to project from when the caller holds a newer
    one than the file -- a runtime switch's rewritten role entry (SYRD-558).
    `owner_user`: whose tree these are, when root reads them (`_tenant_json`).
    """
    from scripts import team_launcher as launcher

    if raw is None:
        raw = _tenant_json(config_path, owner_user)
        if raw is None:
            raise FileNotFoundError(2, "No such file or directory", str(config_path))
    raw = copy.deepcopy(raw)
    document = validate(document, project=raw["project"])
    projected = project_roles(raw, document)
    layout = Path(projected["layout"])
    if not layout.is_absolute():
        layout = config_path.parent / layout
    visible = max(
        1, 1 + max((r.get("slot", -1) for r in projected["roles"]), default=-1)
    )
    files = {
        config_path: json.dumps(projected, indent=2, sort_keys=True) + "\n",
        layout: json.dumps(
            launcher._new_project_layout_payload(visible), indent=2, sort_keys=True
        )
        + "\n",
        config_path.parent
        / "workflow.json": json.dumps(validate(document), indent=2, sort_keys=True)
        + "\n",
    }
    plan_path = config_path.parent / "plan.json"
    plan = _tenant_json(plan_path, owner_user)
    if plan is not None:
        plan["workflow"] = validate(document)
        refresh_plan_role_accounts(plan, projected)
        files[plan_path] = json.dumps(plan, indent=2, sort_keys=True) + "\n"
    artifact_path = config_path.parent.parent / f'{projected["project"]}.project.json'
    artifact = _tenant_json(artifact_path, owner_user)
    if artifact is not None:
        artifact["workflow"] = document
        files[artifact_path] = json.dumps(artifact, indent=2, sort_keys=True) + "\n"
    return files


def tenant_workflow_copy(rendered: dict[str, bytes], *, project: str) -> dict[str, bytes]:
    """Root's generated files as the tenant's copies: `workflow.json` the projection, not root's record (SYRD-1007).

    The tenant's `workflow.json` is its projection of the board's declaration -- the bare document `projection_files`
    writes, for `workflow apply` and a runtime switch alike. Root's record of the same document (`project`, `digest`,
    `document`) is root's, kept in root's own provisioning directory. The upgrade republished the record over the
    projection, so after every upgrade the projection no longer matched the board's declaration, and only a no-op
    `set-role-runtime` brought it back. Here the record's document is validated for the project and written by
    `projection_files`' rule. A document that does not validate is left out, so the tenant's copy stays as it is:
    root never writes an unvalidated document as the tenant's projection. Every other file is passed through.
    """
    from scripts.ticket_board.project_provision import WORKFLOW_RECORD_NAME

    copies = {name: body for name, body in rendered.items() if name != WORKFLOW_RECORD_NAME}
    if WORKFLOW_RECORD_NAME not in rendered:
        return copies
    try:
        document = validate(json.loads(rendered[WORKFLOW_RECORD_NAME].decode("utf-8"))["document"], project=project)
        text = json.dumps(validate(document), indent=2, sort_keys=True) + "\n"
    except (ValueError, KeyError, TypeError):  # not UTF-8 JSON, no document, not a record, or refused
        return copies
    return {**copies, WORKFLOW_RECORD_NAME: text.encode("utf-8")}


def refresh_plan_role_accounts(plan: dict[str, Any], projected: dict[str, Any]) -> list[str]:
    """Erase legacy account projections; role membership now lives in PostgreSQL."""
    plan["role_accounts"] = []
    plan["role_worktrees"] = [
        [role["role"], str(role["workdir"])]
        for role in projected["roles"] if role.get("workdir")
    ]
    return []


def board_unit_role_account_gap(plan: dict[str, Any], provision_dir: Path) -> list[str]:
    """Roles the generated board unit cannot resolve a uid to yet.

    The unit carries the authoritative table, and only an operator can rewrite
    and install it, so a role added by a workflow document is configured on the
    board before the board can recognise its account. Saying which roles are in
    that state is the difference between a documented next step and a role that
    silently cannot write (SYRD-39).
    """
    return []


def prepare_role(config_path: Path, role_name: str, *, runner=None) -> None:
    """Prepare only the named role through established owner/trust/hook paths."""
    import subprocess
    from dataclasses import replace
    from scripts import team_launcher as launcher

    runner = runner or subprocess.run
    raw = json.loads(config_path.read_text())
    expected = project_roles(raw, raw["workflow"])
    if raw["roles"] != expected["roles"]:
        raise ValueError(
            "launcher roles differ from validated workflow; apply projection before preparation"
        )
    config = launcher.load_project_config(raw["project"], config_path)
    role = launcher._role_by_name(config, role_name)
    narrowed = launcher.prepare_project_desktop(
        replace(config, roles=[role]), runner=runner
    )
    role_runner = runner
    if config.run_as_user and launcher.current_user_name() != config.run_as_user:
        role_runner = launcher._owner_project_git_runner(
            owner_user=config.run_as_user,
            project_dir=config.repository or Path("/"),
            owned_roots=launcher._control_repository_owned_roots(config),
            runner=runner,
        )
    result = launcher.ensure_project_worktrees(
        narrowed, refresh=True, runner=role_runner
    )
    if not result.ok:
        raise RuntimeError(f"role worktree preparation failed: {result.failed_roles}")
    launcher.ensure_generated_project_pane_hooks(
        config,
        config_path=config_path,
        script_path=Path(launcher.__file__).with_name("team-launcher"),
        pane_state_dir=launcher.default_pane_state_dir_for_user(
            config.run_as_user, project=config.project
        ),
        runner=runner,
    )
    report = launcher.run_switchyard_launch_first_run_auth(narrowed, runner=runner)
    launcher.report_first_run_auth_warnings(report)
    if report.has_warnings:
        raise RuntimeError("role authentication/trust needs completion before start")


def assign_projection_owner(config, config_path: Path, *, runner) -> None:
    """Initial privileged provisioning hands generated controls to the tenant."""
    from scripts import team_launcher as launcher

    raw = launcher.read_owner_json(config.run_as_user, config_path)
    # Initially legacy projects need writable controls too: their first workflow
    # is applied after startup. Enumerate the projection paths without requiring
    # an existing workflow document or rendering a replacement configuration.
    layout = Path(raw["layout"])
    if not layout.is_absolute():
        layout = config_path.parent / layout
    files = [
        config_path,
        layout,
        config_path.parent / "workflow.json",
        config_path.parent / "plan.json",
        config_path.parent.parent / f'{raw["project"]}.project.json',
    ]
    # This is deliberately non-recursive: service receipts and unrelated host
    # paths are not part of tenant configuration ownership.
    for path in [config_path.parent, *files]:
        if path.exists():
            launcher.ensure_owner_file(config, path, runner=runner)
