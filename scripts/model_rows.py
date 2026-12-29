"""One list of every model a role may be given, whichever CLI runs it: the row chosen decides the runtime (SYRD-1096).

The User, trying the first version: "I don't want runtime then models, I just want all the models - the runtime is
decided from that." So a role's question shows every model of every CLI it may use, on the screen `model_menu` draws.
A model several CLIs offer has one row for each way, next to each other, the maker's own CLI first, the way named in
plain words. The CLI is asked for only when a name is typed that several could run, or that no list has.

`ask` returns (runtime, model). A model of '' is that CLI's own default.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from scripts import model_menu
from scripts.ticket_board import model_policy, runtime_catalog, terminal_select
from scripts.ticket_board.prompt_schema import KIND_SINGLE, Choice, Field

Row = tuple[str, str]  # (runtime, model)

#: A runtime in plain words: what the question for a typed name lists, and the source lines name.
WAY_NAMES = {
    "claude": "Claude Code", "claude-sdk": "the monthly API credits (Claude Agent SDK)",
    "claude-glm": "Claude Code on GLM", "codex": "Codex", "agy": "Antigravity", "hermes": "Hermes",
    "copilot": "GitHub Copilot",
}
#: What a row says after the model's name, unless the CLI is the maker's own.
WAY_SUFFIXES = {
    "claude": "through Claude Code", "claude-sdk": "on the monthly API credits", "claude-glm": "through Claude Code",
    "codex": "through Codex", "agy": "through Antigravity", "hermes": "through Hermes", "copilot": "through GitHub Copilot",
}
#: Each maker's own CLI. Its row comes first and says nothing more than the model's name.
OWN_CLI = {"Anthropic": "claude", "OpenAI": "codex", "Google": "agy", "GitHub": "copilot"}
FIRST_MAKERS = ("Anthropic", "OpenAI", "Google")
#: The vendor part of a provider's id (`z-ai/glm-5.4`), as the heading the same maker has elsewhere.
VENDORS = {
    "anthropic": "Anthropic", "openai": "OpenAI", "google": "Google", "z-ai": "Z.ai", "x-ai": "xAI",
    "meta-llama": "Meta", "mistralai": "Mistral AI", "qwen": "Alibaba", "moonshotai": "Moonshot AI",
    "deepseek": "DeepSeek", "nvidia": "NVIDIA", "cohere": "Cohere", "microsoft": "Microsoft",
}
#: agy makes the reasoning level part of the model's id, so each level is a row of its own.
LEVEL = re.compile(r"-(low|medium|high|xhigh|max)$")
HERMES_OWN = "Hermes's own default model, as its setup names it"
ASK_ATTEMPTS = terminal_select.MAX_ATTEMPTS


def row_value(runtime: str, model: str) -> str:
    return f"{runtime} {model}".strip()


def split_value(value: str) -> Row:
    runtime, _space, model = value.partition(" ")
    return runtime, model


def maker_of(runtime: str, model: str) -> str:
    if not model:
        return "Hermes" if runtime == "hermes" else model_menu.maker_name(runtime, "")
    if "/" in model:
        vendor = model.split("/")[0].lstrip("~")
        return VENDORS.get(vendor, vendor)
    return model_menu.maker_name(runtime, model)


@dataclass(frozen=True)
class _Way:
    """One runtime's model, and what it is grouped by: two ids of one model share `key`."""

    runtime: str
    model: str
    maker: str
    key: str
    level: str
    name: str


def _way(runtime: str, choice: Choice) -> _Way:
    model = choice.value
    base = model.split("/", 1)[-1].lower().replace(".", "-")
    base = re.sub(r"-20\d{6}$", "", base)
    level, name = "", choice.label.strip()
    if runtime == "agy" and (found := LEVEL.search(base)):
        base, level = base[: found.start()], found.group(1)
        name = re.sub(r"\s*\((low|medium|high|xhigh|max)\)$", "", name, flags=re.I)
    return _Way(runtime, model, maker_of(runtime, model), base, level, name)


def _label(way: _Way, shared_name: str) -> str:
    """The row: the model's name, then the way when it is not the maker's own CLI."""
    if not way.model:
        return HERMES_OWN
    name = shared_name
    if way.maker == "Anthropic" and name and not name.lower().startswith("claude") and name != way.model:
        name = f"Claude {name}"
    name = name or way.model
    if way.level and name != way.model:  # an id already ends in its level
        name = f"{name} ({way.level.capitalize() if way.level != 'xhigh' else 'XHigh'})"
    if way.key.endswith(":free") and ":free" not in name:
        name = f"{name}, free"
    if way.runtime != OWN_CLI.get(way.maker):
        name = f"{name}, {WAY_SUFFIXES.get(way.runtime, 'through ' + way.runtime)}"
    return name


