#!/usr/bin/env python3
"""SYRD-1102, SYRD-1262: the rules that find the cheapest setting, on invented tickets.

Every figure here is made up, so the right answer is known. The last part plays whole projects through the rules and says
how many tickets they took to settle.
"""

from __future__ import annotations

import math
import os
import random
import sys
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board import model_choice as mc, model_cost as cost, model_outcomes  # noqa: E402
from scripts.ticket_board.model_choice import Level, Offer, Setting  # noqa: E402
import fixture_processes  # noqa: E402

CHECKS = 0
NOW = 1_800_000_000.0
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-6", "opus": "claude-opus-5-6"}
PLAN, CREDITS, FREE, GEMINI = cost.CLAUDE_PLAN, cost.CREDITS, cost.FREE, cost.AGY_GEMINI


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def on(model: str, effort: str, runtime: str = "claude") -> Setting:
    return Setting(runtime, MODELS.get(model, model), effort)


def ladder(runtime: str = "claude") -> list[Setting]:
    return [on(model, effort, runtime) for model in MODELS for effort in mc.EFFORTS]


def offer(normal: Setting, ceiling: Setting, *, from_normal: bool = False) -> Offer:
    return mc.within("claude", ladder(normal.runtime), normal=normal, ceiling=ceiling, from_normal=from_normal)


LOW, MEDIUM, HIGH = on("haiku", "low"), on("haiku", "medium"), on("haiku", "high")
LEVEL_1 = {PLAN: offer(HIGH, on("sonnet", "high"))}
FREE_A, FREE_B = Setting("hermes", "nvidia/nemotron-4:free"), Setting("hermes", "openai/gpt-oss-2:free")
FREE_OFFER = {FREE: Offer(FREE_A, (FREE_A, FREE_B))}


def used(setting: Setting, amount: float | None, audit: float = 0.0) -> cost.Used:
    """`amount` is points of a plan's week, or tokens of a free model."""
    if amount is None:
        return cost.UNKNOWN
    if setting.way == FREE:
        return cost.Used(None, {f"tokens:{setting.model}": amount}, {"claude": audit} if audit else {})
    part = "agy" if setting.runtime == "agy" else "claude"
    points = {part: amount}
    if audit:
        points["claude"] = points.get("claude", 0.0) + audit
    costs = ({"claude": audit} if audit else {}) if setting.way in cost.COSTS_NOTHING else points
    return cost.Used(points, {"tokens:claude": amount * 1e6}, costs)


def tickets(setting: Setting, amounts, *, rounds=1, sent_back=0, seconds=3600.0, ago: float = 0.0, audit: float = 0.0,
            auditors=("opus",), guarded: bool = False, ways=(PLAN, CREDITS, FREE, GEMINI)) -> list[dict]:
    pick = lambda value, n: value[n % len(value)] if isinstance(value, (list, tuple)) else value  # noqa: E731
    return [{"id": f"{setting.key}-{ago}-{n}", "setting": setting, "auditors": list(auditors), "guarded": guarded, "ways": ways,
             "decided_at": NOW - ago * mc.DAY - 7200 - n, "done_at": NOW - ago * mc.DAY - n, "rounds": pick(rounds, n),
             "sent_back": pick(sent_back, n), "seconds": pick(seconds, n), "used": used(setting, amount, audit)}
            for n, amount in enumerate(amounts)]


def around(middle: float, number: int = 12) -> list[float]:
    return [middle * (0.8 + 0.4 * (n * 7 % number) / number) for n in range(number)]


def settled(outcomes: list[dict], offers=None, state=None, failures=()) -> tuple[Level, list[dict]]:
    level = Level(outcomes, offers or LEVEL_1, state, NOW, failures)
    changes = level.settle()
    for change in changes:
        check(change["from"] and change["to"] and change["why"], change)
    check(all(isinstance(v, (str, dict)) for part in ("best", "before") for v in level.state()[part].values()), level.state())
    return level, changes


def what_is_offered() -> None:
    first = LEVEL_1[PLAN].settings
    check(first[0] == LOW and first[-1] == on("sonnet", "high"), ("from the lowest to the next level's normal setting", first))
    check(on("sonnet", "xhigh") not in first and not any("opus" in s.model for s in first), first)
    check(all(s.effort in ("low", "medium", "high", "xhigh") for s in first), "never max")
    second = offer(on("sonnet", "high"), on("opus", "high")).settings
    check(second[0] == LOW and second[-1] == on("opus", "high"), second)
    third = offer(on("opus", "high"), on("opus", "high"), from_normal=True).settings
    check(third == (on("opus", "high"),), ("level 3: neither below nor above its normal setting", third))
    guarded = offer(HIGH, on("sonnet", "high"), from_normal=True).settings
    check(guarded[0] == HIGH and guarded[-1] == on("sonnet", "high") and MEDIUM not in guarded, guarded)
    for wrong in ("claude-fable-5-2", "gpt-6-luna", "claude-haiku-5-5-20260101-x"):
        check(mc.rank("claude", wrong, "high") is None or "haiku" in wrong, wrong)
    check(mc.rank("claude", MODELS["opus"], "max") is None, "max has no place")
    check(mc.rank("agy:gemini", "gemini-4-carbon-high", "") is None and mc.rank("agy:gemini", "gemini-4-neon-xhigh", "") == (1, 3), "agy")


def the_share() -> None:
    level = Level([], LEVEL_1, None, NOW)
    dice = random.Random(1)
    drawn = [mc.start(level, [PLAN], draw=dice.random()) for _ in range(4000)]
    tries = sum(tried for _setting, tried in drawn)
    check(700 < tries < 900, ("one in five", tries))
    check(all((setting == HIGH) != tried for setting, tried in drawn), "the others start with the normal setting")
    check(mc.start(level, [PLAN], draw=0.09, one_in=10)[1] and not mc.start(level, [PLAN], draw=0.11, one_in=10)[1], "another share")
    part = lambda **more: [(one["setting"], round(one["share"], 9)) for one in level.shares([PLAN], **more) if one["share"]]  # noqa: E731
    check(part() == [(MEDIUM, .1), (on("haiku", "xhigh"), .1)], ("the smallest share each, within one in five", part()))
    check(part(one_in=10) == [(MEDIUM, .1)] and part(one_in=20) == [(MEDIUM, .05)] and len(part(one_in=2)) == 5, "--one-in bounds them all")
    check([mc.start(level, [PLAN], draw=draw)[0] for draw in (0.0, 0.099, 0.101, 0.199, 0.2, 0.999)]
          == [MEDIUM, MEDIUM, on("haiku", "xhigh"), on("haiku", "xhigh"), HIGH, HIGH], "one draw says which")
    check(mc.start(level, [CREDITS], draw=0.0) is None, "a role that can pay in none of the ways has nothing here")


SONNET = on("sonnet", "high")
LEVEL_2 = {PLAN: offer(SONNET, on("opus", "high"))}


