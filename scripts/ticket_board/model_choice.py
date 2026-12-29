"""Which model and effort a complexity level starts with, found by trying (SYRD-1102): the rules, without a database.

A *setting* is a CLI, a model and an effort. An *offer* is what one way of paying (model_cost.WAYS) has for a level: the
normal setting, from the level table, and every setting that may be tried there. An *outcome* is one finished ticket.

`settle` decides after a ticket has finished, in two steps. First, within each way of paying, the setting that uses least
for the whole ticket, among those whose work holds up. What we pay plays no part in it. Then, between those, the one that
costs us least. `start` decides what a new ticket begins with: a setting on trial has a share of the tickets that starts
small and grows with its good tickets (SYRD-1262). A *failure* is a ticket whose work somebody had done again from the
start: two of them end a setting's trying, whatever its figures.

Every comparison is a difference. Nothing here divides by a cost, so a cost of zero is a number like any other.
"""

from __future__ import annotations

import random
from itertools import permutations, product
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

try:
    from . import model_cost
    from .review_comparison import ENOUGH
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import model_cost  # type: ignore[no-redef]
    from review_comparison import ENOUGH  # type: ignore[no-redef]

ONE_IN = 5
#: A difference counts when chance alone would show one like it less often than this. It is low because every finished
#: ticket is another look.
CHANCE = 0.01
#: A setting is dropped when it is worse by this chance, from this many tickets on.
DROP_CHANCE, DROP_FROM = 0.02, 4
#: What is in use gives way for its work alone only by this chance. It is looked at after every ticket: in 192 invented
#: projects with two ways of equal work, a role left its own one for this in 58 at 0.005 and in 25 at 0.002. Bad work was
#: found some ten tickets later.
OUT_CHANCE = 0.002
#: Work holds up less well from this many more review rounds, or returns after sign-off, a ticket.
GAPS = {"rounds": 0.3, "sent_back": 0.1}
#: A setting tried this often without being better has had its turn.
TURN = 2 * ENOUGH
#: The part of the tickets a setting on trial gets (SYRD-1262): at first, after STEPS[0] good tickets, and after STEPS[1].
#: Simulated in model_choice_test: with these a cheaper good model is found sooner than with one fixed share for all, and a
#: bad one gets no more tickets than the smallest share gives it.
SHARES = (0.10, 0.25, 0.50)
STEPS = (3, 6)
#: Bad tickets among the last this many that take a setting back to the smallest share, at once.
FALL_BACK, LOOK_BACK = 2, 3
#: A ticket is bad when it took this many more review rounds than what is in use takes on average, or came back after sign-off.
BAD_ROUNDS = 1.5
#: This many tickets done again from the start drop a setting at that level.
FAILURES = 2
#: The efforts of a cheaper model that are tried before the present model's own steps.
STRONG = ("high", "xhigh")
#: Two costs this close, as a share of the larger, are a tie, and rounds and time decide, once
#: both had their turn.
CLOSE = 0.05
#: A ticket counts half as much as one this many tickets, or days, after it. Older ones than KEEP_DAYS do not count.
HALF_TICKETS, HALF_DAYS, KEEP_DAYS = 15, 45, 90
#: The most tickets of a setting that are looked at.
MOST = 60
SHUFFLES = 999
NOT_RARE = DROP_CHANCE * (1 + SHUFFLES)
DAY = 86400.0
DONE_AGAIN = "its work had to be done again from the start, more than once"
WORSE_WORK = "the work of the other holds up less well"
EFFORTS = ("low", "medium", "high", "xhigh")  # `max` is never tried


