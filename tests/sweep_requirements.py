"""Where each suite can run in a cold sweep, and which are known to be load-sensitive (SYRD-815).

A sweep runs every suite in a bwrap sandbox: no network, a private /tmp and /run, a disposable HOME, nothing of the
invoking pane's environment. Twenty suites were red there on every base and candidate (SYRD-806), each for something
only the host can give, so each guarded nothing while it was red. They are declared here with the reason, and
`tests/sweep.py` runs them on the host instead -- still cold: env -i, a disposable HOME (or, for a suite that calls
`live_boundary.isolate()`, none, so it builds its own), and a temporary directory other accounts can traverse.

Declare a suite here only for a reason the sandbox cannot give, measured, never to hide a failure.
"""

from __future__ import annotations

#: Suites that map a second uid into a user namespace (`unshare ... --map-auto`). Inside `bwrap`, `NoNewPrivs=1`
#: prevents `newuidmap` from acquiring `cap_setuid`, so they must run on the host; on a host/pane that itself cannot
#: map a second uid, a red result is reported as `could not run here` rather than `also red there` (SYRD-1064).
_SECOND_UID_USERNS_SUITES: tuple[str, ...] = (
    "agent_cli_privileged_promotion_test",
    "board_skill_staged_bundle_test",
    "board_supervisor_migration_test",
    "board_supervisor_test",
    "board_ui_delegation_test",
    "caller_cli_discovery_privileged_test",
    "commit_store_access_test",
    "config_path_bounds_test",
    "control_repository_writes_test",
    "image_handoff_two_identity_test",
    "install_switchyard_release_marker_test",
    "legacy_presentation_launch_test",
    "legacy_presentation_migration_test",
    "legacy_release_root_repair_test",
    "legacy_root_owned_provision_upgrade_test",
    "live_boundary_sentinel_test",
    "live_boundary_test",
    "new_caller_decided_owner_test",
    "new_decided_owner_test",
    "new_output_dir_root_alone_test",
    "new_owner_name_test",
    "new_project_link_paths_test",
    "new_project_writes_test",
    "new_uid0_owner_test",
    "onboarding_release_provenance_test",
    "owner_file_writes_test",
    "owner_git_root_account_test",
    "owner_runtime_dir_test",
    "project_vm_sudo_prompt_test",
    "presentation_state_boundary_test",
    "presentation_writes_test",
    "privileged_artifact_privacy_test",
    "privileged_helper_no_follow_test",
    "privileged_plan_read_no_follow_test",
    "project_state_acl_boundary_test",
    "projection_identity_test",
    "publication_boundary_upgrade_test",
    "release_bytecode_boundary_test",
    "release_status_cross_account_test",
    "release_status_trampoline_test",
    "repository_boundary_repair_test",
    "repository_hooks_root_owner_test",
    "role_cutover_writes_test",
    "sweep_batch_test",
    "root_owner_from_record_test",
    "root_plan_identity_test",
    "root_program_starts_test",
    "root_residual_paths_test",
    "root_residuals_two_test",
    "root_role_account_test",
    "root_runs_its_own_copy_test",
    "single_owner_staged_tooling_test",
    "size_review_cache_ownership_test",
    "socket_group_retirement_test",
    "stopped_project_model_repair_test",
    "syrd_85_activation_cache_safe_directory_test",
    "tailnet_user_authority_test",
    "team_launcher_adopt_registry_config_test",
    "team_launcher_declarative_workflow_test",
    "team_launcher_desktop_policy_owner_test",
    "team_launcher_identity_cutover_e2e_test",
    "team_launcher_plan_migration_test",
    "team_launcher_privileged_artifacts_test",
    "team_launcher_role_path_access_test",
    "team_launcher_trusted_migration_artifact_test",
    "tenant_control_bridge_e2e_test",
    "tenant_paths_test",
    "ticket_board_board_authority_boundary_test",
    "ticket_board_release_mode_test",
    "ticket_board_tenant_source_confinement_test",
    "worker_pool_cross_account_test",
    "workflow_layout_owner_test",
    "workflow_projection_ownership_test",
    "worktree_inheritance_test",
)

