#!/usr/bin/env python3
"""Where the option lists come from, and how fresh each one is.

The choices an operator is shown have to come from somewhere nameable. Before
SYRD-115 they came from three different places at once: a runtime was a tuple
declared twice (`SUPPORTED_CONFIG_CLI_NAMES` and `workflow_config.RUNTIMES`), a
model was whatever string somebody typed, and an effort level was a free-form
field rendered four different ways. Only one runtime could enumerate anything:
`agy models`. Claude and Codex enumerate nothing, and Hermes enumerates only
into its own interactive picker.

So this module says, per runtime, three things:

* **what can be asked** -- models, effort levels;
* **where the answer came from** -- a live command, or the recorded table below;
* **how much to trust it** -- `Catalog.provenance`, which is shown to the
  operator rather than implied.

Two honesty rules hold here, and they are the reason this is data rather than
code scattered through prompts.

**A recorded catalog is a record, not a claim about the vendor.** Vendor model
names drift; the launcher already says so of its install commands ("These
strings WILL drift as vendors change their installers, and that is the accepted
trade"). Everything in `RECORDED_MODELS` is sourced below, one line per entry,
from something in this repository. Nothing here was invented to fill the list
out, and the custom entry exists for exactly the case this table is wrong.

**Empty is a legitimate answer.** Hermes has no recorded models because this
repository has never held one: it authenticates by handing the terminal to
`hermes model`, its own picker. An empty catalog offers the custom path and says
why, which is honest; inventing plausible identifiers would not be.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from .prompt_schema import Choice

#: Bumped when the recorded tables below change, so a project can record which
#: version of this data it was configured against.
CATALOG_VERSION = 8

#: When the recorded tables were last checked against the repository. A date an
#: operator can compare against, in the shape the launcher already uses for
#: vendor strings it knows will drift.
CATALOG_RECORDED = "2026-12-28"

PROVENANCE_RECORDED = "recorded"
#: The `unverified_because` of a caller that has already said, once, why its recorded lists are not checked against
#: the account: each list is then marked "recorded" and no more, instead of repeating the sentence for every role's
#: model question (SYRD-783). It is never shown as a reason.
SAID_ONCE = "said once for this run"
PROVENANCE_LIVE = "live"
PROVENANCE_EMPTY = "none recorded"


@dataclass(frozen=True)
class Catalog:
    """Options, and where they came from."""

    choices: tuple[Choice, ...]
    provenance: str
    detail: str = ""

    @property
    def enumerable(self) -> bool:
        """Whether this list came from the account that will use it.

        Only a live list can be checked against; a recorded one is a starting
        point that has never been shown to this account. Nothing may be refused
        on the strength of a table (SYRD-250).
        """
        return self.provenance == PROVENANCE_LIVE

    @property
    def note(self) -> str:
        """One line an operator can read before choosing from this list."""
        if self.provenance == PROVENANCE_LIVE:
            return f"listed by {self.detail} in this account"
        if self.provenance == PROVENANCE_EMPTY:
            return self.detail
        if self.detail == SAID_ONCE:
            # Still marked: a recorded choice is never presented as the account's own (SYRD-250).
            return PROVENANCE_RECORDED
        return (
            f"UNVERIFIED: recorded {CATALOG_RECORDED} (catalog v{CATALOG_VERSION}) and not "
            f"checked against this account; {self.detail}"
        ).rstrip("; ")


#: The runtimes a role can be given. The set is `SUPPORTED_CONFIG_CLI_NAMES`;
#: the descriptions are what the launcher already does with each one, so an
#: operator choosing a runtime is told what choosing it means.
RUNTIMES: tuple[Choice, ...] = (
    Choice("claude", "Claude Code", "takes an --effort flag"),
    Choice("claude-sdk", "Claude Agent SDK", "API-key-only pane runtime for monthly API credits; takes an --effort flag"),
    Choice("claude-glm", "Claude Code on GLM", "Claude Code on the GLM endpoint the role declares; takes an --effort flag"),
    Choice("codex", "Codex", "takes model_reasoning_effort as config"),
    Choice("agy", "Antigravity", "can list its own models; takes no effort level"),
    Choice("hermes", "Hermes", "chooses its model in its own picker"),
    Choice("copilot", "GitHub Copilot CLI", "takes --reasoning-effort where its installed --help lists the level"),
)

#: Models this repository has actually been configured with, per runtime.
#:
#: Sources, one per entry, all in-tree:
#:   codex/agy -- `config/team-launcher/pgu.json`, the bundled launcher
#:     configuration: gpt-5.6-sol (main), gpt-5.5 (app, ops),
#:     gemini-3.7-flash-high (inspector).
#:   claude -- claude-opus-5-6, first and so the default a Claude role is
#:     offered and given (`default_model`): the User's decision on SYRD-1042
#:     (2026-12-22, after putting syrd's Claude roles on Opus 5.6 and its agy
#:     implementers on Gemini Neon Medium: "please change the defaults in
#:     switchyard new to reflect that and the neon medium change as well").
#:   claude -- claude-opus-5-5, the previous default (SYRD-778, SYRD-886):
#:     kept as an explicit choice, not retired.
#:   claude -- claude-opus-5, which that bundled config named until SYRD-886:
#:     kept as an explicit choice, never a default.
#:   claude -- claude-haiku-5-5, Router's default (`router_setup.ROUTER_DEFAULT_MODEL`):
#:     the User's decision on SYRD-779, and what syrd's own Router runs
#:     (`.switchyard/provision/syrd.json`, effort high).
#:   claude -- claude-sonnet-5-6, the Detective's default
#:     (`detective_setup.DETECTIVE_DEFAULT_MODEL`): the User's design of 2026-12-27
#:     (SYRD-1231), a mid-size model.
#:   agy -- gemini-4-neon-medium, first and so the default an agy role is
#:     offered and given (`default_model`): the User's decision on SYRD-1042
#:     (2026-12-22, "please change the defaults in switchyard new to reflect
#:     that and the neon medium change as well"), listed by `agy models` on
#:     2026-12-22 as `gemini-4-neon-medium` ("Gemini Neon (Medium)").
#:   agy -- `tests/team_launcher_test_helpers.py`'s agy catalog, the shape
#:     `agy models` returns: gemini-3.7-flash-high (previous default, kept as
#:     an explicit choice), gemini-3.7-pro.
#:   agy -- gemini-4-neon-low, a new Researcher's default
#:     (`research_stage.RESEARCHER_DEFAULT_MODEL`): the User's decision on
#:     SYRD-1034 (2026-12-21, "thinking researcher should be neon low"), listed
#:     by `agy models` on 2026-12-21 beside -medium, -high and -xhigh.
#:   agy -- gemini-helium-high, an explicit choice replacing the retired Gemini
#:     Hydrogen family: the User on 2026-12-20/21 ("hydrogen has been superceded
#:     by helium", "hydrogen is being superceded by helium so it should be
#:     retired"), listed by `agy models` on 2026-12-21 as `gemini-helium-{low,
#:     medium,high,xhigh}` (no `4-` in Helium's id).
#:   hermes -- nothing. See the module docstring.
#:   copilot -- the built-in catalog `copilot help config` printed on 1.0.101
#:     (tests/fixtures/copilot-1.0.101/help-config.txt), first entries only. It is
#:     what that version knows, not what an account may use, and stays UNVERIFIED.
#:
#: This is a fallback. Where a runtime can enumerate its own models, that is
#: asked first and this is what answers when it cannot be reached.
RECORDED_MODELS: dict[str, tuple[Choice, ...]] = {
    "claude": (
        Choice("claude-opus-5-6", "Opus 5.6", "the default for a Claude role"),
        Choice("claude-fable-5-2", "Fable 5.2"),
        Choice("claude-sonnet-5-6", "Sonnet 5.6", "the Detective's default"),
        Choice("claude-haiku-5-5", "Haiku 5.5", "Router's default"),
    ),
    "claude-sdk": (
        Choice("claude-opus-5-6", "Opus 5.6"),
        Choice("claude-fable-5-2", "Fable 5.2"),
        Choice("claude-sonnet-5-6", "Sonnet 5.6"),
        Choice("claude-haiku-5-5", "Haiku 5.5"),
    ),
    # docs.z.ai's Claude Code page, read 2026-12-23 (SYRD-1081).
    "claude-glm": (
        Choice("glm-5.4", "GLM-5.4", "z.ai's id; another seller's may differ"),
        Choice("glm-5.3-flash", "GLM-5.3-Flash"),
    ),
    "codex": (
        Choice("gpt-6.1-sol", "GPT-6.1-Sol", "the default for a Codex role"),
        Choice("gpt-6.3-astra", "GPT-6.3-Astra"),
        Choice("gpt-6.1-terra", "GPT-6.1 Terra"),
        Choice("gpt-6-luna", "GPT-6-Luna"),
    ),
    "agy": (
        Choice("gemini-4-neon-medium", "Gemini Neon (Medium)", "the default for an agy role"),
        Choice("gemini-4-neon-low", "Gemini Neon (Low)", "a new Researcher's default"),
        Choice("gemini-4-neon-high", "Gemini Neon (High)"),
        Choice("gemini-4-neon-xhigh", "Gemini Neon (XHigh)"),
        Choice("gemini-4-carbon-medium", "Gemini Carbon (Medium)"),
        Choice("gemini-4-carbon-low", "Gemini Carbon (Low)"),
        Choice("gemini-4-carbon-high", "Gemini Carbon (High)"),
        Choice("gemini-helium-high", "Gemini Helium (High)", "explicit choice, replacing retired Gemini Hydrogen"),
        Choice("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
        Choice("gemini-helium-medium", "Gemini Helium (Medium)"),
        Choice("gemini-helium-low", "Gemini Helium (Low)"),
        Choice("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
        Choice("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    ),
    "hermes": (),
    "copilot": (
        Choice("claude-sonnet-5.5", "Claude Sonnet 5.5", "first in copilot 1.0.101's built-in catalog"),
        Choice("claude-opus-5.5", "Claude Opus 5.5"),
        Choice("gpt-5.6-sol", "GPT-5.6 Sol"),
        Choice("gpt-5.5", "GPT-5.5"),
        Choice("gemini-3.7-flash", "Gemini 3.7 Flash"),
    ),
}

#: Effort levels, per runtime, and what rendering each runtime gives them.
#:
#: `agy` is absent on purpose rather than empty: `EFFORT_STYLE_BY_CLI["agy"]` is
#: None, so an effort level is dropped before it reaches the command line. A
#: question whose answer is discarded should not be asked, which is why the
#: schema skips this field for a runtime that is not in this table.
#:
#: `high` is the level every role in `config/team-launcher/pgu.json` uses and is
#: therefore the default. `medium` and `low` are offered as the adjacent levels;
#: a runtime that names its levels differently is reached through the custom
#: entry, which is why that entry is always available here.
RECORDED_EFFORT: dict[str, tuple[Choice, ...]] = {
    "claude": (
        Choice("high", "high", "rendered as --effort high"),
        Choice("medium", "medium"),
        Choice("low", "low"),
    ),
    "claude-sdk": (
        Choice("high", "high", "rendered as --effort high"),
        Choice("medium", "medium"),
        Choice("low", "low"),
    ),
    "claude-glm": (
        Choice("high", "high", "rendered as --effort high"),
        Choice("max", "max"),
        Choice("low", "low"),
    ),
    "codex": (
        Choice("high", "high", 'rendered as -c model_reasoning_effort="high"'),
        Choice("medium", "medium"),
        Choice("low", "low"),
    ),
    "hermes": (
        Choice("high", "high", "set as agent.reasoning_effort in its Hermes home"),
        Choice("medium", "medium"),
        Choice("low", "low"),
    ),
    # Copilot 1.0.101's --help lists none, minimal, low, medium, high, xhigh and
    # max. The launcher passes a level only when the installed copilot lists it,
    # and says so when it does not (scripts/copilot_runtime.effort_args).
    "copilot": (
        Choice("high", "high", "rendered as --reasoning-effort high when the installed copilot lists it"),
        Choice("medium", "medium"),
        Choice("low", "low"),
    ),
}

#: How a runtime lists its own models, where it can. Only `agy` can: the
#: launcher already parses this exact output to suggest a replacement model
#: after a validation failure.
LIVE_MODEL_COMMANDS: dict[str, tuple[str, ...]] = {
    "agy": ("agy", "models"),
}


#: Models retired outright on a runtime: retired -> replacement (SYRD-1034).
#:
#: Unlike a retired default below (`claude-opus-5`, which stays selectable when chosen explicitly), a retired model
#: is superseded outright: new configuration refuses it and names its replacement, and `switchyard upgrade` moves
#: every role still configured with it -- even when chosen explicitly or at a current catalog version.
#: The User, 2026-12-20/21: "hydrogen has been superceded by helium", "hydrogen is being superceded by helium so it
#: should be retired".
RETIRED_MODELS: dict[str, dict[str, str]] = {
    "agy": {
        "gemini-4-hydrogen-low": "gemini-helium-low",
        "gemini-4-hydrogen-medium": "gemini-helium-medium",
        "gemini-4-hydrogen-high": "gemini-helium-high",
        "gemini-4-hydrogen-xhigh": "gemini-helium-xhigh",
    },
}

#: Models Switchyard moves roles off on `switchyard upgrade`, per runtime: retired -> replacement.
#:
#: Includes both retired defaults (Opus 5: stale default only, still selectable explicitly; SYRD-886) and models
#: retired outright (`RETIRED_MODELS`: moved even when chosen explicitly, refused in new configuration; SYRD-1034).
#: `switchyard upgrade` moves roles via `role_model_selection.retired_default_moves`, and a Claude role's session
#: running a retired default while configured with its replacement is no drift (`role_model_selection.role_model_drift`):
#: it takes the replacement at its next ordinary restart.
RETIRED_DEFAULT_MODELS: dict[str, dict[str, str]] = {
    "claude": {"claude-opus-5": "claude-opus-5-6"},
    **{runtime: dict(models) for runtime, models in RETIRED_MODELS.items()},
}

#: The catalog version from which each retired DEFAULT (never a model retired outright in `RETIRED_MODELS`) was no
#: longer the default. A tenant whose project artifact records this version or later chose it explicitly, so an
#: upgrade leaves it alone. `claude-opus-5` stopped being Claude's default at v2, when SYRD-778 put Opus 5.5 first.
RETIRED_DEFAULT_SINCE_CATALOG: dict[str, int] = {"claude-opus-5": 2}


def retired_model_replacement(runtime: str, model: str) -> str:
    """What replaces `model` on `runtime` when it is retired outright (never selectable, always moved on upgrade), else ""."""
    return RETIRED_MODELS.get(runtime, {}).get(model.strip(), "")


def retired_model_refusal(runtime: str, model: str) -> str:
    """Why `model` on `runtime` is refused in new configuration, naming its replacement, or "" when not retired outright."""
    cleaned = model.strip()
    replacement = retired_model_replacement(runtime, cleaned)
    if not replacement:
        return ""
    return f"{cleaned} is retired on {runtime}; use {replacement} instead"


def retired_default_replacement(runtime: str, model: str) -> str:
    """What replaces `model` on `runtime` when an upgrade moves roles off it (retired default or retired model), else ""."""
    return RETIRED_DEFAULT_MODELS.get(runtime, {}).get(model.strip(), "")


#: Models that were previously the target of `RETIRED_DEFAULT_MODELS` before a newer default took over (SYRD-1042).
#: Used only to honour older `retired_default_moved` records that did not store `"to"` (written by SYRD-886 when
#: `claude-opus-5` moved to `claude-opus-5-5`).
PRIOR_RETIRED_DEFAULT_TARGETS: dict[str, tuple[str, ...]] = {
    "claude": ("claude-opus-5-5",),
}


def default_model(runtime: str) -> str:
    """The model a new role on `runtime` is configured with when nobody names one, or "" for the runtime's own.

    Claude's (`claude-opus-5-6`) is its first recorded model, the one `switchyard new` offers first, so `add-role`
    and `new` cannot disagree (SYRD-886, SYRD-1042). Every other runtime is left to choose its own in `add-role`:
    `add-role` does not query a live account catalog, so writing a vendor slug for `agy` would fail the launch gate
    on an account that does not list it.
    """
    recorded = RECORDED_MODELS.get(runtime, ()) if runtime in ("claude", "claude-glm") else ()
    return recorded[0].value if recorded else ""


def picker_default_model(runtime: str) -> str:
    """The model `switchyard new`'s picker offers first when present in the catalog, or "" for catalog order.

    Covers both Claude (`claude-opus-5-6`) and agy (`gemini-4-neon-medium`) (SYRD-1042). In a live catalog
    (`agy models`), the picker promotes this model only when the account actually lists it, falling back to the
    account's first listed model otherwise.
    """
    recorded = RECORDED_MODELS.get(runtime, ()) if runtime in ("claude", "claude-glm", "codex", "agy") else ()
    return recorded[0].value if recorded else ""


def runtime_takes_effort(runtime: str) -> bool:
    """Whether an effort level means anything to this runtime."""
    return runtime in RECORDED_EFFORT


def parse_model_ids(stdout: str) -> tuple[str, ...]:
    """The first token of each non-empty line, in order, without repeats.

    The same reading `_model_failure_suggestion` already applies to `agy
    models`: a catalog line begins with the identifier and continues with prose
    nobody should have to retype.
    """
    seen: dict[str, None] = {}
    for line in stdout.splitlines():
        token = line.strip().split()[:1]
        if token:
            seen.setdefault(token[0], None)
    return tuple(seen)


def recorded_catalog_note(account: str) -> str:
    """The one line `switchyard new` says before its first model question while `account` does not exist yet: where
    its lists come from, and that each choice is checked against the account once it exists (SYRD-783)."""
    return (f"switchyard: model lists come from Switchyard's recorded catalog (v{CATALOG_VERSION}, {CATALOG_RECORDED}); "
            f"{account} does not exist yet, so each choice is confirmed against it after the account is created")


def model_catalog(
    runtime: str,
    *,
    configured: str = "",
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    owner_args: Sequence[str] = (),
    #: Why the live list could not be read, in the caller's own words, when the
    #: caller knows something this module cannot. `switchyard new` chooses
    #: models BEFORE it creates the owner account, and "run this on a host that
    #: can reach the runtime" is a wrong and unhelpful thing to tell somebody
    #: whose host is fine and whose account does not exist yet (SYRD-250 DAT).
    unverified_because: str = "",
) -> Catalog:
    """The models to offer for `runtime`, and where the list came from.

    Live first where a runtime can enumerate, because a recorded table is out of
    date the moment a vendor ships. A live list that cannot be obtained -- no
    runner, a non-zero exit, nothing parseable -- falls back to the recorded
    table rather than to nothing, so an offline host still chooses from a list
    instead of from memory.
    """
    command = LIVE_MODEL_COMMANDS.get(runtime)
    if command and runner is not None:
        argv = [*owner_args, *command]
        try:
            proc = runner(argv, capture_output=True, text=True, check=False)
        except OSError:
            proc = None
        if proc is not None and getattr(proc, "returncode", 1) == 0:
            ids = parse_model_ids(str(getattr(proc, "stdout", "") or ""))
            if ids:
                return Catalog(
                    tuple(Choice(value) for value in ids),
                    PROVENANCE_LIVE,
                    detail=" ".join(command),
                )
    recorded = RECORDED_MODELS.get(runtime, ())
    if not recorded:
        return Catalog(
            (),
            PROVENANCE_EMPTY,
            detail=(
                f"switchyard has no recorded models for {runtime}; it chooses its model in "
                f"its own picker, so name one here only if you know it"
            ),
        )
    if unverified_because:
        detail = unverified_because
    else:
        detail = "run this on a host that can reach the runtime to list its own" if command else ""
    return Catalog(recorded, PROVENANCE_RECORDED, detail=detail)


def owner_model_catalog(
    runtime: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    owner_args: Sequence[str] = (),
) -> Catalog | None:
    """The list `runtime` itself produced in the owner's account, or None.

    None means "this account has not told us anything", which covers a runtime
    that cannot enumerate at all, a runner that was not supplied, and a call
    that failed or returned nothing parseable. It is deliberately not the same
    value as an empty list: a recorded table describes a vendor, not an
    account, and nothing here may be used to contradict a configured model.

    One call answers for every role on that runtime, so callers read it once
    per CLI. It costs one `agy models`: no prompt, no token, no capability
    probe -- the difference between this and the probe SYRD-246 removed.
    """
    if runtime not in LIVE_MODEL_COMMANDS:
        return None
    found = model_catalog(runtime, runner=runner, owner_args=owner_args)
    return found if found.enumerable else None


def model_absent_from(catalog: Catalog | None, model: str) -> Catalog | None:
    """`catalog`, when it exists and does not contain `model`; else None.

    Returns the catalog rather than a bool so the caller can say what the
    account does offer without asking twice. Nothing is substituted for the
    missing value: `test2`'s audit role was configured for a slug its owner
    does not list, and picking a replacement here would be the silent rewrite
    SYRD-250 forbids -- the value may well be right and the account simply not
    set up yet.
    """
    wanted = str(model or "").strip()
    if catalog is None or not wanted:
        return None
    if any(choice.value == wanted for choice in catalog.choices):
        return None
    return catalog


#: Codex keeps, per model, the effort levels it accepts in the account's own
#: model cache; reading it is a local file read, no request (SYRD-534). Pinned
#: to the owner's home, which the owner prefix sets as HOME: the caller's
#: CODEX_HOME passes through that prefix and would read the caller's cache.
CODEX_MODEL_CACHE_READ = ("sh", "-c", 'cat -- "$HOME/.codex/models_cache.json"')


def codex_model_efforts(cache_text: str, model: str) -> tuple[str, ...] | None:
    """The effort levels Codex's model cache lists for `model`, or None when it says nothing about it."""
    try:
        document = json.loads(cache_text)
    except ValueError:
        return None
    models = document.get("models") if isinstance(document, dict) else None
    if not isinstance(models, list):
        return None
    for entry in models:
        if isinstance(entry, dict) and entry.get("slug") == model:
            levels = entry.get("supported_reasoning_levels")
            if not isinstance(levels, list):
                return None
            found = tuple(
                str(level.get("effort")) for level in levels if isinstance(level, dict) and level.get("effort")
            )
            return found or None
    return None


