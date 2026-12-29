#!/usr/bin/env python3
"""SYRD-1143: a new way for root to start a program a project's account chose fails here until somebody has looked.

Root ran an account's own program in several places because the program, or the PATH it is found along, came from that
account. No scan can tell whose value a variable holds, so this suite keeps the answer for each place where the
question arises, and fails for a place it does not know:

- `ENVIRONMENTS`: every call under `scripts/` that hands a program an environment: `env=`, the third argument of
  `execve`, or an `"env"` put in a dictionary; and every change to `os.environ`, under that name or one it was given.
  Python looks the program up along the PATH of that environment, `sudo` included.
- `PROGRAMS`: every start whose program is not written out. The command is followed back through the names, lists and
  choices of its function and module, into the function of ours that builds it, and out to the callers of a function
  that is only handed it, and into a word later put at its front (`argv[0] = ...`, `argv[:0] = ...`). The line names
  where the first word is computed.
- `GIT_DIRS`: every place that names a repository to git with `--git-dir`, in one word or two, which skips git's check
  of who owns it.
- every program a sudo grant names has its interpreter in full and in isolated mode, and is under a rule that gives
  it root's PATH; and the shell scripts root runs start python isolated from the directory they stand in.

What it cannot see, so a reviewer has to:

- whether a listed reason is still true; and a second call with the same words in the same function;
- the program after `env`, `sudo -u ... --` or another program that starts the rest of its command: only the first
  word is followed;
- a command in one string: `shell=True`, `sh -c`, a script written to a file, a unit file;
- a loop over commands that another function lists, a command from a tuple taken apart, an attribute or a subscript:
  the line names the variable, and what is put in it can change without it;
- `os.environ` under a name taken apart from a tuple, kept on an object or handed to a function; and a word put at the
  front of a command that is one of those, or by an index that is computed;
- a function called through a variable, `getattr`, or a name that several files define: neither the commands it builds
  nor those it is handed are followed there. A start is known by its name (`STARTS`), so an import under another name
  hides it;
- an environment given by its position to a function of ours, a dictionary whose "env" key is computed, and a
  relative program with `cwd=` in a directory of the project's.

When it fails for a call of yours, ask: can this run as root, and can the program, its PATH or its environment come
from a project's home, its configuration or a role's `env`? If so, start `/usr/bin/sudo -n -H -u <owner>` with root's
own environment and hand the owner's values over after the account has changed (`_as_owner` in training_policy.py). If
not, add the line under the reason that holds. A line whose call is gone fails too, so the lists stay true.
"""

from __future__ import annotations

import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, pane store or runtime directory, here or in a child (SYRD-819)

import ast
import fnmatch
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.ticket_board import project_provision, sudo_secure_path  # noqa: E402

STARTS = frozenset(
    "run Popen check_output check_call call runner _run run_fn spawner spawn _spawn process_launcher popen "
    "exec_func probe_runner execv execve execvp execvpe execl execle execlp execlpe posix_spawn posix_spawnp "
    "system create_subprocess_exec create_subprocess_shell".split())
THIRD_IS_ENVIRONMENT = frozenset({"execve", "execvpe", "posix_spawn", "posix_spawnp"})
#: The first argument of these is the program itself, not a command that begins with it.
NAMES_ITS_PROGRAM = frozenset(name for name in STARTS if name.startswith(("exec", "posix", "create_subprocess_exec"))
                              and name != "exec_func")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)