#: Why a suite needs the host, and the suites that do. Each reason names what the sandbox lacks.
HOST_ONLY: dict[str, tuple[str, ...]] = {
    # bwrap sets NoNewPrivs=1, which refuses `newuidmap` ("newuidmap: Could not set caps"), or the suite must be uid 0
    # of a namespace it maps itself. live_boundary_test checks each such suite isolates itself first (SYRD-819).
    "user namespaces": tuple(sorted((
        *_SECOND_UID_USERNS_SUITES,
        "operator_packet_cwd_test",
        "project_vm_ipv6_test",
        "release_layout_imports_test",
        "root_staging_parent_test",
        "status_board_text_test",
    ))),
    # ACLs and owners naming ids outside bwrap's map are refused with EINVAL.
    "ids outside a sandbox's map": (
        "board_release_service_acl_test",
        "desktop_access_test",
        "desktop_security_context_test",
        "desktop_socket_rename_test",
        "image_handoff_test",
        "privileged_job_journal_lifecycle_test",
        "privileged_job_reconcile_test",
        "ticket_board_service_deploy_test",
    ),
    # Inside bwrap a root-owned file shows the overflow uid, so a check that a path is root's cannot pass.
    "root-owned host files": (
        "board_ui_record_test",
        "desktop_presentation_boundary_test",
        "generated_config_dry_run_test",
        "host_boundary_bootstrap_test",
        "owned_home_test",
        "privileged_runtime_plan_boundary_test",
        "provision_root_trust_boundary_test",
        "team_launcher_desktop_layout_path_test",
        "team_launcher_installed_release_deploy_test",
        "tenant_resume_presentation_handoff_test",
        # The board UI user's record must be root's to the board, every directory above it included, and inside bwrap
        # `/` is not ("the project record is not trusted: / is not owned by root"): the page is then nobody's. Since
        # SYRD-976 that refuses the User's own decisions, not only the Director operations the page is lent.
        "autonomous_mode_browser_test",
        "board_ui_delegation_browser_test",
        "drain_button_browser_test",
        "detail_pointer_hold_browser_test",  # SYRD-1330: trusts the board UI user's record, as its UAT siblings do
        "review_page_return_test",
        "router_role_browser_test",
        "tailnet_uat_browser_test",
        "ticket_board_ui_audit_test",  # its User accepts a ticket from the UAT panel (SYRD-983)
        "uat_accept_note_browser_test",
        "uat_large_paste_browser_test",
        "uat_link_browser_test",
        "uat_markdown_browser_test",
        "uat_panel_browser_test",
        "uat_send_to_director_message_browser_test",
        "uat_tap_redraw_browser_test",
        "user_authority_test",
        "user_reopen_return_rework_browser_test",
    ),
    # --tmpfs /run hides it.
    "the system bus": (
        "polkit_dependency_test",
        "polkit_preflight_test",
    ),
    # Chromium's own sandbox needs namespaces bwrap does not give it.
    "a browser": (
        "attachment_crop_browser_test",
        "board_write_token_rotation_browser_test",
    ),
    # `git -C ROOT worktree add` writes into the repository's shared `.git/worktrees` directory outside `ROOT`,
    # which `--ro-bind / /` mounts read-only inside bwrap.
    "writable git worktree metadata": (
        "declared_review_return_test",
        "merge_gate_helper_test",
        "relay_user_acceptance_configuration_test",
        "tenant_rollback_note_test",
    ),
    # --unshare-pid and --new-session hide the role pane above the run, and the suite's subject is a process with a
    # pane above it: on main and on SYRD-932's candidate it failed in the sandbox at "a process with a pane above it
    # is refused as a stand-in for a stranger" (SYRD-136's own case).
    "a role pane above the run": (
        "ticket_board_deploy_smoke_boundary_test",
    ),
    # It boots a real VM (tests/vm_kit): /dev/kvm, and the network for the VM's packages and image; --unshare-net
    # takes the network away (SYRD-857).
    "KVM and the network": (
        "vm_kit_test",
    ),
}