class Setting(NamedTuple):
    runtime: str
    model: str
    effort: str = ""

    @property
    def way(self) -> str:
        return model_cost.way_of(self.runtime, self.model)

    @property
    def key(self) -> str:
        return "|".join(self)

    @property
    def quality(self) -> tuple[str, str, str]:
        """The same model does the same work whoever pays: claude-sdk on the credits and claude on the plan are one."""
        return "claude" if self.runtime == "claude-sdk" else self.runtime, self.model, self.effort

    @property
    def step(self) -> str:
        """The effort, which agy has in the model's name."""
        return self.model.rpartition("-")[2] if self.runtime == "agy" else self.effort

    @property
    def named(self) -> str:
        """The model without its effort, which agy has in the name."""
        return self.model.rpartition("-")[0] if self.runtime == "agy" else self.model

    def said(self) -> str:
        return f"{self.model}{'' if not self.effort or self.model.endswith('-' + self.effort) else ' ' + self.effort} on {self.runtime}"


def setting_of(key: str) -> Setting | None:
    parts = str(key or "").split("|")
    return Setting(*parts) if len(parts) == 3 and parts[0] and parts[1] else None


class Offer(NamedTuple):
    normal: Setting
    settings: tuple[Setting, ...]  # from the lowest to the highest, the normal one among them

    def place(self, setting: Setting) -> int:
        return self.settings.index(setting)


# What may be tried.

_TIERS = {"claude": ("haiku", "sonnet", "opus"), "agy:gemini": ("helium", "neon"), "agy:claude": ("sonnet", "opus")}
_NAMES = ("haiku", "sonnet", "opus", "fable", "helium", "neon", "luna", "terra", "sol")


def rank(kind: str, model: str, effort: str) -> tuple[int, int] | None:
    """Where a setting stands among its kind's, or None for a model that has no place there (Fable has none)."""
    low = model.lower()
    if kind.startswith("agy:"):
        effort = low.rpartition("-")[2]
    tier = next((n for n, name in enumerate(_TIERS.get(kind, ())) if f"-{name}-" in f"{low}-"), None)
    return None if tier is None or effort not in EFFORTS else (tier, EFFORTS.index(effort))


def tier(model: str) -> str:
    """Which model this is, whatever its version, its CLI or its effort: 'sonnet' of claude-sonnet-5-6 and of agy's
    claude-sonnet-5-5-high. One with no name we know is only itself."""
    parts = str(model or "").lower().split("-")
    return next((name for name in _NAMES if name in parts), "-".join(parts))


def within(kind: str, settings: Iterable[Setting], *, normal: Setting, ceiling: Setting, from_normal: bool) -> Offer | None:
    """The settings from the lowest, or from the normal one, up to the ceiling."""
    place = {one: rank(kind, one.model, one.effort) for one in (normal, ceiling, *settings)}
    if place[normal] is None or place[ceiling] is None:
        return None
    floor, top = place[normal], max(place[normal], place[ceiling])
    allowed = {one for one, at in place.items() if at is not None and at <= top and (at >= floor or not from_normal)}
    allowed -= {one for one in allowed if one != normal and place[one] == floor}  # another version of the normal one
    return Offer(normal, tuple(sorted(allowed, key=lambda one: (place[one], one))))


# Whether one setting is better than another.