# file | function | program | environment, under the reason it is safe.
ENVIRONMENTS = {
    "written out in the call or just before it, from Switchyard's own constants": """
        agent_cli_promotion.py | _agent_cli_version_in_tenant_context | str(executable) | {'PATH': launcher.DEFAULT_PANE_BASE_PATH, 'HOME': str(home)}
        board_supervisor.py | start | self.python | {}
        copilot_runtime.py | _owner_capabilities | SUDO | {'PATH': SYSTEM_PATH, 'LANG': 'C.UTF-8'}
        switchyard-promote-agent-cli | verify_unprivileged | str(destination) | {'PATH': PANE_BASE_PATH, 'HOME': str(home), 'USER': identity.pw_name, 'LOGNAME': identity.
        switchyard_publication_authority.py | take_own_environment | os.environ | os.environ.update(kept, PATH=OWN_PATH, HOME='/root')
        ticket_board/sudo_secure_path.py | _run | argv | {'PATH': SECURE_PATH, 'LANG': 'C.UTF-8'}
        ticket_board/training_policy.py | _as_owner | SUDO | {'PATH': SYSTEM_PATH, 'LANG': 'C.UTF-8'}
    """,
    "the process's own environment, and beside it only values the program reads as data": """
        board_services.py | _ensure_board_service_peer_auth | str(setup_script) | env
        ephemeral_command.py | start_role | args | role_pane_entry.without_ambient_pane_session()
        first_run_auth.py | _run_owner_cli_until | - | launcher._pane_identity_scrubbed_env()
        first_run_auth.py | desktop_transform | - | environment
        launch_environment.py | applied | os.environ | os.environ.update(clean)
        launch_environment.py | applied | os.environ | os.environ.update(saved)
        owner_git.py | heard | argv | {**os.environ, 'LC_ALL': 'C'}
        project_vm_panes.py | sudo_would_ask | os.environ.get('SWITCHYARD_SUDO_BIN', 'sudo') | {**os.environ, 'LC_ALL': 'C'}
        provider_auth_status.py | _run_owner_cli_probe | args | launcher._pane_identity_scrubbed_env()
        provider_session.py | _run_provider_first_run | - | launcher._pane_identity_scrubbed_env()
        repository_hooks.py | _acting | os.environ | os.environ['HOME'] = account.pw_dir
        repository_hooks.py | _git | 'git' | environment
        switchyard-install-authority | source_commit | 'git' | {**os.environ, 'GIT_NO_REPLACE_OBJECTS': '1'}
        switchyard-tenant-control | main | os.environ | environ[HANDOFF_FD_ENV] = str(HANDOFF_CHILD_FD)
        switchyard-tenant-control | main | os.environ | environ[HANDOFF_PIPE_ENV] = f'{piped.st_dev}:{piped.st_ino}'
        switchyard_publication_authority.py | git | 'git' | env
        worker_admission.py | _start | args | role_pane_entry.without_ambient_pane_session()
        worker_pool.py | start_worker | args | role_pane_entry.without_ambient_pane_session()
    """,
    "started once the process has become the account it is started for": """
        switchyard-display-attach | main | TMUX | environ
        switchyard-display-attach | main | command[0] | environ
        switchyard-tenant-control | main | command[0] | environ
        switchyard_publication_authority.py | run_as | argv | env
    """,
    "refused as root: `installed_capabilities` asks as the owner instead": """
        copilot_runtime.py | installed_capabilities | resolved | {**os.environ, **(env or {})}
    """,
    "runs in the project's own account: a pane, its hook, the listener, the board or the sandbox of one": """
        agy_token_use.py | weekly_period_starts | 'agy' | launch_environment.launch_environment()
        board_supervisor.py | start | - | env
        board_supervisor_sandbox.py | main | argv[0] | env
        claude-sdk | <module> | os.environ | os.environ[_REEXEC_GUARD] = '1'
        claude_glm_launch.py | main | claude | pane_environment(os.environ, pinned=pinned, token=token)
        claude_sdk_pane.py | __init__ | os.environ | self.environ = dict(environ)
        claude_sdk_pane.py | _ensure_client | - | child_env
        copilot_runtime.py | keys | *tmux | env
        copilot_runtime.py | screen_status | *tmux | env
        hermes_openrouter.py | _become | command[0] | {**{key: value for key, value in environ.items() if key not in hermes_local_profile.CLOUD_
        merge-gate-helper | run | args | env
        merge-gate-helper | run_python_test_with_trace | sys.executable | env
        project_vm.py | systemctl | 'systemctl' | user_env()
        role_self_restart.py | arm_successor | sys.executable | launch_environment.launch_environment()
        ticket-board-register-runtime | main | command[0] | os.environ
        ticket-board-socket-smoke | claim_from_manager | argv | env
        test_batch_runner.py | execute | argv | env
        test_batch_runner.py | git | 'git' | env
        ticket_board/api_credits.py | _exec_main | cmd[0] | env
        ticket_board/batch_runs.py | _systemd | list(argv) | dict(environ)
        ticket_board/batch_runs.py | holder | command | env
        ticket_board/batch_runs.py | main_tip | command | env
        ticket_board/commit_cache.py | _first_answer | *git_args | _git_env()
        ticket_board/commit_cache.py | cache_ref_commit | *git_args | _git_env()
        ticket_board/commit_cache.py | refresh_commit_repos | *git_args | {**_git_env(), 'LC_ALL': 'C'}
        ticket_board/commit_cache.py | refresh_refspecs | *git_args | _git_env()
        ticket_board/commit_cache.py | resolve_known_commit | *git_args | _git_env()
        ticket_board/file_size_policy.py | _git | argv | env
        ticket_board/claude_sdk_hooks.py | __init__ | os.environ | self.environ = dict(environ)
        ticket_board/claude_sdk_hooks.py | emit | cmd | self.environ
        ticket_board/claude_sdk_hooks.py | run_shell_guard | guard | dict(env)
        ticket_board/notification_dispatch.py | __call__ | self.directorctl_bin | env
        ticket_board/notification_dispatch.py | submit | self.directorctl_bin | {**os.environ, **BOARD_DELIVERY}
        ticket_board/notification_dispatch.py | submit_only | self.directorctl_bin | {**os.environ, **BOARD_DELIVERY, 'DIRECTORCTL_SUBMIT_ONLY': composer}
        ticket_board/publisher.py | __call__ | argv | self.env
        ticket_board/publisher.py | raw | argv | self.env
        ticket_board/training_policy.py | _codex | os.environ | environ['PATH'] = path or owner_path(home, environ)
        ticket_board/training_policy.py | ask_codex | 'codex' | dict(env)
    """,
    "a test or release check, in a scratch directory of its own": """
        release_smoke.py | build_board | 'bash' | {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'LANG': 'C.UTF-8', 'TICKET_BOARD_ADMIN_D
        release_smoke.py | process_binding | python | {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': env['HOME'], 'TMPDIR': str(scratch)}
        release_smoke.py | process_binding | python | {**env, 'TICKET_BOARD_DATABASE_URL': cluster.url('board', 'ticket_board_service')}
        release_smoke.py | smoke | python | {**env, 'TICKET_BOARD_DATABASE_URL': cluster.url('board', 'ticket_board_service'), 'TICKET
        release_smoke.py | smoke | python | {**env, 'TICKET_BOARD_URL': f'http://127.0.0.1:{port}'}
        release_smoke.py | start | argv | env
        ticket-board-test-suite | run_one_suite | args | sanitized_environment(env)
        ticket-board-test-suite | run_suite | test | env
    """,
    "starts nothing: the environment is handed on, and what is started from it is listed where it starts": """
        claude_glm_launch.py | pinned_settings | - | {**dict.fromkeys(OTHER_SERVICES, ''), **pinned}
        first_run_auth.py | run_first_run_auth_phase | - | {'COPILOT_HOME': step.copilot_home}
        first_run_setup.py | _trust_kwargs | - | dict(role.env)
        generated_layout_upgrade.py | upgrade_generated_project_config | - | raw_env
        new_project_artifacts.py | _new_project_launcher_config_payload | - | launcher._new_project_role_env(role, plan, project_name=project_name, artifact_path=artifa
        project_config_json.py | _role_from_json | - | {str(key): str(value) for key, value in env_raw.items()}
        project_config_json.py | _with_project_board_env | role | {**git_env, **role.env, **role_git_identity_env(config, role), **launcher._role_board_env(
        project_desktop.py | prepare_project_desktop | role | {**{k: v for k, v in role.env.items() if k not in DESKTOP_ENV_KEYS}, **env}
        project_role_add.py | _add_role_payload | - | {'TICKET_BOARD_DIRECTORCTL': directorctl}
        provider_fallback_switch.py | _fresh_primary_config | role | env
        provider_fallback_switch.py | override_role_config | role | clean_env
        role_command.py | effort_args_for_role | role.cli[0] | {'PATH': path or os.environ.get('PATH', '')}
        role_command.py | model_args_for_role | role.cli[0] | {'PATH': path or os.environ.get('PATH', '')}
        ticket-board-shell-guard | <module> | - | {'-u', '-C', '-S', '--unset', '--chdir', '--split-string'}
        ticket_board/background_hold.py | prompt_alert_after_seconds | environ | PROMPT_ALERT_AFTER_ENV
        ticket_board/complexity_session.py | _pass_over_refused_level | runtime | env
        ticket_board/model_tries.py | allowed | setting.runtime | env
        ticket_board/provider_fallback.py | run | ent_rt | {'SWITCHYARD_GLM_ENDPOINT': ent_ep} if ent_ep else None
        ticket_board/provider_fallback.py | run | fb_rt | {'SWITCHYARD_GLM_ENDPOINT': fb_ep} if fb_ep else None
        ticket_board/training_policy.py | accounts | - | {str(k): str(v) for k, v in dict(env or {}).items()}
        ticket_board/training_policy.py | own_accounts | runtime | env
        training_accounts.py | _look | runtime | env
        training_accounts.py | look | chosen | env
        training_accounts.py | look | runtime | env
    """,
}

