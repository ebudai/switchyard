"""A Hermes role that names no model never starts to spend money on OpenRouter unsaid (SYRD-1141).

Such a role runs the default model of its account's Hermes setup, without the proxy that keeps a declared free model
free (`hermes_openrouter`, SYRD-1091); even with a free default, Hermes's helper tasks may pick a paid model by
themselves. So where a role is configured, `for_switch` (`set-role-runtime`) and `for_new` (`switchyard new`) settle it:

* a default that ends in `:free` becomes the role's declared model, and the role runs behind the proxy;
* any other OpenRouter default, or one that cannot be read, needs a person's yes, or `--allow-paid-openrouter` where
  nobody can be asked.

A role already configured this way starts as it is: `at_start` says so once, and leaves the note its registration takes
to the Director (`ticket_board/hermes_default_note.py`). Hermes on a local model or another provider is left alone.

Whether a setup goes to OpenRouter is `hermes_provider.destination`'s answer; where that is open, a person is asked.
"""

from __future__ import annotations

import contextlib
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from scripts import hermes_provider
from scripts.ticket_board import hermes_default_note as note, model_policy, openrouter_free

if TYPE_CHECKING:
    from scripts.team_launcher import ProjectConfig, RoleConfig

FLAG = "--allow-paid-openrouter"
#: Not OpenRouter: nothing here applies.
OTHER = "other"
#: What a model id may look like; the board takes no other (`note_hermes_default`).
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}")
READ_TIMEOUT = 20


@dataclass(frozen=True)
class Default:
    """The model Hermes runs when it is named none, and what kind it is."""

    kind: str
    model: str = ""
    why: str = ""  # for UNKNOWN: why it is not known

    def described(self) -> str:
        if self.kind == note.PAID:
            return f"{self.model}, which is not one of OpenRouter's free models"
        if self.kind == note.FREE:
            return f"{self.model}, which is free, though Hermes's helper tasks may pick a paid model by themselves"
        return f"which {self.why}"


def classify(text: str | None, *, provider: str = "") -> Default:
    """The default in the text of a Hermes config.yaml (None: it could not be read), read as Hermes 0.15.2 reads it.
    `provider` is one the role's own arguments name."""
    unreadable = Default(note.UNKNOWN, why="could not be read")
    if text is None:
        return unreadable
    try:
        import yaml

        document = yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - no PyYAML, or not YAML
        return unreadable
    document = {} if document is None else document
    if not isinstance(document, dict):
        return unreadable
    model = document.get("model")
    model = model if isinstance(model, dict) else {"default": model}
    where = hermes_provider.destination(document, provider=provider)
    if where == hermes_provider.ELSEWHERE:
        return Default(OTHER)
    if where == hermes_provider.UNSETTLED:
        return Default(note.UNKNOWN, why="may be on OpenRouter: the setup does not settle that")
    named = str(model.get("default") or model.get("model") or "").strip()
    if not named:
        return Default(note.UNKNOWN, why="its setup does not name")
    if not MODEL_ID.fullmatch(named):
        return unreadable
    return Default(note.FREE if openrouter_free.is_free_model(named) else note.PAID, named)


def names_no_model(role: RoleConfig) -> bool:
    """Whether `role` runs Hermes on whatever its account's setup names."""
    from scripts import provider_resume, role_command

    return bool(role.cli) and provider_resume._uses_hermes(role) and getattr(role, "hermes_local", None) is None \
        and not role_command.started_model(role).strip()


def _provider_argument(role: RoleConfig) -> str:
    words = [*role.cli[1:], *role.extra_args]
    for index, word in enumerate(words):
        if word == "--provider":
            return words[index + 1] if index + 1 < len(words) else ""
        if word.startswith("--provider="):
            return word.split("=", 1)[1]
    return ""


def account_default(config: ProjectConfig, role: RoleConfig, *, runner: Callable[..., Any],
                    owner_args: Sequence[str]) -> Default:
    """The default of the Hermes setup `role` starts from, read as the project's account and without a model call."""
    from scripts import provider_resume, team_launcher as launcher

    shared = provider_resume.hermes_shared_home_for_session_dir(launcher.role_session_dir(config, role))
    try:
        done = runner([*owner_args, "cat", "--", str(shared / "config.yaml")], capture_output=True, text=True, check=False,
                      timeout=READ_TIMEOUT)
        text = str(done.stdout or "") if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        text = None
    return classify(text, provider=_provider_argument(role))