def rows(lists: Sequence[tuple[str, Sequence[Choice]]], *, first: str = "") -> tuple[Choice, ...]:
    """Every (runtime, model) of `lists` as a choice: the row `first` at the head, then maker by maker, each model's
    ways together."""
    order = [runtime for runtime, _choices in lists]
    groups: dict[tuple[str, str], list[_Way]] = {}
    for runtime, choices in lists:
        for choice in choices:
            way = _way(runtime, choice)
            groups.setdefault((way.maker, way.key), []).append(way)
    makers: dict[str, int] = {}
    for maker, _key in groups:
        makers.setdefault(maker, len(makers))
    found = first and split_value(first)
    lead = next((group for group, ways in groups.items()
                 if found and any((way.runtime, way.model) == found for way in ways)), None)

    def maker_rank(maker: str) -> tuple[int, int]:
        if lead and maker == lead[0]:
            return 0, 0
        if maker in FIRST_MAKERS:
            return 1, FIRST_MAKERS.index(maker)
        return 2, makers[maker]

    positions = {group: index for index, group in enumerate(groups)}
    listed: list[Choice] = []
    for group in sorted(groups, key=lambda g: (maker_rank(g[0]), g != lead, positions[g])):
        ways = sorted(groups[group], key=lambda way: (way.runtime != OWN_CLI.get(way.maker), order.index(way.runtime)))
        ids = {way.model.split("/", 1)[-1] for way in ways}
        # One name for every way of the model: a proper name where a list has one, else the shortest id.
        shared = next((way.name for way in ways if way.name and way.name != way.model), "")
        if not shared and len(ways) > 1:
            shared = min(ids, key=len)
        listed.extend(Choice(row_value(way.runtime, way.model), _label(way, shared)) for way in ways)
    return tuple(listed)


def _read_lists(runtimes: Sequence[str], *, runner: Any, owner_args: Sequence[str],
                unverified_because: str) -> dict[str, model_menu.Listing]:
    memory = model_menu.run_memory()
    lists: dict[str, model_menu.Listing] = {}
    for runtime in runtimes:
        key = ("list", runtime, tuple(owner_args), runner is None, unverified_because)
        found = memory.get(key)
        if found is None:
            found = memory[key] = model_menu.listing(
                runtime, runner=runner, owner_args=owner_args, unverified_because=unverified_because)
        lists[runtime] = found
    return lists


def _source_lines(lists: dict[str, model_menu.Listing], *, unverified_because: str) -> list[str]:
    """Where the lists came from, said once a run: which were read, and which are the release's catalogue."""
    read = [_cli_name(runtime) for runtime, found in lists.items() if not found.recorded and runtime != "hermes"]
    recorded = [_cli_name(runtime) for runtime, found in lists.items() if found.recorded and runtime != "hermes"]
    lines = []
    if read:
        lines.append(f"lists read in this account, with no model call: {', '.join(read)}")
    if recorded and unverified_because != runtime_catalog.SAID_ONCE:  # which already said so for every list
        lines.append(f"UNVERIFIED: recorded lists, from the release's catalogue of {runtime_catalog.CATALOG_RECORDED}, "
                     f"not read from the account: {', '.join(recorded)}")
    if "hermes" in lists:
        lines.append(f"Hermes: {lists['hermes'].note}")
    return lines


def _retired(runtimes: Sequence[str], name: str) -> str:
    """Why a name no list has is refused, when a CLI here retired it: its replacement is named; else ''."""
    return next(filter(None, (runtime_catalog.retired_model_refusal(runtime, name) for runtime in runtimes)), "")


