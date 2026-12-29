"""The `switchyard` command dispatch: `switchyard_main`.

`switchyard_main` answers the wrapper's requires-root probe, reports an
installed release's version notice, and then hands each verb to its own
function -- the menu, help and version; new; the credential, identity,
registration, boundary, desktop, workflow, provisioning, upgrade, release,
publication, worker-pool, role, prompt, presentation, display, stop, start,
restart, teardown, status and model-validation verbs -- and, for a bare project name,
the ordinary launch, returning that command's answer.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-452's measured next
closure, SYRD-453). The launcher imports this module and re-exports the name,
so the `switchyard` wrappers and every caller of `team_launcher.switchyard_main`
still reach the same function. Everything it reads when it runs -- every
command function and parser, the project resolution and config loading, the
tenant, desktop and first-run checks, and the launcher's own file, from which
the team-launcher script beside it is named -- is read through the launcher,
so a suite that rebinds one there still intercepts it. Its four nested imports
are kept where they were. This module imports `team_launcher` only inside the
function, when it runs.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def switchyard_main(argv: list[str] | None = None) -> int:
    from scripts import team_launcher as launcher

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--switchyard-wrapper-requires-root"]:
        print("requires-root" if launcher.switchyard_invocation_requires_root(argv[1:]) else "no-root")
        return 0
    # Before the work, so it is read alongside whatever the command says rather
    # than scrolled past after it. `release_notice_lines` is silent unless this
    # process really is running from an installed release whose source checkout
    # is present and ahead of it, so an ordinary checkout run prints nothing.
    launcher.report_installed_release_version()
    if not argv:
        return launcher.switchyard_menu_command()
    if argv[0] in {"-h", "--help", "help"}:
        print(launcher.switchyard_help_text(), end="")
        return 0
    if argv[0] in {"--version", "version"}:
        print(launcher.switchyard_version_text())
        return 0
    from scripts import archived_copy

    archived = archived_copy.refusal(argv)  # SYRD-1085: one check, for every verb, before any of them loads a project
    if archived:
        print(archived)
        return 1
    if argv[0].casefold() == "new":
        args = launcher._build_switchyard_new_parser().parse_args(argv[1:])
        from scripts import benches_onboarding  # SYRD-915: --ephemeral [--concurrency N]

        return launcher.switchyard_new_command(
            slug=args.slug,
            agent_name=args.agent_name,
            project_name=args.project_name,
            project_path=args.project_path,
            from_artifact=args.from_artifact,
            source_repo=args.source_repo,
            workflow_config=args.workflow_config,
            commit_git_dir=args.commit_git_dir,
            output_dir=args.output_dir,
            agent_cli_policy=args.agent_cli_policy,
            agent_cli_sources=args.agent_cli_source,
            port=args.port,
            database=args.database,
            yes=args.yes,
            desktop_policy=args.desktop_policy,
            headless=args.headless,
            desktop_gui_user=args.desktop_gui_user,
            board_ui_users=args.board_ui_users,
            allow_existing_owner_user=args.allow_existing_owner_user,
            agy_credential_source=args.agy_credential_source,
            no_agy_credential=args.no_agy_credential,
            layout_mode=args.layout,
            git_init=not args.no_git_init,
            upstream_report_url=args.upstream_report_url,
            upstream_report_token_file=args.upstream_report_token_file,
            upstream_report_board=args.upstream_report_board,
            no_upstream_report=args.no_upstream_report,
            benches=benches_onboarding.from_flags(args.ephemeral, args.concurrency),
            **({} if args.commercial is None else {"commercial": args.commercial}),
            **({"allow_paid_openrouter": True} if args.allow_paid_openrouter else {}),
        )
    if argv[0].casefold() == "agy-credential":
        parser = argparse.ArgumentParser(prog="switchyard agy-credential")
        parser.add_argument("action", choices=("show", "set", "clear", "seed"))
        parser.add_argument("user", nargs="?", help="Unix user (set) or registered project slug (seed)")
        parser.add_argument("source_user", nargs="?", help="optional Unix user to seed from (seed only)")
        args = parser.parse_args(argv[1:])
        if args.action == "set" and not args.user:
            raise SystemExit("switchyard: agy-credential set requires a user name")
        return launcher.switchyard_agy_credential_command(
            args.action,
            source_user=args.user if args.action != "seed" else args.source_user,
            **({"project": args.user} if args.action == "seed" else {}),
        )
    if argv[0].casefold() == "seed-role-credentials":
        parser = argparse.ArgumentParser(prog="switchyard seed-role-credentials")
        parser.add_argument("project", help="registered project name or slug")
        parser.add_argument("--role", default="", help="seed only this role")
        parser.add_argument(
            "--reseed",
            action="store_true",
            help="replace credentials a role already has; the deliberate repair path",
        )
        args = parser.parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.switchyard_seed_role_credentials_command(
            config, role_name=args.role, reseed=args.reseed
        )
    if argv[0].casefold() == "set-owner-identity":
        parser = argparse.ArgumentParser(
            prog="switchyard set-owner-identity",
            description=(
                "Record which of the tenant owner's existing SSH keys this project publishes "
                "with, and select it for the forge. Creates no key and reads no private material."
            ),
        )
        parser.add_argument("project", help="registered project name or slug")
        parser.add_argument(
            "--key-name",
            default="",
            help="file name of an existing key pair in the owner's ~/.ssh, without a path",
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            help=(
                "for a tenant that does not publish to GitHub: clear a recorded GitHub identity "
                "from both plans and remove Switchyard's managed block"
            ),
        )
        parser.add_argument(
            "--host-alias",
            default="",
            help="an additional Host pattern the managed block should answer to",
        )
        parser.add_argument("--host", default="github.com", help="forge host, default github.com")
        parser.add_argument("--dry-run", action="store_true", help="say what would change")
        args = parser.parse_args(argv[1:])
        if args.clear == bool(args.key_name):
            parser.error("give exactly one of --key-name or --clear")
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        if args.clear:
            return launcher.clear_owner_github_identity_command(
                config, config_path=entry.config_path, dry_run=args.dry_run
            )
        return launcher.set_owner_github_identity_command(
            config,
            config_path=entry.config_path,
            key_name=args.key_name,
            host_alias=args.host_alias,
            host=args.host,
            dry_run=args.dry_run,
        )
    if argv[0].casefold() == "register":
        args = launcher._build_switchyard_register_parser().parse_args(argv[1:])
        return launcher.switchyard_register_command(args.config_path)
    if argv[0].casefold() == "repair-boundary":
        args = launcher._build_switchyard_repair_boundary_parser().parse_args(argv[1:])
        return launcher.switchyard_repair_boundary_command(args.project, apply=args.apply)
    if argv[0].casefold() == "local-model":
        # SYRD-691: the one host-wide local model service; its own parser, since it names no project.
        return launcher.switchyard_local_model_command(argv[1:])
    if argv[0].casefold() == "approve-desktop":
        args = launcher._build_switchyard_approve_desktop_parser().parse_args(argv[1:])
        return launcher.switchyard_approve_desktop_command(
            gui_user=args.gui_user,
            reference=args.reference,
            show=args.show,
            revoke=args.revoke,
        )
    if argv[0].casefold() == "rebind-workflow-panes":
        args = launcher._build_switchyard_rebind_workflow_panes_parser().parse_args(argv[1:])
        runtimes: dict[str, str] = {}
        for item in args.runtime:
            name, sep, value = item.partition("=")
            if not sep or not name.strip() or not value.strip():
                raise SystemExit(f"switchyard: --runtime takes ROLE=RUNTIME, not {item!r}")
            runtimes[name.strip()] = value.strip()
        slots: dict[str, int] = {}
        for item in args.slot:
            name, sep, value = item.partition("=")
            if not sep or not name.strip() or not value.strip().isdigit():
                raise SystemExit(f"switchyard: --slot takes ROLE=SLOT, not {item!r}")
            slots[name.strip()] = int(value.strip())
        return launcher.switchyard_rebind_workflow_panes_command(
            args.project, apply=args.apply, expect=args.expect, runtimes=runtimes, slots=slots,
            config_path=args.config_path,
        )
    if argv[0].casefold() == "rebind-director":
        # SYRD-738: the operator replaces a Director held by a provider safety hold; its own parser and journal.
        return launcher.switchyard_rebind_director_command(argv[1:])
    if argv[0].casefold() == "set-commercial":
        # SYRD-1092: the User's decision whether a project could make money; its own parser and journal.
        from scripts import project_commercial

        return project_commercial.main(argv[1:])
    if argv[0].casefold() == "break-glass":
        # SYRD-739: the operator's one-operation role for a provider safety hold; its own parser and journal.
        return launcher.switchyard_break_glass_command(argv[1:])
    if argv[0].casefold() == "migrate-workflow":
        args = launcher._build_switchyard_migrate_workflow_parser().parse_args(argv[1:])
        return launcher.switchyard_migrate_workflow_command(
            args.project, apply=args.apply, config_path=args.config_path
        )
    if argv[0].casefold() == "adopt-workflow":
        args = launcher._build_switchyard_adopt_workflow_parser().parse_args(argv[1:])
        return launcher.switchyard_adopt_workflow_command(
            args.project,
            apply=args.apply,
            despite_board=args.despite_board,
            from_live=args.from_live,
            replacing=args.replacing,
            add_role=args.add_role,
            config_path=args.config_path,
        )
    if argv[0].casefold() == "resume-provision":
        args = launcher._build_switchyard_resume_provision_parser().parse_args(argv[1:])
        return launcher.switchyard_resume_provision_command(
            args.project, source_repo=args.source_repo, config_path=args.config_path
        )
    if argv[0].casefold() == "upgrade":
        args = launcher._build_switchyard_upgrade_parser().parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.upgrade_project_command(
            config,
            config_path=entry.config_path,
            dry_run=args.dry_run,
            source_repo=args.source_repo,
            commit_git_dir=args.commit_git_dir,
            deploy_ref=args.deploy_ref,
            desktop_policy=args.desktop_policy,
            publish_remote=getattr(args, "publish_remote", ""),
            upstream_report_url=getattr(args, "upstream_report_url", "") or "",
            upstream_report_token_file=getattr(args, "upstream_report_token_file", "") or "",
            only=args.only,
            upstream_report_board=args.upstream_report_board,
            no_upstream_report=args.no_upstream_report,
            role_models=args.role_models,
            board_ui_users=args.board_ui_users,
        )
    if argv[0].casefold() == "install-shared-release":
        args = launcher._build_switchyard_install_shared_release_parser().parse_args(argv[1:])
        return launcher.switchyard_install_shared_release_command(
            args.commit, rollback=args.rollback, dry_run=args.dry_run
        )
    if argv[0].casefold() == "database-auth":
        return launcher.database_auth_command(argv[1:])
    if argv[0].casefold() == "privileged-action":
        args = launcher._build_switchyard_privileged_action_parser().parse_args(argv[1:])
        values: dict[str, str] = {}
        for item in args.values:
            key, sep, value = item.partition("=")
            if not sep or not key:
                raise SystemExit(f"switchyard: expected key=value, got {item!r}")
            if key in values:
                raise SystemExit(f"switchyard: {key} was given twice")
            values[key] = value
        from scripts.ticket_board import privileged_front_door

        return privileged_front_door.privileged_action_command(
            args.project,
            args.action,
            values,
            dry_run=args.dry_run,
            rollback_commands=lambda project: launcher.release_rollback_commands(project),
        )
    if argv[0].casefold() == "rollout-log":
        args = launcher._build_switchyard_rollout_log_parser().parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        # The registry entry's slug, which is the tenant's `project` field and
        # so the key the journal is written under. `entry.project` does not
        # exist and crashed every invocation of this command (SYRD-132); the
        # config is deliberately not loaded, because reading a record must keep
        # working for a tenant whose configuration does not.
        return launcher.rollout_log_command(entry.slug, attempt=args.attempt, output=args.output)
    if argv[0].casefold() == "publication-status":
        args = launcher._build_switchyard_publication_status_parser().parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.publication_status_command(
            config, config_path=entry.config_path, verify=args.verify
        )
    if argv[0].casefold() == "cutover-roles":
        args = launcher._build_switchyard_cutover_roles_parser().parse_args(argv[1:])
        print(
            f"switchyard: cutover-roles is retired for {args.project}; run `switchyard upgrade "
            f"{args.project}` to repatriate resumable state without creating or deleting accounts"
        )
        return 1
    # `adopt-conversation` shares this block: like finish-upgrade it is the control role's own write, run as the
    # caller on the project's own store (SYRD-694).
    if argv[0].casefold() in ("finish-upgrade", "adopt-conversation"):
        adopt = argv[0].casefold() == "adopt-conversation"
        args = (launcher._build_switchyard_adopt_conversation_parser() if adopt
                else launcher._build_switchyard_finish_upgrade_parser()).parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        if adopt:
            return launcher.adopt_conversation_command(
                config, config_path=entry.config_path, role=args.role, session_id=args.session_id,
                rollback=args.rollback, confirm=args.confirm, plan_json=args.plan_json,
            )
        return launcher.finish_upgrade_command(
            config,
            config_path=entry.config_path,
            dry_run=args.dry_run,
            source_repo=args.source_repo,
            commit_git_dir=args.commit_git_dir,
            deploy_ref=args.deploy_ref,
        )
    if argv[0].casefold() == "deploy-release":
        args = launcher._build_switchyard_deploy_release_parser().parse_args(argv[1:])
        return launcher.switchyard_deploy_release_command(args.project, commit=args.commit, rollback=args.rollback,
                                                          any_staged=args.any_staged)
    if argv[0].casefold() == "release-status":
        args = launcher._build_switchyard_release_status_parser().parse_args(argv[1:])
        return launcher.switchyard_release_status_command(args.project, close=args.close)
    if argv[0].casefold() == "ephemeral":  # SYRD-915: unprivileged, from the Director's pane, as worker-pool is
        from scripts import ephemeral_command

        return ephemeral_command.main(argv[1:])
    if argv[0].casefold() == "worker-pool":
        args = launcher._build_switchyard_worker_pool_parser().parse_args(argv[1:])
        if launcher.WORKER_POOL_ACTIONS[args.action] and not args.member.strip():
            raise SystemExit(
                f"switchyard: worker-pool {args.action} needs the worker it acts on, "
                f"e.g. `switchyard worker-pool {args.project} {args.action} <pool>-3`"
            )
        return launcher.switchyard_worker_pool_command(
            args.project,
            action=args.action,
            member=args.member.strip(),
            apply_changes=args.apply_changes,
            force=args.force,
            out=args.out,
            journal=args.journal,
            # Only the cohort verbs (SYRD-628) take these, so every other verb's call is as it was.
            **{key: value for key, value in (("dry_run", args.dry_run), ("watch", args.watch),
                                             ("interval", max(args.interval, 10.0)))
               if args.action in ("cohorts", "converge")},
        )
    if argv[0].casefold() == "add-role":
        args = launcher._build_switchyard_add_role_parser().parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.add_project_role_command(
            config,
            config_path=entry.config_path,
            role_name=args.role,
            cli=args.cli,
            audit_role=args.audit,
            detached=args.detached,
            slot=args.slot,
            relayout=args.relayout,
            start=not args.no_start,
            script_path=Path(launcher.__file__).resolve().with_name(launcher.TEAM_LAUNCHER_NAME),
            **({"local_qwen": True} if args.local_qwen else {}),  # SYRD-692: every other add is called as before
            **({"model": args.model} if args.model else {}),
        )
    if argv[0].casefold() == "board-skill":
        from scripts import board_skill_cli

        return board_skill_cli.main(argv[1:], prog="switchyard board-skill")
    if argv[0].casefold() == "onboarding-readiness":
        from scripts import onboarding_readiness

        return onboarding_readiness.main(argv[1:])
    # `vm`, `vm-upgrade`, `vm-restart` and `vm-install-release` share this block: like paste-image they cross from the
    # User's desktop into a project's VM (SYRD-1005, SYRD-1009, SYRD-1014).
    if argv[0].casefold() in ("paste-image", "vm", "vm-upgrade", "vm-restart", "vm-install-release", "vm-resize"):
        from scripts import paste_image

        return paste_image.main(argv[1:]) if argv[0].casefold() == "paste-image" else paste_image.vm_shell(argv)
    # `design-stage`, `router-role`, `documentation-gate`, `publisher`, `research-stage`, `plan-gate` and `detective-role`
    # share this block: like role-prompt they write the tenant's own declared workflow through
    # workflow_manage as the caller (SYRD-567, SYRD-599, SYRD-624, SYRD-625, SYRD-842, SYRD-843).
    if argv[0].casefold() in ("role-prompt", "design-stage", "router-role", "documentation-gate", "publisher",
                              "research-stage", "plan-gate", "detective-role"):
        design_stage = argv[0].casefold() == "design-stage"
        router = argv[0].casefold() == "router-role"
        detective = argv[0].casefold() == "detective-role"
        gate = argv[0].casefold() == "documentation-gate"
        publisher = argv[0].casefold() == "publisher"
        research = argv[0].casefold() == "research-stage"
        plan = argv[0].casefold() == "plan-gate"
        parser = argparse.ArgumentParser(
            prog=f"switchyard {argv[0].casefold()}",
            description=(
                "Add the optional design stage to a project's declared workflow: the designer "
                "owns design work and submits it to the Director's design review, which returns "
                "it or accepts it into triage. release_draft is unchanged."
            ) if design_stage else (
                "Turn the optional Router role on or off. Router chooses the implementation owner "
                "for work the Director routes to it, or hands it back to triage with a reason; "
                "implementers get implementer_kick_back for a misroute. Choose its model with "
                "switchyard set-role-runtime <project> router."
            ) if router else (
                "Turn the optional Detective on or off, on a project that tests in batches. When a batch leaves failures "
                "over, the board hands them to the Detective, all together: it decides what broke, corrects a wrongly "
                "blamed commit, and files one ticket per cause for the implementer whose commit did it, first in that "
                "queue. It changes no code and moves no ticket; it can recommend undoing a commit, which the Director "
                "decides. A batch that passes never wakes it. Without it the Director does this, with the same commands."
            ) if detective else (
                "Turn the optional documentation gate on or off. With it, the Director can require "
                "documentation review of a ticket (ticket-board-write require-documentation), which then "
                "waits after Implementation, before its reviews, for an approval with no change, a "
                "documentation commit on top of the candidate, or a return with findings. --runtime gives "
                "that decision to a Librarian role on that agent CLI; without it the Director decides, "
                "and no role or session is created."
            ) if gate else (
                "Turn the Publisher on or off. With it, work Audit approves waits in a publication "
                "stage while the Publisher -- a mechanical system actor with no model, pane or session, "
                "run by the board's listener -- publishes the exact approved candidate to the integration "
                "branch as a compare-and-swap fast-forward, then hands it on to User Review or Final "
                "Sign-Off; a research finding the Director accepts goes on to Done. When main has moved on, it "
                "puts the approved change on the new main itself, if main changed none of its files and it is "
                "still the same change there. A candidate it cannot publish either way goes back to its "
                "implementer (a finding to its researcher), anything else to the "
                "Director. Without it the Director integrates by hand, as before."
            ) if publisher else (
                "Turn the optional research stage on or off. With it, the Director writes a research ticket's "
                "brief -- the question, a timebox and what a usable answer looks like (ticket-board-write "
                "research-brief, or create-ticket --research) -- and starts it (start-research). The researcher keeps "
                "its conversation between research tickets unless the brief says --new-topic. The research "
                "role submits one finding: a commit of one file, the ticket's own under the research directory, "
                "or a no-commit reason that is the finding. Audit reviews its evidence when the ticket keeps "
                "needs_audit, and the finding comes back to the Director in triage to close on (publish-finding, "
                "where the Publisher runs and the finding has a commit), act on with new tickets, or return. The Director is told once when a timebox passes with no finding; the board "
                "stops nothing. Plain enable declares a new detached Researcher on agy with gemini-4-neon-low; "
                "--role gives the research to an existing role instead, and --runtime and --model choose the "
                "Researcher's own. disable is refused while a ticket is in Research or its review."
            ) if research else (
                "Turn the optional plan gate on or off. With it, one owner keeps the project's implementation plan "
                "-- milestones, deliverables, tickets, with a machine-readable index -- and changes it only through "
                "plan tickets, which Audit reviews against its plan checklist and the User approves. The Director "
                "scopes tickets from the approved plan and never edits it: each ticket names its deliverable, or is "
                "unplanned with a reason, before it enters Implementation, and what the plan does not cover is a "
                "scope change (ticket-board-write request-scope-change). --owner gives the plan to an existing role "
                "(the designer, or an Implementation owner); --owner planner --runtime <cli> declares a dedicated "
                "Planner (scoped to plan tickets and left alone by ephemeral benches); --runtime <cli> alone declares "
                "a new Designer. To move the plan from an implementer to a Planner, close or cancel any open plan "
                "ticket, run disable (the approved plan and ticket deliverables stay in the board), then enable "
                "--owner planner --runtime <cli>. disable is refused while a plan ticket is open and retires a Planner."
            ) if plan else (
                "Show, set, or clear the onboarding prompt a role receives when its next "
                "conversation starts fresh. A running conversation is never interrupted or "
                "rewritten: a changed prompt is used by the next fresh session or an "
                "explicit role restart."
            ),
        )
        if router:
            parser.add_argument("action", choices=("enable", "disable"))
            parser.add_argument("--runtime", help="enable: the agent CLI Router runs on")
            parser.add_argument("--template-role", help="enable: the role whose launcher entry Router starts from; "
                                                        "never its model or effort")
            parser.add_argument("--model", help="enable: Router's model; default claude-haiku-5-5 on claude, the "
                                                "runtime's own default on any other")
            parser.add_argument("--effort", help="enable: Router's effort; default high on claude, the runtime's own "
                                                 "default on any other")
        if detective:
            parser.add_argument("action", choices=("enable", "disable"))
            parser.add_argument("--runtime", help="enable: the agent CLI the Detective runs on (default claude)")
            parser.add_argument("--template-role", help="enable: the role whose launcher entry it starts from; never its "
                                                        "model or effort")
            parser.add_argument("--model", help="enable: the Detective's model; default claude-sonnet-5-6 on claude, the "
                                                "runtime's own default on any other")
            parser.add_argument("--effort", help="enable: the Detective's effort; default high on claude, the runtime's own "
                                                 "default on any other")
        if gate:
            parser.add_argument("action", choices=("enable", "disable"))
            parser.add_argument("--runtime", help="enable: the agent CLI a Librarian runs on; without it the "
                                                  "Director decides and no role is created")
            parser.add_argument("--template-role", help="enable --runtime: the role whose launcher entry the "
                                                        "Librarian starts from (its model and effort only when it "
                                                        "runs the same CLI)")
        if publisher:
            parser.add_argument("action", choices=("enable", "disable"))
        if plan:
            parser.add_argument("action", choices=("enable", "disable"))
            parser.add_argument("--owner", help="enable: the existing role that owns the plan, or `planner` with --runtime")
            parser.add_argument("--runtime", help="enable: the agent CLI a new Designer (alone) or Planner (with --owner planner) runs on")
            parser.add_argument("--model", help="enable --owner planner --runtime: the Planner's model")
            parser.add_argument("--effort", help="enable --owner planner --runtime: the Planner's effort")
            parser.add_argument("--template-role", help="enable --runtime: the role whose launcher entry a new "
                                                        "Designer or Planner starts from (its model and effort only "
                                                        "when it runs the same CLI)")
            parser.add_argument("--plan-file", help="enable: the plan file (default docs/implementation-plan.md)")
            parser.add_argument("--decision-log", help="enable: the decision log (default docs/decision-log.md)")
            parser.add_argument("--max-lines", type=int, help="enable: the plan's size limit (default 1500 lines)")
        if research:
            parser.add_argument("action", choices=("enable", "disable"))
            parser.add_argument("--role", help="enable: an existing role that does the research")
            parser.add_argument("--runtime", help="enable: the agent CLI a new Researcher role runs on (default agy)")
            parser.add_argument("--model", help="enable: a new Researcher's model (default gemini-4-neon-low on "
                                                "agy; on any other runtime, the template role's when it runs the "
                                                "same CLI, else the runtime's own default)")
            parser.add_argument("--template-role", help="enable --runtime: the role whose launcher entry the "
                                                        "Researcher starts from (its model and effort only when it "
                                                        "runs the same CLI, on any runtime but agy)")
            parser.add_argument("--research-directory", help="enable: where findings files go in the repository "
                                                             "(default docs/research)")
        if design_stage or router or detective or gate or publisher or research or plan:
            parser.add_argument(
                "--dry-run", action="store_true",
                help="print the document and projection it would apply, and change nothing",
            )
        else:
            parser.add_argument("action", choices=("show", "set", "clear"))
            parser.add_argument("role")
        parser.add_argument(
            "--project",
            default=os.environ.get("TICKET_BOARD_PROJECT", ""),
            help="project name or slug; defaults to TICKET_BOARD_PROJECT in the caller's pane",
        )
        if not (design_stage or router or detective or gate or publisher or research or plan):
            parser.add_argument("--prompt", help="prompt text; use --prompt-file for anything long")
            parser.add_argument(
                "--prompt-file",
                type=Path,
                help="read the prompt from a file, or from stdin when given as -",
            )
        if (router or detective or gate or publisher or research or plan) and len(argv) > 2 and argv[2] in ("enable", "disable") and not argv[1].startswith("-"):
            # `switchyard router-role <project> enable|disable`, as the docs and the
            # User write it, is the same command as `... enable --project <project>`.
            argv = [argv[0], argv[2], "--project", argv[1], *argv[3:]]
        args = parser.parse_args(argv[1:])
        if not args.project.strip():
            raise SystemExit(
                "switchyard: no project selected; pass --project or run where "
                "TICKET_BOARD_PROJECT is set"
            )
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        from scripts import workflow_manage

        if design_stage:
            forwarded = ["add-design-stage", "--board-url", config.board_url, "--config", str(entry.config_path)]
            return workflow_manage.main(forwarded + (["--dry-run"] if args.dry_run else []))
        if publisher:
            forwarded = [f"{args.action}-publisher", "--board-url", config.board_url, "--config", str(entry.config_path)]
            return workflow_manage.main(forwarded + (["--dry-run"] if args.dry_run else []))
        if plan:
            forwarded = [f"{args.action}-plan-gate", "--board-url", config.board_url, "--config", str(entry.config_path)]
            for flag, value in (("--owner", args.owner), ("--runtime", args.runtime), ("--model", args.model),
                                ("--effort", args.effort), ("--template-role", args.template_role),
                                ("--plan-file", args.plan_file), ("--decision-log", args.decision_log),
                                ("--max-lines", str(args.max_lines) if args.max_lines else None)):
                forwarded += [flag, value] if value else []
            return workflow_manage.main(forwarded + (["--dry-run"] if args.dry_run else []))
        if research:
            forwarded = [f"{args.action}-research-stage", "--board-url", config.board_url, "--config", str(entry.config_path)]
            for flag, value in (("--role", args.role), ("--runtime", args.runtime), ("--model", args.model),
                                ("--template-role", args.template_role), ("--research-directory", args.research_directory)):
                forwarded += [flag, value] if value else []
            return workflow_manage.main(forwarded + (["--dry-run"] if args.dry_run else []))
        if router or detective or gate:
            forwarded = [f"{args.action}-{'router' if router else 'detective' if detective else 'documentation-gate'}", "--board-url", config.board_url, "--config", str(entry.config_path)]
            forwarded += ["--runtime", args.runtime] if args.runtime else []
            forwarded += ["--template-role", args.template_role] if args.template_role else []
            # Router's own model and effort (SYRD-779), and the Detective's.
            forwarded += ["--model", args.model] if (router or detective) and args.model else []
            forwarded += ["--effort", args.effort] if (router or detective) and args.effort else []
            return workflow_manage.main(forwarded + (["--dry-run"] if args.dry_run else []))
        forwarded = [
            f"{args.action}-role-prompt",
            "--role",
            args.role,
            "--board-url",
            config.board_url,
        ]
        if args.action != "show":
            forwarded += ["--config", str(entry.config_path)]
        if args.prompt is not None:
            forwarded += ["--prompt", args.prompt]
        if args.prompt_file is not None:
            forwarded += ["--prompt-file", str(args.prompt_file)]
        return workflow_manage.main(forwarded)
    if argv[0].casefold() in {"set-role-runtime", "reconcile-role-models", "restart-role"}:
        # SYRD-579 shares this block: both change what a role runs and restart it. SYRD-750: so does restart-role.
        reconcile = argv[0].casefold() == "reconcile-role-models"
        restart = argv[0].casefold() == "restart-role"
        if restart:
            parser = argparse.ArgumentParser(
                prog="switchyard restart-role",
                description=(
                    "Restart one role's pane, its own included, after an upgrade or a prompt or environment change: "
                    "the replacement runs the current release's hooks, the role's prompt and environment, and resumes "
                    "its recorded conversation. Run it as it is, from the Director's pane: the launch never carries "
                    "the calling pane's identity or its agent CLI's own variables (CLAUDECODE, CLAUDE_CODE_* and "
                    "their like), so clear nothing first. Every display slot that showed the role shows its "
                    "replacement afterwards; a slot that does not fails the command with the exact `switchyard "
                    "present ... show` that reconnects it. A Claude role starts on its configured model and effort: "
                    "one picked in its pane is named in one line, with the command that keeps it. "
                    "A role the board records on a provider fallback restarts on that fallback, with its model, "
                    "effort, billing and conversation; only the board moves it back. Refused, with nothing changed, while the role is working, "
                    "runs a leased command, has its provider held, or holds a ticket not named with --while-holding, "
                    "or when its replacement could not start (its CLI not on its pane's PATH, its working directory "
                    "gone, its local model stopped). Also refused, ending nothing, "
                    "when the pane runs neither the role's own CLI nor its recorded fallback, or when the launcher "
                    "would not start the role again (it starts fresh on each ticket and the ticket handed to it has "
                    "no recorded conversation). If the replacement still fails after the old pane ended, one "
                    "more start is tried; if that fails too, the role is reported stopped -- not 'nothing changed' "
                    "-- with its recorded conversation kept and the `switchyard restart-role` that starts it again."
                ),
            )
            parser.add_argument("project", help="registered project name or slug")
            parser.add_argument("role", help="the role whose pane to restart")
            parser.add_argument("--while-holding", action="append", default=[], metavar="TICKET",
                                help="go ahead although the role holds this ticket; its conversation resumes")
            parser.add_argument("--dry-run", action="store_true", help="say what would happen, change nothing")
        elif reconcile:
            parser = argparse.ArgumentParser(
                prog="switchyard reconcile-role-models",
                description=(
                    "Record which model and effort each role keeps when its own session last ran another "
                    "than its configuration, and restart only the live roles not running it, resuming "
                    "their conversations."
                ),
            )
            parser.add_argument("project", help="registered project name or slug")
            parser.add_argument(
                "--role", action="append", default=[],
                help="a role to reconcile; repeat it for more (default: every role)",
            )
            parser.add_argument(
                "--keep",
                default="running",
                choices=("running", "configured"),
                help="keep what each session ran last (default), or put each back on its configuration",
            )
            parser.add_argument("--model", default=None, help="set this model for the roles named with --role")
            parser.add_argument(
                "--dry-run", action="store_true", help="say what would be recorded and restarted, change nothing"
            )
        else:
            parser = launcher._build_switchyard_set_role_runtime_parser()
        args = parser.parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        if restart:
            return launcher.restart_role_command(config, config_path=entry.config_path, role_name=args.role,
                                                 while_holding=args.while_holding, dry_run=args.dry_run)
        if reconcile:
            return launcher.reconcile_role_models_command(
                config,
                config_path=entry.config_path,
                roles=args.role,
                keep=args.keep,
                model=args.model,
                dry_run=args.dry_run,
            )
        return launcher.set_project_role_runtime_command(
            config,
            config_path=entry.config_path,
            role_name=args.role,
            runtime=args.cli,
            model=args.model,
            effort=args.effort,
            force=args.force,
            reason=args.reason,
            dry_run=args.dry_run,
            **({} if args.local is None else {"local": args.local}),  # SYRD-692: every other switch is called as before
            **({} if args.compact_at is None else {"compact_at": args.compact_at}),  # SYRD-1067: likewise
            **({"allow_paid_openrouter": True} if args.allow_paid_openrouter else {}),  # SYRD-1141: likewise
        )
    if argv[0].casefold() == "present":
        args = launcher._build_switchyard_present_parser().parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.switchyard_present_command(config, config_path=entry.config_path, args=args)
    if argv[0].casefold() == "attach":
        args = launcher._build_switchyard_attach_parser().parse_args(argv[1:])
        from scripts import project_vm_panes

        words = [*([args.role] if args.role else []), *(["--json"] if args.json else [])]
        crossed = project_vm_panes.attach_in_vm(args.project, words)  # SYRD-1094: its roles are in its VM
        if crossed is not None:
            return crossed
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.switchyard_attach_command(config, args=args)
    if argv[0].casefold() == "replace-window":
        args = launcher._build_switchyard_replace_window_parser().parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(" ".join(args.project))
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.replace_presentation_window_command(config, config_path=entry.config_path)
    if argv[0].casefold() == "set-vcs-close-role":
        args = launcher._build_switchyard_set_vcs_close_role_parser().parse_args(argv[1:])
        entry = launcher._resolve_switchyard_project(args.project)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.set_project_vcs_close_role_command(
            config,
            config_path=entry.config_path,
            role_name=args.role,
        )
    if argv[0].casefold() == "recover-display":
        return launcher.switchyard_recover_display_command(argv)
    if argv[0].casefold() == "stop":
        args = launcher._build_switchyard_stop_parser().parse_args(argv[1:])
        project = " ".join(args.project)
        entry = launcher._resolve_switchyard_project(project)
        from scripts import project_vm_panes, tenant_placement

        if tenant_placement.moved_to(entry.slug) == "vm":  # SYRD-999: the copy that runs is in its VM; stop it there
            return project_vm_panes.lifecycle(entry.slug, "stop")
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        # SYRD-193: the public verb is a whole-tenant suspension now -- window,
        # sessions, escaped processes, listener and board -- and it preserves
        # every byte of restart state. The worker-only stop it used to be is
        # still `stop_role_sessions`, which is what the upgrade transaction
        # calls and what must not take a board or a window down.
        problems = launcher.suspend_tenant(config, config_path=entry.config_path)
        for problem in problems:
            print(f"switchyard: {problem}")
        if problems:
            print(
                f"switchyard: {config.project} is partially stopped; nothing was removed and "
                f"`switchyard start {config.project}` still resumes what is down."
            )
            return 1
        print(
            f"switchyard: {config.project} is suspended. Its board database, history, worktrees, "
            f"credentials, provider state and session records are untouched; "
            f"`switchyard start {config.project}` brings it back."
        )
        return 0
    if argv[0].casefold() == "start":
        args = launcher._build_switchyard_start_parser().parse_args(argv[1:])
        project = " ".join(args.project)
        entry = launcher._resolve_switchyard_project(project)
        from scripts import project_vm_panes, tenant_placement

        if tenant_placement.moved_to(entry.slug) == "vm":  # SYRD-999: the copy that runs is in its VM; start it there
            if args.check:  # SYRD-1094: never a start
                print(f"switchyard: {entry.slug} runs in its own VM; `switchyard restart {entry.slug}` checks there")
                return 2
            return project_vm_panes.lifecycle(entry.slug, "start", discard=args.discard_worktree_changes)
        config = launcher._load_switchyard_project_config_for_command(entry, argv)
        if args.check:
            return launcher.check_start_command(config, config_path=entry.config_path)
        problems = launcher.resume_tenant(config, config_path=entry.config_path)
        for problem in problems:
            print(f"switchyard: {problem}")
        if problems:
            return 1
        config = launcher.prepare_project_desktop(config)
        started = launcher.launch_project(
            config,
            config_path=entry.config_path,
            mode="start",
            script_path=Path(launcher.__file__).resolve().with_name(launcher.TEAM_LAUNCHER_NAME),
            report_session_records=True,
            discard_worktree_changes=frozenset(args.discard_worktree_changes),
        )
        if started == 0:
            launcher.present_project_board(entry.slug, config=config)  # SYRD-680
        return started
    if argv[0].casefold() == "restart":
        from scripts import tenant_restart  # SYRD-999: stop, then start; in its VM for a tenant moved there

        return tenant_restart.restart_command(argv[1:])
    if argv[0].casefold() == "teardown":
        args = launcher._build_switchyard_teardown_parser().parse_args(argv[1:])
        return launcher.switchyard_teardown_command(
            args.project,
            dry_run=args.dry_run,
            confirm=args.confirm,
            drop_nonempty_board=args.drop_nonempty_board,
            destroy_registered_tenant=args.destroy_registered_tenant,
            remove_owner_home=args.remove_owner_home,
            remove_owner_user=args.remove_owner_user,
            owner_user=args.owner_user,
            # The whole tenant by default; these keep a part, and --yes skips the typed slug (SYRD-786).
            keep_home=args.keep_home,
            keep_user=args.keep_user,
            keep_board_data=args.keep_board_data,
            yes=args.yes,
        )
    if argv[0].casefold() == "status":
        args = launcher._build_switchyard_status_parser().parse_args(argv[1:])
        selection = " ".join(args.project)
        if selection:
            # One project needs no root: its own owner can answer for it. That
            # matters beyond tidiness -- crossing accounts then uses the same
            # policy as every other project command, which is what lets the
            # recorded human reach it over the control bridge without a
            # password. The unscoped listing still reads every tenant, so it
            # still takes the root path (SYRD-50 rollout review).
            # Resolved, not loaded: loading the tenant's configuration here
            # would cross to its owner -- or re-exec under root when the file
            # cannot be read -- for a command that only reports. The status
            # itself reads what this account may read and says what it may not
            # (SYRD-241).
            entry = launcher._resolve_switchyard_project(selection)
            return launcher.switchyard_status_command(json_output=args.json, project=entry.slug)
        return launcher.switchyard_status_command(json_output=args.json)
    if argv[0].casefold() == "validate-models":
        if len(argv) < 2:
            raise SystemExit("switchyard validate-models requires <project>")
        project = " ".join(argv[1:])
        entry = launcher._resolve_switchyard_project(project)
        launcher._load_switchyard_project_config_for_command(entry, argv)
        return launcher.switchyard_validate_models_command(project)
    selection = " ".join(argv)
    try:
        entry = launcher._resolve_switchyard_project(selection)
    except SystemExit as unknown:
        # SYRD-908: no tenant of that name here; a project placed in its own VM opens its window here, its roles there.
        from scripts import project_vm_panes

        if str(unknown.code).startswith("switchyard: unknown project") and project_vm_panes.vm_project(selection):
            return project_vm_panes.open_windows(selection)
        raise
    from scripts import project_vm_panes, tenant_placement

    if tenant_placement.moved_to(entry.slug) == "vm" and project_vm_panes.vm_project(entry.slug):
        return project_vm_panes.open_windows(entry.slug)  # SYRD-912: moved into its VM; this copy is archived
    config = launcher._load_switchyard_project_config_for_command(entry, argv)
    # Model validation intentionally runs only for `switchyard new` and the
    # explicit validate-models command. It performs provider API calls, so a
    # routine team start should not depend on provider availability.
    # SYRD-193: a suspended tenant is recovered by the ordinary launch, not only
    # by the explicit `start` verb. The bridge maps its `start` operation onto
    # this bare path, so a resumption that only lived in the named verb would be
    # unreachable through the very route a desktop user takes. Units already
    # active are left alone, so a running tenant is untouched by this.
    for problem in launcher.resume_tenant(config, config_path=entry.config_path):
        print(f"switchyard: {problem}")
        return 1
    config = launcher.prepare_project_desktop(config)
    first_run_auth_report = launcher.run_switchyard_launch_first_run_auth(config)
    if launcher.stop_before_launch_for_missing_owner_clis(first_run_auth_report):
        return 1
    if launcher.stop_before_launch_for_unauthenticated_providers(first_run_auth_report):
        return 1
    if launcher.stop_before_launch_for_unknown_models(first_run_auth_report, project=config.project):
        return 1
    launch_result = launcher.launch_project(
        config,
        config_path=entry.config_path,
        mode="start",
        script_path=Path(launcher.__file__).resolve().with_name(launcher.TEAM_LAUNCHER_NAME),
        report_session_records=True,
    )
    if launch_result != 0:
        return launch_result
    launcher.report_first_run_auth_warnings(first_run_auth_report)
    # Last, once the board is proven up: the operator's tab onto it, once (SYRD-680).
    launcher.present_project_board(entry.slug, config=config)
    return 0
