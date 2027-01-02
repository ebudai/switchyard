"""A role's model question: every model its CLI offers, as one numbered list grouped by maker (SYRD-1096).

`listing` reads the list from the provider or the CLI where that costs no model call, in the account the role runs as,
and otherwise takes the release's catalog; its note says which. `ask` shows it a screen at a time: the models, then
entering a name, keeping the current one and going back. There are no prices.

None of these reads decides what may be configured: `runtime_catalog.owner_model_catalog` still does. A typed name is
checked against it only where the caller passes `Menu.refusal`, which `set-role-runtime` does. `project_policy` names the project's setting for the questions asked inside it, and `allowed`
leaves out what it refuses (SYRD-1092). `model_validation._model_field` builds a named CLI's question from these, and
`model_rows` the one list of every CLI's models, whose row decides the runtime; both hand the asking to `ask`, so every
place that asks for a model shows the same screen.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import shutil
import subprocess
import textwrap
import urllib.request
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterator, Mapping, Sequence

from scripts import copilot_runtime
from scripts.ticket_board import model_policy, runtime_catalog, terminal_select
from scripts.ticket_board.prompt_schema import Choice, Field

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
READ_TIMEOUT = 20

CLAUDE_CATALOG_READ = (
    "sh", "-c",
    'cd "$HOME/.claude/cache/model-catalog" 2>/dev/null || exit 1; '
    'for name in $(ls -t); do case "$name" in *.badges.json) ;; *.json) cat -- "$name"; exit 0 ;; esac; done; exit 1',
)
CODEX_MODELS_READ = runtime_catalog.CODEX_MODEL_CACHE_READ
COPILOT_MODELS_READ = ("copilot", "help", "config")
HERMES_CONFIG_READ = ("sh", "-c", 'cat -- "$HOME/.hermes/config.yaml"')
HERMES_CATALOG_READ = ("sh", "-c", 'cat -- "$HOME/.hermes/cache/model_catalog.json"')

#: Runtimes whose own configuration names a model, so Enter keeps that rather than taking the first of a long list.
OWN_DEFAULT_RUNTIMES = frozenset({"hermes"})
#: Lines of model rows and maker headings shown at once on an 80 by 24 terminal (minimum page size).
SCREEN_ROWS = 12
WIDTH = 79
#: Generous fallback dimensions when stdout is not a tty (or reports 0x0).
DEFAULT_WIDTH = 79
DEFAULT_HEIGHT = 40


def _screen_size() -> tuple[int, int]:
    """(width, screen_rows) for the current terminal, or generous defaults when not on a tty."""
    size = shutil.get_terminal_size(fallback=(0, 0))
    cols = size.columns if size.columns > 0 else DEFAULT_WIDTH + 1
    lines = size.lines if size.lines > 0 else DEFAULT_HEIGHT
    width = max(40, cols - 1)
    chrome = 12 if lines <= 24 else 8
    screen_rows = max(SCREEN_ROWS, lines - chrome)
    return width, screen_rows

Runner = Callable[..., "subprocess.CompletedProcess[Any]"]


@dataclass(frozen=True)
class Listing:
    choices: tuple[Choice, ...]
    note: str
    #: The list is the release's catalogue, not one read from the account or a provider.
    recorded: bool = False


def _public_openrouter_models() -> str:
    """OpenRouter's public model list: no key, no account and no model call."""
    request = urllib.request.Request(OPENROUTER_MODELS_URL, headers={"Accept": "application/json",
                                                                     "User-Agent": "switchyard"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return response.read().decode("utf-8")


def _read(runner: Runner | None, owner_args: Sequence[str], command: Sequence[str]) -> str:
    if runner is None:
        return ""
    try:
        proc = runner([*owner_args, *command], capture_output=True, text=True, check=False, timeout=READ_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return str(getattr(proc, "stdout", "") or "") if getattr(proc, "returncode", 1) == 0 else ""


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _entries(document: Any, *keys: str) -> list[Mapping[str, Any]]:
    for key in keys:
        document = document.get(key) if isinstance(document, Mapping) else None
    return [entry for entry in document if isinstance(entry, Mapping)] if isinstance(document, list) else []


def _choices(pairs: Sequence[tuple[Any, Any]]) -> tuple[Choice, ...]:
    """(id, name) pairs as choices, in order, without repeats. Anything that is not one word is not a model id."""
    seen: dict[str, Choice] = {}
    for value, name in pairs:
        value = str(value or "").strip()
        if len(value.split()) == 1 and value.isprintable():
            name = str(name or "").strip()
            seen.setdefault(value, Choice(value, name if name.isprintable() else ""))
    return tuple(seen.values())


def parse_claude_catalog(text: str) -> tuple[Choice, ...]:
    """Claude Code's cached model catalog, without the disabled and deprecated entries."""
    return _choices([
        (entry.get("id"), entry.get("name")) for entry in _entries(_json(text), "catalog", "config", "models")
        if entry.get("disabled") is not True and str(entry.get("section") or "").lower() != "deprecated"
    ])


def parse_codex_cache(text: str) -> tuple[Choice, ...]:
    """Codex's cached model list in its own order, without the entries it hides."""
    entries = [entry for entry in _entries(_json(text), "models") if entry.get("visibility") != "hide"]
    entries.sort(key=lambda entry: entry["priority"] if isinstance(entry.get("priority"), int) else 10**6)
    return _choices([(entry.get("slug"), entry.get("display_name")) for entry in entries])


def parse_openrouter_models(text: str) -> tuple[Choice, ...]:
    """Every OpenRouter model that takes tool calls, free variants included. An agent cannot run one that does not."""
    return tuple(sorted(_choices([
        (entry.get("id"), "") for entry in _entries(_json(text), "data")
        if "tools" in (entry.get("supported_parameters") or ())
    ]), key=lambda choice: choice.value))


def hermes_provider(config_text: str) -> str:
    """`model.provider` from a Hermes config.yaml, or ''. Nothing else in the file is looked at."""
    block = re.search(r"^model:[ \t]*\n((?:[ \t]+.*\n?|[ \t]*\n)*)", config_text, re.M)
    found = re.search(r"^[ \t]+provider:[ \t]*['\"]?([A-Za-z0-9_-]+)", block.group(1), re.M) if block else None
    return found.group(1).lower() if found else ""


def _cached_hermes(runner: Runner | None, owner_args: Sequence[str], provider: str) -> tuple[Choice, ...]:
    entries = _entries(_json(_read(runner, owner_args, HERMES_CATALOG_READ)), "providers", provider, "models")
    return _choices([(entry.get("id"), "") for entry in entries])


def _hermes_listing(runner: Runner | None, owner_args: Sequence[str]) -> Listing:
    provider = hermes_provider(_read(runner, owner_args, HERMES_CONFIG_READ))
    if provider in ("", "auto", "openrouter"):
        try:
            found = parse_openrouter_models(_public_openrouter_models())
        except (OSError, ValueError, http.client.HTTPException):
            found = ()
        if found:
            signed = ("" if provider == "openrouter"
                      else "; if Hermes is signed in to another provider, enter that provider's model name")
            return Listing(found, f"listed by OpenRouter's public model list{signed}")
        problem, provider = "OpenRouter's model list could not be read", "openrouter"
    else:
        problem = ""
    cached = _cached_hermes(runner, owner_args, provider)
    if cached:
        why = f"{problem}; " if problem else ""
        return Listing(cached, f"{why}listed by Hermes's cached list for {provider}, which may leave models out")
    return Listing((), f"{problem or f'no model list could be read for Hermes on {provider}'}; "
                       "switchyard has none recorded for hermes", recorded=True)


#: Per runtime: what is read, how it is parsed and what the list is called.
SOURCES: dict[str, tuple[Sequence[str], Callable[[str], tuple[Choice, ...]], str]] = {
    "claude": (CLAUDE_CATALOG_READ, parse_claude_catalog, "Claude Code's model list in this account"),
    "claude-sdk": (CLAUDE_CATALOG_READ, parse_claude_catalog, "Claude Code's model list in this account"),
    "codex": (CODEX_MODELS_READ, parse_codex_cache, "Codex's model list in this account"),
    "copilot": (COPILOT_MODELS_READ,
                lambda text: _choices([(name, "") for name in copilot_runtime.parse_model_catalog(text)]),
                "copilot help config: what the installed version knows"),
}


def listing(
    runtime: str,
    *,
    configured: str = "",
    runner: Runner | None = None,
    owner_args: Sequence[str] = (),
    unverified_because: str = "",
) -> Listing:
    """The models `runtime` offers, and one line saying where the list came from."""
    if runtime == "hermes":
        return _hermes_listing(runner, owner_args)
    source = SOURCES.get(runtime)
    if source is not None and runner is not None:
        command, parse, name = source
        found = parse(_read(runner, owner_args, command))
        if found:
            return Listing(found, f"listed by {name}")
        unverified_because = f"{name.split(':')[0]} could not be read"
    catalog = runtime_catalog.model_catalog(
        runtime, configured=configured, runner=runner, owner_args=owner_args, unverified_because=unverified_because,
    )
    if runtime in runtime_catalog.LIVE_MODEL_COMMANDS and runner is not None and not catalog.enumerable:
        command_line = " ".join(runtime_catalog.LIVE_MODEL_COMMANDS[runtime])
        catalog = runtime_catalog.Catalog(catalog.choices, catalog.provenance, f"`{command_line}` could not be read")
    return Listing(catalog.choices, catalog.note, recorded=not catalog.enumerable)


_POLICY: ContextVar[model_policy.Policy | None] = ContextVar("model_menu_policy", default=None)
#: What the questions of one run share: the lists already read and the source lines already said.
_RUN: ContextVar[dict[Any, Any] | None] = ContextVar("model_menu_run", default=None)


@contextlib.contextmanager
def project_policy(policy: model_policy.Policy) -> Iterator[None]:
    """The setting of the project the questions asked inside this belong to."""
    token, run = _POLICY.set(policy), _RUN.set({})
    try:
        yield
    finally:
        _POLICY.reset(token)
        _RUN.reset(run)


def run_memory() -> dict[Any, Any]:
    """What the questions of this run share; a throwaway outside `project_policy`."""
    held = _RUN.get()
    return {} if held is None else held


def refused(runtime: str, choices: Sequence[Choice]) -> tuple[tuple[Choice, ...], int, int]:
    """The choices the project may use, and how many are left out: free offers that allow training, and the rest."""
    policy = _POLICY.get()
    if policy is None:
        return tuple(choices), 0, 0
    kept: list[Choice] = []
    free = other = 0
    for choice in choices:
        why = model_policy.refusal(policy, runtime, choice.value)
        if not why:
            kept.append(choice)
        elif "free offer" in why:
            free += 1
        else:
            other += 1
    return tuple(kept), free, other


def left_out_line(free: int, other: int) -> str:
    """One line saying how many models are left out and why, or ''."""
    policy = _POLICY.get()
    left_out = free + other
    if policy is None or not left_out:
        return ""
    reasons = [text for count, text in ((free, f"{free} free with terms that allow training"),
                                        (other, f"{other} refused by project policy")) if count]
    return (f"{left_out} model{'s' if left_out != 1 else ''} not shown, because "
            f"{policy.project or 'this project'} is commercial: {', '.join(reasons)}")


def allowed(runtime: str, choices: Sequence[Choice]) -> tuple[tuple[Choice, ...], str]:
    """The choices the project may use, and one line saying how many are left out and why ('' when none are)."""
    kept, free, other = refused(runtime, choices)
    return kept, left_out_line(free, other)


def refusal(runtime: str, model: str, where: str = "") -> str:
    """Why the project may not use this choice, or ''."""
    policy = _POLICY.get()
    return "" if policy is None else model_policy.refusal(policy, runtime, model, where=where)


def recommended_model(role: str, runtime: str) -> str:
    """The model Switchyard recommends for `role` on `runtime`, or '' when it recommends none."""
    from scripts import router_onboarding
    from scripts.ticket_board.research_stage import RESEARCHER_ROLE, researcher_default_model

    named = ""
    if role == router_onboarding.ROUTER_ROLE:
        named = router_onboarding.router_defaults(runtime)[0]
    elif role == RESEARCHER_ROLE:
        named = researcher_default_model(runtime)
    recorded = runtime_catalog.RECORDED_MODELS.get(runtime, ())
    picker = "" if runtime == "codex" else runtime_catalog.picker_default_model(runtime)
    return (named or picker
            or (recorded[0].value if recorded and runtime == "claude-sdk" else ""))


#: Display-only vendor headings for non-slashed model names in the menu (not policy).
_DISPLAY_FAMILIES: dict[str, str] = {
    "claude": "Anthropic", "opus": "Anthropic", "sonnet": "Anthropic", "haiku": "Anthropic", "fable": "Anthropic",
    "opusplan": "Anthropic",
    "gpt": "OpenAI", "chatgpt": "OpenAI", "codex": "OpenAI", "o1": "OpenAI", "o3": "OpenAI", "o4": "OpenAI",
    "gemini": "Google", "gemma": "Google",
    "glm": "Z.ai", "chatglm": "Z.ai",
    "qwen": "Alibaba", "qwq": "Alibaba",
    "kimi": "Moonshot AI", "moonshot": "Moonshot AI",
    "deepseek": "DeepSeek",
    "llama": "Meta", "codellama": "Meta",
    "mistral": "Mistral AI", "mixtral": "Mistral AI", "codestral": "Mistral AI", "devstral": "Mistral AI",
    "grok": "xAI", "command": "Cohere", "nemotron": "NVIDIA", "phi": "Microsoft",
}
_DISPLAY_RUNTIMES: dict[str, str] = {
    "claude": "Anthropic", "claude-sdk": "Anthropic", "codex": "OpenAI", "agy": "Google",
    "copilot": "GitHub", "claude-glm": "Z.ai",
}


def maker_name(runtime: str, model: str) -> str:
    """The heading `model` is listed under: the vendor an id names (`z-ai/glm-5.4`), else a display heading."""
    if "/" in model:
        return model.split("/")[0]
    wanted = (model or "").strip().lower()
    if not wanted:
        return _DISPLAY_RUNTIMES.get((runtime or "").strip().lower(), "Other")
    token = re.split(r"[-_.]", wanted.split("[")[0].split(":")[0])[0]
    if token[:2] in {"o1", "o3", "o4"} and not token[2:3].isalnum():
        return _DISPLAY_FAMILIES[token[:2]]
    letters = re.match(r"[a-z]*", token).group(0)
    return _DISPLAY_FAMILIES.get(letters, "Other")


def grouped(runtime: str, choices: Sequence[Choice], *, first: str = "") -> tuple[Choice, ...]:
    """`choices` with `first` at the top, then every maker's models together, makers in the order they appear."""
    ordered = sorted(choices, key=lambda choice: choice.value != first)
    groups: dict[str, list[Choice]] = {}
    for choice in ordered:
        groups.setdefault(maker_name(runtime, choice.value), []).append(choice)
    return tuple(choice for group in groups.values() for choice in group)


@dataclass(frozen=True)
class Menu:
    """What one model question knows besides its choices."""

    runtime: str
    recommended: str = ""
    #: The model the role has now on this runtime, or '' when it has none to keep.
    current: str = ""
    back_label: str = "Go back"
    #: Why the account cannot run a name the person types, or '' (and '' whenever its list cannot say).
    refusal: Callable[[str], str] | None = None
    #: A list over several runtimes (`model_rows`) says the rest itself: each row's heading and model id, what
    #: keeping takes and is called, and how a typed name is taken.
    heading: Callable[[Choice], str] | None = None
    model_of: Callable[[Choice], str] | None = None
    kept: str | None = None
    keep_label: str = ""
    custom: Callable[[Callable[[str], str], Callable[[str], None]], str | None] | None = None
    #: Optional casefolded exact model ids -> return values (e.g. concrete leveled agy ids typed directly).
    exact_values: Mapping[str, str] | None = None

    def heading_of(self, choice: Choice) -> str:
        return self.heading(choice) if self.heading else maker_name(self.runtime, choice.value)

    def keeping(self) -> str:
        """What keeping the current one takes."""
        return self.current if self.kept is None else self.kept

    def matching(self, choices: Sequence[Choice], needle: str) -> tuple[Choice, ...]:
        if self.model_of is None:
            return tuple(terminal_select._matching(choices, needle))
        folded = needle.casefold()
        return tuple(choice for choice in choices
                     if folded in self.model_of(choice).casefold() or folded in choice.display.casefold())

    def resolve(self, raw: str, visible: Sequence[Choice]) -> Choice | None:
        """A number on the screen, the row whose whole name was typed, or the one row of a whole model id."""
        if self.model_of is None or raw.isdigit():
            return terminal_select._resolve_token(raw, visible)
        folded = raw.casefold()
        if self.exact_values and folded in self.exact_values:
            return Choice(self.exact_values[folded])
        for said in (lambda choice: choice.display, self.model_of):
            named = [choice for choice in visible if said(choice).casefold() == folded]
            if named:
                return named[0] if len(named) == 1 else None
        return None


def _typed(field: Field, menu: Menu) -> Field:
    """`field` as a typed name is checked: as it always was, then against the account where the caller can."""
    if menu.refusal is None:
        return field

    def validate(value: str) -> str:
        cleaned = field.validate(value) if field.validate is not None else value
        problem = menu.refusal(cleaned)
        if problem:
            raise ValueError(problem)
        return cleaned

    return replace(field, validate=validate)


def _fit(line: str, width: int = WIDTH) -> str:
    return line if len(line) <= width else line[: width - 3] + "..."


def _page(menu: Menu, visible: Sequence[Choice], start: int, screen_rows: int = SCREEN_ROWS) -> int:
    """How many of `visible`, from `start`, fit on one screen with their maker headings."""
    rows, shown, heading = 0, 0, None
    for choice in visible[start:]:
        maker = menu.heading_of(choice)
        rows += 1 if maker == heading else 2
        if rows > screen_rows and shown:
            break
        heading, shown = maker, shown + 1
    return shown


def _show(field: Field, menu: Menu, visible: Sequence[Choice], start: int, default: str | None,
          print_func: Callable[[str], None]) -> tuple[int, dict[str, str]]:
    """Print one screen. Returns how many models it showed, and which number asks for which other entry."""
    width, screen_rows = _screen_size()
    print_func(f"{field.title}:")
    shown = _page(menu, visible, start, screen_rows)
    heading = None
    for number, choice in enumerate(visible[start:start + shown], start=start + 1):
        maker = menu.heading_of(choice)
        if maker != heading:
            print_func(f" {maker}")
            heading = maker
        marks = [mark for mark, holds in (("recommended", choice.value == menu.recommended),
                                          ("current", bool(menu.current) and choice.value == menu.current),
                                          ("default", choice.value == default)) if holds]
        if choice.unlisted:
            marks.append("not currently offered")
        suffix = f"  [{', '.join(marks)}]" if marks else ""
        description = f" -- {choice.description}" if choice.description else ""
        row = f"  {number}) {choice.display}"
        if len(row) + len(suffix) > width:
            row = row[: max(width - len(suffix) - 3, 8)] + "..."  # the marks stay
        room = width - len(row) - len(suffix)
        if description and len(description) > room:
            description = textwrap.shorten(description, max(room, 8), placeholder="...")
        print_func(_fit(f"{row}{description}{suffix}", width))
    after = len(visible) - start - shown
    if after or start:
        moves = [word for word, holds in (("'more' for the next page", after), ("'prev' for the last", start)) if holds]
        print_func(f"  ({start + 1}-{start + shown} of {len(visible)}: {', '.join(moves)})")
    keep = menu.keep_label or (f"Keep the current one ({menu.current})" if menu.current
                               else f"Name no model: {menu.runtime}'s own default")
    extras = [("c", "Enter a model name"), ("k", keep), ("b", menu.back_label)]
    numbers: dict[str, str] = {}
    for number, (letter, label) in enumerate(extras, start=len(visible) + 1):
        if (letter == "c" and not field.allow_custom) or not label:
            continue
        numbers[str(number)] = letter
        print_func(_fit(f"  {number}) {label}  ('{letter}')", width))
    print_func("  (number, part of a name to filter, Enter for the default, 'cancel' to stop)")
    return shown, numbers


def _default(field: Field, menu: Menu, choices: Sequence[Choice]) -> str | None:
    """What Enter takes: a model, or None for keeping the current one (naming none when there is none)."""
    values = [choice.value for choice in choices]
    for wanted in (str(field.default or ""), menu.recommended):
        if wanted and wanted in values:
            return wanted
    if menu.current or menu.kept is not None or menu.runtime in OWN_DEFAULT_RUNTIMES or not values:
        return None
    return values[0]


def ask(
    field: Field,
    choices: Sequence[Choice],
    menu: Menu,
    *,
    interactive: bool = True,
    input_func: Callable[[str], str] = input,
    print_func: Callable[[str], None] = print,
) -> str:
    """The chosen model; the current one, or '' for none, when it is kept. `Back` when the person goes back."""
    default = _default(field, menu, choices)
    if not interactive:
        chosen = menu.keeping() if default is None else default
        if chosen:
            return chosen
        raise terminal_select.NoAnswer(
            f"switchyard: {field.title} has no default and was not supplied; pass it rather than relying on a prompt")
    visible, start, refused = tuple(choices), 0, 0
    pages: list[int] = []
    while refused < terminal_select.MAX_ATTEMPTS:
        shown, numbers = _show(field, menu, visible, start, default, print_func)
        if default is None and menu.keep_label:
            named = menu.keep_label
        elif default is None:
            named = f"keep {menu.current}" if menu.current else f"{menu.runtime}'s own default"
        else:
            named = next((choice.display for choice in choices if choice.value == default), default)
        raw = input_func(f"{field.title} [{named}]: ").strip()
        folded = raw.casefold()
        if not raw:
            return menu.keeping() if default is None else default
        folded = numbers.get(folded, folded)
        if folded == "cancel":
            raise terminal_select.Cancelled(field.name, deliberate=True)
        if folded == "more":
            if start + shown < len(visible):
                pages.append(start)
                start += shown
                continue
            refused += 1
            print_func("switchyard: already on the last page")
            continue
        if folded == "prev":
            if pages:
                start = pages.pop()
                continue
            refused += 1
            print_func("switchyard: already on the first page")
            continue
        if folded == "b" and menu.back_label:
            raise terminal_select.Back(field.name, deliberate=True)
        if folded == "k":
            return menu.keeping()
        if folded in {"c", "custom"} and field.allow_custom:
            if menu.custom is not None:
                typed = menu.custom(input_func, print_func)
                if typed is not None:
                    return typed
                refused += 1  # nothing taken: the list again
                visible, start, pages = tuple(choices), 0, []
                default = _default(field, menu, choices)
                continue
            return terminal_select._custom_value(_typed(field, menu), input_func=input_func, print_func=print_func)
        chosen = menu.resolve(raw, visible)
        if chosen is not None:
            return chosen.value
        narrowed = () if raw.isdigit() else menu.matching(choices, raw)
        if narrowed:
            visible, start, pages = tuple(narrowed), 0, []
            if default not in {choice.value for choice in narrowed}:
                default = narrowed[0].value  # Enter takes what is on the screen
            if len(narrowed) == 1:
                print_func(f"switchyard: one match: {narrowed[0].display}")
            continue
        refused += 1
        problem = f"no choice matches {raw!r}"
        if field.validate is not None:
            try:
                field.validate(raw)
            except (ValueError, SystemExit) as exc:
                problem = str(exc)
        print_func(f"switchyard: {problem}")
        visible, start, pages = tuple(choices), 0, []
        default = _default(field, menu, choices)
    raise terminal_select.Cancelled(field.name)
