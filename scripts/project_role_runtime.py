"""Moving an existing role to another agent runtime: `switchyard set-role-runtime`.

`set_project_role_runtime_command` settles the runtime and model. At a terminal
with neither named, one list of every CLI's models is asked and the row chosen
decides both (`model_rows`, SYRD-1096). Otherwise the runtime is the named one
(asked only when `--model` alone was given), then the model, against the
project owner's own catalog rather than the caller's: an explicit model is
checked and an unavailable one refused; a runtime that changes gets its model
chosen again, or its own default when nobody can be asked; the same runtime with
a model the owner does not offer is repaired at a terminal and refused without
one. It then hands the change to `scripts.role_runtime.switch_role_runtime` and
reports what happened -- a dry run's verdict, or the switch, and a forced
interruption of a busy role (SYRD-115, SYRD-250). `_role_named` finds the role
being changed.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-358). The launcher
imports this module at its top and re-exports both names, so the CLI and the
suites call the same objects. Every launcher facility the command uses -- the
role lookup, the role's current CLI, the owner's catalog prefix, the runtime and
model fields, the catalog and the terminal selector -- is read from
`team_launcher` when it runs, as it was; `scripts.role_runtime` is still
imported inside the command. The standard-library names are this module's own
imports, the same objects. This module never imports `team_launcher` at its
top.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from scripts.team_launcher import ProjectConfig, RoleConfig


def _role_named(config: ProjectConfig, role_name: str) -> RoleConfig | None:
    for role in config.roles:
        if role.role == role_name:
            return role
    return None


def set_project_role_runtime_command(
    config: ProjectConfig,
    *,
    config_path: Path,
    role_name: str,
    runtime: str = "",
    #: `None` means "keep whatever is configured, unless the owner does not
    #: offer it"; `""` drops the model; anything else is an explicit choice.
    model: str | None = None,
    #: `None` keeps the role's effort; `""` clears it (the runtime's default);
    #: anything else is an explicit level, checked against the account (SYRD-534).
    effort: str | None = None,
    force: bool = False,
    reason: str = "",
    dry_run: bool = False,
    pane_state_dir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    interactive: bool | None = None,
    input_func: Callable[[str], str] = input,
    print_func: Callable[[str], None] = print,
    #: SYRD-692: True puts the role on the host's local model service, as Hermes, exactly as the service's record
    #: pins it (again, to re-pin); False takes it off; None leaves a local role local.
    local: bool | None = None,
    #: SYRD-1067: `None` keeps the role's compaction limit; `""` goes back to the agy default.
    compact_at: str | None = None,
    #: SYRD-1141: the User agreed that a Hermes role with no model of its own may spend money on OpenRouter.
    allow_paid_openrouter: bool = False,
) -> int:
    from scripts import team_launcher as launcher

    from scripts import hermes_default_model, hermes_local_profile, interrupted_switch, model_menu, model_rows, role_runtime
    from scripts.ticket_board import model_policy

    existing = launcher._role_named(config, role_name)
    current_runtime = launcher._role_cli_name(existing) if existing is not None else ""
    current_profile = getattr(existing, "hermes_local", None)
    profile = None
    if local:
        runtime = runtime or "hermes"
        if runtime != "hermes":
            raise SystemExit(f"switchyard: --local-qwen is Hermes configuration and {runtime} is not Hermes. "
                             "Nothing was changed.")
        profile = hermes_local_profile.profile_from_service()
        if model is not None and model.strip() != profile.model:
            raise SystemExit(f"switchyard: the local model service serves exactly {profile.model}, not {model!r}; "
                             "drop --model. Nothing was changed.")
        model = profile.model
    elif local is False:
        if current_profile is None:
            raise SystemExit(f"switchyard: {role_name} is not on the local model service. Nothing was changed.")
        if model is None:
            raise SystemExit(f"switchyard: name the model {role_name} runs instead with --model (or --model '' for its "
                             f"runtime's default), so it does not run {current_profile.model} on a hosted provider. "
                             "Nothing was changed.")
    chosen_compact_at = limit_to_record = None
    if compact_at is not None:
        from scripts import agy_compaction

        try:
            chosen_compact_at = agy_compaction.parse(compact_at)
        except ValueError as exc:
            raise SystemExit(f"switchyard: --compact-at {exc}. Nothing was changed.") from exc
        runtime = runtime or current_runtime  # a limit alone moves nothing, so nobody is asked for a runtime
        role_runtime._role_or_refuse(config, role_name)
        if runtime != "agy":
            # Only agy reads it, so the switch below is not asked to restart anything over it: it is recorded for
            # the role's agy fallback.
            limit_to_record, chosen_compact_at = chosen_compact_at, None
            if limit_to_record:
                document = agy_compaction.declared_workflow(config)
                if not agy_compaction.can_run_agy(document, role_name, runtime):
                    why = ("the board's workflow could not be read, so whether it falls back to agy is unknown"
                           if document is None else "it is not on agy and declares no fallback that reaches it")
                    print_func(f"switchyard: --compact-at {limit_to_record} would do nothing for {role_name}: {why}. "
                               "Nothing was changed.")
                    return 1
            if runtime == current_runtime and model is None and effort is None and local is None:
                return agy_compaction.record_only(config, config_path=config_path, role_name=role_name,
                                                  compact_at=limit_to_record, dry_run=dry_run, runner=runner,
                                                  print_func=print_func)
            agy_compaction.require_director(config)  # before the switch, not after it has happened
    can_ask = (sys.stdin.isatty() if interactive is None else interactive)
    # Whose catalog decides. This used to be nobody's: the model selector below
    # ran with no owner prefix, so a director repairing a tenant was offered
    # their OWN models -- the same account mix-up this ticket is about, in the
    # command meant to repair it (SYRD-250 DAT).
    owner_user, owner_args = launcher._owner_catalog_args(config)
    def unoffered_on(cli: str, chosen: str) -> str:
        """Why the account cannot run `chosen`, when its own list can say; else ''. Only `agy models` can."""
        unavailable = launcher.runtime_catalog.model_absent_from(
            launcher.runtime_catalog.owner_model_catalog(cli, runner=runner, owner_args=owner_args), chosen)
        if unavailable is None:
            return ""
        offered = ", ".join(choice.value for choice in unavailable.choices)
        return (f"{cli} on {owner_user or 'the project account'} does not offer {chosen!r}; it offers: "
                f"{offered}")

    def unoffered(chosen: str) -> str:
        return unoffered_on(runtime, chosen)

    def ask_model(current: str) -> str:
        """The named runtime's model question, saying which of the role's models Switchyard recommends and
        offering to keep its own (SYRD-1096)."""
        policy = model_policy.read_policy(config.project)
        with model_menu.project_policy(policy):
            return launcher.terminal_select.select_one(
                launcher._model_field(
                    role_name, runner=runner, owner_args=owner_args, print_func=print_func, current=current,
                    back_label="Go back (change nothing)", typed_refusal=unoffered,
                ),
                {"runtime": runtime},
                input_func=input_func,
                print_func=print_func,
            )

    def ask_runtime_and_model() -> tuple[str, str | None]:
        """One list of every CLI's models: the row chosen decides the runtime (SYRD-1096). The model is None
        when the role keeps what it has."""
        role_runtime._role_or_refuse(config, role_name)
        left = interrupted_switch.left_by(config, config_path=config_path, role_name=role_name, runner=runner)
        if left is not None:  # its journal already says what it was switching to
            print_func(f"switchyard: taking up the interrupted switch of {role_name} to {left.requested_runtime}")
            return left.requested_runtime, left.requested_model
        configured = str(getattr(existing, "model", "") or "")
        current: tuple[str, str] = (current_runtime, configured)
        runtimes = tuple(choice.value for choice in launcher._runtime_choices())
        if current_runtime and current_runtime not in runtimes:
            runtimes = (*runtimes, current_runtime)
        unavailable = launcher.runtime_catalog.model_absent_from(
            launcher.runtime_catalog.owner_model_catalog(current_runtime, runner=runner, owner_args=owner_args),
            configured) if configured else None
        if unavailable is not None:
            print_func(
                f"switchyard: {current_runtime} on {owner_user or 'the project account'} does not offer "
                f"{role_name}'s configured model {configured!r}, so the provider would ignore it and run "
                "something else.")
            current = (current_runtime, "")  # not offered to keep, nor taken by Enter (SYRD-250)
        if current_profile is not None:  # no hosted Hermes rows, and what "keep" names is the local model
            print_func(f"switchyard: {role_name} runs {current_profile.model} on the local model service; a hosted "
                       "Hermes model needs --no-local-qwen")
            current = (current_runtime, current_profile.model)
            runtimes = tuple(cli for cli in runtimes if cli != "hermes")
        policy = model_policy.read_policy(config.project)
        with model_menu.project_policy(policy):
            chosen_runtime, chosen = model_rows.ask(
                role_name, runtimes=runtimes, default_runtime=current_runtime or "codex",
                current=current, runner=runner, owner_args=owner_args,
                back_label="Go back (change nothing)", refuse=unoffered_on, input_func=input_func,
                print_func=print_func,
            )
        # Against what is configured, not what was offered to keep: naming none drops a model the account refuses.
        if chosen_runtime == current_runtime and (current_profile is not None or chosen == configured):
            return chosen_runtime, None
        return chosen_runtime, chosen

    if not runtime and model is None and effort is not None and current_runtime:
        role_runtime._role_or_refuse(config, role_name)
        runtime = current_runtime  # an effort alone moves nothing either, so nobody is asked for a model (SYRD-1096)
    #: Neither a runtime nor a model was named, at a terminal or not.
    asks_runtime = not runtime
    asks_both = asks_runtime and model is None and can_ask
    if asks_runtime and not can_ask:
        raise SystemExit(
            "switchyard: set-role-runtime needs --cli when there is no terminal to choose at"
        )
    # The model is the dependent half of this choice. Recalculated whenever the
    # runtime actually changes, because a model name belongs to the runtime that
    # advertises it: a role moved from Codex to Claude used to keep `gpt-5.5`,
    # and the new runtime was started with the old one's model (SYRD-115).
    configured_model = str(getattr(existing, "model", "") or "")

    def choose_model() -> str | None:
        """What the switch is told about the model: None keeps it, "" drops it."""
        # A local role's model is its profile's, served by the local endpoint, not the owner's hosted catalog.
        keeps_local = local is None and current_profile is not None and runtime == "hermes"
        if keeps_local and model is not None and model.strip() != current_profile.model:
            raise SystemExit(f"switchyard: {role_name} runs {current_profile.model} on the local model service; pass "
                             "--no-local-qwen with the hosted model instead. Nothing was changed.")
        if profile is not None or keeps_local:
            return model
        if model is not None:
            # Explicit, and checked against retired models and the owner's own list
            # rather than taken on faith. Refused rather than replaced: substituting
            # a model nobody asked for is what this ticket forbids.
            chosen = model.strip()
            if chosen:
                from scripts.ticket_board.runtime_catalog import retired_model_refusal

                refusal = retired_model_refusal(runtime, chosen)
                if refusal:
                    raise SystemExit(f"switchyard: {refusal}. Nothing was changed.")
                problem = unoffered(chosen)
                if problem:
                    raise SystemExit(f"switchyard: {problem}. Nothing was changed.")
            return chosen
        if existing is not None and current_runtime and runtime != current_runtime:
            if configured_model:
                print_func(
                    f"switchyard: {role_name}'s model {configured_model} belongs to "
                    f"{current_runtime}; {runtime} advertises its own"
                )
            if can_ask:
                return ask_model("")
            # Nobody to ask, so the honest move is to leave the role on the new
            # runtime's own default rather than on a model it does not have.
            return "" if configured_model else None
        # Same runtime, and this is the repair path. `set-role-runtime` used to
        # compute a model only when the runtime CHANGED, so an audit role
        # already on `agy` could not be moved off a model its account does not
        # recognise by any supported command at all -- the launch was stopped
        # and the remedy it named did nothing (SYRD-250 DAT).
        unavailable = launcher.runtime_catalog.model_absent_from(
            launcher.runtime_catalog.owner_model_catalog(
                runtime, runner=runner, owner_args=owner_args
            ),
            configured_model,
        ) if configured_model else None
        if unavailable is not None:
            offered = ", ".join(choice.value for choice in unavailable.choices)
            print_func(
                f"switchyard: {runtime} on {owner_user or 'the project account'} does not "
                f"offer {role_name}'s configured model {configured_model!r}, so the provider "
                f"would ignore it and run something else. That account offers: {offered}."
            )
            if not can_ask:
                raise SystemExit(
                    f"switchyard: nothing was changed. Re-run naming the model, for example "
                    f"`switchyard set-role-runtime {config.project} {role_name} "
                    f"--cli {runtime} --model {unavailable.choices[0].value}`, or pass "
                    f"`--model ''` to take {runtime}'s own default."
                )
            # Not seeded with `configured_model`: the account has just refused
            # it, so offering it to keep, or as the default, would mean
            # pressing Enter keeps the broken value. It is named in the line
            # above, and typed again it is refused while the account's list still lacks it.
            return ask_model("")
        # A command that says what it changes is asked nothing, and neither is one taking up a switch that was cut
        # off, whose journal already says what it was switching to (SYRD-1096).
        if (not can_ask or existing is None or effort is not None or compact_at is not None
                or interrupted_switch.pending(config, config_path=config_path, role_name=role_name, runner=runner)):
            return None
        answer = ask_model(configured_model)
        return None if answer == configured_model else answer

    try:
        if asks_both:
            runtime, chosen_model = ask_runtime_and_model()
        else:
            if asks_runtime:  # --model named the model; only its runtime is left to ask
                runtime = launcher.terminal_select.select_one(
                    launcher._runtime_field(role_name, default=current_runtime or "codex"),
                    input_func=input_func,
                    print_func=print_func,
                )
            chosen_model = choose_model()
    except launcher.terminal_select.Back:
        print_func("switchyard: nothing was changed")
        return 1
    except launcher.terminal_select.Cancelled as exc:
        print_func("switchyard: cancelled; nothing was changed" if exc.deliberate
                   else f"switchyard: too many invalid answers for {exc}; nothing was changed")
        return 1

    agreed = None  # SYRD-1141: a yes to what the role may cost, kept only if the switch goes ahead
    if runtime == "hermes" and profile is None and (current_profile is None or local is False):
        chosen_model, agreed = hermes_default_model.for_switch(
            config, existing, chosen_model, allow_paid=allow_paid_openrouter, can_ask=can_ask, dry_run=dry_run,
            runner=runner, owner_args=owner_args, input_func=input_func, print_func=print_func)

    chosen_effort = None if effort is None else effort.strip()
    if chosen_effort:
        # Checked before anything is written, against the model the role will
        # run: the one chosen now, or the one it keeps.
        effective_model = chosen_model if chosen_model is not None else configured_model
        if not launcher.runtime_catalog.runtime_takes_effort(runtime):
            print_func(
                f"switchyard: {runtime} does not take an effort level, so --effort {chosen_effort} would be "
                "dropped before the command line. Nothing was changed."
            )
            return 1
        efforts = launcher.runtime_catalog.owner_effort_catalog(
            runtime, effective_model, runner=runner, owner_args=owner_args
        )
        offered = [choice.value for choice in efforts.choices]
        if chosen_effort not in offered:
            if efforts.enumerable:
                print_func(
                    f"switchyard: {runtime} does not accept effort {chosen_effort!r} for "
                    f"{effective_model or 'its default model'}; {efforts.detail}: {', '.join(offered)}. "
                    "Nothing was changed."
                )
                return 1
            # A recorded table describes a vendor, not this account, and nothing
            # may be refused on its strength (SYRD-250): said, and carried out.
            print_func(
                f"switchyard: effort {chosen_effort!r} is not among {', '.join(offered)} ({efforts.detail or 'recorded'}); "
                "it could not be checked against the account, so the start will tell"
            )

    if profile is not None:
        print_func(f"switchyard: {role_name} {'would run' if dry_run else 'runs'} hermes on {profile.describe()}")
        if hermes_local_profile.context_problem(profile):
            print_func(f"switchyard: it will not start until then: {hermes_local_profile.context_problem(profile)}")
    # The declaration is written before the switch, which carries the entry's other fields through, and put back if
    # the switch does not happen.
    written = not dry_run and (profile is not None or local is False)
    previous = hermes_local_profile.write_entry(config, config_path, role_name, profile, runner=runner) if written else None
    if profile is not None or local is False:
        # SYRD-732: the switch's checks see the role as it will run, dry run or not: on its keyless local profile,
        # which signs in to no hosted provider, or off it, when the owner must be signed in again (Audit).
        from dataclasses import replace

        config = replace(config, roles=[replace(role, hermes_local=profile, model=profile.model if profile else role.model)
                                        if role.role == role_name else role for role in config.roles])
    try:
        result = role_runtime.switch_role_runtime(
            config,
            config_path=config_path,
            role_name=role_name,
            runtime=runtime,
            model=chosen_model,
            # Only when chosen, so a switch without one is called exactly as before.
            **({} if chosen_effort is None else {"effort": chosen_effort}),
            **({} if chosen_compact_at is None else {"compact_at": chosen_compact_at}),
            **({} if agreed is None else {"before_change": agreed.keep}),
            force=force,
            reason=reason,
            dry_run=dry_run,
            pane_state_dir=pane_state_dir,
            runner=runner,
            print_func=print_func,
        )
    except BaseException:
        if agreed is not None:
            agreed.undo()
        if written:
            hermes_local_profile.restore_entry(config, config_path, role_name, previous, runner=runner)
        raise
    if agreed is not None and not dry_run:
        agreed.keep()  # also where there was nothing to change
    if limit_to_record is not None:
        agy_compaction.record_only(config, config_path=config_path, role_name=role_name, compact_at=limit_to_record,
                                   dry_run=dry_run, runner=runner, print_func=print_func, after_switch=True)
    if not dry_run and current_profile is not None and runtime != "hermes":
        # Off Hermes, nothing starts it again to replace the profile's config: it goes now, and only it.
        hermes_local_profile.remove_role_material(config, existing)
    if written and not result.configured_changed:
        print_func(f"switchyard: {role_name}'s session keeps running as it is; the profile applies at its next start")
    if dry_run and result.configured_changed:
        # Every place the switch records the role's runtime, model and effort, so a durable change is seen to be one
        # before it is made, and nobody goes looking for the files it missed (SYRD-899).
        from scripts.runtime_projection import recorded_where

        where = recorded_where(config_path, role_name, owner_user=config.run_as_user or "")
        print_func(f"switchyard: would record {role_name}'s runtime, model and effort in: {'; '.join(where)}")
        # Read as optional: a result that does not say it is a repair is a move.
        if getattr(result, "argument_repair", False):
            print_func(
                f"switchyard: would keep {result.role} on {result.runtime} and update its effort and arguments as listed; "
                "every check passed and nothing was changed"
            )
            return 0
        print_func(
            f"switchyard: would move {result.role} from {result.previous_runtime} to {result.runtime}; "
            "every check passed and nothing was changed"
        )
        return 0
    print_func(result.describe())
    if result.forced and result.reason:
        print_func(f"switchyard: forced past a busy role: {result.reason}")
    return 0
