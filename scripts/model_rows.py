"""One list of every distinct model a role may be given: the model chosen decides the runtime (SYRD-1096).

Each distinct model appears once, with no duplicate rows for different harnesses or billing modes. The harness is
determined by the model: Claude -> Claude Code (`claude`), Gemini -> Antigravity (`agy`), ChatGPT/GPT -> Codex
(`codex`), and the rest -> Hermes (or, if several non-native harnesses offer the same model, which harness is asked).
Native-CLI models (Anthropic, OpenAI, Google) appear first so all three major makers are immediately visible on the
first screen, followed by Hermes's own default and the release's Hermes models (and any remaining non-native models).

For Antigravity (`agy`) models whose effort level is encoded in the model id (e.g. `gemini-4-neon-{low,medium,high,
xhigh}`), the model menu shows one row per model family (`Gemini Neon`) and delay-selects the effort level at the
effort stage, resolving to the concrete `agy` model id while keeping `effort` empty.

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

#: Release's Hermes models shown in the unified model menu (instead of dumping all of OpenRouter).
HERMES_CONFIGURED_MODELS: tuple[Choice, ...] = (
    Choice("qwen/qwen4-max", "Qwen4 Max"),
)

#: A runtime in plain words: what the question for a typed name or multi-harness model lists, and the source lines name.
WAY_NAMES = {
    "claude": "Claude Code", "claude-sdk": "the monthly API credits (Claude Agent SDK)",
    "claude-glm": "Claude Code on GLM", "codex": "Codex", "agy": "Antigravity", "hermes": "Hermes",
    "copilot": "GitHub Copilot",
}
#: What a keep-current label says after the model's name when the role currently runs on a non-native harness.
WAY_SUFFIXES = {
    "claude": "through Claude Code", "claude-sdk": "on the monthly API credits", "claude-glm": "through Claude Code",
    "codex": "through Codex", "agy": "through Antigravity", "hermes": "through Hermes", "copilot": "through GitHub Copilot",
}
#: Each major maker's own CLI: choosing a model from that maker selects its CLI directly.
OWN_CLI = {"Anthropic": "claude", "OpenAI": "codex", "Google": "agy"}
FIRST_MAKERS = ("Anthropic", "OpenAI", "Google")
#: The vendor part of a provider's id (`z-ai/glm-5.4`), as the heading the same maker has elsewhere.
VENDORS = {
    "anthropic": "Anthropic", "openai": "OpenAI", "google": "Google", "z-ai": "Z.ai", "x-ai": "xAI",
    "meta-llama": "Meta", "mistralai": "Mistral AI", "qwen": "Alibaba", "moonshotai": "Moonshot AI",
    "deepseek": "DeepSeek", "nvidia": "NVIDIA", "cohere": "Cohere", "microsoft": "Microsoft",
}
#: agy makes the reasoning level part of the model's id; we collapse levels into one family row and ask effort after.
LEVEL = re.compile(r"-(low|medium|high|xhigh|max)$")
LEVEL_ORDER = ("high", "medium", "low", "xhigh", "max")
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
    raw_label: str = ""


def _way(runtime: str, choice: Choice) -> _Way:
    model = choice.value
    base = model.split("/", 1)[-1].lower().replace(".", "-")
    base = re.sub(r"-20\d{6}$", "", base)
    level, raw_label = "", choice.label.strip()
    name = raw_label
    if runtime == "agy" and (found := LEVEL.search(base)):
        base, level = base[: found.start()], found.group(1)
        if name == model and choice.description.strip():
            name = choice.description.strip()
        name = re.sub(r"(?:[-_\s]+|\s*\()(low|medium|high|xhigh|max)\)?$", "", name, flags=re.I)
    return _Way(runtime, model, maker_of(runtime, model), base, level, name, raw_label)


def _label(way: _Way, shared_name: str, *, include_way: bool = False, include_level: bool = True) -> str:
    """The row: the model's clean name, with no harness suffix unless `include_way` is set (for keep-current)."""
    if not way.model:
        return HERMES_OWN
    if way.runtime == "agy" and not include_level:
        name = way.name or way.key
    elif way.runtime == "agy" and way.raw_label:
        name = way.raw_label
    else:
        name = shared_name
        if way.maker == "Anthropic" and name and not name.lower().startswith("claude") and name != way.model:
            name = f"Claude {name}"
        name = name or way.model
        if include_level and way.level and name != way.model and not re.search(rf"\b{re.escape(way.level)}\b", name, re.I):
            name = f"{name} ({way.level.capitalize() if way.level != 'xhigh' else 'XHigh'})"
    if way.key.endswith(":free") and ":free" not in name:
        name = f"{name}, free"
    if include_way and way.runtime != OWN_CLI.get(way.maker):
        name = f"{name}, {WAY_SUFFIXES.get(way.runtime, 'through ' + way.runtime)}"
    return name