# -- where a role is configured ------------------------------------------------------------------------------------


def _held(config: ProjectConfig, role: RoleConfig) -> dict[str, Any]:
    """The role's note, read as its owner; {} for none."""
    from scripts import owner_writes, team_launcher as launcher

    place = note.path(role.target, launcher.role_session_dir(config, role))
    try:
        return note.parsed((owner_writes.read_owner_bytes(config.run_as_user, place) or b"").decode("utf-8", "replace"))
    except (OSError, SystemExit):
        return {}


def _accepted(config: ProjectConfig, role: RoleConfig, default: Default) -> bool:
    """Whether a person said yes for this role and this default before."""
    held = _held(config, role)
    return bool(held) and held["accepted"] and (held["kind"], held["model"]) == (default.kind, default.model)


class Agreement:
    """A person's yes. It is kept only once what it was given for goes ahead, and before the role starts, so that the
    start does not report it. One that cannot be kept is reported: no harm."""

    def __init__(self, config: ProjectConfig, role: RoleConfig, default: Default) -> None:
        self.config, self.role, self.default = config, role, default
        self.before: dict[str, Any] | None = None

    def _write(self, content: dict[str, Any]) -> None:
        from scripts import team_launcher as launcher

        place = note.path(self.role.target, launcher.role_session_dir(self.config, self.role))
        try:
            launcher._write_json_atomic(place, content, owner_user=self.config.run_as_user)
        except (OSError, SystemExit):
            pass

    def keep(self) -> None:
        if self.before is None:
            self.before = _held(self.config, self.role)
            self._write({"kind": self.default.kind, "model": self.default.model, "accepted": True, "told": False})

    def undo(self) -> None:
        """What it was kept for did not happen after all."""
        if self.before is not None:
            self._write(self.before)
            self.before = None


def _own_model_refusal(policy: Any, role: RoleConfig, default: Default) -> str:
    """Why a free default may not become the role's own model, or ""."""
    if _provider_argument(role):
        return "its arguments name a provider, which the free model's proxy cannot answer for"
    return model_policy.refusal(policy, "hermes", default.model)


def _agreed(who: str, default: Default, *, one: bool, allow_paid: bool, can_ask: bool, input_func: Callable[[str], str],
            print_func: Callable[[str], None], aside: str = "") -> bool:
    """Say that `who` can spend money, and whether a person agrees."""
    from scripts import team_launcher as launcher

    print_func(f"switchyard: {who} can spend money on OpenRouter: {'it names' if one else 'they name'} no model, so Hermes "
               f"runs its own default, {default.described()}.{aside}")
    if allow_paid:
        print_func(f"switchyard: accepted with {FLAG}")
        return True
    if not can_ask:
        return False
    try:
        return launcher._prompt_bool("May it spend money on OpenRouter?" if one else "May they spend money on OpenRouter?",
                                     default=False, input_func=input_func)
    except (EOFError, SystemExit):
        return False


def _taken(who: str, model: str, verb: str) -> str:
    return (f"switchyard: {who} {verb} {model}, the default of the account's Hermes setup, as its own model: every "
            "request of the role then goes to that free model only")


