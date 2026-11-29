"""`team-launcher new`: provision a project from its design artifact, through the existing phases.

`new_project_command` loads the project's design artifact, resolves the source,
repository, worktree and role choices, prechecks the host, writes the board
plan and launcher artifacts, renders and (with --execute) installs the
privileged artifacts, and records the rollout. `_new_project_artifact_dir`
names the default output directory and `recorded_provisioning_command` wraps
the privileged step in the rollout recorder.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-426), in their original
order. The launcher imports this module and re-exports all three names; its
`main` still dispatches `new` to the launcher's name, and
`scripts/new_project_phases.py` still reads it there. Everything the three read
-- each other included, and the launcher's config and artifact helpers, the
design-artifact loader, the precheck, the plan builder and writers, the
privileged renderer and installer, the desktop and onboarding steps and the
role-account migration -- is read through the launcher at call time, so a suite
that rebinds one there still intercepts it. The definition-time defaults -- the
port and socket probes and `subprocess.run` -- are the objects the launcher
bound: the probes are imported from the module the launcher imports them from.
This module imports `team_launcher` only inside the functions, when they run.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping

from scripts.new_project_precheck import _path_exists, _tcp_port_in_use


def recorded_provisioning_command(project: str, script_name: str) -> str:
    """How an operator runs the provisioning packet so it records itself.

    `script_name` is a path, and callers pass an absolute one: the packet is run
    from a journal, a Polkit transaction or whatever directory the operator was
    in, and none of those is a promise about the cwd (SYRD-149).
    """
    from scripts import team_launcher as launcher

    recorder = launcher._rollout_recorder_path()
    if recorder is None:
        return f"bash {shlex.quote(script_name)}"
    return " ".join(
        [
            "sudo",
            shlex.quote(str(recorder)),
            shlex.quote(project),
            "--label",
            "provisioning",
            "--",
            "bash",
            shlex.quote(script_name),
        ]
    )


def _new_project_artifact_dir(project: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"{project}-team-launcher-new."))


def new_project_command(
    project: str,
    *,
    from_artifact: Path | None = None,
    owner_user: str | None = None,
    owner_home: Path | None = None,
    desktop_policy: Path | None = None,
    port: int | None = None,
    database: str | None = None,
    source_repo: Path | None = None,
    workflow_config: Path | None = None,
    commit_git_dir: str | None = None,
    repository: Path | None = None,
    output_dir: Path | None = None,
    director_onboarding: Path | None = None,
    execute: bool = False,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    port_in_use: Callable[[int], bool] = _tcp_port_in_use,
    socket_exists: Callable[[Path], bool] = _path_exists,
    require_owner_user: bool | None = None,
    enable_owner_linger: bool = True,
    upstream_report_url: str = "",
    upstream_report_token_file: str = "",
    #: Chosen per role by the selectors, when this came from an interactive
    #: `switchyard new`. A scripted run passes neither and the generated
    #: configuration carries no model or effort, exactly as before (SYRD-115).
    role_models: Mapping[str, str] | None = None,
    role_efforts: Mapping[str, str] | None = None,
    #: The owner and project directory `switchyard new` already decided and confirmed, before it handed the
    #: artifact's directory to that owner. Root acts for those, never for what the artifact says by now (SYRD-758).
    decided: tuple[str, Path] | None = None,
    print_func: Callable[[str], None] = print,
) -> int:
    from scripts import team_launcher as launcher

    if execute and dry_run:
        raise SystemExit("team-launcher: --execute and --dry-run are mutually exclusive")
    effective_source_repo = (source_repo or launcher._repo_root()).expanduser().resolve(strict=False)
    from scripts import owner_writes

    artifact_document = None
    if from_artifact and decided is not None:
        # `switchyard new` has handed the artifact's directory to the owner by now, so as root it is read once, by
        # descriptor from the owner's roots -- the decided project directory among them -- never through a link the
        # owner left; every decision below is taken from that one read (SYRD-758).
        owner_writes.trust_project_root(*decided)
        if owner_writes.root_writes_in(decided[0], from_artifact):
            artifact_document = owner_writes.read_owner_json(decided[0], from_artifact)
    design_artifact = launcher.load_project_design_artifact(
        from_artifact, expected_project=project,
        **({"document": artifact_document} if artifact_document is not None else {})) if from_artifact else None
    if design_artifact is not None:
        if owner_user is not None or repository is not None:
            raise SystemExit("team-launcher: --from owns owner/repository answers; do not also pass --owner-user or --repository")
        effective_owner = design_artifact.owner_user
        # As named, never resolved: root trusts it as the owner's project root below (SYRD-666).
        effective_repository = launcher._resolve_project_path(design_artifact.repository)
        if decided is not None:
            if effective_owner != decided[0]:
                raise SystemExit(
                    f"switchyard: {from_artifact} now names {effective_owner!r} as {project}'s owner, but this run "
                    f"decided on {decided[0]!r} before handing the artifact's directory over; root acts only for "
                    "the owner it decided. Nothing more was created.")
            effective_owner, effective_repository = decided
        remote = design_artifact.remote
        default_branch = design_artifact.default_branch
        worktree_policy = design_artifact.worktree_policy
        ticket_prefix = design_artifact.ticket_prefix
        project_name = design_artifact.project_name
        design_document = design_artifact.design_document if design_artifact.include_designer else None
        implementer_roles = design_artifact.implementer_roles
        role_clis = design_artifact.role_clis
        # A checked-in artifact reproduces the whole choice, not just the
        # runtime: an explicit argument still wins, so nothing a caller passes
        # is overridden by the file (SYRD-115).
        role_models = role_models or dict(design_artifact.role_models)
        role_efforts = role_efforts or dict(design_artifact.role_efforts)
        from scripts import hermes_local_profile  # SYRD-692: the artifact's local model service roles

        role_local, role_models = hermes_local_profile.new_project_roles(design_artifact, role_models, print_func=print_func)
        include_designer = design_artifact.include_designer
        include_audit = design_artifact.include_audit
        audit_roles = design_artifact.audit_roles
        board_service_traversal = bool(design_artifact.capability_grants.get("board_service_traversal", True))
    else:
        if repository is None:
            raise SystemExit("team-launcher: new project requires --repository for the project's working checkout")
        effective_owner = (owner_user or launcher._default_new_project_owner(project)).strip()
        effective_repository = launcher._resolve_project_path(repository)
        remote = "origin"
        default_branch = "main"
        worktree_policy = "shared"
        ticket_prefix = None
        project_name = project
        design_document = None
        role_local = {}
        implementer_roles = launcher.DEFAULT_PROJECT_IMPLEMENTER_ROLES
        role_clis = launcher._default_role_cli_pairs(implementer_roles, include_designer=True, include_audit=True)
        include_designer = True
        include_audit = True
        audit_roles = ("audit",)
        board_service_traversal = True
    # Where the owner is decided -- the artifact, --owner-user or the default -- and before anything is created: a
    # uid-0 owner would send every root write for it down its by-path branch (SYRD-763), and a name
    # that is not a plain account name may be read as a uid further on (SYRD-765).
    refusal = owner_writes.new_owner_refusal(
        effective_owner, str(from_artifact) if design_artifact is not None else "--owner-user")
    if refusal:
        raise SystemExit(refusal)
    # The project directory this command was handed is root's own choice of where the owner's project lives: root's
    # writes for the owner go there by descriptor, while it is a real directory the owner owns (SYRD-608).
    owner_writes.trust_project_root(effective_owner, effective_repository)
    if worktree_policy not in launcher.WORKTREE_POLICIES:
        raise SystemExit(f"team-launcher: worktree policy must be one of {sorted(launcher.WORKTREE_POLICIES)}")
    plan = launcher.build_plan(
        project=project,
        project_name=project_name,
        workflow=launcher.seed_director_onboarding(
            json.loads(workflow_config.read_text())
            if workflow_config
            else (artifact_document if artifact_document is not None else launcher._load_json(from_artifact)).get("workflow")
            if from_artifact
            else None,
            effective_repository,
        )[0],
        owner_user=effective_owner,
        owner_home=owner_home,
        # The human at the keyboard, so they can run `switchyard <project>`
        # afterwards without sudo and without becoming the owner account.
        control_user=launcher.resolve_control_user(
            project, invoking_user=launcher.invoking_human(), owner_user=effective_owner
        ),
        port=port,
        database=database,
        source_repo=effective_source_repo,
        # The tenant's own checkout, which is not the release the artifacts are
        # rendered from. Passing the release where this was meant is what made
        # the packet confine nothing (SYRD-156).
        project_repository=effective_repository,
        commit_git_dir=commit_git_dir,
        ticket_prefix=ticket_prefix,
        implementer_roles=implementer_roles,
        board_service_traversal=board_service_traversal,
        include_designer=include_designer,
        include_audit=include_audit,
        audit_roles=audit_roles,
    )
    # Every new tenant declares a workflow (SYRD-860): the one its plan describes, composed as adopt-workflow composes
    # one for an older tenant, so the composers -- research stage, plan gate, Router, documentation gate, Publisher --
    # work on it at once. `--workflow-config`, or a workflow an artifact carries, is used instead; the options below
    # compose onto whichever it is. The legacy table seed stays only for tenants provisioned before.
    from scripts import router_onboarding

    plan = router_onboarding.declared_by_default(plan, role_clis=role_clis, repository=effective_repository,
                                                 print_func=print_func)
    # Router, when the design chose it, is declared before anything is rendered,
    # so the packet, root's record and the launcher config all carry it (SYRD-599).
    router = design_artifact.router if design_artifact is not None else ()
    if router:
        plan = router_onboarding.plan_with_router(
            plan, router=router, role_clis=role_clis, repository=effective_repository, print_func=print_func
        )
    # The documentation gate the same way, after Router so both are in one document (SYRD-624).
    documentation = design_artifact.documentation if design_artifact is not None else ()
    if documentation:
        from scripts import documentation_onboarding

        plan = documentation_onboarding.plan_with_documentation_gate(
            plan, documentation=documentation, role_clis=role_clis, repository=effective_repository,
            print_func=print_func,
        )
    # And the research stage, after both (SYRD-842).
    research = getattr(design_artifact, "research", ()) if design_artifact is not None else ()
    if research:
        from scripts import research_onboarding

        plan = research_onboarding.plan_with_research_stage(
            plan, research=research, role_clis=role_clis, repository=effective_repository, print_func=print_func)
    # And the plan gate, after them all (SYRD-843).
    plan_gate = getattr(design_artifact, "plan", ()) if design_artifact is not None else ()
    if plan_gate:
        from scripts import plan_onboarding

        plan = plan_onboarding.plan_with_plan_gate(
            plan, gate=plan_gate, role_clis=role_clis, repository=effective_repository, print_func=print_func)
    # And the ephemeral benches, last: they replace the persistent implementer and auditor every stage above may
    # name (SYRD-915). Their record goes to the launcher config beside the projection.
    benches = getattr(design_artifact, "benches", ()) if design_artifact is not None else ()
    bench_record: dict = {}
    if benches:
        from scripts import benches_onboarding

        plan, bench_record = benches_onboarding.plan_with_benches(
            plan, benches=benches, role_clis=role_clis, repository=effective_repository, print_func=print_func)
    launcher.precheck_new_project(
        plan,
        source_repo=effective_source_repo,
        repository=effective_repository,
        runner=runner,
        port_in_use=port_in_use,
        socket_exists=socket_exists,
        config_dir=None,
        registry_dir=None,
        require_owner_user=execute if require_owner_user is None else require_owner_user,
    )
    if execute and os.geteuid() != 0:
        # Executing means root runs the packet, and root runs only a copy it
        # staged itself. A packet the caller wrote can be replaced by the
        # caller's own account between any check and root opening it, so a
        # directory the caller owns, however closed, is no root trust boundary
        # (SYRD-607).
        raise SystemExit(
            f"team-launcher: --execute runs {plan.project}'s provisioning packet as root, and root runs only a copy "
            f"it staged itself: re-run it as root (`sudo team-launcher {plan.project} new --execute ...`), or "
            "drop --execute to review the packet. Nothing was written or run."
        )
    # Made absolute as named, never resolved: under `switchyard new` this is the tenant's provision directory, and
    # resolving it would follow a link the tenant left at `.switchyard` to wherever it points (SYRD-611).
    artifact_dir = Path(os.path.abspath((output_dir or launcher._new_project_artifact_dir(plan.project)).expanduser()))
    if os.geteuid() == 0 and not execute:
        # Root's dry run writes its artifacts by path, so never into a tenant's tree, where a link the tenant left
        # would redirect them (SYRD-666). `switchyard new` always executes; this is `team-launcher <p> new`. Whatever
        # chose the directory: a temporary one root just made is no safer in a tenant's tree, where the tenant can
        # rename it and put a link in its place (Audit of b4a2b905).
        holder = owner_writes.tenant_root_holding(artifact_dir, plan.owner_user)
        if holder:
            remedy = ("name an output directory of your own or root's with --new-output-dir" if output_dir is None
                      else "name an output directory of your own or root's, or leave --new-output-dir out")
            raise SystemExit(
                f"team-launcher: a dry run as root writes {plan.project}'s artifacts by path, and {artifact_dir} is in "
                f"{holder}'s tree; {remedy}. Nothing was written into it."
            )
    if os.geteuid() == 0 and not owner_writes.root_writes_in(plan.owner_user, artifact_dir):
        # Outside the owner's roots every artifact below is written by path, executing or not: only into a directory
        # nobody but root can change -- not another tenant's tree, nor anything else somebody could plant a link in
        # (SYRD-759; the dry run's own tenant-tree refusal above is SYRD-666's).
        problem = owner_writes.root_alone_directory(artifact_dir)
        if problem:
            raise SystemExit(
                f"team-launcher: root writes {plan.project}'s artifacts into {artifact_dir} by path, and only root may "
                f"be able to change it ({problem}); name an output directory only root controls with "
                "--new-output-dir, or leave it out. Nothing was written into it.")
    if desktop_policy is not None:
        from scripts.desktop_access import validate_policy
        selected = {"mode": "headless"} if str(desktop_policy) == "headless" else launcher._load_json(desktop_policy)
        selected = validate_policy(selected, project=plan.project, tenant=plan.owner_user)
        if owner_writes.root_writes_in(plan.owner_user, artifact_dir):
            # Root's own record in the tenant's provision directory, by descriptor from the owner's root (SYRD-611).
            owner_writes.write_root_record(plan.owner_user, artifact_dir / "desktop-policy.json",
                                           (json.dumps(selected, indent=2, sort_keys=True) + "\n").encode(),
                                           mode=0o600, parents_mode=0o755)
        else:
            artifact_dir.mkdir(parents=True, exist_ok=True)
            launcher._write_json_atomic(artifact_dir / "desktop-policy.json", selected)
    # The rollout must hand each role the tree it works in, so record those
    # paths on the plan before the operator artifact is rendered (SYRD-39).
    _role_worktree_base = launcher._new_project_worktree_base(plan.project, plan.owner_user)
    plan = replace(
        plan,
        role_worktrees=tuple(
            (role, str(_role_worktree_base / role)) for role, _account in plan.role_accounts
        ),
    )
    from scripts import root_packet

    root_packet_path: Path | None = None
    if execute:
        # Root, as checked above. The provision directory is handed to the tenant, so root renders once
        # where only root can reach, keeps its own copy of everything it installs
        # or executes there, and runs the packet from that copy. The tenant's
        # directory gets a record made from the same bytes, never the source of
        # what runs; a copy root cannot stage stops everything here (SYRD-39,
        # SYRD-607).
        rendered_privileged, mirrored_privileged = root_packet.stage_root_packet(
            plan, enable_owner_linger=enable_owner_linger
        )
        root_packet_path = mirrored_privileged / root_packet.PACKET_NAME
        record_problem = root_packet.publish_packet_record(
            artifact_dir, rendered_privileged, root_copy=mirrored_privileged, owner_user=plan.owner_user
        )
        print_func(
            f"switchyard: root installs {plan.project} units, grants and SQL from {mirrored_privileged}, "
            f"and runs its own {root_packet.PACKET_NAME} there "
            f"(sha256 {root_packet.digest(rendered_privileged[root_packet.PACKET_NAME])})"
        )
        if record_problem:
            print_func(f"switchyard: {record_problem}")
    else:
        launcher.write_artifacts(plan, artifact_dir, enable_owner_linger=enable_owner_linger)
    config_path = launcher.write_new_project_launcher_artifacts(
        plan,
        artifact_dir,
        repository=effective_repository,
        project_name=project_name,
        artifact_path=from_artifact,
        design_document=design_document,
        director_onboarding=director_onboarding,
        implementer_roles=implementer_roles,
        role_clis=role_clis,
        role_models=role_models,
        role_efforts=role_efforts,
        include_designer=include_designer,
        include_audit=include_audit,
        audit_roles=audit_roles,
        remote=remote,
        default_branch=default_branch,
        worktree_policy=worktree_policy,
        upstream_report_url=upstream_report_url.strip(),
        upstream_report_token_file=upstream_report_token_file.strip(),
        print_func=print_func,
        **({"role_local": role_local} if role_local else {}),
        **({"launcher_extra": bench_record} if bench_record else {}),
    )
    if router:
        router_onboarding.record_router_runtime(config_path, from_artifact, router=router, owner_user=plan.owner_user)
    if documentation:
        documentation_onboarding.record_librarian_runtime(config_path, from_artifact, documentation=documentation,
                                                          owner_user=plan.owner_user)
    if research:
        research_onboarding.record_researcher_runtime(config_path, research=research, owner_user=plan.owner_user)
    if design_artifact is not None and from_artifact is not None:
        # The artifact writer copies the declared workflow into the design artifact, which may not carry one; every
        # tenant now has one, so take it out again, or a retry `switchyard new --from` refuses it (SYRD-860).
        router_onboarding.drop_artifact_workflow(from_artifact, owner_user=plan.owner_user)
    commands_path = artifact_dir / "operator-commands.sh"
    # The complete role-isolation handoff -- accounts, ownership, runtime,
    # tooling AND credential seeding -- is written beside the other artifacts, so
    # an operator who follows the printed instruction once has everything. It
    # used to be produced only by a later failed start, which meant doing exactly
    # what provisioning said still left the credential gaps open (SYRD-39).
    try:
        handoff_config = launcher.load_project_config(plan.project, config_path)
    except SystemExit:
        handoff_config = None
    if handoff_config is not None and launcher.role_isolation_gaps(handoff_config):
        handoff_path, handoff_problems = launcher.publish_role_account_migration(
            handoff_config, config_path=config_path, print_func=print_func
        )
        if handoff_path is not None:
            print_func(
                f"team-launcher: roles are not isolated yet; run {handoff_path} as an operator "
                "(safe to re-run) before starting them"
            )
        else:
            print_func(
                "team-launcher: roles are not isolated yet, and the migration script was not "
                "published where root can run it: " + "; ".join(handoff_problems)
            )
    if not execute:
        print_func(f"team-launcher: dry-run for {plan.project}; artifacts in {artifact_dir}")
        print_func(f"team-launcher: launcher config {config_path}")
        print_func("team-launcher: execution plan:")
        print_func("  sudo -v")
        # Never a packet path for root to run, and never a program from the
        # checkout the dry run ran from: whatever its caller owns, its caller can
        # change before an operator runs the command. The plan is the same `new`
        # again with --execute through the installed release's team-launcher,
        # proven root's from `/` down, so root renders, stages and runs its own
        # copy. A --source-repo goes with it only when it is root's too, since
        # the packet runs helpers from it. Every path is absolute, so neither
        # the directory the operator is in nor root's PATH chooses what runs
        # (SYRD-149, SYRD-607).
        script, unavailable = root_packet.trusted_launcher()
        if script is not None and source_repo is not None:
            problem = root_packet.root_controlled(source_repo.expanduser().resolve(strict=False))
            unavailable = f"--source-repo {source_repo} is not root's: {problem}" if problem else ""
        if script is None or unavailable:
            print_func(f"  (no root command: {unavailable}. Install the release to provision from, as "
                       "docs/team-launcher.md describes, and run this dry run again for the command.)")
        else:
            print_func("  " + root_packet.root_execute_command(
                plan.project,
                script=script,
                options=(
                    ("--from", from_artifact), ("--owner-user", owner_user), ("--repository", repository),
                    ("--desktop-policy", desktop_policy), ("--port", port), ("--database", database),
                    ("--source-repo", source_repo), ("--workflow-config", workflow_config),
                    ("--commit-git-dir", commit_git_dir), ("--new-output-dir", output_dir),
                    ("--upstream-report-url", upstream_report_url.strip()),
                    ("--upstream-report-token-file", upstream_report_token_file.strip()),
                ),
            ))
        print_func(
            f"team-launcher: that leaves a root-owned record of the run; read it with "
            f"`switchyard rollout-log {plan.project}` (SYRD-128)"
        )
        print_func("")
        print_func(commands_path.read_text(encoding="utf-8").rstrip("\n"))
        return 0
    print_func(f"team-launcher: provisioning {plan.project}; artifacts in {artifact_dir}")
    sudo_result = runner(["sudo", "-v"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if sudo_result.returncode != 0:
        stderr = str(getattr(sudo_result, "stderr", "") or "").strip()
        detail = f": {stderr}" if stderr else ""
        raise SystemExit(f"team-launcher: sudo authentication failed{detail}")
    # Recorded when the recorder is reachable, plain otherwise: provisioning a
    # project must not depend on the journal, but when it can be recorded it
    # should be, because this is the run whose evidence matters most and the
    # one an operator is least likely to still have a terminal for (SYRD-128).
    recorder = launcher._rollout_recorder_path()
    if recorder is not None:
        result = runner(
            ["sudo", str(recorder), plan.project, "--label", "provisioning",
             "--", "bash", str(root_packet_path)],
        )
        print_func(
            f"team-launcher: the run is recorded; read it with "
            f"`switchyard rollout-log {plan.project}`"
        )
    else:
        result = runner(["bash", str(root_packet_path)])
    if result.returncode != 0:
        raise SystemExit(f"team-launcher: provisioning failed with exit status {result.returncode}")
    config = launcher.load_project_config(plan.project, config_path)
    if config.desktop_access is not None:
        launcher.configure_project_desktop(config, config_path=config_path,
            helper=effective_source_repo / "scripts/desktop_access.py", runner=runner)
    from scripts.workflow_launcher import assign_projection_owner
    assign_projection_owner(config, config_path, runner=runner)
    print_func(f"team-launcher: provisioned {plan.project}; launcher config {config_path}")
    return 0
