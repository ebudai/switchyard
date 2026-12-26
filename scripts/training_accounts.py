"""The launcher's side of "no training on a commercial project's data" (SYRD-1097).

`scripts/ticket_board/training_policy.py` holds the rule and reads whose account a runtime uses. This finds the home a
role's accounts are in, asks the User about each account whose switch no program can read (`switchyard new`,
`switchyard set-commercial <project> yes`, and `--confirm-accounts`), keeps the answer in root's project record, and
says in `switchyard status` what is known.

This module imports `team_launcher` only inside functions, when they run.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from scripts.ticket_board import model_policy, training_policy

Look = Callable[[], tuple[training_policy.Account, ...]]


def of_role(config: Any, role: Any, runtime: str = "", *, session_dir: Path | None = None, path: str = "",
            owner: str = "", endpoint: str = "") -> Look:
    """The accounts `role` uses, or would use on `runtime`, looked at only when a rule asks, and by `owner` itself."""

    def look() -> tuple[training_policy.Account, ...]:
        from scripts import provider_resume, role_command, team_launcher as launcher
        from scripts.ticket_board import openrouter_free

        sessions = session_dir or launcher.role_session_dir(config, role)
        chosen = runtime or launcher._role_cli_name(role)
        same = chosen == launcher._role_cli_name(role)
        whose = str(getattr(role, "run_as_user", "") or getattr(config, "run_as_user", "") or owner or "")
        env = dict(getattr(role, "env", None) or {})
        if endpoint and not env.get("SWITCHYARD_GLM_ENDPOINT"):
            env["SWITCHYARD_GLM_ENDPOINT"] = endpoint
        return _look(
            chosen, whose, provider_resume._home_from_session_dir(sessions), path=path, env=env,
            args=[*role.cli[1:], *role.extra_args] if same else (),
            free=same and openrouter_free.is_free_model(role_command.started_model(role)),
            hermes_home=launcher.hermes_home_for_role(role, session_dir=sessions) if chosen == "hermes" else None)

    return look


def of_owner(config: Any, runtime: str, *, endpoint: str = "") -> Look:
    """The accounts a role that does not exist yet would use: the project owner's."""

    def look() -> tuple[training_policy.Account, ...]:
        from scripts import provider_resume

        env = {"SWITCHYARD_GLM_ENDPOINT": endpoint} if endpoint else None
        return _look(runtime, str(config.run_as_user or ""), provider_resume._home_from_session_dir(config.session_dir),
                     env=env)

    return look


def _look(runtime: str, owner: str, home: Path, *, path: str = "", env: Any = None, **more: Any) -> tuple[
        training_policy.Account, ...]:
    from scripts import team_launcher as launcher

    env = dict(env or {})
    path = path or launcher._prepend_paths(str(env.get("PATH") or "") or launcher.default_pane_base_path(owner),
                                           launcher._owner_home_bin_dirs(home))
    return training_policy.accounts(runtime, home=home, env=env, path=path, owner=owner, **more)


def looked_at(choices: Iterable[model_policy.Choice]) -> list[training_policy.Account]:
    """Each account these choices use, once."""
    found: dict[training_policy.Account, None] = {}
    for choice in choices:
        if not choice.local and choice.accounts is not None:
            found.update(dict.fromkeys(choice.accounts()))
    return list(found)


def unseen(choices: Iterable[model_policy.Choice]) -> tuple[list[model_policy.Choice], dict[str, list[str]]]:
    """(the choices without the accounts this process may not look at, each such service and where it is used)."""
    kept, missed = [], {}
    for choice in choices:
        found = choice.accounts() if choice.accounts is not None and not choice.local else ()
        for account in found:
            if account.unseen:
                missed.setdefault(account.service.name, []).append(choice.where)
        seen = tuple(account for account in found if not account.unseen)
        kept.append(with_accounts(choice, lambda seen=seen: seen) if len(seen) < len(found) else choice)
    return kept, missed


def described(accounts: Iterable[training_policy.Account], confirmed: set[tuple[str, str]]) -> list[str]:
    """What is known of each account, for `switchyard status`: never which account it is."""
    lines = []
    for account in accounts:
        name = account.service.name
        if account.training is not None:
            known = "used for training" if account.training else "not used for training, by its terms"
        elif (name, account.fingerprint) in confirmed:
            known = "not used for training, as the User confirmed"
        elif account.unseen:
            known = "could not be looked at from this account"
        elif account.problem:
            known = f"not known ({account.problem})"
        else:
            known = f"nobody has said whether training is off ({account.service.page})"
        lines.append(f"{name}: {known}")
    return lines


# -- the question -------------------------------------------------------------------------------------------------
def _ask(accounts: Sequence[training_policy.Account], *, input_func: Callable[[str], str],
         print_func: Callable[[str], None]) -> dict[training_policy.Account, bool]:
    """The User's answer for each account that can be asked about. No answer is no: nothing is taken as off unsaid."""
    from scripts import team_launcher as launcher

    answers = {}
    for account in accounts:
        if account.training is False:
            continue
        if account.training:
            print_func(f"switchyard: {training_policy.unsettled(account, set(), '')}")
            continue
        if account.problem:
            print_func(f"switchyard: {account.service.name}: {account.problem}. It was not asked about, so no "
                       "role of a commercial project starts on it.")
            continue
        print_func(f"switchyard: {account.service.name}: no program can read whether it trains on what this account "
                   "sends it.")
        print_func(f"switchyard:   look at {account.service.page}, signed in to the same account.")
        try:
            answers[account] = launcher._prompt_bool("Is training off there?", default=False, input_func=input_func)
        except (EOFError, SystemExit):
            answers[account] = False
    return answers