def cheaper_models_first() -> None:
    order = lambda outcomes=(), offers=LEVEL_2, state=None, ways=(PLAN,), **more: [  # noqa: E731
        one[0] for one in Level(outcomes, offers, state, NOW, **more).order(list(ways))]
    first = [on("haiku", "xhigh"), HIGH]
    check(order()[:3] == [*first, on("sonnet", "medium")], ("its strongest first, then the present model's own steps", order()))
    check(order()[-1] == LOW and set(order()) == set(LEVEL_2[PLAN].settings) - {SONNET}, "each of the rest in the order of its distance")
    begun = tickets(on("sonnet", "medium"), around(8.0, 5)) + tickets(SONNET, around(9.0))
    check(order(begun)[:3] == [*first, on("sonnet", "medium")], "also before an effort step that has begun")
    check(order(offers=LEVEL_1)[0] == MEDIUM, "no model is below this level's: the steps, as before")
    opus = on("opus", "high")
    third = {PLAN: offer(opus, opus)}
    check(order(offers=third)[:4] == [on("sonnet", "xhigh"), SONNET, *first], "the nearest model first")
    # One that nothing speaks for so far lets the others go first.
    dear = tickets(on("haiku", "xhigh"), around(9.5, 5)) + tickets(SONNET, around(9.0))
    check(order(dear)[0] == HIGH and order(dear).index(on("haiku", "xhigh")) > order(dear).index(on("opus", "high")), order(dear))
    # And one whose work does not hold up takes its lower efforts with it.
    bad = tickets(on("haiku", "xhigh"), around(4.0, 5), rounds=[4, 5]) + tickets(SONNET, around(9.0))
    check(not any("haiku" in one.model for one in order(bad)), order(bad))
    # What was replaced is still the first to be tried again.
    was = {"best": {PLAN: HIGH.key}, "before": {PLAN: {"key": SONNET.key, "at": NOW - 3600}}}
    check(order(state=was)[0] == SONNET, "the old one")
    # agy has the effort in the model's name.
    agy = {GEMINI: mc.within("agy:gemini", [Setting("agy", f"gemini-4-{one}") for one in ("helium-low", "helium-high", "neon-low", "neon-medium")],
                             normal=Setting("agy", "gemini-4-neon-low"), ceiling=Setting("agy", "gemini-4-neon-medium"), from_normal=False)}
    check(order(offers=agy, ways=(GEMINI,)) == [Setting("agy", f"gemini-4-{one}") for one in ("helium-high", "neon-medium", "helium-low")], order(offers=agy, ways=(GEMINI,)))
    check([mc.tier(one) for one in (MODELS["sonnet"], "claude-sonnet-5-5-high", "gemini-4-neon-low", "gpt-6.1-sol", "z-ai/glm-5.4")]
          == ["sonnet", "sonnet", "neon", "sol", "z-ai/glm-5.4"], "a model by its name, whatever its version, CLI and effort")


def a_share_grows() -> None:
    small, base = on("haiku", "xhigh"), tickets(SONNET, around(9.0), ago=20, sent_back=[0, 0, 0, 0, 0, 1], rounds=[1, 1, 1, 3])
    share = lambda outcomes, failures=(), one_in=5, setting=small: next((  # noqa: E731
        (round(one["share"], 9), one["step"], one["why"]) for one in Level([*base, *outcomes], LEVEL_2, None, NOW, failures).shares([PLAN], one_in=one_in)
        if one["setting"] == setting), None)
    good = lambda number, **more: tickets(small, around(4.0, 12)[:number], **more)  # noqa: E731
    for number, expected in ((0, .1), (2, .1), (3, .25), (5, .25), (6, .5), (9, .5)):
        check(share(good(number))[0] == expected, (number, share(good(number))))
    check("held up and used no more than claude-sonnet-5-6 high on claude" in share(good(6))[2] and "3 good ones are needed" in share([])[2], "and why")
    check(share(good(3), one_in=50)[0] == .25 and share(good(2), one_in=50)[0] == .02, "beyond --one-in once it is earned, not before")
    # What it has earned is the room for all: the others wait.
    level = Level([*base, *good(3)], LEVEL_2, None, NOW)
    parts = {one["setting"]: one["share"] for one in level.shares([PLAN])}
    check(math.isclose(sum(parts.values()), .25) and parts[HIGH] == 0, parts)
    check("waits its turn" in next(one["why"] for one in level.shares([PLAN]) if one["setting"] == HIGH), "and it is said")
    two = Level([*base, *good(6), *tickets(HIGH, around(3.0, 6))], LEVEL_2, None, NOW).shares([PLAN])
    check(math.isclose(sum(one["share"] for one in two), .5), "never more than half the tickets")
    check(mc.start(level, [PLAN], draw=.24) == (small, True) and mc.start(level, [PLAN], draw=.26) == (SONNET, False), "the draw follows")
    # It holds up and costs no more, or it stays where it is.
    for name, outcomes in (("dearer", tickets(small, [7.0, 13.0, 8.0, 12.0, 9.0, 10.0])), ("more rounds", good(8, rounds=[1, 3, 2, 2])),
                           ("what it used is not known", tickets(small, [None] * 8)), ("another auditor", good(8, auditors=("sonnet",)))):
        check(share(outcomes)[1] == 0 and share(outcomes)[0] <= .1, (name, share(outcomes)))
    check(share(tickets(small, [4.0, 4.0, 4.0, None, None, None, None]))[0] == .25, "only known ones count towards more")
    # After bad ones it begins anew, at once, and grows by its later tickets.
    at = lambda days, number, **more: good(number, ago=days, **more)  # noqa: E731
    check(share(at(9, 8) + at(5, 1, rounds=3))[0] == .5, "one bad ticket among good ones")
    for bad in ({"rounds": 3}, {"sent_back": 1}):
        check(share(at(9, 8) + at(5, 2, **bad))[:2] == (.1, 0), (bad, share(at(9, 8) + at(5, 2, **bad))))
        check("bad" in share(at(9, 8) + at(5, 2, **bad))[2], "and it says so")
        check(share(at(9, 8) + at(5, 2, **bad) + at(1, 3))[0] == .25, "and grows again, from the start")
    # A ticket done again from the start is one such failure by itself; two end it.
    once = [(small, NOW - 5 * mc.DAY)]
    check(share(at(9, 8), once)[:2] == (.1, 0) and "done again from the start" in share(at(9, 8), once)[2], share(at(9, 8), once))
    check(share(at(9, 8) + at(1, 6), once)[0] == .5, "its tickets since then count")
    check(share(at(9, 8), once * 2) is None, "the second time it is dropped")
    level = Level([*base, *at(9, 8)], LEVEL_2, None, NOW, once * 2)
    check(level.turn(small, SONNET, "points").startswith("dropped: its work had to be done again"), level.turn(small, SONNET, "points"))
    check(HIGH not in [one[0] for one in level.order([PLAN])], "and less effort of the same model with it")
    check(share(at(9, 8), [(small, NOW - 91 * mc.DAY)] * 2)[0] == .5, "not for ever")
    check(share(at(9, 8), [(on("haiku", "xhigh", "claude-sdk"), NOW - 5 * mc.DAY)] * 2) is None, "the same model, whoever paid")
    check(share(at(9, 8), [(HIGH, NOW - 5 * mc.DAY)] * 2)[0] == .5, "but not another setting")


def done_again_twice() -> None:
    """A setting that won its level loses it for two such tickets, without waiting for ten."""
    small = on("haiku", "xhigh")
    won = {"best": {PLAN: small.key}, "before": {PLAN: {"key": SONNET.key, "at": NOW - 10 * mc.DAY}}}
    rows = tickets(small, around(4.0, 9)) + tickets(SONNET, around(9.0))
    check(not settled(rows, LEVEL_2, won, [(small, NOW - 3600)])[1], "once is not enough")
    level, changes = settled(rows, LEVEL_2, won, [(small, NOW - 3600), (small, NOW - 7200)])
    check([(c["from"], c["to"]) for c in changes] == [(small.key, SONNET.key)] and "done again" in changes[0]["why"], changes)
    again = Level(rows + tickets(small, around(1.0, 12)), LEVEL_2, level.state(), NOW, [(small, NOW - 3600), (small, NOW - 7200)])
    check(not again.settle() and again.chosen([PLAN]) == SONNET, "it does not win it back while that is known")
    check(not settled(rows, LEVEL_2, None, [(SONNET, NOW - 3600)] * 3)[1], "the level table's own setting has nothing to give way to")
    # The one before it is no better: the level table's.
    state = {"best": {PLAN: small.key}, "before": {PLAN: {"key": HIGH.key, "at": NOW - 10 * mc.DAY}}}
    _level, changes = settled(rows, LEVEL_2, state, [(one, NOW - 3600) for one in (small, small, HIGH, HIGH)])
    check([c["to"] for c in changes] == [SONNET.key], changes)
    # One that is only on trial is still tried after one such ticket, and no more after two.
    for times in (1, 2):
        level = Level(tickets(SONNET, around(9.0)), LEVEL_2, {}, NOW, [(small, NOW - 3600)] * times)
        check((small in [one["setting"] for one in level.shares([PLAN])]) is (times == 1), ("on trial", times))