# file | function | program, under the reason it is safe. The starts above that also compute their program are not
# repeated: `ENVIRONMENTS` holds them.
PROGRAMS = {
    "sudo by its name, or the one the operator's own shell names; sudo itself passes neither on": """
        agent_cli_promotion.py | promote_agent_cli_through_sudo | sudo
        command_crossing.py | _switchyard_exec_through_tenant_control | sudo_bin
        command_crossing.py | _switchyard_exec_with_root | sudo_bin
        paste_image.py | to_vm | os.environ.get('SWITCHYARD_SUDO_BIN', 'sudo')
        project_vm_panes.py | _in_vm | os.environ.get('SWITCHYARD_SUDO_BIN', 'sudo')
        project_vm_panes.py | door | sudo
        project_vm_panes.py | install_release_command | sudo
        project_vm_panes.py | open_windows | os.environ.get('SWITCHYARD_SUDO_BIN', 'sudo')
        project_vm_panes.py | resize_command | sudo
        switchyard-integrate | main | args.sudo
        switchyard-publish | main | args.sudo
        ticket_board/sudo_secure_path.py | host_secure_path | SUDO
    """,
    "this interpreter, or a program of the installed release or of the system": """
        agy_credential.py | switchyard_agy_credential_command | args
        conversation_adoption_record.py | plan_argv | RUNUSER
        ephemeral_command.py | prepare | sys.executable
        local_model_service.py | _server_help | str(server)
        owner_runtime_dirs.py | helper_argv | sys.executable or '/usr/bin/python3'
        polkit_readiness.py | polkit_service_problem | pkcheck
        project_vm.py | seed_iso | maker
        switchyard-install-authority | install_sudoers | visudo
        switchyard-request-publication | main | sys.executable
        switchyard-tenant-control | record_privileged_boundary | str(ROLLOUT_RECORDER)
        switchyard_pane_relay.py | _start_handover | sys.executable
        tenant_restart.py | restart_command | program
        ticket_board/polkit_preflight.py | polkit_decision | pkcheck
        ticket_board/privileged_front_door.py | run_action | pkexec
        ticket_board/privileged_operations.py | command_for | build(values)
        ticket_board/provision_tenant_paths.py | tenant_paths_argv | sys.executable or '/usr/bin/python3'
        vm_root_grant.py | visudo_check | visudo
    """,
    "begins with the words that change to the owner's account first": """
        board_tab.py | present_project_board | prefix
        desktop_presentation.py | terminal_launch_args | prefix
        director_rebind.py | _model_problems | owner_args
        first_run_auth.py | runner | args
        gui_window_launch.py | konsole_launch_args | prefix
        hermes_default_model.py | for_new | owner_args
        model_validation.py | confirm_unknown_models_with_owner | owner_args
        project_role_runtime.py | choose_model | owner_args
        project_role_runtime.py | set_project_role_runtime_command | owner_args
        project_role_runtime.py | ask_runtime_and_model | owner_args
        project_role_runtime.py | unoffered_on | owner_args
        stopped_project_model_repair.py | check_repair | owner_args
        switchyard-project-vm-migrate | run | self.ssh
    """,
    "runs in the project's own account, or is a test's": """
        capture-test-flake | command_for_test | str(test_file)
        capture-test-flake | command_for_test | sys.executable
        claude-sdk | _preferred_python | str(os.environ.get('SWITCHYARD_CLAUDE_SDK_PYTHON') or '').strip()
        hermes_data_policy.py | execvp | file
        hermes_data_policy.py | main | python
        hermes_local_profile.py | main | command[0]
        hermes_openrouter.py | _dead_turn | sys.executable
        local_model_supervisor.py | main | args.server
        local_model_supervisor.py | main | args.server[1:]
        merge-gate-helper | run_tests | test
        release_smoke.py | check_agy_guard | python
        release_smoke.py | check_imports | python
        release_smoke.py | compose | python
        release_smoke.py | process_binding | python
        release_smoke.py | smoke | python
        role_self_restart.py | _spawn | args
        switchyard-integrate | main | integrator
        switchyard-publish | main | publisher
        switchyard-publish | resolve | write_client
        switchyard_pane_relay.py | main | argv[0]
        switchyard_pane_relay.py | run | self.argv[0]
        ticket_board/agy_menu_recovery.py | _launch_restart | sys.executable
        ticket_board/agy_usage.py | _command_for | shlex.split(custom)
        ticket_board/api_credits.py | start | sys.executable
        ticket_board/board_notifications.py | send_director_message | DEFAULT_DIRECTORCTL
        ticket_board/claude_background_session.py | run | sys.executable
        ticket_board/codex_effort.py | main | command[0]
        ticket_board/codex_effort.py | read_help | words[0]
        ticket_board/complexity_session.py | _launch_switch | sys.executable
        ticket_board/demand_start.py | trigger | sys.executable
        ticket_board/provider_fallback.py | _start_switch | sys.executable
        ticket_board/role_session_loss.py | _start_next | sys.executable
        ticket_board/session_scratchpads.py | _start | sys.executable
        warn_worktree_count.py | cleanup_command | shlex.split(explicit)
        warn_worktree_count.py | cleanup_command | sys.executable
    """,
    # Every load of a configuration that root makes refuses one that names root, nobody or a stranger as the account
    # (`root_owner_refusal`, `root_role_account_refusal`), so root always has `sudo -u` in front of these.
    "without `sudo -u` in front only when the process already is that account, which root never is": """
        owner_commands.py | _owner_command_args | command
        project_onboarding.py | install_generated_project_board_skill_args | str(installer)
        tmux_session_argv.py | pane_command_args | str(script_path)
    """,
    "one after another from a list of Switchyard's own, whose programs are written out in it": """
        board_authority_install.py | install_board_authority_files | step
        database_auth_transition.py | run_probes | argv
        owner_preparation.py | _ensure_owner_user_and_project_dir | install_args
        owner_preparation.py | _ensure_owner_user_and_project_dir | useradd_args
        presentation_controller.py | _apply_mapping | args
        presentation_controller.py | attach_role_command | command
        presentation_display_session.py | _configure_display_session | args
        presentation_display_session.py | _configure_display_session | lock_args
        presentation_display_session.py | prepare_locked_attach | args
        presentation_viewer.py | _exact_target_args | args
        presentation_viewer.py | _launch_viewer | args
        project_teardown.py | _run_teardown_actions | action.command
        release_notice.py | ensure_timer | argv
        ticket_board/database_admin.py | administer_release_database | command
        user_notify_setup.py | install_service | step
    """,
    "the command the program's own caller typed after it; it is given to nobody else": """
        switchyard-record-rollout | main | rest[boundary + 1:]
        team-launcher | <module> | sys.argv[1:]
        tenant_paths.py | <module> | sys.argv[1:]
        ticket_board/bounded_exec.py | main | args.command
        ticket_board/bounded_exec.py | main | args.command[1:]
    """,
    "no program: this `run` is a function of ours that starts nothing itself, or asyncio's": """
        break_glass_role.py | command | config
        claude_sdk_pane.py | handle_prompt | TurnResult(ok=False, session_id=self.session_id, interrupted=True)
        claude_sdk_pane.py | handle_prompt | self.backend.run_turn(prompt, session_id=self.session_id, transcript_p
        claude_sdk_pane.py | main | pane.backend.close()
        ephemeral_command.py | main | args.project
        owner_preparation.py | _ensure_owner_user_and_project_dir | install_args[install_args.index('--root'):]
        repository_boundary_repair.py | _run_helper | shlex.split(line)[4:]
        ticket_board/board_identity.py | read | json.loads(body.decode('utf-8'))
    """,
}