def _keep(slug: str, answers: dict[training_policy.Account, bool], *, by: str, at: str,
          registry_dir: Path | None) -> str:
    """Put the answers in root's records: a yes in this project's, a no out of every project's. '' or what failed.

    This project's gets its list even when nothing in it is a yes: that is what says the User was asked, and what a role
    of a project set to commercial before accounts were asked about is held to from then on."""
    from scripts import project_commercial, team_launcher as launcher

    said = {(account.service.name, account.fingerprint): off for account, off in answers.items()}
    root = Path(registry_dir or launcher.switchyard_registry_dir())
    for path in sorted(root.glob("*.json")):
        try:
            block = json.loads(path.read_text(encoding="utf-8")).get(model_policy.SETTING_KEY)
        except (OSError, ValueError, AttributeError):
            block = None
        block = dict(block) if isinstance(block, dict) else {}
        held = [entry for entry in block.get("accounts") or [] if isinstance(entry, dict)]
        kept = [entry for entry in held if (entry.get("service"), entry.get("account")) not in said]
        if path.stem == slug:
            kept += [{"service": service, "account": account, "by": by, "at": at}
                     for (service, account), off in said.items() if off]
        if kept != held or (path.stem == slug and block and not isinstance(block.get("accounts"), list)):
            problem = project_commercial.record(path.stem, {**block, "accounts": kept}, registry_dir=registry_dir)
            if problem:
                return problem
    return ""


def _not_asked(registry_dir: Path | None) -> list[str]:
    """The projects set to commercial before accounts were asked about, which a "no" to another project does not stop."""
    from scripts import team_launcher as launcher

    slugs = sorted(path.stem for path in Path(registry_dir or launcher.switchyard_registry_dir()).glob("*.json"))
    policies = {slug: model_policy.read_policy(slug, registry_dir=registry_dir) for slug in slugs}
    return [slug for slug, held in policies.items() if held.declared and held.commercial and not held.accounts_asked]


def ask_and_keep(slug: str, choices: Iterable[model_policy.Choice], *, by: str, at: str, again: bool,
                 registry_dir: Path | None = None, input_func: Callable[[str], str] = input,
                 print_func: Callable[[str], None] = print) -> tuple[int, dict[str, str]]:
    """Ask about each account these choices use and record the answers; `again` asks about confirmed ones too.
    Returns (how many are still not confirmed, what was answered for each service)."""
    confirmed = model_policy.confirmed_accounts(registry_dir=registry_dir)
    asked = [account for account in looked_at(choices)
             if again or (account.service.name, account.fingerprint) not in confirmed]
    answers = _ask(asked, input_func=input_func, print_func=print_func)
    problem = _keep(slug, answers, by=by, at=at, registry_dir=registry_dir)
    if problem:
        print_func(f"switchyard: the answers were not recorded: {problem}")
        return len(answers), {}
    for account, off in answers.items():
        print_func(f"switchyard: {account.service.name}: " + (
            f"recorded as {by}'s answer: training is off for the account signed in now. Another account is asked about "
            "again." if off else "not confirmed, so no role of a commercial project starts on it."))
    for other in _not_asked(registry_dir) if not all(answers.values()) else ():
        print_func(f"switchyard: {other} was set to commercial before accounts were asked about, so its roles still start "
                   f"on the accounts they have. Ask for it too: {training_policy.confirm_command(other)}")
    unsettled = sum(1 for account in asked if account.training is not False and not answers.get(account))
    return unsettled, {account.service.name: "off" if off else "not confirmed" for account, off in answers.items()}


def ask_for_new(slug: str, config: Any, *, yes: bool, interactive: bool | None, input_func: Callable[[str], str],
                print_func: Callable[[str], None]) -> None:
    """`switchyard new`, once its accounts are signed in and before its roles start."""
    from scripts import project_commercial
    from scripts.ticket_board.rollout_journal import resolve_operator

    policy = model_policy.read_policy(slug)
    if not (policy.commercial and policy.declared):
        return
    choices = project_commercial.configured_choices(config)
    if not yes and (sys.stdin.isatty() if interactive is None else interactive):
        ask_and_keep(slug, choices, by=resolve_operator().name, at=project_commercial._now(), again=False,
                     input_func=input_func, print_func=print_func)
    confirmed = model_policy.confirmed_accounts()
    for account in looked_at(choices):
        why = training_policy.unsettled(account, confirmed, slug)
        if why:
            print_func(f"switchyard: roles on it will not start: {why}")


def with_accounts(choice: model_policy.Choice, look: Look) -> model_policy.Choice:
    return dataclasses.replace(choice, accounts=look)