def _shared_name(ways: Sequence[_Way]) -> str:
    """One display name for a distinct model: a proper name where a list has one, else the shortest id."""
    shared = next((way.name for way in ways if way.name and way.name != way.model), "")
    if not shared and len(ways) > 1:
        ids = {way.model.split("/", 1)[-1] for way in ways}
        shared = min(ids, key=len)
    return shared


def _plan_rows(
    lists: Sequence[tuple[str, Sequence[Choice]]],
    *,
    first: str = "",
) -> tuple[
    tuple[Choice, ...],
    tuple[Choice, ...],
    dict[str, tuple[_Way, ...]],
    dict[str, tuple[_Way, ...]],
    dict[str, str],
]:
    """Collapse `lists` into one row per distinct model, partitioned into native-CLI (Tier 0) and other (Tier 1).

    Returns `(tier0_choices, tier1_choices, ambiguous_ways, agy_levels, headings)`.
    """
    order = [runtime for runtime, _choices in lists]
    runtimes_present = set(order)
    groups: dict[tuple[str, str], list[_Way]] = {}
    for runtime, choices in lists:
        for choice in choices:
            way = _way(runtime, choice)
            bucket = groups.setdefault((way.maker, way.key), [])
            if not any(existing.runtime == way.runtime and existing.model == way.model for existing in bucket):
                bucket.append(way)

    found = first and split_value(first)

    # Partition into Tier 0 (models offered by their maker's native CLI) and Tier 1 (the rest).
    tier0_entries: list[tuple[str, int, Choice, bool]] = []  # (maker, pos, choice, is_lead)
    tier1_entries: list[tuple[str, int, Choice, bool, tuple[_Way, ...]]] = []
    ambiguous: dict[str, tuple[_Way, ...]] = {}
    agy_levels: dict[str, tuple[_Way, ...]] = {}

    for pos, ((maker, _key), group_ways) in enumerate(groups.items()):
        native = OWN_CLI.get(maker)
        native_ways = [way for way in group_ways if way.runtime == native] if native else []
        if native_ways:
            if native == "agy":
                leveled = [way for way in native_ways if way.level]
                unleveled = [way for way in native_ways if not way.level]
                if leveled:
                    # Collapse all effort levels of an agy family into one row; effort is delay-selected next.
                    primary = next((w for w in leveled if found and (w.runtime, w.model) == found), leveled[0])
                    val = row_value(primary.runtime, primary.model)
                    is_lead = bool(found and any((w.runtime, w.model) == found for w in leveled))
                    multi_level = len(leveled) > 1
                    label = _label(primary, _shared_name(leveled), include_level=not multi_level)
                    tier0_entries.append((maker, pos * 100, Choice(val, label), is_lead))
                    if multi_level:
                        agy_levels[val] = tuple(leveled)
                for idx, way in enumerate(unleveled, start=1):
                    val = row_value(way.runtime, way.model)
                    is_lead = bool(found and (way.runtime, way.model) == found)
                    tier0_entries.append((maker, pos * 100 + idx, Choice(val, _label(way, way.name)), is_lead))
            else:
                primary = native_ways[0]
                shared = _shared_name([*native_ways, *(w for w in group_ways if w.runtime != native)])
                val = row_value(primary.runtime, primary.model)
                is_lead = bool(found and any((w.runtime, w.model) == found for w in group_ways))
                tier0_entries.append((maker, pos * 100, Choice(val, _label(primary, shared)), is_lead))
        else:
            # Skip non-native duplicates/old versions of Anthropic/OpenAI/Google when their native CLI is present.
            if native and native in runtimes_present:
                continue
            # Non-native model: Hermes first (the default for "the rest"), then list order; one entry per runtime.
            sorted_ways = sorted(group_ways, key=lambda w: (w.runtime != "hermes", order.index(w.runtime)))
            by_rt: dict[str, _Way] = {}
            for way in sorted_ways:
                by_rt.setdefault(way.runtime, way)
            deduped = tuple(by_rt.values())
            primary = deduped[0]
            shared = _shared_name(deduped)
            val = row_value(primary.runtime, primary.model)
            is_lead = bool(found and any((w.runtime, w.model) == found for w in deduped))
            tier1_entries.append((maker, pos, Choice(val, _label(primary, shared)), is_lead, deduped))
            if len(deduped) > 1:
                ambiguous[val] = deduped

    tier0_lead_maker = next((maker for maker, _pos, _c, is_lead in tier0_entries if is_lead), None)

    def tier0_maker_rank(maker: str) -> tuple[int, int]:
        if tier0_lead_maker and maker == tier0_lead_maker:
            return 0, 0
        if maker in FIRST_MAKERS:
            return 1, FIRST_MAKERS.index(maker)
        return 2, 0

    tier0_entries.sort(key=lambda e: (tier0_maker_rank(e[0]), not e[3], e[1]))
    tier0_choices = tuple(entry[2] for entry in tier0_entries)
    tier0_makers = {entry[0] for entry in tier0_entries}

    tier1_makers: dict[str, int] = {}
    for maker, _pos, _c, _is_lead, _ways in tier1_entries:
        tier1_makers.setdefault(maker, len(tier1_makers))
    tier1_lead_maker = next((maker for maker, _pos, _c, is_lead, _ways in tier1_entries if is_lead), None)

    def tier1_maker_rank(maker: str) -> tuple[int, int]:
        if tier1_lead_maker and maker == tier1_lead_maker:
            return 0, 0
        return 1, tier1_makers[maker]

    tier1_entries.sort(key=lambda e: (tier1_maker_rank(e[0]), not e[3], e[1]))
    tier1_choices = tuple(entry[2] for entry in tier1_entries)

    headings: dict[str, str] = {}
    for maker, _pos, choice, _is_lead in tier0_entries:
        headings[choice.value] = maker
    for maker, _pos, choice, _is_lead, ways in tier1_entries:
        if maker in tier0_makers:
            suffix = "Hermes" if all(w.runtime == "hermes" for w in ways) else "other"
            headings[choice.value] = f"{maker} ({suffix})"
        else:
            headings[choice.value] = maker

    return tier0_choices, tier1_choices, ambiguous, agy_levels, headings