# file | function
GIT_DIRS = {
    "root reads only a cache that root alone controls": """
        onboarding_provenance.py | shipped_body
        source_cache_git.py | cache_git
    """,
    "runs as an account of the project or the board, or only reads the option": """
        owner_git.py | _git_target_path_from_args
        project_worktrees.py | git_control_worktree_add_args
        report_file_size_limit.py | git_output
        report_file_size_limit.py | line_count_for_blob
        report_file_size_limit.py | parse_args
        switchyard-integrate-main | refresh_integration_cache
        switchyard-publish-candidate | refresh_board_repositories
        switchyard_publication_authority.py | refresh_commit_cache
        ticket_board/commit_cache_reader.py | command_prefix
        ticket_board/publisher.py | __call__
        ticket_board/publisher.py | raw
        ticket_board/report_closure.py | release_contains
    """,
    "a command shown to a person, or run in the VM as its own account": """
        switchyard-project-vm-migrate | origin_refs
        tenant_release_report.py | tenant_release_deploy_command
    """,
    "asks git where a checkout's own directory is, and names none": """
        ticket_board/publisher.py | workspace
        version_notice.py | describe_checkout
        version_notice.py | release_notice_lines
    """,
}

#: Shell scripts no root process runs; every other one starts python isolated from the directory it stands in.
NEVER_ROOT = frozenset({"directorctl"})


def entries(table: dict[str, str]) -> list[str]:
    return [line.strip() for block in table.values() for line in block.strip().splitlines()]


def names(called: ast.expr, scope: "Scope | None" = None, seen: frozenset[str] = frozenset()) -> set[str]:
    """What is called: `run` for subprocess.run, for (runner or subprocess.run), and for a name either was given."""
    if isinstance(called, (ast.BoolOp, ast.IfExp)):
        choices = called.values if isinstance(called, ast.BoolOp) else [called.body, called.orelse]
        return {name for value in choices for name in names(value, scope, seen)}
    if isinstance(called, ast.Attribute):
        return {called.attr}
    if not isinstance(called, ast.Name):
        return set()
    given = scope.given(called.id) if scope is not None and called.id not in seen else None
    return {called.id}.union(*(names(value, given[0], seen | {called.id}) for value in given[1]
                               if isinstance(value, (ast.Name, ast.Attribute, ast.BoolOp, ast.IfExp)))
                             if given else ())


def said(node: ast.expr | None, limit: int) -> str:
    return "-" if node is None else " ".join(ast.unparse(node).split())[:limit].strip()