def for_switch(config: ProjectConfig, existing: RoleConfig | None, chosen: str | None, *, allow_paid: bool, can_ask: bool,
               dry_run: bool, runner: Callable[..., Any], owner_args: Sequence[str], input_func: Callable[[str], str],
               print_func: Callable[[str], None]) -> tuple[str | None, Agreement | None]:
    """The model `set-role-runtime` gives a role that goes to, or stays on, hosted Hermes: `chosen` (None keeps the
    role's, "" names none), or the account's free default in place of none. With it a yes just given, for the caller to
    keep once the switch goes ahead. SystemExit when nobody agrees to the cost."""
    from scripts import provider_resume

    if existing is None:
        return chosen, None
    stays = provider_resume._uses_hermes(existing)
    # Another runtime's arguments do not come along.
    role = replace(existing, hermes_local=None, model=existing.model if chosen is None else chosen,
                   **({} if stays else {"cli": ["hermes"], "extra_args": []}))
    if not names_no_model(role):
        return chosen, None
    policy = model_policy.read_policy(config.project)
    if model_policy.refusal(policy, "hermes") and not (stays and names_no_model(existing)):
        return chosen, None  # the switch refuses it and says to name a model
    default = account_default(config, role, runner=runner, owner_args=owner_args)
    if default.kind == OTHER:
        return chosen, None
    aside = ""
    if default.kind == note.FREE:
        refused = _own_model_refusal(policy, role, default)
        if not refused:
            print_func(_taken(existing.role, default.model, "would take" if dry_run else "takes"))
            return default.model, None
        aside = f" It cannot be the role's own model: {refused}."
    if _accepted(config, role, default):
        return chosen, None
    if not _agreed(existing.role, default, one=True, allow_paid=allow_paid, can_ask=can_ask, input_func=input_func,
                   print_func=print_func, aside=aside):
        raise SystemExit(f"switchyard: nothing was changed. Name the model with --model, or pass {FLAG} once the User has "
                         "agreed to the cost.")
    return chosen, Agreement(config, role, default)


def for_new(config: ProjectConfig, *, config_path: Path, allow_paid: bool, can_ask: bool, runner: Callable[..., Any],
            input_func: Callable[[str], str], print_func: Callable[[str], None]) -> tuple[ProjectConfig, bool]:
    """`switchyard new`, once its account is signed in and before a role starts: the configuration, and whether its
    roles may start."""
    from scripts import team_launcher as launcher

    policy = model_policy.read_policy(config.project)
    _owner, owner_args = launcher._owner_catalog_args(config)
    costly: dict[Default, list[RoleConfig]] = {}
    for role in filter(names_no_model, config.roles):
        default = account_default(config, role, runner=runner, owner_args=owner_args)
        if default.kind == OTHER or model_policy.refusal(policy, "hermes"):
            continue
        if default.kind == note.FREE and not _own_model_refusal(policy, role, default):
            print_func(_taken(role.role, default.model, "takes"))
            config = launcher.record_role_model(config, config_path=config_path, role_name=role.role, model=default.model,
                                                runner=runner)
        else:
            costly.setdefault(default, []).append(role)
    may_start = True
    for default, roles in costly.items():
        names = ", ".join(role.role for role in roles)
        if _agreed(names, default, one=len(roles) == 1, allow_paid=allow_paid, can_ask=can_ask, input_func=input_func,
                   print_func=print_func):
            for role in roles:
                Agreement(config, role, default).keep()
            continue
        may_start = False
        print_func(f"switchyard: not starting {config.project}. Everything else it needs was created. Give each of these "
                   f"roles a model, or pass {FLAG} in place of --model once the User has agreed to the cost:")
        for role in roles:
            print_func(f"switchyard:   switchyard set-role-runtime {config.project} {role.role} --cli hermes --model <model>")
        print_func(f"switchyard: then start it with: switchyard {config.project}")
    return config, may_start


# -- a role's start ------------------------------------------------------------------------------------------------


def at_start(role: RoleConfig, *, session_dir: Path, hermes_home: Path) -> None:
    """Say once that this start can spend money unasked, and leave it for the Director. Nothing is changed or stopped.

    `hermes_home` is the role's own, already prepared: its config.yaml is the one Hermes is about to read."""
    held = note.read(role.target, session_dir)
    default = Default(OTHER)
    if names_no_model(role):
        try:
            text = (hermes_home / "config.yaml").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = None
        default = classify(text, provider=_provider_argument(role))
    if default.kind == OTHER:
        if held and not held["accepted"] and not held["told"]:
            with contextlib.suppress(OSError):
                note.path(role.target, session_dir).unlink(missing_ok=True)  # no longer so, and not told yet
        return
    if held and (held["kind"], held["model"]) == (default.kind, default.model):
        return
    print(f"team-launcher: {role.role} can spend money on OpenRouter: it names no model, so Hermes runs its own default, "
          f"{default.described()}. It starts as before; `switchyard set-role-runtime` settles it.", file=sys.stderr)
    note.write(role.target, session_dir, {"kind": default.kind, "model": default.model, "accepted": False, "told": False})