def rows(lists: Sequence[tuple[str, Sequence[Choice]]], *, first: str = "") -> tuple[Choice, ...]:
    """Every distinct model of `lists` as one choice: native-CLI models first (Anthropic, OpenAI, Google), then the
    rest."""
    tier0, tier1, _ambiguous, _agy_levels, _headings = _plan_rows(lists, first=first)
    return (*tier0, *tier1)


def _read_lists(runtimes: Sequence[str], *, runner: Any, owner_args: Sequence[str],
                unverified_because: str) -> dict[str, model_menu.Listing]:
    memory = model_menu.run_memory()
    lists: dict[str, model_menu.Listing] = {}
    for runtime in runtimes:
        if runtime == "hermes":
            lists[runtime] = model_menu.Listing(HERMES_CONFIGURED_MODELS, "the release's Hermes models", recorded=True)
            continue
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
    """Which CLI runs a model when several non-native harnesses offer it, or no list has a typed name."""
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


def _ask_agy_effort(
    role_label: str,
    ways: Sequence[_Way],
    *,
    default_model: str = "",
    input_func: Callable[[str], str],
    print_func: Callable[[str], None],
) -> _Way:
    """Delay-select the effort level for an Antigravity (`agy`) model whose levels are encoded in the model id."""
    ordered = sorted(
        ways,
        key=lambda w: (LEVEL_ORDER.index(w.level) if w.level in LEVEL_ORDER else len(LEVEL_ORDER), w.level),
    )
    default_level = next((w.level for w in ordered if w.model == default_model), "")
    if not default_level:
        default_level = next((lvl for lvl in ("medium", "high") if any(w.level == lvl for w in ordered)),
                             ordered[0].level)
    field = Field(
        name="effort",
        kind=KIND_SINGLE,
        title=f"{role_label} effort",
        choices=tuple(Choice(w.level, w.level) for w in ordered),
        default=default_level,
        allow_custom=False,
    )
    chosen_level = terminal_select.select_one(field, interactive=True, input_func=input_func, print_func=print_func)
    return next(w for w in ordered if w.level == chosen_level)