class Scope:
    """What one function (or the module) gives each name, within `outer`; its parameters in order."""

    def __init__(self, node: ast.AST, outer: "Scope | None") -> None:
        self.node, self.outer = node, outer
        self.name = getattr(node, "name", "<module>")
        self.parameters: list[str] = []
        self.values: dict[str, list[ast.expr]] = {}
        self.added: dict[str, list[ast.expr]] = {}  # to a list after it was made: the program only if it began empty
        self.fronted: dict[str, list[ast.expr]] = {}  # put at its front after it was made: the program as well
        self.unknown: set[str] = set()  # given by a loop, a `with`, or an unpacking
        if isinstance(node, FUNCTIONS):
            given = node.args
            self.parameters = [arg.arg for arg in (*given.posonlyargs, *given.args, *given.kwonlyargs)]
            self.unknown |= {arg.arg for arg in (given.vararg, given.kwarg) if arg}
        for child in self.own():
            self._note(child)

    def own(self) -> list[ast.AST]:
        """Every node of this function, but those of a function inside it."""
        found, waiting = [], list(ast.iter_child_nodes(self.node))
        while waiting:
            child = waiting.pop(0)
            found.append(child)
            if not isinstance(child, FUNCTIONS):
                waiting[:0] = ast.iter_child_nodes(child)
        return found

    def _note(self, child: ast.AST) -> None:
        targets: list[ast.expr] = []
        if isinstance(child, ast.Assign):
            targets = child.targets
        elif isinstance(child, (ast.AnnAssign, ast.NamedExpr)):
            targets = [child.target]
        elif isinstance(child, ast.AugAssign) and isinstance(child.target, ast.Name):
            self.added.setdefault(child.target.id, []).append(child.value)
        for target in targets:
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and child.value is not None:
                self._note_front(target.value.id, target.slice, child.value)
            if isinstance(target, ast.Name) and getattr(child, "value", None) is not None:
                self.values.setdefault(target.id, []).append(child.value)
            elif isinstance(target, (ast.Tuple, ast.List)):
                self.unknown |= {name.id for name in ast.walk(target) if isinstance(name, ast.Name)}
        if isinstance(child, (ast.For, ast.AsyncFor, ast.comprehension)):
            if isinstance(child.target, ast.Name) and isinstance(child.iter, (ast.List, ast.Tuple)):
                self.values.setdefault(child.target.id, []).extend(child.iter.elts)  # one command after another
                return
            self.unknown |= {name.id for name in ast.walk(child.target) if isinstance(name, ast.Name)}
        elif isinstance(child, ast.withitem) and child.optional_vars is not None:
            self.unknown |= {name.id for name in ast.walk(child.optional_vars) if isinstance(name, ast.Name)}
        elif isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.args \
                and isinstance(child.func.value, ast.Name):
            name, how = child.func.value.id, child.func.attr
            if how in ("append", "extend"):
                self.added.setdefault(name, []).append(
                    child.args[0] if how == "extend" else ast.List([child.args[0]], ast.Load()))
            elif how == "insert" and isinstance(child.args[0], ast.Constant) and child.args[0].value == 0:
                self.values.setdefault(name, []).append(ast.List([child.args[-1]], ast.Load()))

    def _note_front(self, name: str, index: ast.expr, value: ast.expr) -> None:
        """`name[0] = word`, or a slice from the front given other words."""
        def zero(node: ast.expr | None) -> bool:
            return isinstance(node, ast.Constant) and node.value == 0

        if isinstance(index, ast.Slice) and (index.lower is None or zero(index.lower)):
            self.fronted.setdefault(name, []).append(value)
        elif zero(index):
            self.fronted.setdefault(name, []).append(ast.List([value], ast.Load()))

    def fronts(self, name: str) -> "list[tuple[Scope, ast.expr]]":
        """What is put at the front of `name`, here and out to the scope that binds it."""
        found, scope = [], self
        while scope is not None:
            found += [(scope, value) for value in scope.fronted.get(name, [])]
            if name in scope.values or name in scope.parameters or name in scope.unknown:
                break
            scope = scope.outer
        return found

    def environment(self, node: ast.expr, seen: frozenset[str] = frozenset()) -> bool:
        """`os.environ`, `environ`, or a name given one of them."""
        if is_environ(node):
            return True
        if isinstance(node, (ast.BoolOp, ast.IfExp)):
            choices = node.values if isinstance(node, ast.BoolOp) else [node.body, node.orelse]
            return any(self.environment(value, seen) for value in choices)
        given = self.given(node.id) if isinstance(node, ast.Name) and node.id not in seen else None
        return given is not None and any(given[0].environment(value, seen | {node.id}) for value in given[1])

    def given(self, name: str) -> "tuple[Scope, list[ast.expr]] | None":
        """The scope that gives `name` a value, and the values; None for a parameter or a name it does not know."""
        scope: Scope | None = self
        while scope is not None:
            if name in scope.values:
                values = scope.values[name]
                empty = any((isinstance(value, ast.List) and not value.elts)
                            or (isinstance(value, ast.Call) and names(value.func) == {"list"} and not value.args)
                            for value in values)
                return scope, values + (scope.added.get(name, []) if empty else [])
            if name in scope.parameters or name in scope.unknown:
                return None
            scope = scope.outer
        return None

    def taker(self, name: str) -> "Scope | None":
        """The function whose parameter `name` is, if it is one and nothing else gives it a value."""
        scope: Scope | None = self
        while scope is not None:
            if name in scope.values or name in scope.unknown:
                return None
            if name in scope.parameters:
                return scope
            scope = scope.outer
        return None


