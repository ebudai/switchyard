"""The launcher's side of a project's `commercial` setting (SYRD-1092).

`scripts/ticket_board/model_policy.py` holds the rules and the one check; this is where the setting is chosen, kept,
changed and shown: `switchyard new`'s question and its check of the whole plan, root's record of the answer,
`switchyard set-commercial` (the User's alone), and what `switchyard status` and `upgrade` say about it.

The setting is kept in root's registry record (/etc/switchyard/projects/<slug>.json), which no role can write. In a
project VM every role can become root (SYRD-906), so there the record is only as protected as the VM is.

This module imports `team_launcher` only inside functions, when they run.
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from scripts.ticket_board import model_policy

SERVICE_USER = "boardsvc"
QUESTION = "Could this project make money?"
FOLLOWS = ("switchyard: a project that could make money is commercial: it uses no Chinese provider, and no model or "
           "account that trains on its code.")
BOARD_TIMEOUT_SECONDS = 5.0


def chosen_for_new(flag: bool | None, from_artifact: bool | None, *, ask: bool,
                   input_func: Callable[[str], str], print_func: Callable[[str], None]) -> bool:
    """`switchyard new`'s answer: the flag, else the artifact's, else the question, else yes."""
    from scripts import team_launcher as launcher

    if flag is not None:
        return flag
    if from_artifact is not None:
        return from_artifact
    if not ask:
        return True
    print_func(FOLLOWS)
    return launcher._prompt_bool(QUESTION, default=True, input_func=input_func)


def role_endpoint(role: Any, document: Mapping[str, Any] | None = None, role_name: str = "") -> str:
    """The GLM/custom endpoint declared for `role` in its env or workflow document, or ''."""
    endpoint = str((getattr(role, "env", None) or {}).get("SWITCHYARD_GLM_ENDPOINT") or "").strip()
    if endpoint or not isinstance(document, Mapping):
        return endpoint
    wanted = role_name or str(getattr(role, "role", "") or "")
    for entry in document.get("roles") or []:
        if isinstance(entry, Mapping) and entry.get("name") == wanted and entry.get("endpoint"):
            return str(entry["endpoint"]).strip()
    return ""


def new_policy(slug: str, commercial: bool) -> model_policy.Policy:
    return model_policy.Policy(commercial=commercial, declared=True, project=slug)


def new_plan_choices(
    role_clis: Sequence[tuple[str, str]],
    role_models: Mapping[str, str],
    *,
    records: Mapping[str, Sequence[tuple[str, str]]],
    local_roles: Sequence[str] = (),
) -> list[model_policy.Choice]:
    """Every model a new project's plan chooses: each role's, and each optional stage's own record."""
    out = [model_policy.Choice(cli, role_models.get(role, ""), where=f"role {role}", local=role in set(local_roles))
           for role, cli in role_clis]
    for name, record in records.items():
        chosen = dict(record)
        if chosen.get("runtime"):
            out.append(model_policy.Choice(chosen["runtime"], chosen.get("model", ""), where=f"the {name}"))
    return out


def require_allowed_plan(policy: model_policy.Policy, choices: Sequence[model_policy.Choice]) -> None:
    refused = model_policy.violations(policy, choices)
    if refused:
        raise SystemExit("switchyard: " + "\nswitchyard: ".join(refused) + "\nswitchyard: Nothing was created.")


def _registry_path(slug: str, registry_dir: Path | None) -> Path:
    from scripts import team_launcher as launcher

    return Path(registry_dir or launcher.switchyard_registry_dir()) / f"{slug}.json"