def what_wins() -> None:
    _level, changes = settled(tickets(MEDIUM, around(1.0)) + tickets(HIGH, around(3.0)))
    check([(c["from"], c["to"]) for c in changes] == [(HIGH.key, MEDIUM.key)], changes)
    level = Level([], LEVEL_1, _level.state(), NOW)
    check(level.chosen([PLAN]) == MEDIUM and level.next_try([PLAN]) == HIGH, "the old one is the first to be tried again")
    for name, ones, twos in (
        ("nine tickets are too few", around(1.0, 9), around(3.0)), ("on either side", around(1.0), around(3.0, 9)),
        ("a small difference", [1.0 + n % 5 * 0.4 for n in range(12)], [1.1 + n % 5 * 0.4 for n in range(12)]),
        ("no spread, and nothing between them", [2.0] * 12, [2.0] * 12), ("all of them unknown", [None] * 12, around(3.0)),
    ):
        level, changes = settled(tickets(MEDIUM, ones) + tickets(HIGH, twos))
        check(not changes and level.chosen([PLAN]) == HIGH, (name, changes))
    _level, changes = settled(tickets(MEDIUM, around(1.0), rounds=[2, 3, 2]) + tickets(HIGH, around(3.0)))
    check(not changes, "cheaper, and clearly more rounds")
    _level, changes = settled(tickets(MEDIUM, around(1.0), sent_back=[1, 1, 0]) + tickets(HIGH, around(3.0)))
    check(not changes, "cheaper, and sent back after sign-off")
    # A higher one wins only with less use in all: its review and its rounds are in it.
    up = on("haiku", "xhigh")
    check(not settled(tickets(up, around(3.1), rounds=1) + tickets(HIGH, around(3.0), rounds=[1, 2]))[1], "fewer rounds, and no less use")
    check(settled(tickets(up, around(1.5)) + tickets(HIGH, around(3.0), rounds=[1, 2]))[1][0]["to"] == up.key, "a higher one that uses less")
    # Tickets of another kind, or another auditing model, are not set against these.
    check(not settled(tickets(MEDIUM, around(1.0), auditors=("sonnet",)) + tickets(HIGH, around(3.0)))[1], "another auditor")
    check(not settled(tickets(MEDIUM, around(1.0)) + tickets(HIGH, around(3.0), guarded=True))[1], "guarded tickets are other work")
    # A tie goes to fewer rounds, then to less time, once both had their turn.
    tie = lambda **more: settled(tickets(MEDIUM, [2.0] * 24, **more) + tickets(HIGH, [2.0] * 24, rounds=1, seconds=7200.0))[1]  # noqa: E731
    check([c["why"] for c in tie(seconds=around(3600.0))] == ["less time at the same cost"], "time")
    fewer = settled(tickets(MEDIUM, [2.0] * 24, seconds=9000.0) + tickets(HIGH, [2.0] * 24, rounds=[1, 2]))[1]
    check([c["why"] for c in fewer] == ["fewer rounds at the same cost"], ("rounds come before time", fewer))


def what_goes() -> None:
    old = {"best": {PLAN: MEDIUM.key}, "before": {PLAN: {"key": HIGH.key, "at": NOW - 60 * mc.DAY}}}
    good, bad = tickets(MEDIUM, around(1.0, 20), ago=30), tickets(MEDIUM, around(5.0, 30))
    level, changes = settled(good + tickets(HIGH, around(3.0), ago=5), state=old)
    check(not changes and level.chosen([PLAN]) == MEDIUM, "it holds")
    level, changes = settled(good + bad + tickets(HIGH, around(3.0), ago=5), state=old)
    check([c["to"] for c in changes] == [HIGH.key], ("recent tickets weigh more, and it uses more now", changes))
    level, changes = settled(good + tickets(MEDIUM, around(1.0, 20), rounds=[3, 4]) + tickets(HIGH, around(3.0, 20), ago=5), state=old)
    check([c["to"] for c in changes] == [HIGH.key] and "holds up less well" in changes[0]["why"], ("its work got worse", changes))
    fresh = {"best": {PLAN: MEDIUM.key}, "before": {PLAN: {"key": HIGH.key, "at": NOW - 3600}}}
    check(not settled(good + bad + tickets(HIGH, around(3.0), ago=5), state=fresh)[1], "a change stands for ten tickets")
    # A new version of the model begins with what the level table says.
    newer = {PLAN: mc.within("claude", [Setting("claude", s.model.replace("haiku-5-5", "haiku-5-6"), s.effort) for s in ladder()],
                             normal=Setting("claude", "claude-haiku-5-6", "high"), ceiling=on("sonnet", "high"), from_normal=False)}
    level, changes = settled(good, offers=newer, state=old)
    check(level.chosen([PLAN]).model == "claude-haiku-5-6" and level.chosen([PLAN]).effort == "high" and not changes, "a new version")
    check(level.state()["best"] == {} and level.next_try([PLAN]).model == "claude-haiku-5-6", level.state())
    # Clearly worse after a few: dropped, and with it the efforts beyond.
    level = Level(tickets(on("haiku", "xhigh"), around(30.0, 6)) + tickets(HIGH, around(3.0)), LEVEL_1, None, NOW)
    check(level.turn(on("haiku", "xhigh"), HIGH, "points") == "dropped: uses more", level.turn(on("haiku", "xhigh"), HIGH, "points"))
    check(level.next_try([PLAN]) != on("haiku", "xhigh"), "and not tried again")
    level = Level(tickets(MEDIUM, around(2.0, 8), rounds=[4, 5]) + tickets(HIGH, around(3.0)), LEVEL_1, None, NOW)
    check(level.turn(MEDIUM, HIGH, "points").startswith("dropped: more review rounds"), level.turn(MEDIUM, HIGH, "points"))
    check(level.next_try([PLAN]) not in (LOW, MEDIUM), "less effort than one whose work does not hold up is not tried")