class Scan:
    """The starts with an environment, those with a computed program, and the uses of `--git-dir`, in all `files`.

    A command is followed back to its first word: through the names, lists and choices of its function and module,
    into a function of ours that builds it, and out to the callers of a function that is only handed it.
    """

    def __init__(self, files: dict[str, str]) -> None:
        self.environments: set[str] = set()
        self.programs: set[str] = set()
        self.git_dirs: set[str] = set()
        self.scopes: list[tuple[str, Scope]] = []
        for where, source in files.items():
            self._enter(where, ast.parse(source), None)
        self.defined: dict[str, list[tuple[str, Scope]]] = {}
        for where, scope in self.scopes:
            if isinstance(scope.node, FUNCTIONS):
                self.defined.setdefault(scope.name, []).append((where, scope))
        self.handed: dict[int, set[tuple[int, str, bool]]] = {}  # a function only handed a command: which parameter
        self.built: set[int] = set()  # functions that build one
        before = None
        while before != (len(self.built), sum(map(len, self.handed.values()))):
            before = (len(self.built), sum(map(len, self.handed.values())))
            for where, scope in self.scopes:
                self._look(where, scope)

    def _enter(self, where: str, node: ast.AST, outer: Scope | None) -> None:
        scope = Scope(node, outer)
        self.scopes.append((where, scope))
        for child in scope.own():
            if isinstance(child, FUNCTIONS):
                self._enter(where, child, scope)

    def meant(self, name: str, where: str) -> ast.AST | None:
        """The one function of ours a call of `name` in `where` can mean: its file's own, or the only one there is."""
        found = self.defined.get(name, [])
        here = [scope.node for file, scope in found if file == where]
        return here[0] if len(here) == 1 else found[0][1].node if len(found) == 1 else None

    def _look(self, where: str, scope: Scope) -> None:
        here = f"{where} | {scope.name}"
        if id(scope.node) in self.built:
            for child in scope.own():
                if isinstance(child, ast.Return) and child.value is not None:
                    self.programs |= {f"{here} | {said}" for said in self.first(child.value, scope, where, building=True)}
        for child in scope.own():
            if isinstance(child, ast.Dict):
                for key, value in zip(child.keys, child.values):
                    if isinstance(key, ast.Constant) and key.value == "env":
                        self.environments.add(f"{here} | - | {said(value, 90)}")
            elif isinstance(child, (ast.Assign, ast.AugAssign)):
                for target in child.targets if isinstance(child, ast.Assign) else [child.target]:
                    if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) \
                            and target.slice.value == "env":
                        self.environments.add(f"{here} | - | {said(child.value, 90)}")
                    if (scope.environment(target.value) if isinstance(target, ast.Subscript) else
                            scope.environment(target) if isinstance(child, ast.AugAssign) else is_environ(target)
                            and not isinstance(target, ast.Name)):
                        self.environments.add(f"{here} | os.environ | {said(child, 90)}")
            elif isinstance(child, ast.Call):
                self._call(here, child, scope)
        for child in scope.own():
            if not isinstance(child, ast.Expr):  # a docstring
                for word in ast.iter_child_nodes(child):
                    if isinstance(word, ast.Constant) and isinstance(word.value, str) \
                            and (word.value == "--git-dir" or "--git-dir=" in word.value):
                        self.git_dirs.add(here)

    def _call(self, here: str, call: ast.Call, scope: Scope) -> None:
        called, where = names(call.func, scope), here.split(" | ")[0]
        if isinstance(call.func, ast.Attribute) and call.func.attr in ("update", "setdefault", "putenv") \
                and (scope.environment(call.func.value) or call.func.attr == "putenv"):
            self.environments.add(f"{here} | os.environ | {said(call, 90)}")
        arguments = list(call.args)
        if "partial" in called and arguments and names(arguments[0], scope) & STARTS:
            called, arguments = names(arguments[0], scope), arguments[1:]
        command = arguments[0] if arguments else next(
            (word.value for word in call.keywords if word.arg in ("args", "argv", "command", "cmd")), None)
        environment = [word.value for word in call.keywords if word.arg == "env"]
        if called & THIRD_IS_ENVIRONMENT and len(arguments) >= 3:
            environment = [arguments[2]]
        listed = isinstance(command, (ast.List, ast.Tuple)) and bool(command.elts)
        shown = said(command.elts[0] if listed else command, 70)
        self.environments |= {f"{here} | {shown} | {said(value, 90)}" for value in environment}
        found: set[str] = set()
        if called & STARTS and command is not None:
            found |= self.first(command, scope, where, exact=bool(called & NAMES_ITS_PROGRAM))
            found |= {said(word.value, 70) for word in call.keywords if word.arg == "executable"}
        for name in called - STARTS:
            meant = self.meant(name, where)
            for index, parameter, method in sorted(self.handed.get(id(meant), ())):
                index -= method and isinstance(call.func, ast.Attribute)
                handed = next((word.value for word in call.keywords if word.arg == parameter),
                              call.args[index] if 0 <= index < len(call.args) else None)
                if handed is not None and not any(isinstance(arg, ast.Starred) for arg in call.args[:index + 1]):
                    found |= self.first(handed, scope, where)
        if not (environment and called & STARTS):  # `ENVIRONMENTS` holds those
            self.programs |= {f"{here} | {program}" for program in found}

    def first(self, node: ast.expr, scope: Scope, where: str, *, exact: bool = False, building: bool = False,
              seen: frozenset[int] = frozenset()) -> set[str]:
        """What the first word of the command `node` is computed from; nothing when it is written out."""
        if id(node) in seen:
            return set()

        def again(part: ast.expr, within: Scope = scope) -> set[str]:
            return self.first(part, within, where, exact=exact, building=building, seen=seen | {id(node)})

        if isinstance(node, (ast.Constant, ast.Dict, ast.DictComp, ast.Set, ast.Lambda)) or (
                isinstance(node, ast.JoinedStr) and not exact):
            return set()  # a command in one string is the shell's or the database's: see the docstring
        if isinstance(node, (ast.List, ast.Tuple)):
            if not node.elts:
                return set()
            word = node.elts[0]
            if isinstance(word, ast.Starred):
                return again(word.value) | (again(ast.List(node.elts[1:], ast.Load())) if len(node.elts) > 1
                                            and isinstance(word.value, ast.IfExp) else set())
            return set() if isinstance(word, ast.Constant) else {said(word, 70)}
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            return again(node.generators[0].iter)
        if isinstance(node, ast.BinOp):
            return again(node.left)
        if isinstance(node, ast.IfExp):
            return again(node.body) | again(node.orelse)
        if isinstance(node, ast.BoolOp):
            return {program for value in node.values for program in again(value)}
        if isinstance(node, (ast.NamedExpr, ast.Starred, ast.Await)):
            return again(node.value)
        if isinstance(node, ast.Name):
            front = {program for within, value in scope.fronts(node.id) for program in again(value, within)}
            values = scope.given(node.id)
            if values is not None:
                return front | {program for value in values[1] for program in again(value, values[0])}
            taker = scope.taker(node.id)
            if taker is not None and not building:
                method = taker.parameters[:1] in (["self"], ["cls"])
                self.handed.setdefault(id(taker.node), set()).add((taker.parameters.index(node.id), node.id, method))
                return front
            return front | {said(node, 70)}
        if isinstance(node, ast.Call):
            called = names(node.func, scope)
            if called & {"list", "tuple"}:
                return again(node.args[0]) if node.args else set()
            if called & {"format", "join"} and not exact:
                return set()  # a string, as above
            meant = [found for found in (self.meant(name, where) for name in called) if found is not None]
            if meant:
                self.built |= {id(found) for found in meant}
                return set()
        return {said(node, 70)}


