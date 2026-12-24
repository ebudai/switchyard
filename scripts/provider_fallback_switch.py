#!/usr/bin/env python3
"""Switch one ephemeral role pane onto a declared provider fallback or back to primary (SYRD-1025).

Spawned by the notify listener as the project owner (when
`TICKET_BOARD_PROCESS_AUTHORITY=1`), following the bounded-helper pattern of
`scripts/claude_session_recover.py` and `scripts/worker_admission.py`:

1. Takes the role's lifecycle lock (`role_restart._lock`).
2. Re-verifies from the live board and process table that the role is active
   and ephemeral, has no active execution leases, no live child work, and is
   not mid-turn, and that the target `(runtime, model)` is declared in its
   workflow `fallbacks` (for `switch`) or matches its primary config (for `restore`).
3. Builds an in-memory `RoleConfig` for the target runtime/model without
   mutating the tenant's persistent launcher configuration on disk, runs launch
   preflight, stops the old pane cleanly, starts a fresh session on the target
   provider (`resume=False`), awaits board registration, and reconnects any
   presentation display slots showing the role.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib import request as urllib_request

sys.dont_write_bytecode = True


def _strip_model_effort_args(extra_args: list[str], *, strip_resume: bool = False) -> list[str]:
    out: list[str] = []
    skip_next = False
    value_flags = {"--model", "-m", "--effort", "--reasoning-effort"}
    prefix_flags = ("--model=", "--effort=", "--reasoning-effort=")
    if strip_resume:
        value_flags |= {"--resume", "--conversation"}
        prefix_flags += ("--resume=", "--conversation=")
    for word in extra_args:
        if skip_next:
            skip_next = False
            continue
        if word in value_flags:
            skip_next = True
            continue
        if word.startswith(prefix_flags):
            continue
        out.append(word)
    return out


def override_role_config(
    role: Any,
    *,
    runtime: str,
    model: str,
    effort: str = "",
    resume_session_id: str = "",
    billing: str = "",
) -> Any:
    """Return an ephemeral in-memory RoleConfig for `(runtime, model, effort, billing)` with optional session resume."""
    from scripts import role_command, team_launcher as launcher
    from scripts.ticket_board import api_credits, runtime_catalog

    primary_runtime = launcher._command_name(role.cli[0])
    same_runtime = primary_runtime == runtime
    model_arg = role_command.DEFAULT_MODEL_ARG_BY_CLI.get(runtime, "--model")
    resume_mode = role_command.DEFAULT_RESUME_MODE_BY_CLI.get(runtime, "flag")
    resume_flag = role_command.DEFAULT_RESUME_FLAG_BY_CLI.get(runtime, "")
    resume_subcommand = role_command.DEFAULT_RESUME_SUBCOMMAND_BY_CLI.get(runtime, "")
    resolved_effort = effort if runtime_catalog.runtime_takes_effort(runtime) else ""
    extra = _strip_model_effort_args(list(role.extra_args), strip_resume=bool(resume_session_id)) if same_runtime else []
    sid = str(resume_session_id or "").strip()
    if sid and resume_mode == "flag" and resume_flag and runtime in {"claude", "claude-sdk", "claude-glm", "copilot"}:
        extra = [resume_flag, sid, *extra]
    clean_env = dict(role.env)
    unset = tuple(role.unset_env)
    if runtime == "claude":
        for forbidden in api_credits.CLAUDE_FORBIDDEN_API_ENV_KEYS:
            clean_env.pop(forbidden, None)
        clean_env.pop(api_credits.ROLE_BILLING_ENV, None)
        unset = tuple(dict.fromkeys((*unset, *api_credits.CLAUDE_FORBIDDEN_API_ENV_KEYS, api_credits.ROLE_BILLING_ENV)))
    elif billing:
        clean_env[api_credits.ROLE_BILLING_ENV] = str(billing)
    else:
        clean_env.pop(api_credits.ROLE_BILLING_ENV, None)
    return dataclasses.replace(
        role,
        cli=[runtime],
        # SYRD-1126: the start check looks for these names, not `cli`. The launcher's entry names the primary's
        # program, so a pane on another runtime that ran perfectly well was read as never started.
        live_commands=list(dict.fromkeys([runtime, *(role.live_commands if same_runtime else ())])),
        model=model,
        model_arg=model_arg,
        effort=resolved_effort,
        extra_args=extra,
        env=clean_env,
        unset_env=unset,
        resume_mode=resume_mode,
        resume_flag=resume_flag,
        resume_subcommand=resume_subcommand,
        fresh_session_per_ticket=True,
        hermes_local=role.hermes_local if same_runtime else None,
    )


def _fresh_primary_config(role: Any, *, declared: dict[str, Any] | None = None) -> Any:
    """Return the role's primary RoleConfig with fresh-session semantics and declared billing so restore starts clean."""
    from scripts import team_launcher as launcher
    from scripts.ticket_board import api_credits

    env = dict(role.env)
    unset = tuple(role.unset_env)
    cli_name = launcher._command_name(role.cli[0]) if role.cli else ""
    declared_billing = str((declared or {}).get("billing") or "").strip().lower()
    if cli_name == "claude":
        for forbidden in api_credits.CLAUDE_FORBIDDEN_API_ENV_KEYS:
            env.pop(forbidden, None)
        env.pop(api_credits.ROLE_BILLING_ENV, None)
        unset = tuple(dict.fromkeys((*unset, *api_credits.CLAUDE_FORBIDDEN_API_ENV_KEYS, api_credits.ROLE_BILLING_ENV)))
    elif declared_billing == api_credits.API_CREDITS_BILLING:
        env[api_credits.ROLE_BILLING_ENV] = api_credits.API_CREDITS_BILLING
    elif declared is not None and "billing" in declared:
        env.pop(api_credits.ROLE_BILLING_ENV, None)
    return dataclasses.replace(role, env=env, unset_env=unset, fresh_session_per_ticket=True)