def recent(outcomes: Iterable[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """The newest first, each with its weight."""
    kept = sorted((t for t in outcomes if t["done_at"] is not None and now - t["done_at"] <= KEEP_DAYS * DAY),
                  key=lambda t: (-t["done_at"], t["id"]))[:MOST]
    return [{**t, "weight": 0.5 ** (n * (1 / HALF_TICKETS) + (now - t["done_at"]) * (1 / (HALF_DAYS * DAY)))}
            for n, t in enumerate(kept)]


Pair = tuple[list[tuple[Any, float]], list[tuple[Any, float]]]


def _alike(ones: list[dict[str, Any]], twos: list[dict[str, Any]], figure: Callable[[dict[str, Any]], Any]) -> list[Pair]:
    """The known values of both sides with their weights, apart for each auditing model, for guarded tickets, which are
    another kind of work, and for tickets that could be paid in other ways: where one way takes only small tickets, or only
    some roles have it, the tickets left to the others are not like those. An older ticket weighs less, but it counts: what replaced a setting is compared with it as
    it is now, not as it was when both were in use."""
    strata: dict[Any, Pair] = {}
    for number, side in enumerate((ones, twos)):
        for t in side:
            if figure(t) is not None:
                strata.setdefault((tuple(t["auditors"]), t["guarded"], tuple(sorted(t["ways"]))), ([], []))[number].append((figure(t), t["weight"]))
    return [pair for pair in strata.values() if pair[0] and pair[1]]


def _means(strata: list[Pair]) -> tuple[float, float]:
    """Both sides' weighted means, with the same mix of strata on both."""
    total, means = 0.0, [0.0, 0.0]
    for pair in strata:
        share = len(pair[0]) * len(pair[1]) / (len(pair[0]) + len(pair[1]))
        total += share
        for n in (0, 1):
            means[n] += share * sum(v * w for v, w in pair[n]) / sum(w for _v, w in pair[n])
    return means[0] / total, means[1] / total


def chance_lower(strata: list[Pair]) -> float:
    """How often chance alone puts the first side as far below the second: a permutation test on weighted ranks,
    exact enough only where the answer is rare. Two sides whose values are all the same differ by nothing, and get 1."""
    rows = []
    for ones, twos in strata:
        values = [v for v, _w in (*ones, *twos)]
        ordered = sorted(values)
        places = {v: ordered.index(v) + (ordered.count(v) - 1) / 2 for v in set(values)}
        share = len(ones) * len(twos) / ((len(ones) + len(twos)) * (len(values) + 1))
        factors = ([share * w / sum(x for _v, x in ones) for _v, w in ones]
                   + [-share * w / sum(x for _v, x in twos) for _v, w in twos])
        rows.append(([places[v] for v in values], factors))
    if all(len(set(ranks)) == 1 for ranks, _factors in rows):
        return 1.0
    dice = random.Random(1102)
    seen = sum(r * f for ranks, factors in rows for r, f in zip(ranks, factors))
    lower = 0
    for _ in range(SHUFFLES):
        off = 0.0
        for ranks, factors in rows:
            dice.shuffle(ranks)
            off += sum(map(float.__mul__, ranks, factors))
        lower += off <= seen + 1e-9
        if lower > NOT_RARE:
            break  # too often to be rare, however the rest falls
    return (1 + lower) / (1 + SHUFFLES)


def _amounts(strata: list[Pair]) -> Iterable[list[Pair]]:
    """The strata in plain numbers, once for each end of every error: what is off by the same share on both sides cancels."""
    parts = sorted({part for pair in strata for side in pair for used, _w in side for part in used})
    ends = [(1 - model_cost.error_of(part), 1 + model_cost.error_of(part)) for part in parts]
    for factors in product(*ends) if len(parts) > 1 else [(1.0,) * len(parts)]:
        scale = dict(zip(parts, factors))
        yield [tuple([(sum(amount * scale[part] for part, amount in used.items()), w) for used, w in side]  # type: ignore[misc]
                     for side in pair) for pair in strata]


def _number(strata: list[Pair]) -> int:
    return min(sum(len(pair[n]) for pair in strata) for n in (0, 1))


def _worse(ones: list[dict[str, Any]], twos: list[dict[str, Any]], least: int, chance: float) -> str:
    """Whether the first setting's work clearly holds up less well, and in what."""
    for figure, title in (("rounds", "more review rounds"), ("sent_back", "sent back more often after sign-off")):
        strata = _alike(twos, ones, lambda t: None if t[figure] is None else float(t[figure]))
        if _number_or_none(strata) >= least:
            theirs, own = _means(strata)
            if own - theirs >= GAPS[figure] and chance_lower(strata) < chance:
                return title
    return ""


def _number_or_none(strata: list[Pair]) -> int:
    return _number(strata) if strata else 0


class Verdict(NamedTuple):
    tickets: tuple[int, int]
    better: str = ""  # why the first setting is the better one
    worse: str = ""  # why it is clearly worse: enough to stop trying it


def compare(ones: list[dict[str, Any]], twos: list[dict[str, Any]], measure: str,
            same: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None) -> Verdict:
    """The first setting against the second by one figure of model_cost.Used. `same` is every ticket of the two models
    whoever paid: quality is judged on those."""
    cost = _alike(ones, twos, lambda t: getattr(t["used"], measure))
    counts = tuple(sum(len(pair[n]) for pair in cost) for n in (0, 1))
    least = min(counts)
    worse_work = _worse(*(same or (ones, twos)), DROP_FROM, DROP_CHANCE)
    if not cost or least < DROP_FROM:
        return Verdict(counts, worse=worse_work)  # type: ignore[arg-type]
    ends = list(_amounts(cost))
    means = [_means(end) for end in ends]
    if all(one > two for one, two in means) and all(
            chance_lower([(b, a) for a, b in end]) < DROP_CHANCE for end in ends):
        return Verdict(counts, worse="uses more")  # type: ignore[arg-type]
    if worse_work or least < ENOUGH:
        return Verdict(counts, worse=worse_work)  # type: ignore[arg-type]
    if all(one < two for one, two in means) and all(chance_lower(end) < CHANCE for end in ends):
        return Verdict(counts, better="less")  # type: ignore[arg-type]
    if least >= TURN and all(abs(one - two) <= CLOSE * max(one, two) for one, two in means):
        for figure, title in (("rounds", "fewer rounds at the same cost"), ("seconds", "less time at the same cost")):
            strata = _alike(ones, twos, lambda t: None if t[figure] is None else float(t[figure]))
            if _number_or_none(strata) < ENOUGH:
                continue
            one, two = _means(strata)
            if one < two and chance_lower(strata) < CHANCE:
                return Verdict(counts, better=title)  # type: ignore[arg-type]
            if one > two and chance_lower([(b, a) for a, b in strata]) < CHANCE:
                break  # the first of the two that says anything decides
    return Verdict(counts)  # type: ignore[arg-type]


def measure_of(way: str) -> str:
    return "tokens" if way == model_cost.FREE else "points"


# One level.

class Level:
    """What is known of one complexity level now: its outcomes by setting, the offers, and what was settled before."""

    def __init__(self, outcomes: Iterable[dict[str, Any]], offers: Mapping[str, Offer], state: Mapping[str, Any] | None,
                 now: float, failures: Iterable[tuple[Setting, float]] = ()) -> None:
        self.offers, self.now = dict(offers), now
        #: When each model's tickets had to be done again, whoever paid: the same model does the same work.
        self._failed: dict[Any, list[float]] = {}
        for setting, at in failures:
            if now - at <= KEEP_DAYS * DAY:
                self._failed.setdefault(setting.quality, []).append(at)
        state = state or {}
        self.best = {way: key for way, key in (state.get("best") or {}).items()}
        self.before = {way: dict(was) for way, was in (state.get("before") or {}).items()}
        #: (one way, another): the setting with which the first one won, on its own tickets. With any other setting, a better one
        #: or a new version of the model, the way has to win again.
        self.cheaper = {(one, two): key for one, two, key in state.get("cheaper") or []}
        #: (one way, another): when the first one last had to give way to the other. It needs new tickets to win again.
        self.lost = {(one, two): at for one, two, at in state.get("lost") or []}
        self._by: dict[Setting, list[dict[str, Any]]] = {}
        self._quality: dict[Any, list[dict[str, Any]]] = {}
        for t in outcomes:
            self._by.setdefault(t["setting"], []).append(t)
            self._quality.setdefault(t["setting"].quality, []).append(t)
        self._by = {setting: recent(group, now) for setting, group in self._by.items()}
        self._quality = {key: recent(group, now) for key, group in self._quality.items()}
        self._verdicts: dict[Any, Verdict] = {}

    def state(self) -> dict[str, Any]:
        return {"best": self.best, "before": self.before, "cheaper": sorted([*pair, key] for pair, key in self.cheaper.items()),
                "lost": sorted([*pair, at] for pair, at in self.lost.items())}

    def tickets(self, setting: Setting) -> list[dict[str, Any]]:
        return self._by.get(setting, [])

    def best_of(self, way: str) -> Setting:
        """The way's setting now. One that is not offered any more, such as an old version of its model, gives way to
        the normal one."""
        offer = self.offers[way]
        kept = setting_of(self.best.get(way, ""))
        return kept if kept in offer.settings else offer.normal

    def versus(self, one: Setting, two: Setting, measure: str) -> Verdict:
        key = (one, two, measure)
        if key not in self._verdicts:
            same = (self._quality.get(one.quality, []), self._quality.get(two.quality, [])) if one.quality != two.quality else ([], [])
            self._verdicts[key] = compare(self.tickets(one), self.tickets(two), measure, same)
        return self._verdicts[key]

    def settle(self) -> list[dict[str, Any]]:
        """Both steps. What changed, for the Director."""
        changes: list[dict[str, Any]] = []
        for way, offer in self.offers.items():
            now, measure = self.best_of(way), measure_of(way)
            if self.best.get(way, now.key) != now.key:  # it is not offered any more: this level starts anew
                self.best.pop(way)
                self.before.pop(way, None)
            if now != offer.normal and self.failed(now) >= FAILURES:  # at once: this is no average that two could take turns in
                back = setting_of((self.before.get(way) or {}).get("key", ""))
                back = back if back in offer.settings and back != now and self.failed(back) < FAILURES else offer.normal
                changes.append({"way": way, "from": now.key, "to": back.key, "why": DONE_AGAIN, "measure": measure})
                self.before[way] = {"key": now.key, "at": self.now}
                self.best[way] = back.key
                continue
            if self._since(way, now) < ENOUGH:
                continue  # a change stands for some tickets, or two that are close would take turns
            won: tuple[Setting, str] | None = None
            for old in (setting_of((self.before.get(way) or {}).get("key", "")), offer.normal):
                if old in offer.settings and old != now and won is None:
                    if why := self._outdone(now, old):
                        won = old, f"{WORSE_WORK}: {why}"
            if won is None:
                better = [(self._mean(one, now, measure), offer.place(one), one, verdict.better) for one in offer.settings
                          if one != now and self.failed(one) < FAILURES and (verdict := self.versus(one, now, measure)).better]
                if better:
                    _use, _place, one, why = min(better)
                    won = one, "less use for the whole ticket" if why == "less" else why
            if won is not None:
                setting, why = won
                changes.append({"way": way, "from": now.key, "to": setting.key, "why": why, "measure": measure})
                self.before[way] = {"key": now.key, "at": self.now}
                self.best[way] = setting.key
        # What a way had won with another setting than it uses now: one that does better here, another normal one, or because
        # the old one is not offered any more. Nothing is inherited: less use within a way is not less cost to us, since
        # Audit's part may be larger. Every win that is dropped for this is told, once.
        held = {pair: key for pair, key in self.cheaper.items() if pair[0] in self.offers and key != self.best_of(pair[0]).key}
        self.cheaper = {pair: key for pair, key in self.cheaper.items() if pair not in held}
        for bad, good in permutations(self.offers, 2):
            worse, now = self.best_of(bad), self.best_of(good)
            if (good, bad) not in self.cheaper and (why := self._outdone(worse, now)):
                self._over(good, bad)
                self.lost[bad, good] = self.now
                changes.append({"way": good, "from": worse.key, "to": now.key, "over": bad, "why": f"{WORSE_WORK}: {why}", "measure": "costs_us"})
        for one, two in permutations(self.offers, 2):
            if (one, two) not in self.cheaper and self._new(self.best_of(one), self.lost.get((one, two))) >= ENOUGH and (
                    verdict := self.versus(self.best_of(one), self.best_of(two), "costs_us")).better:
                self._over(one, two)
                changes.append({"way": one, "from": self.best_of(two).key, "to": self.best_of(one).key, "over": two,
                                "why": "costs us less for the whole ticket" if verdict.better == "less" else verdict.better,
                                "measure": "costs_us"})
        # Won again at once: the order of the two is as it was, and there is nothing to tell.
        changes = [change for change in changes if (change["way"], change.get("over")) not in held]
        for (one, two), key in held.items():
            if (one, two) not in self.cheaper and (two, one) not in self.cheaper and two in self.offers:
                old, new = setting_of(key), self.best_of(one)
                # Which replaced which, unless the change within the way says it already.
                said = any(change["way"] == one and "over" not in change and change["from"] == key for change in changes)
                gone = "" if old in self.offers[one].settings else ", which is not offered any more,"
                replaced = "" if said else f" took the place of {old.said()}{gone} and"
                changes.append({"way": two, "from": key, "to": self.best_of(two).key, "over": one, "open": True, "measure": "costs_us",
                                "why": f"{new.said()}{replaced} has yet to show on its own tickets that it is the better of the two"})
        return changes

    def _outdone(self, one: Setting, two: Setting) -> str:
        """Why the first one gives way for its work alone. Not where each is worse in something: they would take turns."""
        ones, twos = (self._quality.get(setting.quality, []) if one.quality != two.quality else [] for setting in (one, two))
        why = _worse(ones, twos, ENOUGH, OUT_CHANCE)
        return "" if why and _worse(twos, ones, ENOUGH, OUT_CHANCE) else why

    def failed(self, setting: Setting) -> int:
        """How many of its tickets had to be done again from the start."""
        return len(self._failed.get(setting.quality, []))

    def _since(self, way: str, setting: Setting) -> float:
        """How many tickets a setting has had since the way's setting last changed."""
        return self._new(setting, (self.before.get(way) or {}).get("at"))

    def _new(self, setting: Setting, at: float | None) -> float:
        return sum(t["decided_at"] >= at for t in self.tickets(setting)) if at is not None else float("inf")

    def _over(self, one: str, two: str) -> None:
        """The first way comes before the second from now on."""
        if self.cheaper.pop((two, one), None) is not None:
            self.lost[two, one] = self.now
        self.cheaper[one, two] = self.best_of(one).key

    def _mean(self, one: Setting, two: Setting, measure: str) -> float:
        return _means(next(iter(_amounts(_alike(self.tickets(one), self.tickets(two), lambda t: getattr(t["used"], measure))))))[0]

    def chosen(self, ways: Sequence[str]) -> Setting | None:
        """What a role starts with that can pay in these ways, its own first."""
        offered = [way for way in ways if way in self.offers]
        if not offered:
            return None
        way = offered[0]
        for _ in offered:  # each step is one that costs us less
            way = next((other for other in offered if self.cheaper.get((other, way)) == self.best_of(other).key), way)
        return self.best_of(way)

    def best_not_free(self) -> Setting | None:
        """The proven choice for when the credits run out or a free model is overloaded."""
        return self.chosen([way for way in self.offers if way not in model_cost.COSTS_NOTHING])

    # -- the next one to try

    def turn(self, setting: Setting, against: Setting, measure: str) -> str:
        """Where a setting's trying stands: 'new', 'begun', 'later' when others should have a turn first, 'done', or why
        it was dropped."""
        verdict = self.versus(setting, against, measure)
        if self.failed(setting) >= FAILURES:
            return f"dropped: {DONE_AGAIN}"
        if verdict.worse:
            return f"dropped: {verdict.worse}"
        # Counted as finished, whether or not its cost is known: one that never is must not be tried for ever.
        tried = len(self.tickets(setting))
        if verdict.tickets[0] >= TURN or tried >= 2 * TURN:
            return "done"
        if min(verdict.tickets) >= DROP_FROM and not verdict.better and self._mean(setting, against, measure) >= self._mean(
                against, setting, measure):
            return "done" if min(verdict.tickets) >= ENOUGH else "later"  # nothing speaks for it so far
        return "begun" if tried else "new"

    def order(self, ways: Sequence[str], among: Mapping[str, Offer] | None = None) -> list[tuple[Setting, Setting, str]]:
        """The settings to try, the one whose turn it is first, each with what it is measured against and in what. `among`
        is what this ticket may be given, where that is less than what the level offers."""
        among = self.offers if among is None else among
        chosen = self.chosen(ways)
        if chosen is None:
            return []
        waiting: list[tuple[float, float, int, Setting, Setting, str]] = []
        had: list[tuple[float, Setting, Setting, str]] = []
        for number, way in enumerate(w for w in ways if w in self.offers and w in among):
            offer, best = self.offers[way], self.best_of(way)
            own = way == chosen.way
            dropped = {one: turn for one in offer.settings if one != best
                       and (turn := self.turn(one, best, measure_of(way))).startswith("dropped")}
            for setting in offer.settings:
                if setting not in among[way].settings or setting == chosen:
                    continue
                against, measure = (chosen, "costs_us") if setting == best else (best, measure_of(way))
                if setting == best:
                    state = self.turn(setting, chosen, "costs_us")
                    after = 3.0
                else:
                    state = dropped.get(setting) or self.turn(setting, best, measure_of(way))
                    after = 2.0 * abs(offer.place(setting) - offer.place(best)) + (0 if own else 3)
                    if self._no_hope(offer, setting, best, dropped):
                        continue
                    if setting.key == (self.before.get(way) or {}).get("key") and self._since(way, setting) < ENOUGH and not state.startswith("dropped"):
                        state, after = "begun", -100.0  # the old one is the first to be tried again
                if state.startswith("dropped"):
                    continue
                if state == "done":
                    had.append((max((t["done_at"] for t in self.tickets(setting)), default=0.0), setting, against, measure))
                    continue
                lead = 0.0
                if after < 0:
                    pass
                elif self._cheaper_model(offer, setting, best):
                    # Before any effort step of the present model, begun or not: the nearest model, its most effort first.
                    after = -80.0 + number + 0.01 * (offer.place(best) - offer.place(setting))
                elif state == "begun":  # of those begun, the one that promises most goes on
                    after = -50.0 + number
                    lead = (self._mean(setting, against, measure) - self._mean(against, setting, measure)
                            if min(self.versus(setting, against, measure).tickets) >= DROP_FROM else -float("inf"))
                waiting.append((after + (200 if state == "later" else 0), lead, offer.place(setting), setting, against, measure))
        if waiting:
            return [one[3:] for one in sorted(waiting)]
        return [one[1:] for one in sorted(had)[:1]]

    @staticmethod
    def _cheaper_model(offer: Offer, setting: Setting, best: Setting) -> bool:
        """The best that a model below the present one can do. A free model has no place among the others."""
        return (setting.way != model_cost.FREE and setting.named != best.named and setting.step in STRONG
                and offer.place(setting) < offer.place(best))

    def next_try(self, ways: Sequence[str], among: Mapping[str, Offer] | None = None) -> Setting | None:
        """The setting whose turn it is."""
        return next((setting for setting, _against, _measure in self.order(ways, among)), None)

    def earned(self, setting: Setting, against: Setting, measure: str) -> tuple[int, str]:
        """How far a setting's share has grown, as a place in SHARES, and why. Its tickets are looked at in their order:
        FALL_BACK bad ones of the last LOOK_BACK, or one done again from the start, and it begins anew after them."""
        base = self.tickets(against)
        usual = [t["rounds"] for t in base if t["rounds"] is not None]
        usual_rounds = sum(usual) / len(usual) if usual else 1.0
        bad = lambda t: bool(t["sent_back"]) or t["rounds"] is not None and t["rounds"] >= usual_rounds + BAD_ROUNDS  # noqa: E731
        since = max(self._failed.get(setting.quality, []), default=None)
        run: list[dict[str, Any]] = []
        fell = "a ticket of it was done again from the start" if since is not None else ""
        for t in sorted(self.tickets(setting), key=lambda t: (t["done_at"], t["id"])):
            if since is not None and t["decided_at"] <= since:
                continue
            run.append(t)
            if sum(map(bad, run[-LOOK_BACK:])) >= FALL_BACK:
                run, fell = [], f"{FALL_BACK} of {LOOK_BACK} tickets in a row were bad"
        good = len(run)
        reached = sum(good >= step for step in STEPS)
        after = f" since {fell}" if fell else ""
        count = f"{good} finished ticket{'' if good == 1 else 's'}{after}"
        if not reached:
            return 0, f"{count}; {STEPS[0]} good ones are needed for more"
        for figure, title in (("rounds", "more review rounds"), ("sent_back", "more of them sent back")):
            strata = _alike(run, base, lambda t: None if t[figure] is None else float(t[figure]))
            if not strata:
                return 0, f"{count}, and no ticket like them to compare with"
            one, two = _means(strata)
            if one - two >= GAPS[figure]:
                return 0, f"{count}, and {title} than {against.said()}"
        cost = _alike(run, base, lambda t: getattr(t["used"], measure))
        if not cost or sum(len(pair[0]) for pair in cost) < STEPS[0]:
            return 0, f"{count}, and what they used is not known"
        if any(one > two for one, two in map(_means, _amounts(cost))):
            return 0, f"{count}, and they used more than {against.said()}"
        known = sum(sum(len(pair[0]) for pair in cost) >= step for step in STEPS)
        return min(reached, known), f"{count}, which held up and used no more than {against.said()}"

    def shares(self, ways: Sequence[str], among: Mapping[str, Offer] | None = None, *, one_in: int = ONE_IN) -> list[dict[str, Any]]:
        """The part of the tickets each setting on trial gets now, in the order they are drawn, and why. All tries together
        are 1 in `one_in`, until a setting has earned more: then they are what it has earned. What one has earned comes
        first, and the rest of the room goes to the others in their order, the smallest share each."""
        found = []
        for number, (setting, against, measure) in enumerate(self.order(ways, among)):
            step, why = self.earned(setting, against, measure)
            found.append({"setting": setting, "step": step, "why": why, "turn": number})
        room = max([1 / one_in, *(SHARES[one["step"]] for one in found if one["step"])])
        out = []
        for one in sorted(found, key=lambda one: (-one["step"], one["turn"])):
            share = min(SHARES[one["step"]], room)
            room -= share
            if share > 1e-9:
                out.append({**one, "share": share})
            else:
                out.append({**one, "share": 0.0, "why": f"{one['why']}; it waits its turn"})
        return out

    @staticmethod
    def _no_hope(offer: Offer, setting: Setting, best: Setting, dropped: Mapping[Setting, str]) -> bool:
        """More effort than one that already uses more, or less than one whose work already does not hold up, is not
        tried. Only for the same model: another one may need less for the whole ticket."""
        at, middle = offer.place(setting), offer.place(best)
        for other, why in dropped.items():
            place = offer.place(other)
            if other.named != setting.named:
                continue
            if middle < place < at and why.endswith("uses more") or at < place < middle and not why.endswith("uses more"):
                return True
        return False


def start(level: Level, ways: Sequence[str], *, among: Mapping[str, Offer] | None = None, draw: float = 1.0,
          one_in: int = ONE_IN) -> tuple[Setting, bool] | None:
    """What a new ticket starts with, and whether that is a try. `ways` are how its role can pay, the role's own first.
    `draw` is chance, from 0 to 1: it alone decides which ticket is a try, and of what."""
    among = {way: offer for way, offer in (level.offers if among is None else among).items() if way in ways}
    chosen = level.chosen([way for way in ways if way in among])
    if chosen is None:
        return None
    if draw < most(one_in):
        upto = 0.0
        for one in level.shares(ways, among, one_in=one_in):
            upto += one["share"]
            if draw < upto:
                return one["setting"], True
    allowed = among[chosen.way]
    return (chosen if chosen in allowed.settings else allowed.normal), False


def most(one_in: int = ONE_IN) -> float:
    """The most that tries can be of all tickets: a draw from here on needs no look at what is known."""
    return max(1 / one_in, SHARES[-1])


def rework(setting: Setting, normal: Setting, kind: str) -> Setting:
    """What a ticket that was sent back goes on with: the normal setting, or its own where that is higher."""
    own, usual = rank(kind, setting.model, setting.effort), rank(kind, normal.model, normal.effort)
    return setting if own is not None and usual is not None and own >= usual else normal