#: Host/pane capabilities that `tests/sweep.py` probes once per run (SYRD-1064). A red suite whose declared
#: requirement is missing is reported as `could not run here` with the requirement, never as `also red there`. One
#: missing what only a pane gives (`sweep_needs.PROBES`) is listed there without being run (SYRD-1207).
REQUIRES: dict[str, tuple[str, ...]] = {
    "a second uid in a user namespace": _SECOND_UID_USERNS_SUITES,
    "root": (
        "repository_hooks_foreign_owner_test",
    ),
    # They run a pane on the pinned claude-agent-sdk, which root installs (docs/anthropic-api-credits.md, SYRD-1110).
    "the claude-sdk package": (
        "claude_sdk_first_prompt_stop_test",
        "claude_sdk_log_lines_test",
        "claude_sdk_program_lines_test",
        "claude_sdk_real_package_test",
        "claude_sdk_real_stop_test",
        "claude_scheduled_prompt_pause_test",
    ),
    # It runs a pane on Claude Code itself, which root installs (SYRD-1169).
    "the claude CLI": (
        "claude_real_cli_stop_test",
        "claude_scheduled_prompt_pause_test",
    ),
    # Its subject is a process with a pane above it (SYRD-136), which a batch run as a user unit has not.
    "a role pane above the run": (
        "ticket_board_deploy_smoke_boundary_test",
    ),
    # One of its cases reads the cpu limit of the cgroup qemu runs under, and a user unit's cgroup has none.
    "a cpu controller on its cgroup": (
        "project_vm_test",
    ),
}

#: Suites that call `live_boundary.isolate()` at the top of main() rather than at module level, each for a measured
#: reason. A sweep treats them as isolating suites: no HOME, and the live pane's two store names (SYRD-820). Each may
#: import only the standard library at module level; sweep_test checks it.
ISOLATES_IN_MAIN: dict[str, str] = {
    "live_boundary_test": "its child modes run before isolate(), to show the guard reaches a namespace child through "
                          "sitecustomize alone",
}

#: Suites measured green alone and red only under a parallel sweep's load. A sweep retries each once, alone, before
#: calling it red, and says it did.
LOAD_SENSITIVE: tuple[str, ...] = (
    "tenant_deploy_identity_test",
    "ticket_board_declarative_workflow_test",
    "uat_panel_browser_test",
)

#: Suites that only make sense when named explicitly, excluded from `tests/sweep.py --all`, with the reason. Naming
#: one on the command line still runs it.
EXPLICIT_ONLY: dict[str, str] = {
    "vm_kit_test": "boots a real KVM VM and runs ./install (run explicitly, or via tests/vm_kit/vm_kit.py check)",
}


def _stem(suite: str) -> str:
    return suite.rsplit("/", 1)[-1].removesuffix(".py").removesuffix(".sh")


def host_reason(suite: str) -> str:
    """Why `suite` runs on the host in a sweep, or '' when the sandbox can run it."""
    stem = _stem(suite)
    return next((reason for reason, suites in HOST_ONLY.items() if stem in suites), "")


def load_sensitive(suite: str) -> bool:
    return _stem(suite) in LOAD_SENSITIVE


def isolates_in_main(suite: str) -> bool:
    return _stem(suite) in ISOLATES_IN_MAIN


def explicit_only_reason(suite: str) -> str:
    """Why `suite` is excluded from `--all` (runs only when named explicitly), or ''."""
    return EXPLICIT_ONLY.get(_stem(suite), "")


def requirements(suite: str) -> tuple[str, ...]:
    """Host/pane capabilities `suite` requires (probed once per sweep), in declaration order."""
    stem = _stem(suite)
    return tuple(req for req, suites in REQUIRES.items() if stem in suites)