def switch_role(
    config: Any,
    *,
    config_path: Path,
    role_name: str,
    action: str,
    runtime: str = "",
    model: str = "",
    effort: str = "",
    billing: str = "",
    resume_session_id: str = "",
    runner: Callable[..., Any] = subprocess.run,
    opener: Callable[..., Any] = urllib_request.urlopen,
    ensure: Callable[..., int] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    proc_root: Path | None = None,
    pane_state_dir: Path | None = None,
    process_table_reader: Callable[[], list[Any]] | None = None,
) -> dict[str, Any]:
    """Verify and switch one ephemeral role pane to a declared fallback or back to primary."""
    from scripts import launch_environment, role_restart, team_launcher as launcher
    from scripts.ticket_board import (
        claude_background_session as cbs,
        notify_listener as nl,
        pane_activity_gate as gate_mod,
        peer_identity,
        quota_hold,
    )

    root = proc_root or peer_identity.PROC_ROOT
    known = {r.role: r for r in config.roles}
    if role_name not in known:
        return {"status": "refused", "role": role_name, "detail": f"unknown role {role_name}"}
    role = known[role_name]
    if role.role == "director":
        return {"status": "refused", "role": role.role, "detail": "director is never switched to a fallback"}
    try:
        lock = role_restart._lock(config, role)
    except role_restart.Refused as exc:
        return {"status": "refused", "role": role.role, "transient": True, "detail": str(exc)}
    try:
        try:
            facts = role_restart.board_facts(config, role.role, opener=opener)
        except role_restart.Refused as exc:
            return {"status": "refused", "role": role.role, "transient": False, "detail": str(exc)}
        declared = facts["declared"] or {}
        if not declared.get("active", True) or declared.get("ephemeral") is not True:
            return {"status": "refused", "role": role.role, "transient": False, "detail": "role is not an active ephemeral role"}
        if facts["leases"]:
            ids = ", ".join(str(row.get("id")) for row in facts["leases"])
            return {"status": "refused", "role": role.role, "transient": True, "detail": f"open execution lease(s): {ids}"}

        if action == "switch":
            from scripts.ticket_board import provider_fallback

            is_ranked, exclude_providers, model_entries = provider_fallback.parse_role_fallbacks(declared)
            want_billing = (billing or "").strip().lower()
            matched = next(
                (
                    fb for fb in model_entries
                    if isinstance(fb, dict)
                    and fb.get("runtime") == runtime
                    and fb.get("model") == model
                    and (
                        not want_billing
                        or str(fb.get("billing") or "plan").strip().lower() == want_billing
                    )
                ),
                None,
            )
            if matched is not None:
                target_role = override_role_config(
                    role, runtime=runtime, model=model, effort=effort or str(matched.get("effort") or ""),
                    billing=str(matched.get("billing") or ""),
                )
            elif is_ranked:
                wf_doc = facts.get("workflow") if isinstance(facts.get("workflow"), dict) else {}
                ranking = wf_doc.get("provider_ranking") or list(provider_fallback.DEFAULT_PROVIDER_RANKING)
                prov = provider_fallback.provider_id_for(runtime, model)
                if (
                    runtime not in provider_fallback.RUNTIMES
                    or not isinstance(model, str)
                    or not provider_fallback.MODEL_RE.fullmatch(model)
                    or not prov
                    or prov not in ranking
                    or prov in exclude_providers
                ):
                    return {"status": "refused", "role": role.role, "transient": False,
                            "detail": f"{runtime}/{model} is not allowed by {role.role}'s ranked fallbacks"}
                target_role = override_role_config(
                    role, runtime=runtime, model=model, effort=effort, billing=want_billing,
                )
            else:
                return {"status": "refused", "role": role.role, "transient": False,
                        "detail": f"{runtime}/{model} is not declared in {role.role}'s fallbacks"}
        elif action == "apply-model":
            from scripts.ticket_board import role_kinds

            if not role_kinds.has_kind(declared, role_kinds.IMPLEMENTER):
                return {"status": "refused", "role": role.role, "transient": False,
                        "detail": "complexity model switching applies only to ephemeral implementers"}
            active_rt = str((facts.get("registration") or {}).get("runtime") or runtime or launcher._command_name(role.cli[0]))
            target_role = override_role_config(
                role, runtime=runtime or active_rt, model=model, effort=effort, resume_session_id=resume_session_id,
                billing=billing,
            )
        elif action == "restore":
            try:
                fb_info = role_restart._get(f"{str(config.board_url).rstrip('/')}/api/provider-fallbacks", opener)
                active_entry = next(
                    (item for item in (fb_info.get("active") or []) if isinstance(item, dict) and item.get("role") == role.role),
                    None,
                )
                if active_entry is not None and active_entry.get("primary_hold_cleared") is False:
                    return {"status": "refused", "role": role.role, "transient": True, "detail": "primary provider hold has not cleared"}
            except (OSError, ValueError):
                pass
            target_role = _fresh_primary_config(role, declared=declared)
        else:
            return {"status": "refused", "role": role.role, "transient": False, "detail": f"unknown action {action!r}"}

        role_runner = launcher.role_process_runner_for(config, role, runner=runner)
        registration = facts["registration"] or {}
        old_pane = role_restart._process(launcher.pane_pid_for_role(role, runner=role_runner), root)
        if old_pane is not None:
            if (registration.get("process_pid"), registration.get("process_start_time")) != old_pane:
                return {"status": "refused", "role": role.role, "transient": False, "detail": "pane does not match registered provider"}
            table = list(process_table_reader() if process_table_reader is not None else gate_mod.read_process_table(proc_root=root))
            sample = nl.descendant_work_sample(old_pane[0], table)
            if getattr(sample, "observed", False):
                _daemons, other_detached = cbs.partition_detached(sample, table=table, proc_root=root)
                if other_detached:
                    return {"status": "refused", "role": role.role, "transient": True, "detail": "detached child work running under pane"}

        state_dir = pane_state_dir or launcher.default_pane_state_dir_for_user(
            config.run_as_user or launcher.current_user_name(), project=config.project
        )
        hook_state = nl.PaneHookStateStore(state_dir).read(role.target)
        cur_rt = str(registration.get("runtime") or "")
        idle_ok = (
            hook_state is None
            or hook_state.state == "idle"
            or (action in {"switch", "restore"} and cur_rt == "codex" and (hook_state.state, hook_state.source) in quota_hold.CODEX_UNENDED)
        )
        if not idle_ok:
            return {"status": "refused", "role": role.role, "transient": True,
                    "detail": f"pane hook state is {hook_state.state}; never switching mid-turn"}

        if action != "restore":  # SYRD-1092: a fallback or a level's model is a new choice
            from scripts import role_command, training_accounts
            from scripts.ticket_board import model_policy

            policy = model_policy.read_policy(config.project)
            chosen = launcher._command_name(target_role.cli[0])
            # A level changes only the effort, or hands the role back its own model: on a project that records
            # nothing that is no new choice, and the role keeps running it.
            own = (chosen, target_role.model) == (launcher._command_name(role.cli[0]), role_command.started_model(role))
            refused = "" if own and not policy.declared else model_policy.refusal(
                policy, chosen, target_role.model, accounts=training_accounts.of_role(config, target_role, chosen),
                held=chosen == launcher._command_name(role.cli[0]))
            if refused and target_role.hermes_local is None:
                # The pane was not touched, said so: otherwise the listener holds the ticket for a restart.
                return {"status": "refused", "role": role.role, "transient": False, "pane_killed": False,
                        "detail": refused}

        session_dir = launcher.role_session_dir(config, target_role)
        preflight = role_restart.launch_preflight(
            config, target_role, session_dir=session_dir, pane_state_dir=state_dir, role_runner=role_runner,
            # Only a fallback, or a level started with another CLI (SYRD-1102), may be one that never opened this worktree;
            # a restore goes back to one that ran there.
            check_trust=action == "switch" or action == "apply-model" and target_role.cli[0] != launcher._command_name(role.cli[0]),
        )
        if preflight:
            return {"status": "refused", "role": role.role, "transient": False, "detail": "; ".join(preflight)}

        if old_pane is not None:
            role_runner(launcher.tmux_kill_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = clock() + role_restart.OLD_GONE_SECONDS
            while not role_restart.ended(old_pane[0], old_pane[1], root) and clock() < deadline:
                sleep(0.2)

        def session_alive() -> bool:
            return role_runner(launcher.tmux_has_session_args(target_role), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL).returncode == 0

        def failed(detail: str) -> dict[str, Any]:
            """A start that failed after the old pane ended: whatever it left behind is ended, and said (SYRD-1126).

            A session nobody recorded has no window slot, no idle state and no notices, so nothing ever reaches it.
            """
            replacement = "none"
            if session_alive():
                role_runner(launcher.tmux_kill_session_args(target_role), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
                replacement = "running" if session_alive() else "ended"
            return {"status": "failed", "role": role.role, "pane_killed": old_pane is not None,
                    "replacement": replacement, "detail": detail}

        with launch_environment.applied():
            rc = (ensure or launcher.ensure_visible_role_session_for_viewer)(
                target_role, mode="attach-or-start", session_dir=session_dir, pane_state_dir=state_dir,
                bin_user=config.run_as_user, runner=role_runner,
            )
        if rc != 0:
            return failed(f"replacement start exited {rc}")
        row = role_restart._await_registration(
            config, role.role, old_pane, opener=opener, sleep=sleep, clock=clock, proc_root=root, session_alive=session_alive
        )
        if row is None:
            return failed("replacement pane did not register")
        role_restart.reconnect_slots(
            config, config_path=config_path, role_name=role.role, runner=runner, print_func=lambda _msg: None
        )
        return {
            "status": {"switch": "switched", "restore": "restored", "apply-model": "applied"}[action],
            "role": role.role,
            "runtime": launcher._command_name(target_role.cli[0]),
            "model": target_role.model,
            "effort": target_role.effort,
            "old_pid": old_pane[0] if old_pane else None,
            "new_pid": row.get("process_pid"),
        }
    finally:
        lock.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Switch an ephemeral role pane to a provider fallback or primary (SYRD-1025).")
    parser.add_argument("action", choices=["switch", "restore", "apply-model"])
    parser.add_argument("project")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--role", required=True)
    parser.add_argument("--runtime", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--effort", default="")
    parser.add_argument("--billing", default="")
    parser.add_argument("--resume-session", default="")
    args = parser.parse_args(argv)
    from scripts import team_launcher as launcher

    config = launcher.load_project_config(args.project, args.config)
    answer = switch_role(
        config,
        config_path=args.config,
        role_name=args.role,
        action=args.action,
        runtime=args.runtime,
        model=args.model,
        effort=args.effort,
        billing=args.billing,
        resume_session_id=args.resume_session,
    )
    print(json.dumps(answer, sort_keys=True))
    return 0 if answer.get("status") in {"switched", "restored", "applied"} else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