def what_it_costs_us() -> None:
    credits = {CREDITS: offer(on("haiku", "high", "claude-sdk"), on("sonnet", "high", "claude-sdk"))}
    small, large = on("haiku", "high", "claude-sdk"), on("sonnet", "high", "claude-sdk")
    # Both cost us nothing, and the credits are drawn by use: the smaller one is chosen, whatever is free.
    level, changes = settled(tickets(large, around(4.0)) + tickets(small, around(1.0)), offers=credits)
    check(level.chosen([CREDITS]) == small and not changes, "free chooses no model")
    level, changes = settled(tickets(large, around(4.0)) + tickets(small, around(1.0)), offers=credits, state={"best": {CREDITS: large.key}})
    check([c["to"] for c in changes] == [small.key], ("and leaves the large one", changes))
    # Half the tokens at many times the rate is more credits.
    row = lambda tokens: {"input_tokens": tokens, "output_tokens": tokens // 10}  # noqa: E731
    check(cost.rated_usd(MODELS["opus"], row(10_000)) > 5 * cost.rated_usd(MODELS["haiku"], row(20_000)), "the rates")
    one = lambda setting, tokens: [cost.used({"partial": False, "runtime": "claude-sdk", "counted_model": setting.model, "model": setting.model,  # noqa: E731
                                              "family": "claude", "input_tokens": t, "cached_tokens": 0, "cache_write_tokens": 0,
                                              "output_tokens": t // 10, "rated_usd": cost.rated_usd(setting.model, row(int(t))),
                                              "allowance_points": None}, plan="default_claude_max_5x") for t in map(int, around(tokens))]
    big = on("sonnet", "low", "claude-sdk")
    rows = [{**t, "used": u} for setting, tokens in ((big, 10_000), (small, 20_000)) for t, u in zip(tickets(setting, around(1.0)), one(setting, tokens))]
    level, changes = settled(rows, offers=credits)
    check(not changes and level.versus(big, small, "points").worse == "uses more" and all(t["used"].costs_us == {} for t in rows), "fewer tokens, more credits")

    # Two free models: tokens by kind decide, and no dollar has a part in it.
    level, changes = settled(tickets(FREE_B, around(1e5)) + tickets(FREE_A, around(3e5)), offers=FREE_OFFER)
    check([(c["to"], c["measure"]) for c in changes] == [(FREE_B.key, "tokens")], changes)
    check(all(t["used"].points is None for t in tickets(FREE_A, [1.0])), "a free model has no points and no dollars")
    check(not settled(tickets(FREE_B, around(2.4e5)) + tickets(FREE_A, around(3e5)), offers=FREE_OFFER)[1],
          "a small difference between two families' tokens decides nothing")

    # The second step: what costs us least, free first, and the best that is not free is known beside it.
    both = {**LEVEL_1, **FREE_OFFER}
    rows = tickets(FREE_A, around(3e5), audit=0.5) + tickets(HIGH, around(3.0), audit=0.5)
    level, changes = settled(rows, offers=both)
    check(level.chosen([PLAN, FREE]) == FREE_A and level.best_not_free() == HIGH, (level.state(), changes))
    check(level.chosen([PLAN]) == HIGH and level.chosen([]) is None, "a role that has only the plan stays on it")
    rows = tickets(FREE_A, around(3e5), audit=0.5, rounds=[3, 4]) + tickets(HIGH, around(3.0), audit=0.5)
    check(settled(rows, offers=both)[0].chosen([PLAN, FREE]) == HIGH, "free, and often sent back")
    rows = tickets(FREE_A, [None] * 12) + tickets(HIGH, around(3.0))
    check(settled(rows, offers=both)[0].chosen([PLAN, FREE]) == HIGH, "what is not known is not free")
    check(settled(tickets(FREE_A, around(3e5, 9)) + tickets(HIGH, around(3.0)), offers=both)[0].chosen([PLAN, FREE]) == HIGH, "too few")
    # All free, all the same, and nothing to choose by.
    level, changes = settled(tickets(FREE_A, [2e5] * 12) + tickets(FREE_B, [2e5] * 12), offers=FREE_OFFER)
    check(not changes and level.versus(FREE_A, FREE_B, "costs_us") == mc.Verdict((12, 12)), "two real zeros are a tie, not a win")
    mixed = tickets(FREE_A, [None] * 12) + tickets(FREE_B, around(2e5))
    level, changes = settled(mixed, offers=FREE_OFFER)
    check(not changes and level.versus(FREE_A, FREE_B, "tokens").tickets == (0, 0), "unknown beside a real zero")
    level, changes = settled(tickets(FREE_A, [0.0] * 12) + tickets(FREE_B, [0.0] * 12), offers=FREE_OFFER)
    check(not changes, "nothing used at all divides by nothing")

    # The credits are used up: the way is not offered, and what was known of it is there when they are back.
    three = {**both, **credits}
    state = settled(tickets(small, around(1.0)) + tickets(HIGH, around(3.0)), offers=three)[0].state()
    level = Level([], three, state, NOW)
    check(level.chosen([PLAN, CREDITS]) == small and level.chosen([PLAN]) == HIGH, "used up, then back")
    # The same model is the same work, whoever pays.
    check(on("haiku", "high").quality == small.quality and on("haiku", "high") != small, "claude and claude-sdk")
    more = tickets(small, around(1.0, 5), rounds=[4, 5]) + tickets(HIGH, around(1.0, 5), rounds=[4, 5]) + tickets(MEDIUM, around(1.0, 12))
    check(mc._worse(Level(more, three, None, NOW)._quality[HIGH.quality], mc.recent(tickets(MEDIUM, around(1.0)), NOW), 10, 0.02), "judged together")

    # They run out in the middle of a ticket: what the plan then paid for costs us, and is no use of the credits.
    row = {"partial": False, "runtime": "claude-sdk", "counted_model": MODELS["haiku"], "model": MODELS["haiku"], "family": "claude", "input_tokens": 1,
           "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1, "rated_usd": 2.0, "allowance_points": None}
    halves = [cost.used({**row, **more}, plan="default_claude_max_5x") for more in ({}, {"runtime": "claude", "rated_usd": 3.0})]
    whole = cost.together(halves)
    check(math.isclose(whole.points["claude"], 0.525) and math.isclose(whole.costs_us["claude"], 0.315), ("both parts are used, one costs us", whole))
    broken = [{**t, "used": whole} for t in tickets(small, around(1.0))]
    level, changes = settled(broken + tickets(HIGH, around(3.0)), offers=three)
    check(level.chosen([PLAN, CREDITS]) == small and all(math.isfinite(v) for t in broken for v in t["used"].costs_us.values()), "and it is a figure like any other")

    # Between two plans the Claude estimate's error plays a part, inside one it does not.
    agy = Setting("agy", "gemini-4-helium-high")
    two = {**LEVEL_1, GEMINI: Offer(agy, (agy,))}
    check(not any("over" in c for c in settled(tickets(agy, around(2.0)) + tickets(HIGH, around(3.0)), offers=two)[1]), "within the error")
    check([c["over"] for c in settled(tickets(agy, around(0.5)) + tickets(HIGH, around(3.0)), offers=two)[1]] == [PLAN], "beyond it")


def what_a_way_keeps() -> None:
    """A way that won over another keeps that only for the setting it won with, and while its work holds up."""
    agy, newer = Setting("agy", "gemini-4-helium-high"), Setting("agy", "gemini-5-helium-high")
    offers = {**LEVEL_1, GEMINI: Offer(agy, (agy,)), **FREE_OFFER}
    plan = tickets(HIGH, around(3.0, 40), audit=0.2)
    for setting, amounts in ((FREE_A, around(3e5, 40)), (agy, around(0.3, 40))):
        way = setting.way
        won = {"cheaper": [[way, PLAN, setting.key]]}
        good = tickets(setting, amounts, audit=0.2)
        level, changes = settled(good + plan, offers=offers, state=won)
        check(not changes and level.chosen([PLAN, way]) == setting, (way, "it holds", changes))
        for bad, why in (({"rounds": [4, 5]}, "more review rounds"), ({"sent_back": 1}, "sent back more often after sign-off")):
            level, changes = settled(tickets(setting, amounts, audit=0.2, **bad) + plan, offers=offers, state=won)
            check([(c["way"], c["over"], c["from"], c["to"]) for c in changes] == [(PLAN, way, setting.key, HIGH.key)] and why in changes[0]["why"], (way, changes))
            check(level.chosen([PLAN, way]) == HIGH, (way, "given up"))
            check(level.chosen([way, PLAN]) == HIGH, (way, "also by a role whose own way it is"))
            again = Level(tickets(setting, amounts, audit=0.2, **bad) + plan, offers, level.state(), NOW)
            check(not again.settle() and again.next_try([PLAN, way]) != setting, (way, "once, and not tried again while that is known"))
        # It wins again with ten new tickets, not with the old ones.
        lost = {**again.state(), "lost": [[way, PLAN, NOW - 40 * mc.DAY]]}
        for ago, wins in ((50, False), (1, True)):
            level, changes = settled(tickets(setting, amounts, audit=0.2, ago=ago) + plan, offers=offers, state=lost)
            check((level.chosen([PLAN, way]) == setting) is wins, (way, ago, changes))
        level, _changes = settled(tickets(setting, amounts, audit=0.2, rounds=[4, 5])[:9] + plan, offers=offers, state=won)
        check(level.chosen([PLAN, way]) == setting, (way, "nine tickets are too few to give it up"))
        # It costs more now: the other one takes its place.
        dear = tickets(setting, amounts, audit=9.0)
        level, changes = settled(dear + plan, offers=offers, state=won)
        check(level.chosen([PLAN, way]) == HIGH and (way, PLAN) not in level.cheaper, (way, "undone by cost", changes))

    # A new version has won nothing yet, from the first ticket on, and wins like any other.
    won = {"cheaper": [[GEMINI, PLAN, agy.key]]}
    later = {**LEVEL_1, GEMINI: Offer(newer, (newer,))}
    check(Level([], offers, won, NOW).chosen([PLAN, GEMINI]) == agy, "the old version")
    check(Level([], later, won, NOW).chosen([PLAN, GEMINI]) == HIGH, "the new one before anything is settled")
    level, changes = settled(tickets(agy, around(0.3, 20)) + plan, offers=later, state=won)
    check(level.chosen([PLAN, GEMINI]) == HIGH and level.cheaper == {} and level.next_try([PLAN, GEMINI]) is not None, "and after")
    # The Director is told which took whose place, and what is started with until it has shown itself. Once.
    check([(c["way"], c["over"], c["from"], c["to"], c.get("open")) for c in changes] == [(PLAN, GEMINI, agy.key, HIGH.key, True)], changes)
    text = model_outcomes.notice(1, changes, tickets(agy, around(0.3, 20)) + plan)
    check(f"it no longer starts with {cost.WAYS[GEMINI]}, unless that is its own: claude-haiku-5-5 high on claude instead of gemini-4-helium-high on agy" in text
          and "Why: gemini-5-helium-high on agy took the place of gemini-4-helium-high on agy, which is not offered any more, and "
              "has yet to show on its own tickets that it is the better of the two" in text, text)
    again = Level(tickets(agy, around(0.3, 20)) + plan, later, level.state(), NOW)
    check(not again.settle(), "not on every pass")
    check(not settled(plan, offers={GEMINI: later[GEMINI]}, state=won)[1], "nothing to say where the other way is not offered")
    level, changes = settled(tickets(newer, around(0.3)) + plan, offers=later, state=level.state())
    check([c["over"] for c in changes] == [PLAN] and level.chosen([PLAN, GEMINI]) == newer, changes)
    # A new version of the one that lost: the winner stays, and the new one is tried against it.
    sonnet = on("sonnet", "high")
    level = Level([], {PLAN: Offer(sonnet, (sonnet,)), GEMINI: Offer(agy, (agy,))}, won, NOW)
    check(level.chosen([PLAN, GEMINI]) == agy and level.next_try([PLAN, GEMINI]) == sonnet, "the other one's new version")
    # A setting that comes back for the other's bad work has won nothing between the ways either.
    both = {**LEVEL_1, FREE: FREE_OFFER[FREE]}
    worse = {"best": {FREE: FREE_B.key}, "cheaper": [[FREE, PLAN, FREE_B.key]]}
    level, changes = settled(tickets(FREE_B, around(1e5, 40), rounds=[4, 5]) + tickets(FREE_A, around(3e5)), offers=both, state=worse)
    check([c["to"] for c in changes] == [FREE_A.key, HIGH.key] and level.cheaper == {} and level.chosen([PLAN, FREE]) == HIGH, (level.cheaper, changes))
    # The same model whoever pays: its rounds are no reason to pay with the other.
    small = on("haiku", "high", "claude-sdk")
    credits = {PLAN: Offer(HIGH, (HIGH,)), CREDITS: Offer(small, (small,))}
    level, changes = settled(tickets(small, around(1.0, 20), rounds=[4, 5]) + tickets(HIGH, around(1.0, 20)), offers=credits, state={"cheaper": [[CREDITS, PLAN, small.key]]})
    check(not changes and level.chosen([PLAN, CREDITS]) == small and not level.versus(small, HIGH, "costs_us").worse, changes)


def a_new_setting_earns_its_own_win() -> None:
    """Less use within a way is not less cost to us: what takes the winner's place starts nothing until its own tickets show it."""
    offers = {PLAN: Offer(HIGH, (MEDIUM, HIGH)), **FREE_OFFER}
    plan, first = tickets(HIGH, around(1.0, 20), audit=0.1), tickets(FREE_A, around(3e5, 20), audit=0.1)
    level, changes = settled(plan + first, offers=offers)
    check([c["over"] for c in changes] == [PLAN] and level.chosen([PLAN, FREE]) == FREE_A, ("the first one won", changes))
    won, other = level.state(), {"auditors": ("another",)}
    moved = [(FREE, FREE_A.key, FREE_B.key)]
    lapsed = moved + [(PLAN, FREE_A.key, HIGH.key)]
    said = lambda changes: [(c["way"], c["from"], c["to"]) for c in changes]  # noqa: E731
    elsewhere = tickets(FREE_A, around(3e5, 20), audit=0.1, **other) + tickets(FREE_B, around(1e5, 20), audit=2.0, **other)
    for name, more, counts, told, chosen in (
        ("no ticket like the plan's", elsewhere, (0, 0), lapsed, HIGH),
        ("Audit makes it dearer than the plan", tickets(FREE_B, around(1e5, 10), audit=1.2), (10, 20), lapsed, HIGH),
        ("nine tickets are too few", elsewhere + tickets(FREE_B, around(1e5, 9), audit=0.1), (9, 20), lapsed, HIGH),
        ("ten are enough, and the order is as it was", elsewhere + tickets(FREE_B, around(1e5, 10), audit=0.1), (10, 20), moved, FREE_B),
        ("clearly dearer: the plan has won, and that is the one thing told", tickets(FREE_B, around(1e5, 20), audit=4.0), (20, 20),
         moved + [(PLAN, FREE_B.key, HIGH.key)], HIGH),
        ("a small difference to the plan", tickets(FREE_B, around(1e5, 20), audit=1.05), (20, 20), lapsed, HIGH),
    ):
        level, changes = settled(plan + first + more, offers=offers, state=won)
        check(level.versus(FREE_B, HIGH, "costs_us").tickets == counts, (name, level.versus(FREE_B, HIGH, "costs_us")))
        check(level.best_of(FREE) == FREE_B and said(changes) == told, (name, changes))
        check(level.chosen([PLAN, FREE]) == chosen and mc.start(level, [PLAN, FREE], draw=1.0) == (chosen, False), (name, level.cheaper))
        check(level.cheaper.get((FREE, PLAN)) == (FREE_B.key if chosen == FREE_B else None), (name, level.cheaper))
        check(settled(plan + first + more, offers=offers)[0].chosen([PLAN, FREE]) in (chosen, FREE_A), (name, "from the same tickets alone"))
        again = Level(plan + first + more, offers, level.state(), NOW)
        check(not again.settle() and again.chosen([PLAN, FREE]) == chosen, (name, "and it stays so"))
    # A setting that takes another's place and, in the same pass, wins over a way that the old one had not: that is told,
    # though the win it takes over is not.
    agy = Setting("agy", "gemini-4-helium-high")
    third = {**offers, GEMINI: Offer(agy, (agy,))}
    rows = (plan + first + elsewhere + tickets(FREE_B, around(1e5, 10), audit=0.1) + tickets(agy, around(3.0, 20), audit=0.1))
    level, changes = settled(rows, offers=third, state=won)
    mine = [(c["from"], c["to"], c.get("over")) for c in changes if c["way"] == FREE]
    check(mine == [(FREE_A.key, FREE_B.key, None), (agy.key, FREE_B.key, GEMINI)], changes)
    check(f"Where a role can use both, {cost.WAYS[FREE]} now come before {cost.WAYS[GEMINI]}: openai/gpt-oss-2:free on hermes"
          in model_outcomes.notice(1, changes, rows), model_outcomes.notice(1, changes, rows))
    # Another setting is the normal one now, such as a new version put first among the fallbacks, and the winner is still
    # offered: its win is dropped all the same, and which took whose place is told, once.
    newest = Setting("hermes", "meta/llama-5:free")
    listed = {PLAN: offers[PLAN], FREE: Offer(newest, (newest, FREE_B, FREE_A))}
    quiet = lambda setting, amount: tickets(setting, around(amount, 20), audit=2.0, **other)  # noqa: E731
    for more, took, within in (
        ([], newest, []),
        # One that does better takes the new normal one's place in the same pass: what that says does not name the winner.
        (quiet(newest, 3e5) + quiet(FREE_B, 1e5), FREE_B, [(newest.key, FREE_B.key, None)]),
    ):
        level, changes = settled(plan + first + more, offers=listed, state=won)
        mine = [(c["from"], c["to"], c.get("over")) for c in changes]
        check(mine == within + [(FREE_A.key, HIGH.key, FREE)] and level.chosen([PLAN, FREE]) == HIGH and not level.cheaper, (changes, level.cheaper))
        text = model_outcomes.notice(1, changes, plan + first + more)
        check(f"Why: {took.said()} took the place of nvidia/nemotron-4:free on hermes and has yet to show on its own tickets" in text, text)
        check(not Level(plan + first + more, listed, level.state(), NOW).settle(), "once")
    # The Director is told what the others start with now, and why.
    level, changes = settled(plan + first + elsewhere, offers=offers, state=won)
    text = model_outcomes.notice(1, changes, plan + first + elsewhere)
    check("On free OpenRouter models: openai/gpt-oss-2:free on hermes instead of nvidia/nemotron-4:free on hermes" in text
          and "\nWhere a role can use both, it no longer starts with free OpenRouter models, unless that is its own: claude-haiku-5-5 high on claude instead of nvidia/nemotron-4:free" in text
          and "openai/gpt-oss-2:free on hermes has yet to show on its own tickets" in text, text)
    # It is tried, and wins like any other.
    check(level.next_try([PLAN, FREE]) in (FREE_B, MEDIUM), level.next_try([PLAN, FREE]))
    level, changes = settled(plan + first + elsewhere + tickets(FREE_B, around(1e5, 12), audit=0.1), offers=offers, state=level.state())
    check(said(changes) == [(FREE, HIGH.key, FREE_B.key)] and level.chosen([PLAN, FREE]) == FREE_B, changes)
    # A way that is not offered just now, such as used-up credits, keeps what it had, and is not named as the one to use.
    small = on("haiku", "high", "claude-sdk")
    away = [[CREDITS, PLAN, small.key], [FREE, CREDITS, FREE_A.key], [FREE, PLAN, FREE_A.key]]
    level, changes = settled(plan + first + elsewhere, offers=offers, state={"cheaper": away})
    check(said(changes) == lapsed and level.state()["cheaper"] == away[:1], (changes, level.state()))
    # The same for a win that was for the other one's bad work: the plan's new setting has to be the better one itself.
    bad = tickets(FREE_A, around(3e5, 20), audit=0.1, rounds=[4, 5])
    state = settled(plan + bad, offers=offers)[0].state()
    check(state["cheaper"] == [[PLAN, FREE, HIGH.key]], state)
    alone = tickets(HIGH, around(1.0, 20), **other)
    for more, chosen in ((tickets(MEDIUM, around(0.2, 20)), MEDIUM), (alone + tickets(MEDIUM, around(0.2, 20), **other), FREE_A)):
        level, changes = settled(plan + bad + more, offers=offers, state=state)
        check(level.best_of(PLAN) == MEDIUM and level.chosen([FREE, PLAN]) == chosen, (chosen, changes))


def bad_work_of_ones_own() -> None:
    """A role leaves its own provider for bad work too, not only one that had won before."""
    agy = Setting("agy", "gemini-4-helium-high")
    offers = {**LEVEL_1, GEMINI: Offer(agy, (agy,)), **FREE_OFFER}
    plan = tickets(HIGH, around(3.0, 40), audit=0.2)
    for setting, amounts in ((FREE_A, around(3e5, 40)), (agy, around(0.3, 40))):
        way = setting.way
        check(settled(tickets(setting, amounts) + plan, offers=offers)[0].chosen([way, PLAN]) == setting, (way, "good work"))
        rows = tickets(setting, amounts, audit=0.2, rounds=[4, 5]) + plan
        level, changes = settled(rows, offers=offers)
        check([(c["way"], c["over"]) for c in changes] == [(PLAN, way)] and level.chosen([way, PLAN]) == HIGH, (way, changes))
        check(level.lost == {(way, PLAN): NOW}, (way, "new tickets are needed to win", level.lost))
        check(not Level(rows, offers, level.state(), NOW).settle(), (way, "once"))
        level, changes = settled(tickets(setting, amounts[:9], rounds=[4, 5]) + plan, offers=offers)
        check(not changes and level.chosen([way, PLAN]) == setting, (way, "nine are too few"))
        # Each is worse in something: neither gives way, or they would take turns with every ticket.
        rows = tickets(setting, amounts, rounds=[4, 5]) + tickets(HIGH, around(3.0, 40), sent_back=1)
        for state in (None, {"cheaper": [[way, PLAN, setting.key]]}, {"cheaper": [[PLAN, way, HIGH.key]]}):
            level, changes = settled(rows, offers=offers, state=state)
            check(not changes and level.state()["cheaper"] == (state or {"cheaper": []})["cheaper"], (way, "both", changes))
    old = {"best": {PLAN: MEDIUM.key}, "before": {PLAN: {"key": HIGH.key, "at": NOW - 60 * mc.DAY}}}
    rows = tickets(MEDIUM, around(3.0, 20), rounds=[4, 5]) + tickets(HIGH, around(3.0, 20), sent_back=1)
    check(not settled(rows, state=old)[1], "nor within a way")


def only_alike_tickets() -> None:
    """Only tickets that both could have been given are compared: agy here takes small ones, and the rest are left to Claude."""
    agy = Setting("agy", "gemini-4-helium-high")
    offers = {**LEVEL_1, GEMINI: Offer(agy, (agy,))}
    few, many = (PLAN, GEMINI), (PLAN,)
    large = tickets(HIGH, around(9.0, 30), ways=many)
    check(not settled(tickets(agy, around(1.0, 20), ways=few) + large, offers=offers)[1], "nothing to compare with")
    check(not settled(tickets(agy, around(1.0, 20), ways=few) + large + tickets(HIGH, around(1.0), ways=few), offers=offers)[1], "alike, and no difference")
    check([c["over"] for c in settled(tickets(agy, around(0.2, 20), ways=few) + large + tickets(HIGH, around(1.0), ways=few), offers=offers)[1]] == [PLAN], "alike, and less")
    # Within a way too: once agy has the small tickets, Claude's own setting is left with the large ones.
    check(not settled(tickets(MEDIUM, around(1.0, 20), ways=few) + large, offers=offers)[1], "small ones against large ones")


def what_a_ticket_goes_on_with() -> None:
    check(mc.rework(LOW, HIGH, "claude") == HIGH and mc.rework(HIGH, HIGH, "claude") == HIGH, "at the normal setting")
    check(mc.rework(on("sonnet", "low"), HIGH, "claude") == on("sonnet", "low"), "or higher")
    check(mc.rework(FREE_A, HIGH, "claude") == HIGH, "one with no place in the table is not known to be higher")


def figures() -> None:
    """Measured use, stated zeros and unknowns are three things."""
    base = {"partial": False, "runtime": "claude", "counted_model": MODELS["haiku"], "model": MODELS["haiku"], "family": "claude",
            "input_tokens": 10, "cached_tokens": 20, "cache_write_tokens": 0, "output_tokens": 4, "rated_usd": 2.0, "allowance_points": None}
    plan = "default_claude_max_5x"
    check(cost.used(base, plan=plan) == cost.Used({"claude": 0.21}, {"tokens:claude": 32.0}, {"claude": 0.21}), cost.used(base, plan=plan))
    check(cost.used({**base, "runtime": "claude-sdk"}, plan=plan).costs_us == {}, "the credits cost us nothing, and it is said")
    check(cost.used({**base, "rated_usd": None}, plan=plan).points is None, "no price is not a zero")
    check(list(cost.used(base, plan="something new").points) == [cost.CLAUDE_UNKNOWN_PLAN], "an unknown plan has a wider error")
    check(cost.used({**base, "partial": True}, plan=plan) == cost.UNKNOWN, "a part is not the whole")
    check(cost.used({**base, "runtime": "agy", "model": "gemini-4-neon-low", "counted_model": "", "allowance_points": 1.5}, plan=plan).points == {"agy": 1.5}, "agy")
    check(cost.used({**base, "runtime": "codex", "input_tokens": 30}, plan=plan).tokens == {"tokens:claude": 32.0}, "codex counts the cached ones twice")
    known = cost.used(base, plan=plan)
    check(cost.together([known, known]).points == {"claude": 0.42} and cost.together([known, cost.UNKNOWN]) == cost.UNKNOWN, "a ticket")
    check(cost.together([]) == cost.UNKNOWN, "no round at all is not known")
    check(set(cost.COSTS_NOTHING) == {CREDITS, FREE} and all(cost.COSTS_NOTHING.values()), "each with its reason")
    for runtime, model in (("codex", "gpt-6-luna"), ("claude-glm", "glm-5.4"), ("copilot", ""), ("hermes", "openai/gpt-6")):
        check(cost.way_of(runtime, model) == "", (runtime, "is never tried"))
    check(cost.rated_usd("claude-opus-9", {"input_tokens": 1}) is None and cost.rated_usd(MODELS["opus"], {"input_tokens": 1, "speed": "fast"}) is None, "no rate")
    hour = {"input_tokens": 0, "cache_creation_input_tokens": 1_000_000, "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}, "output_tokens": 0}
    check(math.isclose(cost.rated_usd(MODELS["opus"], hour), 8.0) and math.isclose(cost.rated_usd(MODELS["haiku"], {"input_tokens": 200_000}), 0.1), "by kind, and by length")


# Whole projects.

WORK = {LOW: (1.0, .35), MEDIUM: (1.2, .8), HIGH: (2.5, .85), on("haiku", "xhigh"): (4, .86), on("sonnet", "low"): (4, .8),
        on("sonnet", "medium"): (6, .88), on("sonnet", "high"): (9, .9)}  # what a round uses, and how often it passes
FAILS = {LOW: (2, .15), MEDIUM: (3, .2), HIGH: (4, .3), on("haiku", "xhigh"): (4, .35), on("sonnet", "low"): (2, .85),
         on("sonnet", "medium"): (4, .88), on("sonnet", "high"): (7, .9)}
WORSE = {**WORK, MEDIUM: (3, .3)}
PROJECTS = {
    "less effort is enough": (WORK, None, MEDIUM), "a larger model needs less in all": (FAILS, None, on("sonnet", "low")),
    "the normal setting is right": ({**WORK, MEDIUM: (2.4, .5), LOW: (2.3, .3)}, None, HIGH),
    "the winner turns bad after 150": (WORK, (150, WORSE), HIGH),
}
SEEDS, LENGTH = 12, 300


def project(job: tuple[str, int]) -> tuple[str, bool, list[int], int, int]:
    name, seed = job
    truth, change, right = PROJECTS[name]
    dice, state, done, now, changed, tries, too_high = random.Random(seed), {}, [], NOW, [], 0, 0
    for number in range(LENGTH):
        now += mc.DAY / 5
        if change and number >= change[0]:
            truth = change[1]
        setting, tried = mc.start(Level(done, LEVEL_1, state, now), [PLAN], draw=dice.random())
        tries += tried
        too_high += setting not in truth
        uses, passes = truth[setting]
        rounds, amount = 0, 0.0
        while rounds < 6:
            rounds += 1
            amount += uses * dice.lognormvariate(0, .5) + dice.lognormvariate(0, .3)
            if dice.random() < passes:
                break
        done.append({"id": str(number), "setting": setting, "auditors": ["opus"], "guarded": False, "ways": (PLAN,), "decided_at": now, "done_at": now + 3600,
                     "rounds": rounds, "sent_back": int(dice.random() < .05), "seconds": 3600.0 * rounds, "used": used(setting, amount)})
        level = Level(done, LEVEL_1, state, now + 3600)
        if level.settle():
            changed.append(number + 1)
        state = level.state()
    return name, mc.setting_of(state["best"].get(PLAN, HIGH.key)) == right, changed, tries, too_high


# Complexity 2, with the model of the level below it: what it does well, what it does badly, and the latter where Audit has
# every second hopeless first attempt done again from the start on the level's own setting.
OWN = {on("sonnet", "low"): (5, .6), on("sonnet", "medium"): (8.7, .8), on("sonnet", "high"): (9, .9), on("sonnet", "xhigh"): (13, .91),
       on("opus", "low"): (12, .9), on("opus", "medium"): (16, .93), on("opus", "high"): (22, .95)}
GOOD_BELOW = {**OWN, **{on("haiku", effort): one for effort, one in zip(mc.EFFORTS, ((1, .35), (1.2, .6), (2.5, .85), (4, .87)))}}
BAD_BELOW = {**OWN, **{on("haiku", effort): one for effort, one in zip(mc.EFFORTS, ((1, .05), (1.2, .1), (2.5, .2), (4, .25)))}}
BELOW = {"a cheaper model that does well": (GOOD_BELOW, 0.0), "a cheaper model that does badly": (BAD_BELOW, 0.0),
         "the same, and Audit has half of its failures done again": (BAD_BELOW, 0.5)}
BELOW_LENGTH = 150


def below(job: tuple[str, int]) -> tuple[str, int | None, int | None, int, int]:
    """When it had half the tickets, when it had the level, how many it was given, and how many of those went badly."""
    name, seed = job
    truth, again = BELOW[name]
    dice, state, done, failures, now = random.Random(seed), {}, [], [], NOW
    half = won = None
    given = spoiled = 0
    for number in range(BELOW_LENGTH):
        now += mc.DAY / 5
        level = Level(done, LEVEL_2, state, now, failures)
        if half is None and number % 3 == 0 and any(one["share"] == .5 and "haiku" in one["setting"].model for one in level.shares([PLAN])):
            half = number
        setting, _tried = mc.start(level, [PLAN], draw=dice.random())
        cheap = "haiku" in setting.model
        uses, passes = truth[setting]
        rounds, amount, restarted = 0, 0.0, False
        while rounds < 6:
            rounds += 1
            amount += uses * dice.lognormvariate(0, .5) + dice.lognormvariate(0, .3)
            if dice.random() < passes:
                break
            if cheap and rounds == 1 and dice.random() < again:
                failures.append((setting, now))
                restarted, (uses, passes) = True, truth[SONNET]
        given += cheap
        spoiled += cheap and (restarted or rounds >= 3)
        done.append({"id": str(number), "setting": setting, "auditors": ["opus"], "guarded": False, "ways": (PLAN,), "decided_at": now - 60,
                     "done_at": now + 3600, "rounds": rounds, "sent_back": int(dice.random() < .05), "seconds": 3600.0 * rounds, "used": used(setting, amount)})
        level = Level(done, LEVEL_2, state, now + 3600, failures)
        level.settle()
        state = level.state()
        if won is None and "haiku" in state["best"].get(PLAN, ""):
            won = number + 1
    return name, half, won, given, spoiled


def a_model_from_below() -> None:
    found = defaultdict(list)
    with ProcessPoolExecutor(max(2, min(24, (os.cpu_count() or 4) // 2))) as pool:
        for name, *rest in pool.map(below, [(name, seed) for name in BELOW for seed in range(8)]):
            found[name].append(rest)
    middle = lambda values: sorted(values)[len(values) // 2]  # noqa: E731
    for name, runs in found.items():
        halves, wins, given, spoiled = zip(*runs)
        when = lambda values: f"{middle(values)} (last {max(values)})" if None not in values else f"in {sum(v is not None for v in values)} of {len(values)}"  # noqa: E731
        print(f"{name}: half the tickets after {when(halves)}, the level after {when(wins)}; of {BELOW_LENGTH} tickets it was given "
              f"{middle(given)} (most {max(given)}), and {middle(spoiled)} of them went badly (most {max(spoiled)})")
    good, bad, stopped = found.values()
    check(all(half is not None and won is not None for half, won, _given, _spoiled in good), ("half, then the level", good))
    check(middle([half for half, *_rest in good]) <= 60 and middle([run[1] for run in good]) <= 80, ("soon", good))
    check(not any(won for runs in (bad, stopped) for _half, won, _given, _spoiled in runs), ("never the level", bad, stopped))
    check(max(run[2] for run in bad) <= 25 and max(run[3] for run in bad) <= 15, ("few are spoiled", bad))
    check(middle([run[2] for run in stopped]) <= middle([run[2] for run in bad]) and max(run[3] for run in stopped) <= 8, ("fewer with a restart", stopped))


FREE_ONLY = {PLAN: Offer(HIGH, (HIGH,)), FREE: Offer(FREE_A, (FREE_A,))}
SMALL_ONLY = {PLAN: Offer(HIGH, (HIGH,)), GEMINI: Offer(Setting("agy", "gemini-4-helium-high"), (Setting("agy", "gemini-4-helium-high"),))}


def two_ways(job: tuple[str, int]) -> tuple[str, list[tuple[int, str]]]:
    """A project with two ways of paying: which way each change went to, and when."""
    name, seed = job
    dice, state, done, now, changed = random.Random(seed), {}, [], NOW, []
    offers = FREE_ONLY if name.startswith("free") else SMALL_ONLY
    for number in range(LENGTH):
        now += mc.DAY / 5
        small = dice.random() < .5
        among = offers if small or offers is FREE_ONLY else {PLAN: offers[PLAN]}  # agy takes small tickets only
        setting, _tried = mc.start(Level(done, offers, state, now), list(among), among=among, draw=dice.random())
        other = setting.way != PLAN
        amount = (1.0 if small or offers is FREE_ONLY else 10.0) * dice.lognormvariate(0, .4) * (.2 if other and "less" in name else 1.0)
        rounds = 1 + (dice.random() < .2) + (2 if other and offers is FREE_ONLY and number >= 150 else 0)
        done.append({"id": str(number), "setting": setting, "auditors": ["opus"], "guarded": False, "ways": tuple(among), "decided_at": now, "done_at": now + 3600,
                     "rounds": rounds, "sent_back": 0, "seconds": 3600.0, "used": used(setting, amount * (3e5 if setting.way == FREE else 1.0), .1)})
        level = Level(done, offers, state, now + 3600)
        changed += [(number + 1, change["way"]) for change in level.settle()]
        state = level.state()
    return name, changed


def projects_with_two_ways() -> None:
    ways = defaultdict(list)
    names = ("free, and its work turns bad after 150", "agy takes only small tickets, and needs as much", "agy takes only small tickets, and needs less")
    with ProcessPoolExecutor(max(2, min(24, (os.cpu_count() or 4) // 2))) as pool:
        for name, changed in pool.map(two_ways, [(name, seed) for name in names for seed in range(8)]):
            ways[name].append(changed)
    for name, runs in ways.items():
        print(f"{name}: {runs}")
    free, same, less = (ways[name] for name in names)
    # Three of the first five tickets of a good one can need another round by chance. At the smallest share it may then take
    # longer than the 150 tickets there are to make up for that: in one project of eight it never wins (SYRD-1262).
    won = [run for run in free if run]
    check(len(won) >= 7 and all([way for _n, way in run] == [FREE, PLAN] and run[0][0] < 150 < run[1][0] for run in won), ("won, then given up", free))
    check(not any(same), ("as much for the same ticket: no change", same))
    check(all([way for _n, way in run] == [GEMINI] for run in less), ("less for the same ticket: it wins", less))


def whole_projects() -> None:
    found = defaultdict(list)
    with ProcessPoolExecutor(max(2, min(24, (os.cpu_count() or 4) // 2))) as pool:
        for name, right, changed, tries, too_high in pool.map(project, [(name, seed) for name in PROJECTS for seed in range(SEEDS)]):
            found[name].append((right, changed, tries))
            check(too_high == 0 and 10 <= tries <= 90, (name, tries, too_high))  # fewer than one in five once the rest are dropped
    for name, runs in found.items():
        last = sorted(changed[-1] for _right, changed, _tries in runs if changed)
        print(f"{name}: right in {sum(right for right, _c, _t in runs)} of {SEEDS} projects of {LENGTH} tickets, "
              f"last change after {f'{last[0]} to {last[-1]} tickets (middle {last[len(last) // 2]})' if last else 'none'}; "
              f"changes {dict(Counter(len(changed) for _r, changed, _t in runs))}")
        # In a few the right setting has bad luck with its first tickets and is dropped (SYRD-1262: 20 of 24, before it 23).
        check(sum(right for right, _c, _t in runs) >= SEEDS - 2, (name, runs))
        check(all(len(changed) <= 4 for _r, changed, _t in runs), (name, "does not take turns", runs))
    check(not any(changed for _r, changed, _t in found["the normal setting is right"]), "no change where there is nothing to gain")


def main() -> int:
    for part in (what_is_offered, the_share, cheaper_models_first, a_share_grows, done_again_twice, what_wins, what_goes, what_it_costs_us, what_a_way_keeps, a_new_setting_earns_its_own_win, bad_work_of_ones_own, only_alike_tickets, what_a_ticket_goes_on_with, figures, a_model_from_below, projects_with_two_ways, whole_projects):
        part()
    print(f"model_choice_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