def is_environ(node: ast.expr) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ")


def first_line(path: Path) -> bytes:
    with path.open("rb") as stream:
        return stream.readline()


def sources(kind: str) -> list[Path]:
    found = []
    for path in sorted((ROOT / "scripts").rglob("*")):
        if path.is_file() and not path.is_symlink() and "__pycache__" not in path.parts:
            line = first_line(path)
            if (kind == "python" and (path.suffix == ".py" or (not path.suffix and b"python" in line))) or (
                    kind == "shell" and re.match(rb"#!.*\b(ba|da)?sh\b", line)):
                found.append(path)
    return found


def compared(what: str, found: set[str], table: dict[str, str]) -> list[str]:
    known = entries(table)
    twice = {line for line in known if known.count(line) > 1}
    return ([f"{what}, not looked at yet: {line}" for line in sorted(found - set(known))]
            + [f"{what}, listed but gone: {line}" for line in sorted(set(known) - found)]
            + [f"{what}, listed twice: {line}" for line in sorted(twice)])


def problems() -> list[str]:
    found = Scan({path.relative_to(ROOT / "scripts").as_posix(): path.read_text(encoding="utf-8")
                  for path in sources("python")})
    return (compared("a program given an environment", found.environments, ENVIRONMENTS)
            + compared("a computed program", found.programs, PROGRAMS)
            + compared("a repository named with --git-dir", found.git_dirs, GIT_DIRS))


PYTHON_START = re.compile(r"""(?:^|[\s(|;&])(?:/usr/bin/)?(?:python3|"\$(?:PYTHON_BIN|verify_python|python_for_resolver|"""
                          r"""SWITCHYARD_PYTHON_VENV/bin/python)")\s+(?P<rest>\S+.*)$""")


def unisolated(name: str, text: str) -> list[str]:
    """The lines of a shell script that start python with the current directory, or its home, on the import path."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        match = PYTHON_START.search(line)
        if match is None or line.lstrip().startswith(("#", "printf", "APT_PACKAGES", "local", "echo", "verify_ticket_board_entry_point ")):
            continue
        rest = match["rest"]
        if rest.startswith(("-I", "-E -s -m")) or "PYTHONSAFEPATH=1" in line[: match.start("rest")] \
                or rest.startswith(('"$script_dir/', "]", "&&", "||")):
            continue
        found.append(f"scripts/{name}:{number}: {line.strip()[:110]}")
    return found


def granted() -> dict[str, str]:
    """Each program a grant of Switchyard's names as root, with the document that grants it."""
    out = {}
    for document in (project_provision.tenant_control_sudoers_document("pie", "pie-agent"),
                     project_provision.publish_sudoers_document("pie", "pie-agent")):
        for program in re.findall(r"^\S+ ALL=\(root\) NOPASSWD: (\S+)", document, re.M):
            out[program] = document
    return out