def owner_effort_catalog(
    runtime: str,
    model: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    owner_args: Sequence[str] = (),
) -> Catalog:
    """The effort levels `runtime` accepts for `model`, as the owner's account knows them.

    Codex: the levels its own model cache lists for that model, read in the
    owner's account. Anything else, or Codex when the cache says nothing about
    the model: the recorded levels, with where they came from.
    """
    if runtime == "codex" and model and runner is not None:
        try:
            proc = runner([*owner_args, *CODEX_MODEL_CACHE_READ], capture_output=True, text=True, check=False)
        except OSError:
            proc = None
        if proc is not None and getattr(proc, "returncode", 1) == 0:
            levels = codex_model_efforts(str(getattr(proc, "stdout", "") or ""), model)
            if levels:
                return Catalog(
                    tuple(Choice(level) for level in levels),
                    PROVENANCE_LIVE,
                    detail=f"the levels the owner's Codex model cache lists for {model}",
                )
    recorded = effort_catalog(runtime)
    if runtime == "codex" and recorded.choices:
        return Catalog(recorded.choices, recorded.provenance,
                       detail=f"switchyard's recorded levels; the owner's Codex model cache says nothing about {model or 'this model'}")
    return recorded


def effort_catalog(runtime: str) -> Catalog:
    """The effort levels to offer for `runtime`."""
    recorded = RECORDED_EFFORT.get(runtime, ())
    if not recorded:
        return Catalog((), PROVENANCE_EMPTY, detail=f"{runtime} does not take an effort level")
    return Catalog(recorded, PROVENANCE_RECORDED)