def _typed_name(title: str, runtimes: Sequence[str], offered: Sequence[Row], refuse: Callable[[str, str], str] | None,
                default_runtime: str, input_func: Callable[[str], str],
                print_func: Callable[[str], None]) -> str | None:
    """A name the person types: the maker's native CLI if it lists it, else the sole CLI that lists it, else the way
    is asked. A refused name is asked for again; Enter goes back to the list (None)."""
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
        own = OWN_CLI.get(maker_of(listed[0] if listed else "", name))
        if listed and own in listed:
            runtime = own
        else:
            ways = listed or list(runtimes)
            ways.sort(key=lambda r: (r != own, (r != "hermes") if not own else False,
                                       r != default_runtime))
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
    tier0, tier1, ambiguous, agy_levels, headings = _plan_rows(tuple(by_runtime.items()), first=lead)
    own_rows = [Choice(row_value(runtime, ""), HERMES_OWN) for runtime in own_default]
    for row in own_rows:
        headings[row.value] = maker_of(*split_value(row.value))
    ordered = [*tier0, *own_rows, *tier1]
    if not default and default_runtime in own_default:  # Enter keeps it, so it is on the first screen too
        ordered.sort(key=lambda choice: choice.value != row_value(default_runtime, ""))
    choices = tuple(ordered)

    labels = {choice.value: choice.display for choice in choices}
    if current is None:
        kept = row_value(default_runtime, "")
        keep_label = f"Name no model: {_cli_name(default_runtime)}'s own default"
    elif held:
        kept = row_value(*current)
        if kept in agy_levels:
            held_way = next((w for w in agy_levels[kept] if w.model == held), _way(current[0], Choice(held)))
            kept_name = _label(held_way, held_way.name, include_way=True, include_level=True)
        else:
            kept_name = labels.get(kept) or _label(_way(current[0], Choice(held)), "", include_way=True)
        keep_label = f"Keep the current one ({kept_name})"
    else:
        kept = row_value(current[0], "")
        keep_label = f"Name no model: {_cli_name(current[0])}'s own default"

    if not default and default_runtime in own_default and kept == row_value(default_runtime, ""):
        default = kept  # its own row is what Enter takes, and is marked so

    # If the default/recommended runtime was collapsed into its maker's native CLI (e.g. claude-sdk -> claude),
    # keep `default` and `mark` aligned only for a new role (`current is None`); otherwise Enter keeps it.
    choice_values = {choice.value for choice in choices}
    if default and default not in choice_values:
        if current is None:
            native = OWN_CLI.get(maker_of(*split_value(default)))
            if native and row_value(native, wanted) in choice_values:
                default = row_value(native, wanted)
            else:
                fallback = next((c.value for c in choices if split_value(c.value)[0] == default_runtime), "")
                if fallback:
                    default = fallback
        else:
            default = ""
    if mark and mark not in choice_values:
        if current is None:
            native = OWN_CLI.get(maker_of(*split_value(mark)))
            if native and row_value(native, recommended) in choice_values:
                mark = row_value(native, recommended)
        else:
            mark = ""

    width, _screen_rows = model_menu._screen_size()
    said = model_menu.run_memory().setdefault("said", set())
    notes = [*_source_lines(found, unverified_because=unverified_because), model_menu.left_out_line(free, other)]
    for note in notes:
        if note and note not in said:
            said.add(note)
            for line in textwrap.wrap(f"({note})", width - 2):
                print_func(f"  {line}")
    if unverified_because == runtime_catalog.SAID_ONCE:
        print_func("  (recorded)")  # every list is marked, so none passes for the account's own (SYRD-250)

    role_label = label or role
    title = f"{role_label} model"

    def not_retired(value: str) -> str:  # a name no row matches is told it is retired, and what replaced it
        problem = _retired(runtimes, value)
        if problem:
            raise ValueError(problem)
        return value

    used_custom = [False]

    def custom_entry(ask_input: Callable[[str], str], say: Callable[[str], None]) -> str | None:
        result = _typed_name(title, runtimes, offered, refuse, default_runtime, ask_input, say)
        if result is not None:
            used_custom[0] = True
        return result

    # Allow typing a concrete leveled agy model id (e.g. `gemini-4-neon-low`) directly at the list without asking effort.
    exact_prefix = "exact:"
    exact_values: dict[str, str] = {}
    for ways in agy_levels.values():
        for way in ways:
            exact_values[way.model.casefold()] = f"{exact_prefix}{row_value(way.runtime, way.model)}"

    # Distinguish `k` (keep current) from picking a collapsed family row whose primary value equals `kept`
    # (e.g. an agy role on `gemini-4-neon-medium` choosing the `Gemini Neon` row to switch to `high`).
    keep_token = f"keep:{kept}"
    field = Field(name="model", kind=KIND_SINGLE, title=title, choices=choices, default=default or None,
                  allow_custom=True, required=False, validate=not_retired)
    menu = model_menu.Menu(
        "", mark, row_value(*current) if held else "", back_label,
        heading=lambda choice: headings.get(choice.value) or maker_of(*split_value(choice.value)),
        model_of=lambda choice: split_value(choice.value)[1],
        kept=keep_token, keep_label=keep_label,
        custom=custom_entry,
        exact_values=exact_values or None,
    )
    picked = model_menu.ask(
        field, choices, menu, interactive=interactive, input_func=input_func, print_func=print_func)
    if picked == keep_token:
        return split_value(kept)
    if picked.startswith(exact_prefix):
        return split_value(picked[len(exact_prefix):])
    if not used_custom[0]:
        if picked in agy_levels:
            ways = agy_levels[picked]
            preferred = wanted if default_runtime == "agy" and wanted else (
                held if current and current[0] == "agy" else "")
            if interactive:
                chosen_way = _ask_agy_effort(
                    role_label, ways, default_model=preferred, input_func=input_func, print_func=print_func)
                return chosen_way.runtime, chosen_way.model
            chosen_way = next((w for w in ways if w.model == preferred), ways[0])
            return chosen_way.runtime, chosen_way.model
        if picked in ambiguous:
            ways = ambiguous[picked]
            if interactive:
                chosen_runtime = _ask_way(
                    labels.get(picked, split_value(picked)[1]), True, [w.runtime for w in ways], title,
                    input_func=input_func, print_func=print_func)
                chosen_way = next(w for w in ways if w.runtime == chosen_runtime)
                return chosen_way.runtime, chosen_way.model
            return ways[0].runtime, ways[0].model
    return split_value(picked)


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