def main() -> int:
    found = problems()
    assert not found, "see this suite's docstring:\n" + "\n".join(found)

    # The scan sees a new one of each kind, however it is written.
    def seen(body: str, **files: str) -> tuple[list[str], list[str], list[str]]:
        scanned = Scan({"new.py": "import os, subprocess\nTOOL = ['tool']\ndef new(role, owner, repo, runner):\n    "
                                  + body.replace("\n", "\n    ") + "\n",
                        **{f"{name}.py": text for name, text in files.items()}})
        return sorted(scanned.environments), sorted(scanned.programs), sorted(scanned.git_dirs)

    sudo = "['sudo', '-u', owner, 'x']"
    for body, expected in {
        f"subprocess.run({sudo}, env=role.env)": "new.py | new | 'sudo' | role.env",
        "os.execve('/bin/x', ['x'], role.env)": "new.py | new | '/bin/x' | role.env",
        f"kw = {{'env': role.env}}\nsubprocess.run({sudo}, **kw)": "new.py | new | - | role.env",
        f"kw = dict(env=role.env)\nsubprocess.run({sudo}, **kw)": "new.py | new | - | role.env",
        f"kw = {{}}\nkw['env'] = role.env\nsubprocess.run({sudo}, **kw)": "new.py | new | - | role.env",
        f"os.environ.update(role.env)\nsubprocess.run({sudo})": "new.py | new | os.environ | os.environ.update(role.env)",
        f"os.environ['PATH'] = role.path\nsubprocess.run({sudo})":
            "new.py | new | os.environ | os.environ['PATH'] = role.path",
        f"os.environ |= role.env\nsubprocess.run({sudo})": "new.py | new | os.environ | os.environ |= role.env",
        "os.putenv('PATH', role.path)": "new.py | new | os.environ | os.putenv('PATH', role.path)",
        # The same, under another name of the process's environment (SYRD-1160).
        "e = os.environ\ne['PATH'] = role.path": "new.py | new | os.environ | e['PATH'] = role.path",
        "e = os.environ\ne.update(role.env)": "new.py | new | os.environ | e.update(role.env)",
        "e = os.environ\nf = e\nf.setdefault('PATH', role.path)":
            "new.py | new | os.environ | f.setdefault('PATH', role.path)",
        "e = role.env or os.environ\ne |= role.env": "new.py | new | os.environ | e |= role.env",
    }.items():
        assert seen(body) == ([expected], [], []), f"an environment: {body}: {seen(body)}"
    cli = "new.py | new | role.cli[0]"
    for body, expected in {
        "(runner or subprocess.run)([role.cli[0], '--help'])": cli,
        "argv = [role.cli[0], '--help']\nsubprocess.run(argv)": cli,
        "argv = []\nargv.append(role.cli[0])\nsubprocess.run(argv)": cli,
        "argv = []\nargv += [role.cli[0]]\nsubprocess.run(argv)": cli,
        "argv = ['--help']\nargv.insert(0, role.cli[0])\nsubprocess.run(argv)": cli,
        "subprocess.run([role.cli[0]] + ['--help'])": cli,
        "subprocess.run(args=[role.cli[0]])": cli,
        "for argv in (TOOL, [role.cli[0]]):\n    subprocess.run(argv)": cli,
        "start = subprocess.Popen\nstart([role.cli[0]])": cli,
        "functools.partial(subprocess.run, [role.cli[0]])()": cli,
        "subprocess.run(TOOL if owner else [role.cli[0]])": cli,
        "subprocess.run(list(role.cli))": "new.py | new | role.cli",
        "subprocess.run([*role.cli, '--help'])": "new.py | new | role.cli",
        "subprocess.run([str(word) for word in role.cli])": "new.py | new | role.cli",
        "subprocess.run(role.cli)": "new.py | new | role.cli",
        "binary = f'{role.home}/bin/x'\nos.execv(binary, ['x'])": "new.py | new | f'{role.home}/bin/x'",
        # A word put in front of a command after it was made (SYRD-1160).
        "argv = ['x']\nargv[0] = role.cli[0]\nsubprocess.run(argv)": cli,
        "argv = ['--help']\nargv[:0] = [role.cli[0]]\nsubprocess.run(argv)": cli,
        "argv = ['--help']\nargv[0:0] = role.cli\nsubprocess.run(argv)": "new.py | new | role.cli",
        "argv = ['x', '--help']\nargv[:1] = [role.cli[0]]\nsubprocess.run(argv)": cli,
    }.items():
        assert seen(body) == ([], [expected], []), f"a computed program: {body}: {seen(body)}"
    # Through a function of ours: one that builds the command, and one that is only handed it.
    build = "def build(role):\n    return [role.cli[0], '--help']\n"
    assert seen("subprocess.run(build(role))", other=build)[1] == ["other.py | build | role.cli[0]"]
    hand = "def hand(cwd, command):\n    subprocess.run(command, cwd=cwd)\n"
    for call in ("hand('/', [role.cli[0]])", "hand('/', command=[role.cli[0]])", "self.hand('/', [role.cli[0]])"):
        assert seen(call, other=hand)[1] == [cli], call
    # Putting a word in front hides nothing of what was there: a parameter's callers, and a name it does not know.
    front = "def hand(command):\n    command[:0] = ['sudo']\n    subprocess.run(command)\n"
    assert seen("hand([role.cli[0]])", other=front)[1] == [cli]
    front = "def hand(role, command):\n    command[:0] = [role.cli[0]]\n    subprocess.run(command)\n"
    assert seen("hand(role, TOOL)", other=front)[1] == ["other.py | hand | role.cli[0]"]
    assert seen("for argv in role.commands:\n    argv[0] = role.cli[0]\n    subprocess.run(argv)")[1] == [
        "new.py | new | argv", cli]
    for body in ("subprocess.run(['git', f'--git-dir={repo}', 'log'])", "subprocess.run(['git', '--git-dir', str(repo)])",
                 "subprocess.run(['git', '--git-dir=' + str(repo)])"):
        assert seen(body) == ([], [], ["new.py | new"]), f"--git-dir: {body}: {seen(body)}"
    for body in ("subprocess.run(['git', 'log'])", "argv = ['git']\nargv.append(role.branch)\nsubprocess.run(argv)",
                 "subprocess.run(TOOL + [role.branch])", "conn.execute(role.query)",
                 "argv = ['git', 'log']\nargv[1] = role.branch\nargv[1:] = role.words\nsubprocess.run(argv)",
                 "e = dict(os.environ)\ne['PATH'] = role.path\ne.update(role.env)"):
        assert seen(body) == ([], [], []), f"a program that is written out: {body}: {seen(body)}"
    assert compared("x", {"a", "b"}, {"why": "a\nc\nc"}) == [
        "x, not looked at yet: b", "x, listed but gone: c", "x, listed twice: c"]

    programs_granted = granted()
    assert len(programs_granted) == 4, programs_granted
    for program, document in programs_granted.items():
        line = first_line(ROOT / "scripts" / Path(program).name)
        assert line == b"#!/usr/bin/python3 -I\n", f"{program}: sudo starts it, so its first line names it all: {line!r}"
        assert re.search(rf"^Defaults!.*{re.escape(program)}\b.* secure_path=", document, re.M), (
            f"{program}: its grant says which PATH sudo gives it")
        assert any(fnmatch.fnmatchcase(program, pattern) and program.count("/") == pattern.count("/")
                   for pattern in sudo_secure_path.PROGRAMS), f"{program}: the installer's rule covers it"
    assert first_line(ROOT / "scripts" / "switchyard-project-vm") == b"#!/usr/bin/python3 -I\n"
    others = set(sudo_secure_path.PROGRAMS) - {
        pattern for pattern in sudo_secure_path.PROGRAMS for program in programs_granted
        if fnmatch.fnmatchcase(program, pattern)}
    assert others == {"/opt/switchyard/current/scripts/switchyard-project-vm"}, others

    loose = [line for path in sources("shell") if path.name not in NEVER_ROOT
             for line in unisolated(path.relative_to(ROOT / "scripts").as_posix(), path.read_text(encoding="utf-8"))]
    assert not loose, "python started from the directory root stands in; give it -I:\n" + "\n".join(loose)
    assert unisolated("x.sh", "python3 - \"$a\" <<'PY'\npython3 -I - x\n    if \"$PYTHON_BIN\" -c 'y'; then") == [
        "scripts/x.sh:1: python3 - \"$a\" <<'PY'", "scripts/x.sh:3: if \"$PYTHON_BIN\" -c 'y'; then"]
    print("root_program_starts_guard_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