def record(slug: str, block: Mapping[str, Any], *, registry_dir: Path | None = None) -> str:
    """Write the setting into root's registry record of `slug`; '' or why it was not."""
    from scripts.board_ui_record import REGISTRY_SCHEMA, _write_atomically

    path = _registry_path(slug, registry_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"{path} cannot be read ({exc})"
    if not isinstance(payload, dict) or payload.get("schema") != REGISTRY_SCHEMA:
        return f"{path} is not a project registry record"
    # The User's answers about its accounts (SYRD-1097) outlive a change of the setting itself. Even with none, the
    # list says the setting was made since they are asked about: from then on a role's start needs an answer.
    held = payload.get(model_policy.SETTING_KEY)
    answers = held.get("accounts") if isinstance(held, dict) else None
    payload[model_policy.SETTING_KEY] = {"accounts": answers if isinstance(answers, list) else [], **block}
    try:
        _write_atomically(path, payload)
    except OSError as exc:
        return f"{path} cannot be written ({exc.strerror or exc})"
    return ""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def record_new(slug: str, commercial: bool, *, registry_dir: Path | None = None,
               print_func: Callable[[str], None] = print) -> None:
    """Record `switchyard new`'s answer, once the project is registered."""
    from scripts.ticket_board.rollout_journal import resolve_operator

    if not _registry_path(slug, registry_dir).is_file():
        return  # not registered: the run stopped, or never gets that far; an unrecorded setting counts as yes
    commercial = commercial is not False  # only a clear no is recorded as one
    block = model_policy.setting_block(commercial, reason="chosen in switchyard new",
                                       by=resolve_operator().name, at=_now())
    problem = record(slug, block, registry_dir=registry_dir)
    if problem:
        print_func(f"switchyard: the commercial setting was not recorded, so {slug} counts as commercial: {problem}. "
                   f"Record it with: {model_policy.change_command(slug, 'yes' if commercial else 'no')}")


def configured_choices(config: Any) -> list[model_policy.Choice]:
    """Each configured role's model, as it would be started."""
    from scripts import role_command, team_launcher as launcher, training_accounts

    return [model_policy.Choice(launcher._role_cli_name(role), role_command.started_model(role),
                                where=f"role {role.role}", local=getattr(role, "hermes_local", None) is not None,
                                accounts=training_accounts.of_role(config, role),
                                endpoint=str((getattr(role, "env", None) or {}).get("SWITCHYARD_GLM_ENDPOINT") or ""))
            for role in config.roles]


def _entry_choices(text: str) -> list[model_policy.Choice]:
    """Each role's runtime and model in a launcher configuration's text."""
    try:
        roles = json.loads(text).get("roles") if text else []
    except (ValueError, AttributeError):
        return []
    out = []
    for entry in roles if isinstance(roles, list) else []:
        cli = entry.get("cli") if isinstance(entry, dict) else None
        if isinstance(cli, list) and cli:
            env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
            out.append(model_policy.Choice(Path(str(cli[0])).name, str(entry.get("model") or ""),
                                           where=f"role {entry.get('role')}", local=bool(entry.get("hermes_local")),
                                           endpoint=str(env.get("SWITCHYARD_GLM_ENDPOINT") or "")))
    return out


def projected_refusals(slug: str, before: str, after: str) -> list[str]:
    """Why a change to a project's launcher configuration is refused: each role it creates or gives another runtime
    or model that the project may not use. A role it leaves as it was is not a choice."""
    chosen = model_policy.introduced(_entry_choices(after), _entry_choices(before))
    return model_policy.violations(model_policy.read_policy(slug), chosen) if chosen else []


def _board_get(config: Any, path: str) -> Any:
    """`path` as the project's board answers it. As root, only the board root's own unit names, over a connection
    that board's process holds; as anyone else, the configured socket (SYRD-766)."""
    if os.geteuid() == 0:
        from scripts.ticket_board import board_identity

        return board_identity.board_get_for(config.project)("", path)
    from scripts.ticket_board.write_client import UnixHTTPConnection

    connection = UnixHTTPConnection(config.board_socket, timeout=BOARD_TIMEOUT_SECONDS)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read().decode("utf-8", errors="replace")
    finally:
        connection.close()
    if response.status != 200:
        raise OSError(f"{path} answered {response.status}")
    return json.loads(body)


def board_choices(config: Any, *, get: Callable[[Any, str], Any] = _board_get) -> tuple[list[model_policy.Choice], str]:
    """(the board's declared fallbacks and level mappings, '' or why the board could not say)."""
    try:
        from scripts import training_accounts

        document = (get(config, "/api/workflow") or {}).get("document")
        wf_choices = model_policy.workflow_choices(document)
        found = [training_accounts.with_accounts(choice, training_accounts.of_owner(config, choice.runtime, endpoint=choice.endpoint))
                 for choice in wf_choices]
        glm_endpoint = next((c.endpoint for c in wf_choices if c.runtime == "claude-glm" and c.endpoint), "")
        report = get(config, "/api/complexity-report") or {}
        found += model_policy.mapping_choices((report.get("config") or {}).get("mappings"),
                                              endpoints={"claude-glm": glm_endpoint} if glm_endpoint else None)
    except Exception as exc:  # noqa: BLE001 - a board that cannot answer is said, never fatal
        return [], f"its board did not answer ({type(exc).__name__})"
    return found, ""


def project_report(slug: str, config: Any | None, *, registry_dir: Path | None = None,
                   get: Callable[[Any, str], Any] = _board_get) -> dict[str, Any]:
    """The setting, what breaks its rules, and the roles served locally; `unchecked` says what could not be read."""
    policy = model_policy.read_policy(slug, registry_dir=registry_dir)
    found: dict[str, Any] = {"commercial": policy.commercial, "declared": policy.declared, "setting": policy.setting,
                             "violations": [], "local": [], "training": [],
                             "unchecked": [policy.problem] if policy.problem else []}
    if config is None:
        found["unchecked"].append("its configuration could not be read, so its roles were not checked")
        return found
    choices = configured_choices(config)
    found["local"] = [f"{c.where} runs {c.model} (local)" for c in choices if c.local]
    from scripts import training_accounts

    found["training"] = training_accounts.described(training_accounts.looked_at(choices),
                                                    model_policy.confirmed_accounts(registry_dir=registry_dir))
    if policy.commercial:
        declared, why = board_choices(config, get=get)
        if why:
            found["unchecked"].append(f"fallbacks and complexity levels were not checked: {why}")
        choices = [*choices, *declared]
        choices, missed = training_accounts.unseen(choices)
        if policy.declared:  # only then does the rule about accounts apply
            found["unchecked"] += [
                f"not checked for {', '.join(dict.fromkeys(where))}: whether {name} trains on the project's data. Its sign-in "
                f"could not be looked at from this account; `sudo switchyard status {slug}` can" for name, where in missed.items()]
        found["violations"] = model_policy.violations(policy, choices)
    return found


def status_lines(reports: Mapping[str, Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    for slug, found in reports.items():
        head = f"switchyard: {slug} {found['setting']}"
        if not found["declared"]:
            head += f" (counts as yes; the User sets it with `{model_policy.change_command(slug)}`, or yes)"
        lines.append(head)
        lines.extend(f"switchyard:   breaks a rule: {why}" for why in found["violations"])
        lines.extend(f"switchyard:   training: {known}" for known in found["training"])
        lines.extend(f"switchyard:   {why}" for why in found["local"])
        lines.extend(f"switchyard:   {why}" for why in found["unchecked"])
    return lines


def upgrade_advice(slug: str, *, registry_dir: Path | None = None) -> list[str]:
    """What `switchyard upgrade` says about a registered project that records no setting."""
    from scripts.ticket_board import training_policy

    policy = model_policy.read_policy(slug, registry_dir=registry_dir)
    if policy.declared and policy.commercial and not policy.accounts_asked:
        return [f"switchyard: {slug} is commercial, and nobody has been asked whether the accounts its roles use are "
                "trained on. Its roles are left as they are; `switchyard status` lists the accounts.",
                f"switchyard:   the User answers: {training_policy.confirm_command(slug)}"]
    if policy.declared or not (Path(registry_dir or model_policy.REGISTRY_DIR) / f"{slug}.json").is_file():
        return []  # set already, or not registered: there is no record the User could set
    return [f"switchyard: {slug} records no commercial setting, so every new choice of model treats it as commercial "
            "(no Chinese provider, no free offer that trains on its code). Running roles are left as they are.",
            f"switchyard:   the User sets it: {model_policy.change_command(slug, 'yes')}   (or no)"]


# -- set-commercial: the User's alone ------------------------------------------------------------------------------
def not_the_user(operator: str, configs: Sequence[tuple[Any, Path]], *,
                 getpwnam: Callable[[str], Any] = pwd.getpwnam, getgrnam: Callable[[str], Any] = grp.getgrnam) -> str:
    """Why `operator` is an account of a project or the board service, never the User; '' otherwise."""
    from scripts.ticket_board.provision_role_accounts import roles_group_name

    never = {SERVICE_USER: "the board service"}
    for config, config_path in configs:
        never[str(config.run_as_user or "")] = f"{config.project}'s project account"
        try:  # the file's owner is the tenant account whatever the file says
            never[pwd.getpwuid(Path(config_path).lstat().st_uid).pw_name] = f"{config.project}'s project account"
        except (OSError, KeyError):
            pass
        for role in config.roles:
            never[str(getattr(role, "run_as_user", "") or "")] = f"a role account of {config.project}"
        try:
            for member in getgrnam(roles_group_name(config.project)).gr_mem:
                never[member] = f"a role account of {config.project}"
        except KeyError:
            pass
    never.pop("", None)
    never.pop("root", None)  # a root shell is the User's
    return never.get(operator, "")


def command(slug: str, value: bool | None, *, reason: str = "", registry_dir: Path | None = None,
            config_dir: Path | None = None, euid_getter: Callable[[], int] = os.geteuid,
            operator_resolver: Callable[[], Any] | None = None, journal_root: Path | None = None,
            get: Callable[[Any, str], Any] = _board_get, print_func: Callable[[str], None] = print,
            input_func: Callable[[str], str] | None = None) -> int:
    """Change the setting to `value`; with None, only ask about the project's accounts (SYRD-1097). `input_func` is
    None when nobody is there to answer."""
    from scripts import team_launcher as launcher, training_accounts
    from scripts.ticket_board import training_policy
    from scripts.ticket_board.rollout_journal import Attempt, resolve_operator

    word = "yes" if value else "no"
    again = training_policy.confirm_command(slug) if value is None else model_policy.change_command(slug, word)
    if euid_getter() != 0:
        print_func(f"switchyard: the commercial setting is root's record, and only the User changes it. Run: {again}")
        return 1
    operator = (operator_resolver or resolve_operator)()
    if getattr(operator, "source", "") != "pkexec" or not getattr(operator, "known", False):
        print_func("switchyard: changing the commercial setting is the User's decision and has to be authorized as "
                   f"one. This run was elevated by {getattr(operator, 'source', None) or 'nothing that names a person'}. "
                   f"Run: {again}")
        return 1
    reason = " ".join(reason.split())
    if value is None and input_func is None:
        print_func(f"switchyard: this asks a question, so run it in a terminal: {again}. Nothing was changed.")
        return 1
    if value is not None and not reason:
        print_func("switchyard: changing the commercial setting needs a reason (--reason or --reason-file). "
                   "Nothing was changed.")
        return 1
    entry = launcher._resolve_switchyard_project(slug, config_dir=config_dir, registry_dir=registry_dir)
    configs: list[tuple[Any, Path]] = []
    config = None
    for other in launcher._switchyard_entries(config_dir=config_dir, registry_dir=registry_dir):
        try:
            loaded = launcher.load_project_config(other.slug, other.config_path)
        except (OSError, ValueError, SystemExit) as exc:
            if other.slug == entry.slug:
                print_func(f"switchyard: {other.config_path} cannot be read ({exc}), so this cannot say whose "
                           "accounts are the project's. Nothing was changed.")
                return 1
            continue
        configs.append((loaded, other.config_path))
        if other.slug == entry.slug:
            config = loaded
    if config is None:
        print_func(f"switchyard: {entry.slug}'s configuration was not found. Nothing was changed.")
        return 1
    refused = not_the_user(operator.name, configs)
    if refused:
        print_func(f"switchyard: {operator.name} is {refused}; a role or the Director never changes the commercial "
                   f"setting. The User runs: {again}. Nothing was changed.")
        return 1
    before = model_policy.read_policy(entry.slug, registry_dir=registry_dir)

    def ask(again: bool) -> tuple[int, dict[str, str]]:
        return training_accounts.ask_and_keep(
            entry.slug, [*configured_choices(config), *board_choices(config, get=get)[0]], by=operator.name, at=_now(),
            again=again, registry_dir=registry_dir, input_func=input_func, print_func=print_func)

    attempt = Attempt(entry.slug, ["switchyard", "set-commercial", entry.slug,
                                   "--confirm-accounts" if value is None else word], operator=operator.name,
                      root=journal_root)
    attempt.operator = operator
    attempt.open()
    if value is None:
        unsettled, answers = ask(True)
        attempt.write("stdout", json.dumps({"training": answers}, sort_keys=True) + "\n")
        attempt.close(status="failed" if unsettled else "succeeded", exit_status=1 if unsettled else 0,
                      detail=f"{unsettled} accounts not confirmed" if unsettled else "every account confirmed")
        if not answers and not unsettled:
            print_func(f"switchyard: {entry.slug} uses no account that has to be asked about.")
        return 1 if unsettled else 0
    attempt.write("stdout", json.dumps({"was": before.setting, "now": f"commercial: {word}", "reason": reason},
                                       sort_keys=True) + "\n")
    block = model_policy.setting_block(value, reason=reason, by=operator.name, at=_now())
    problem = record(entry.slug, block, registry_dir=registry_dir)
    attempt.close(status="failed" if problem else "succeeded", exit_status=1 if problem else 0,
                  detail=problem or f"commercial: {word}")
    if problem:
        print_func(f"switchyard: {problem}. Nothing was changed.")
        return 1
    print_func(f"switchyard: {entry.slug} is now commercial: {word} (was {before.setting}); recorded as "
               f"{operator.name}'s: {reason}")
    if value:
        if input_func is not None:
            ask(False)
        found = project_report(entry.slug, config, registry_dir=registry_dir, get=get)
        for why in found["violations"]:
            print_func(f"switchyard:   no longer fits: {why}")
        for why in [*found["local"], *found["unchecked"]]:
            print_func(f"switchyard:   {why}")
        if found["violations"]:
            print_func("switchyard: nothing was stopped. Each role above is refused at its next start, and a fallback "
                       "or level above is passed over; change them when ready.")
        elif not found["unchecked"]:
            print_func("switchyard:   every role, fallback and complexity level fits.")
        for line in hermes_restarts(entry.slug, config, model_policy.read_policy(entry.slug, registry_dir=registry_dir), get=get):
            print_func(f"switchyard: {line}")
    return 0


def _running(config: Any, get: Callable[[Any, str], Any]) -> tuple[dict[str, tuple[str, str, str]], str]:
    """(what the board records each role as running, by runtime, model and mode; '' or why it could not say)."""
    try:
        rows = get(config, "/api/provider-fallbacks")["roles"]
        return {str(row["role"]): (str(row.get("active_runtime") or ""), str(row.get("active_model") or ""),
                                   str(row.get("mode") or "")) for row in rows}, ""
    except Exception as exc:  # noqa: BLE001 - a board that cannot answer is said, never fatal
        return {}, f"its board did not answer ({type(exc).__name__})"


def hermes_restarts(slug: str, config: Any, policy: model_policy.Policy, *,
                    get: Callable[[Any, str], Any] = _board_get) -> list[str]:
    """What `set-commercial <project> yes` says about the Hermes panes that run already: `role_command` starts them
    through `hermes_data_policy`, and nothing gives it to one that runs (SYRD-1142).

    A fallback, or a level's model, is in the board's record and never in the configuration. `restart-role` starts a
    role on the fallback recorded for it, so its refusal is judged by the fallback's model; for any other role it starts
    what the configuration says, and it refuses a pane on another CLI than that."""
    from scripts import hermes_openrouter, provider_fallback_switch, provider_resume, role_command, team_launcher as launcher
    from scripts import training_accounts, vm_placement

    recorded, unknown = _running(config, get)
    lines = []
    for role, choice in zip(config.roles, configured_choices(config)):
        runtime, model, mode = recorded.get(role.role, ("", "", ""))
        runs = role
        if runtime and (runtime, model or choice.model) != (choice.runtime, choice.model):
            runs = provider_fallback_switch.override_role_config(role, runtime=runtime, model=model)
        if launcher._role_cli_name(runs) != "hermes" or getattr(runs, "hermes_local", None) is not None \
                or hermes_openrouter.is_free_role(runs, provider_resume.hermes_shared_home_for_session_dir(
                    launcher.role_session_dir(config, role))):
            continue
        if choice.runtime != "hermes" and mode != "fallback":
            lines.append(f"  {role.role} runs on Hermes in place of its own CLI, and `restart-role` refuses it there. Its pane is "
                         f"replaced when it goes back, or now, with every other pane, by: switchyard restart {slug}"
                         + vm_placement.on_the_host(slug))
            continue
        started = choice
        if mode == "fallback":
            started = model_policy.Choice(
                launcher._role_cli_name(runs), runs.model, where=f"role {role.role}",
                accounts=training_accounts.of_role(config, runs, launcher._role_cli_name(runs)))
        refused = model_policy.violations(policy, [started])
        lines.append(f"  {vm_placement.operator_restart_command(slug, role.role)}"
                     + ("   (refused until the role fits, see above)" if refused else ""))
    if lines:
        lines.insert(0, "Hermes leaves out OpenRouter's providers that collect data from a pane's next start on. A Hermes "
                        "pane started before the project was commercial goes on without that until it is replaced:")
    if unknown:
        lines.append(f"which roles run on a Hermes fallback now was not checked: {unknown}. Such a pane too goes on without "
                     "the exclusion of providers that collect data until it is replaced")
    return lines


def parser() -> argparse.ArgumentParser:
    built = argparse.ArgumentParser(
        prog="switchyard set-commercial",
        description="Say whether a project could make money. A commercial project uses no Chinese provider, and no "
                    "model or account that trains on its code. The User's decision, through pkexec, with a "
                    "reason that is recorded.")
    built.add_argument("project", help="project name or slug")
    built.add_argument("value", choices=("yes", "no"), nargs="?")
    built.add_argument("--confirm-accounts", action="store_true",
                       help="change nothing else: ask whether training is off for each account the project uses")
    why = built.add_mutually_exclusive_group()
    why.add_argument("--reason", default="", help="why, recorded with the change")
    why.add_argument("--reason-file", type=Path, help="the same, read from a file")
    return built


def main(argv: Sequence[str]) -> int:
    args = parser().parse_args(list(argv))
    if (args.value is None) != args.confirm_accounts:
        parser().error("give yes or no, or --confirm-accounts alone")
    asker = input if sys.stdin.isatty() else None
    if args.confirm_accounts:
        return command(args.project, None, input_func=asker)
    reason = args.reason
    if args.reason_file is not None:
        try:
            reason = args.reason_file.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"switchyard: cannot read {args.reason_file}: {exc.strerror}. Nothing was changed.", file=sys.stderr)
            return 1
    return command(args.project, args.value == "yes", reason=reason, input_func=asker)
