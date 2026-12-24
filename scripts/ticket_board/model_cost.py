"""What a ticket used and what that costs us, kept apart (SYRD-1102).

A ticket's use is never zero because it was free. Only its cost to us can be, and then as a stated fact with its reason.
What is not known is None, and a ticket with one unknown part has no figure at all.

Three measures, by what runs out:

* a plan: percentage points of its weekly allowance. agy reports what is left of it, so a round is the difference of two
  readings. Claude reports none, so a round's tokens are rated at Anthropic's list prices by kind, and each rated dollar
  counts for a fixed part of the week (`CLAUDE_POINTS_PER_USD`).
* the included API credits: the same rated dollars, which is how the credits are drawn down.
* a free model: its tokens, weighted by kind and never in dollars.

`ERRORS` is how far each measure may be off. A comparison holds only if it holds at both ends of every error that does
not cancel, so inside one plan the Claude estimate's error plays no part, and between two plans it does.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping, NamedTuple

CREDITS, FREE = "credits", "free"
CLAUDE_PLAN, AGY_GEMINI, AGY_CLAUDE = "plan:claude", "plan:agy-gemini", "plan:agy-claude"
WAYS = {CLAUDE_PLAN: "the Claude plan", AGY_GEMINI: "the agy plan's Gemini allowance", AGY_CLAUDE: "the agy plan's Claude allowance",
        CREDITS: "the included API credits", FREE: "free OpenRouter models"}
#: Why a way of paying costs us nothing. A way that is not here is paid for with a plan.
COSTS_NOTHING = {CREDITS: "the monthly API credits are included and expire", FREE: "OpenRouter does not charge for a :free model"}

#: Anthropic's list prices in dollars per million tokens: input, 5-minute cache write, 1-hour cache write, cache read, output.
#: platform.claude.com/docs/en/about-claude/pricing, read 2026-12-24. A model that is not here has no rate, not a zero.
_RATES: dict[str, tuple[float, float, float, float, float]] = {
    "claude-fable-5-2": (8, 10, 16, 0.20, 40),
    "claude-opus-5-6": (4, 5, 8, 0.20, 20),
    "claude-opus-5-5": (4, 5, 8, 0.20, 20),
    "claude-opus-5": (5, 6.25, 10, 0.50, 25),
    "claude-sonnet-5-6": (2, 2.50, 4, 0.10, 10),
    "claude-sonnet-5-5": (2, 2.50, 4, 0.10, 10),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4-5": (1, 1.25, 2, 0.10, 5),
}
#: A request whose whole prompt is longer than this many tokens has its own prices.
_LONG_PROMPT = {"claude-haiku-5-5": (100_000, (0.50, 0.625, 1, 0.05, 2.50))}

#: What one rated dollar takes of a Claude plan's week, in percentage points. Anthropic publishes no figure: 0.105 is one
#: week of a Max 5x plan at about $950, the most that syrd's own transcripts had used when it hit the weekly limit
#: (October to December 2026: $397 to $965; the lower ones had use the board cannot see). The other plans are Anthropic's multiples.
CLAUDE_POINTS_PER_USD = {"default_claude_pro": 0.525, "default_claude_max_5x": 0.105, "default_claude_max_20x": 0.02625}
_UNKNOWN_PLAN_POINTS = 0.105

#: The parts a ticket's figure is kept in, and how far each may be off, as a share of itself.
CLAUDE, CLAUDE_UNKNOWN_PLAN, AGY = "claude", "claude, plan not known", "agy"
ERRORS = {CLAUDE: 0.5, CLAUDE_UNKNOWN_PLAN: 0.9, AGY: 0.1}
#: Tokens of two model families are not counted alike.
TOKEN_ERROR = 0.15
#: What a token of each kind weighs in a free model's use: input, cached input, cache write, output.
_WEIGHTS = (1.0, 0.1, 1.25, 5.0)

Parts = Mapping[str, float]


class Used(NamedTuple):
    """One round, or a whole ticket. Each figure is in parts that share an error, or None where it is not known."""

    points: dict[str, float] | None  # of a weekly allowance; the credits' rated dollars on the same scale
    tokens: dict[str, float] | None  # weighted, by model family
    costs_us: dict[str, float] | None  # points of plans only; {} is a stated zero


UNKNOWN = Used(None, None, None)


def error_of(part: str) -> float:
    return ERRORS.get(part, TOKEN_ERROR)


def way_of(runtime: str, model: str) -> str:
    """How a combination is paid for, or '' for one whose use the board cannot measure: such a one is never tried."""
    runtime, low = (runtime or "").strip().lower(), (model or "").strip().lower()
    if runtime == "claude":
        return CLAUDE_PLAN
    if runtime == "claude-sdk":
        return CREDITS
    if runtime == "agy":
        return AGY_CLAUDE if any(name in low for name in ("claude", "opus", "sonnet")) else AGY_GEMINI
    if runtime == "hermes" and low.endswith(":free"):
        return FREE
    return ""


def _rate_name(model: str) -> str:
    return re.sub(r"-\d{8}$", "", (model or "").strip().lower().removesuffix("[1m]"))


def has_rate(model: str) -> bool:
    return _rate_name(model) in _RATES


def rated_usd(model: str, usage: Mapping[str, Any]) -> float | None:
    """One answer's tokens at the list price of the model that gave it; None where there is no such price."""
    name = _rate_name(model)
    rates = _RATES.get(name)
    if rates is None or usage.get("speed") not in (None, "", "standard"):  # fast answers have prices of their own
        return None
    inp, cached, written, out = (int(usage.get(key) or 0) for key in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
    limit, long_rates = _LONG_PROMPT.get(name, (None, rates))
    if limit is not None and inp + cached + written > limit:
        rates = long_rates
    kinds = usage.get("cache_creation")
    hour = min(written, int(kinds.get("ephemeral_1h_input_tokens") or 0)) if isinstance(kinds, Mapping) else 0
    return (inp * rates[0] + (written - hour) * rates[1] + hour * rates[2] + cached * rates[3] + out * rates[4]) * 1e-6


def claude_plan(home: Path | None = None) -> str:
    """The rate-limit tier Claude Code recorded for the signed-in account, or ''."""
    try:
        account = json.loads(((home or Path.home()) / ".claude.json").read_text(encoding="utf-8")).get("oauthAccount")
        return str(account.get("organizationRateLimitTier") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def used(one: Mapping[str, Any], *, plan: str) -> Used:
    """One round of a role on a ticket, as ticket_board.model_try_facts() gives it."""
    if one["partial"]:
        return UNKNOWN
    runtime = one["runtime"]
    way = way_of(runtime, one["counted_model"] or one["model"])
    kinds = [one[key] for key in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens")]
    tokens = None
    if all(count is not None for count in kinds):
        if runtime == "codex":  # its input count has the cached part in it
            kinds[0] = max(0, kinds[0] - kinds[1])
        tokens = {f"tokens:{one['family'] or runtime}": sum(count * weight for count, weight in zip(kinds, _WEIGHTS))}
    if way in (CLAUDE_PLAN, CREDITS):
        known = plan in CLAUDE_POINTS_PER_USD
        points = None if one["rated_usd"] is None else {
            CLAUDE if known else CLAUDE_UNKNOWN_PLAN: one["rated_usd"] * CLAUDE_POINTS_PER_USD.get(plan, _UNKNOWN_PLAN_POINTS)}
    elif way in (AGY_GEMINI, AGY_CLAUDE):
        points = None if one["allowance_points"] is None else {AGY: one["allowance_points"]}
    else:
        points = None
    return Used(points, tokens, {} if way in COSTS_NOTHING else points)


def together(rounds: list[Used]) -> Used:
    """A whole ticket: each figure only if every round has it."""
    figures = []
    for number in range(3):
        total: dict[str, float] | None = {}
        for one in rounds:
            if one[number] is None:
                total = None
                break
            for part, amount in one[number].items():
                total[part] = total.get(part, 0.0) + amount
        figures.append(total if rounds else None)
    return Used(*figures)