def _ask_way(name: str, listed: bool, ways: Sequence[str], title: str, *, input_func: Callable[[str], str],
             print_func: Callable[[str], None]) -> str:
    """Which CLI runs a typed name: asked only for that name."""
    print_func(f"switchyard: {'several ways run' if listed else 'no list has'} {name!r}. Which way should run it?")
    for number, runtime in enumerate(ways, start=1):
        print_func(f"  {number}) {WAY_NAMES.get(runtime, runtime)}" + ("  [default]" if number == 1 else ""))
    print_func("  (number or name, Enter for the default, 'cancel' to stop)")
    for _attempt in range(ASK_ATTEMPTS):
        raw = input_func(f"{title}, which way [{WAY_NAMES.get(ways[0], ways[0])}]: ").strip().casefold()
        if not raw:
            return ways[0]
        if raw == "cancel":
            raise terminal_select.Cancelled("model", deliberate=True)
        if raw.isdigit() and 1 <= int(raw) <= len(ways):
            return ways[int(raw) - 1]
        named = [runtime for runtime in ways if raw in (runtime, WAY_NAMES.get(runtime, runtime).casefold())]
        if named:
            return named[0]
        print_func(f"switchyard: answer a number from 1 to {len(ways)}, or the way's name")
    raise terminal_select.Cancelled("model")


def _typed_name(title: str, runtimes: Sequence[str], offered: Sequence[Row], refuse: Callable[[str, str], str] | None,
                default_runtime: str, input_func: Callable[[str], str],
                print_func: Callable[[str], None]) -> str | None:
    """A name the person types: the one CLI whose list has it, else the way is asked. A refused name is asked for
    again; Enter goes back to the list (None)."""
    for _attempt in range(ASK_ATTEMPTS):
        name = input_func(f"{title} (exact name, Enter for the list): ").strip()
        if name.casefold() == "cancel":
            raise terminal_select.Cancelled("model", deliberate=True)
        if not name:
            return None
        if len(name.split()) != 1 or not name.isprintable():
            print_func("switchyard: a model name is one word")
            continue
        listed = [runtime for runtime in runtimes if (runtime, name) in offered]
        if not listed and _retired(runtimes, name):
            print_func(f"switchyard: {_retired(runtimes, name)}")
            continue
        ways = listed or list(runtimes)
        own = OWN_CLI.get(maker_of(ways[0], name))
        ways.sort(key=lambda runtime: (runtime != own, runtime != default_runtime))
        runtime = ways[0] if len(ways) == 1 else _ask_way(
            name, bool(listed), ways, title, input_func=input_func, print_func=print_func)
        problem = (model_menu.refusal(runtime, name, where=f"role {title.removesuffix(' model')}")
                   or (refuse(runtime, name) if refuse else ""))
        if not problem:
            return row_value(runtime, name)
        print_func(f"switchyard: {problem}")
    raise terminal_select.Cancelled("model")


def ask(
    role: str,
    *,
    runtimes: Sequence[str],
    default_runtime: str,
    runner: Callable[..., Any] | None = None,
    owner_args: Sequence[str] = (),
    unverified_because: str = "",
    label: str = "",
    #: The model Enter takes on `default_runtime`; `model_menu.recommended_model` says when not given.
    recommended: str | None = None,
    #: What the role has now, or None for a role that has nothing yet.
    current: Row | None = None,
    #: Whether Enter may take a model at all; False keeps (`add-role` names none unless one is chosen).
    enter_takes_a_model: bool = True,
    back_label: str = "",
    #: Why the account cannot run a typed name on a runtime, or ''.
    refuse: Callable[[str, str], str] | None = None,
    interactive: bool = True,
    input_func: Callable[[str], str] = input,
    print_func: Callable[[str], None] = print,
) -> Row:
    """The runtime and model chosen. `terminal_select.Back` when the person goes back."""
    recommended = model_menu.recommended_model(role, default_runtime) if recommended is None else recommended
    found = _read_lists(runtimes, runner=runner, owner_args=owner_args, unverified_because=unverified_because)
    offered: list[Row] = []
    lists: list[tuple[str, tuple[Choice, ...]]] = []
    free = other = 0
    for runtime, listed in found.items():
        choices = tuple(choice for choice in listed.choices
                        if not runtime_catalog.retired_model_replacement(runtime, choice.value))
        offered.extend((runtime, choice.value) for choice in choices)
        choices, more_free, more_other = model_menu.refused(runtime, choices)
        free, other = free + more_free, other + more_other
        lists.append((runtime, choices))
    #: A CLI whose own setup names its model also has a row for that, judged by the rules like any other. It is no
    #: model, so a refused one is not counted as a model left out.
    own_default = [runtime for runtime in runtimes
                   if runtime in model_menu.OWN_DEFAULT_RUNTIMES and not model_menu.refusal(runtime, "")]

    held = current[1] if current else ""
    by_runtime = dict(lists)
    if held and current[0] in runtimes and (current[0], held) not in offered \
            and not model_menu.refusal(current[0], held):
        by_runtime[current[0]] = (*by_runtime[current[0]], Choice(held, unlisted=True))
    here = [choice.value for choice in by_runtime.get(default_runtime, ())]
    wanted = ""
    if enter_takes_a_model:
        if recommended and recommended in here:
            wanted = recommended
        elif not held and default_runtime not in model_menu.OWN_DEFAULT_RUNTIMES and here:
            first = runtime_catalog.picker_default_model(default_runtime)
            wanted = first if first in here else here[0]
    default = row_value(default_runtime, wanted) if wanted else ""
    mark = row_value(default_runtime, recommended) if recommended else ""

    # The row Enter takes heads the list, so it is on the first screen; else the recommended one, else the current.
    lead = default or next((value for value in (mark, row_value(*current) if held else "") if value), "")
    ordered = [*rows(tuple(by_runtime.items()), first=lead),
               *(Choice(row_value(runtime, ""), HERMES_OWN) for runtime in own_default)]
    if not default and default_runtime in own_default:  # Enter keeps it, so it is on the first screen too
        ordered.sort(key=lambda choice: choice.value != row_value(default_runtime, ""))
    choices = tuple(ordered)

    labels = {choice.value: choice.display for choice in choices}
    if current is None:
        kept = row_value(default_runtime, "")
        keep_label = f"Name no model: {_cli_name(default_runtime)}'s own default"
    elif held:
        kept = row_value(*current)
        keep_label = f"Keep the current one ({labels.get(kept) or _label(_way(current[0], Choice(held)), '')})"
    else:
        kept = row_value(current[0], "")
        keep_label = f"Name no model: {_cli_name(current[0])}'s own default"

    if not default and default_runtime in own_default and kept == row_value(default_runtime, ""):
        default = kept  # its own row is what Enter takes, and is marked so

    said = model_menu.run_memory().setdefault("said", set())
    notes = [*_source_lines(found, unverified_because=unverified_because), model_menu.left_out_line(free, other)]
    for note in notes:
        if note and note not in said:
            said.add(note)
            for line in textwrap.wrap(f"({note})", model_menu.WIDTH - 2):
                print_func(f"  {line}")
    if unverified_because == runtime_catalog.SAID_ONCE:
        print_func("  (recorded)")  # every list is marked, so none passes for the account's own (SYRD-250)

    title = f"{label or role} model"

    def not_retired(value: str) -> str:  # a name no row matches is told it is retired, and what replaced it
        problem = _retired(runtimes, value)
        if problem:
            raise ValueError(problem)
        return value

    field = Field(name="model", kind=KIND_SINGLE, title=title, choices=choices, default=default or None,
                  allow_custom=True, required=False, validate=not_retired)
    menu = model_menu.Menu(
        "", mark, row_value(*current) if held else "", back_label,
        heading=lambda choice: maker_of(*split_value(choice.value)),
        model_of=lambda choice: split_value(choice.value)[1],
        kept=kept, keep_label=keep_label,
        custom=lambda ask_input, say: _typed_name(
            title, runtimes, offered, refuse, default_runtime, ask_input, say),
    )
    return split_value(model_menu.ask(
        field, choices, menu, interactive=interactive, input_func=input_func, print_func=print_func))


def for_new_role(config: Any, role: str, *, runtimes: Sequence[str], owner_args: Sequence[str],
                 runner: Callable[..., Any], input_func: Callable[[str], str],
                 print_func: Callable[[str], None]) -> Row:
    """`add-role`'s question: the list, by the project's setting; Enter names no model, on codex as before."""
    with model_menu.project_policy(model_policy.read_policy(config.project)):
        return ask(role, runtimes=runtimes, default_runtime="codex", recommended="", enter_takes_a_model=False,
                   runner=runner, owner_args=owner_args, back_label="Go back (change nothing)",
                   input_func=input_func, print_func=print_func)


def after_gate(gate: Callable[[], Any], selection: Callable[[Any], Any]) -> Any:
    """An optional role's own question, then its model: going back from the model asks the first again."""
    while True:
        answer = gate()
        try:
            return selection(answer)
        except terminal_select.Back:
            continue


def _cli_name(runtime: str) -> str:
    return "Claude Agent SDK" if runtime == "claude-sdk" else WAY_NAMES.get(runtime, runtime)
