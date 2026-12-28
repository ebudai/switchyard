"""How each model's finished tickets did (SYRD-1101): one line per model, effort and CLI at each complexity level.

For the Director alone, from the command line, like the trials (review_trials.py). `facts` is
ticket_board.model_results_facts(): what the board recorded of every finished ticket. Everything else is worked out here:
which model built a ticket, how its reviews went, and which models differ by more than chance.

What is not known is None. It is never a zero, it is left out of every average, and it is counted as left out.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter
from itertools import combinations
from typing import Any, Callable, Iterable

try:
    from . import review_comparison, review_trials, ticket_causes, write_client
    from .review_comparison import ENOUGH
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import ticket_causes  # type: ignore[no-redef]
    import review_comparison  # type: ignore[no-redef]
    import review_trials  # type: ignore[no-redef]
    import write_client  # type: ignore[no-redef]
    from review_comparison import ENOUGH  # type: ignore[no-redef]

OPERATION = "model_results"
OPERATIONS = frozenset({OPERATION})
#: Two models are different when chance would show such a difference less often than this, all comparisons together.
CHANCE = 0.05
#: Two models are compared over the time both finished tickets in, give or take this.
PERIOD_SECONDS = 14 * 86400
#: A session is recorded with the notice or, at the latest, the commit that ends the stay; the two clocks may differ by this.
SKEW_SECONDS = 60
NOT_RECORDED = "not recorded"
_AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_PLANS = frozenset({"claude", "claude-glm", "codex", "agy"})
_DOCS = "documentation"
#: The figures of what a ticket cost. A repair's count with the ticket that caused it (SYRD-1232).
COST_FIGURES = ("tokens", "audit_tokens", "credits_usd")
#: Where work goes from Implementation without being handed in: another owner, back to triage or a queue, or closed.
_NOT_HANDED_IN = frozenset({"implementation", "stage:draft", "stage:system", ""})

Combo = tuple[str, str, str]  # CLI, model, effort ('' when not recorded)


# Which model it was.

def _combo(runtime: str, model: str, effort: str) -> Combo:
    model = model.lower().removesuffix("[1m]")
    if runtime == "agy" and model.rpartition("-")[2] in _AGY_EFFORTS:  # agy's effort is a part of the model's name
        effort = model.rpartition("-")[2]
    return runtime, model, effort.lower()


def _own(rounds: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rounds that are rounds: not a second row a commit added to one, nor one in which no model was called.

    A commit's row names what the pane was registered with, which can be an old model or the one that took over. Where the
    round's conversations say who answered, they decide; where nothing does, the row stands."""
    kept: list[dict[str, Any]] = []
    last: dict[str, dict[str, Any]] = {}
    for one in rounds:
        before = last.get(one["role"])
        last[one["role"]] = one
        if before and one["commit_only"] and before["models"] is not None and all(one[k] == before[k] for k in ("runtime", "family", "fallback")):
            continue
        kept.append(one)
    return [r for r in kept if r["calls"] != 0] or kept


def _answered(one: dict[str, Any]) -> list[Combo]:
    """What answered in a round: what its transcript names, else what the role was handed the ticket with."""
    named = one["models"] or ([{"model": one["counted_model"], "effort": one["counted_effort"]}]
                              if one["counted_model"] and (one["calls"] or not one["model"]) else
                              [{"model": one["model"], "effort": one["effort"]}])
    return [_combo(one["runtime"], m["model"] or "", m["effort"] or one["effort"] or "") for m in named]


def _built_by(rounds: list[dict[str, Any]]) -> list[Combo]:
    """Each model that worked on it, in order. Where one round does not say its effort, the model's effort is not known."""
    found = list(dict.fromkeys(combo for one in rounds for combo in _answered(one)))
    vague = {combo[:2] for combo in found if not combo[2]}
    return list(dict.fromkeys((*combo[:2], "") if combo[:2] in vague else combo for combo in found))


def name(combo: Combo) -> str:
    runtime, model, effort = combo
    tail = "" if effort and model.endswith(f"-{effort}") else f" {effort}" if effort else " (effort not recorded)"
    return f"{model or 'model not recorded'}{tail} on {runtime}"


def paid_by(combo: Combo) -> str:
    """Who pays: a stated fact beside what was used, never a zero in place of it."""
    runtime, model, _effort = combo
    if model.endswith(":free"):
        return "free model"
    if runtime == "claude-sdk":
        return "included API credits (free while they last)"
    return "plan" if runtime in _PLANS else NOT_RECORDED


# What happened to it.

def _path(ticket: dict[str, Any]) -> list[tuple[str, str, float]] | None:
    """Every stay that ended, as (where, where to, when), in order; None when the board does not know them all."""
    if ticket["measured"]:
        return [(s["kind"], s["to"], s["left"]) for s in ticket["stays"]]
    if ticket["history"] is None:
        return None
    return [(m["from"], m["to"], m["at"]) for m in ticket["history"]["moves"]]


def _first_submission(ticket: dict[str, Any], path: list[tuple[str, str, float]]) -> tuple[float | None, float | None]:
    """When the work was first handed in, and the seconds worked until then. Waiting in a queue is not work."""
    handed_in = next((at for where, to, at in path if where == "implementation" and to not in _NOT_HANDED_IN), None)
    if handed_in is None:
        return None, None
    if not ticket["measured"]:
        start = next((h["at"] for h in ticket["history"]["handed"] if h["at"] < handed_in), None)
        return handed_in, None if start is None else handed_in - start
    seconds = 0.0
    for stay in (s for s in ticket["stays"] if s["kind"] == "implementation"):
        last = stay["to"] not in _NOT_HANDED_IN
        if stay["handed"] is not None:
            seconds += stay["left"] - stay["handed"]
        elif last:
            return handed_in, None
        if last:
            break
    return handed_in, seconds


def _verdicts(ticket: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Audit's verdicts in order; None when the board does not know them all.

    A ticket from before the measuring has the verdicts Audit gave with its judgement of the rating, which it could leave
    out. They are all of them only if the ticket went to Audit as often. The notices alone cannot say that Audit approved:
    a move to the Publisher sends none, so only the kick-backs would show."""
    if ticket["measured"]:
        return [a for a in ticket["answers"] if a["problems"] is not None]
    moves = ticket["history"]["moves"]
    looks = sum(m["to"] == "review" for m in moves) - sum(m["from"] == "review" and m["to"] == _DOCS for m in moves)
    return [{**r, "problems": None, "base": None} for r in ticket["ratings"]] if looks == len(ticket["ratings"]) else None


def _returns(ticket: dict[str, Any], path: list[tuple[str, str, float]], verdicts: list[dict[str, Any]]) -> dict[int, bool]:
    """The sign-offs of Audit after which the ticket was with an implementer again before Audit's next verdict, and
    whether the Publisher sent it there. If not, the Director or the User did."""
    worked = [at for where, _to, at in path if where == "implementation"]
    given = [at for _where, to, at in path if to == "implementation"]
    found = {}
    for i, verdict in enumerate(verdicts):
        if verdict["action"] != "audit_sign_off":
            continue
        until = verdicts[i + 1]["at"] if i + 1 < len(verdicts) else math.inf
        # Before a next verdict, by the work's end: a stay that begins with that verdict, a kick-back, is not from this
        # sign-off. After the last one also by its beginning, since the older record does not show a ticket being closed.
        if any(verdict["at"] < at < until for at in (worked if until < math.inf else worked + given)):
            found[i] = any(verdict["at"] < at < until for at in ticket["publisher_returns"])
    return found


def _reviews(verdicts: list[dict[str, Any]], returns: dict[int, bool]) -> tuple[bool | None, int | None]:
    """Whether Audit's first look at the work passed it, and how many looks it took. Not known without a review.

    A kick-back only for a rebase and one only for documentation are not the work's, and neither is the approval of what
    the Publisher returned because it could not be published as it was. The older record cannot tell a rebase, so there it
    is a kick-back like another."""
    apart = review_comparison.rebase_only(verdicts)
    looks, republished = [], False
    for i, verdict in enumerate(verdicts):
        if i in apart or verdict["action"] == "audit_documentation_kick_back":
            continue
        passed = verdict["action"] == "audit_sign_off"
        if not (passed and republished):
            looks.append(passed)
        republished = returns.get(i, False)
    return (looks[0], len(looks)) if looks else (None, None)


def _tokens(rounds: list[dict[str, Any]], known_from_the_start: bool) -> int | None:
    """A part of a ticket's tokens is not its tokens: every round has a count, or the ticket has none."""
    if not rounds or not known_from_the_start or any(r["tokens"] is None for r in rounds):
        return None
    return sum(r["tokens"] for r in rounds)


def read(ticket: dict[str, Any]) -> dict[str, Any]:
    """One finished ticket: who built it (`by`), or why that is not known (`unknown`), and every figure."""
    path = _path(ticket)
    built = _own(r for r in ticket["rounds"] if not r["audits"])
    audits = _own(r for r in ticket["rounds"] if r["audits"])
    by, unknown = _built_by(built), ""
    seconds = first = looks = sent = None
    audited_from_start = reviewed = False
    whole_work = path is not None  # nobody's work on it is missing from the record
    if path is None:
        unknown = "the board's record of its stages is not whole"
    else:
        handed_in, seconds = _first_submission(ticket, path)
        verdicts = _verdicts(ticket) or []
        returns = _returns(ticket, path, verdicts)
        first, looks = _reviews(verdicts, returns)
        sent = None if looks is None else sum(not publisher for publisher in returns.values())
        # By its verdict too: the older record shows no approval among the moves.
        first_review = min([at for where, _to, at in path if where == "review"] + [v["at"] for v in verdicts], default=None)
        audited_from_start = bool(audits) and first_review is not None and audits[0]["at"] <= first_review + SKEW_SECONDS
        reviewed = first_review is not None
        workers = ({s["role"] for s in ticket["stays"] if s["kind"] == "implementation"
                    and (s["handed"] is not None or s["to"] not in _NOT_HANDED_IN)}
                   if ticket["measured"] else {h["role"] for h in ticket["history"]["handed"]})
        silent = sorted(workers - {r["role"] for r in ticket["rounds"]})
        if handed_in is not None and built[0]["at"] > handed_in + SKEW_SECONDS:
            unknown = "its first work was before the board recorded models"
        elif silent:
            unknown = f"no model is recorded for {', '.join(silent)}, who worked on it"
        whole_work = not unknown
    if not unknown and any(r["partial"] and r["models"] is None for r in built):
        unknown = "one of its rounds went on in a second conversation, and its models could not be read"
    if not unknown and any(not model for _runtime, model, _effort in by):
        unknown = "no model is recorded for one of its rounds"
    auditors = sorted({combo[1] or NOT_RECORDED for one in audits for combo in _answered(one)}
                      | (set() if audited_from_start and not any(r["partial"] and r["models"] is None for r in audits) else {NOT_RECORDED}))
    # The Director counts them at a return from Final Sign-Off; any other return leaves the ticket's number unknown, and
    # so does none: nobody has said that a ticket that never came back has no problem.
    missed = [a["missed"] for a in ticket["answers"] if a["missed"] is not None]
    costs = [r["cost_usd"] for r in built]
    # Audit's part is whole where its rounds are, or where nobody looked at the ticket at all.
    audit_whole = (audited_from_start and not any(r["partial"] and r["models"] is None for r in audits)) or not (audits or reviewed)
    # What the ticket itself used of each cost, none being zero: Audit's where nobody looked at it, dollars where no round
    # drew on the credits. A repair's cost is added to this (`charge`), since the figures below say nothing there instead.
    spent = {
        "tokens": _tokens(built, True),
        "audit_tokens": 0 if path is not None and not (audits or reviewed) else _tokens(audits, audited_from_start),
        "credits_usd": ticket_causes.total(r["cost_usd"] for r in built if r["runtime"] == "claude-sdk"),
    }
    return {
        "id": ticket["id"], "level": ticket["level"], "done_at": ticket["done_at"], "by": by, "unknown": unknown,
        "family": built[0]["family"], "fallback": any(r["fallback"] for r in built), "auditors": auditors,
        "measured": ticket["measured"], "first": first, "rounds": looks, "sent_back": sent,
        "missed": sum(missed) if ticket["measured"] and sent and len(missed) >= sent else None,
        "seconds": seconds, "tokens": _tokens(built, True), "audit_tokens": _tokens(audits, audited_from_start),
        "credits_usd": None if any(c is None for c in costs) else sum(costs),
        "rating": next((r["verdict"] for r in reversed(ticket["ratings"])
                        if r["rated"] == ticket["level"] and r["rated"] is not None), None),
        "whole_work": whole_work, "whole_audit": audit_whole,
        "spent": spent, "on_credits": any(r["runtime"] == "claude-sdk" for r in built),
    }


def charge(tickets: list[dict[str, Any]], repaired: ticket_causes.Repairs, read_of: dict[str, dict[str, Any]]) -> None:
    """Put a repair's cost with the first ticket of its chain (SYRD-1232): that ticket's cost figures become its own and
    its repairs', unknown if one of them is, and the repair is marked so that no figure counts it a second time."""
    for t in tickets:
        if t["id"] in repaired.counted_with:
            t["counted_with"] = repaired.counted_with[t["id"]]
        its = repaired.of.get(t["id"])
        if not its:
            continue
        theirs = [read_of[repair] if state == "done" and repair in read_of else None for repair, state in its]
        t["repairs"] = [repair for repair, _state in its]
        t["own"] = {figure: t[figure] for figure in COST_FIGURES}
        if any(one and one["on_credits"] for one in theirs):
            t["repair_on_credits"] = True
        for figure in COST_FIGURES:
            added = ticket_causes.total(one["spent"][figure] if one and one["whole_work"] else None for one in theirs)
            t["spent"][figure] = ticket_causes.total([t["spent"][figure], added])
            if added != 0:  # repairs that used none of it leave the figure as it is: a ticket on a plan says no dollars
                t[figure] = t["spent"][figure]


# Whether two models differ.

def exact_test(strata: list[tuple[int, int, int, int]]) -> float:
    """Fisher's exact test over tickets reviewed alike: each stratum is (passed, all, passed, all) of the two models."""
    spread = {0: 1.0}
    for one, ones, two, twos in strata:
        passed, both = one + two, ones + twos
        ways = {k: math.comb(ones, k) * math.comb(twos, passed - k) / math.comb(both, passed)
                for k in range(max(0, passed - twos), min(ones, passed) + 1)}
        after: dict[int, float] = {}
        for sum_, chance in spread.items():
            for k, way in ways.items():
                after[sum_ + k] = after.get(sum_ + k, 0.0) + chance * way
        spread = after
    seen = spread[sum(s[0] for s in strata)]
    return min(1.0, sum(chance for chance in spread.values() if chance <= seen * (1 + 1e-9)))


def rank_test(strata: list[tuple[list[float], list[float]]]) -> float:
    """Wilcoxon's rank sum test over tickets reviewed alike (van Elteren's), by its normal approximation."""
    off = spread = 0.0
    for ones, twos in strata:
        values = sorted([*ones, *twos])
        count = len(values)
        rank = {v: values.index(v) + (values.count(v) + 1) / 2 for v in set(values)}
        middle = (count + 1) / 2
        off += (sum(rank[v] for v in ones) - len(ones) * middle) / (count + 1)
        spread += (len(ones) * len(twos) / (count * (count - 1)) * sum((rank[v] - middle) ** 2 for v in values)) / (count + 1) ** 2
    return 1.0 if spread <= 0 else math.erfc(abs(off) / math.sqrt(2 * spread))


def _alike(ones: list[dict[str, Any]], twos: list[dict[str, Any]], figure: str) -> list[tuple[list[float], list[float]]]:
    """The two models' known values, over the time both worked, apart for each auditing model and way of measuring."""
    ones, twos = ([t for t in side if t["done_at"] is not None] for side in (ones, twos))
    if not ones or not twos:
        return []
    begin = max(min(t["done_at"] for t in side) for side in (ones, twos)) - PERIOD_SECONDS
    end = min(max(t["done_at"] for t in side) for side in (ones, twos)) + PERIOD_SECONDS
    strata: dict[Any, tuple[list[float], list[float]]] = {}
    for number, side in enumerate((ones, twos)):
        for t in side:
            if figure in COST_FIGURES and t.get("counted_with"):
                continue
            if begin <= t["done_at"] <= end and t[figure] is not None and NOT_RECORDED not in t["auditors"]:
                strata.setdefault((tuple(t["auditors"]), t["measured"]), ([], []))[number].append(float(t[figure]))
    return [pair for pair in strata.values() if pair[0] and pair[1]]


_COMPARED = {"first": "passed Audit first time", "rounds": "review rounds", "seconds": "time to first submission",
             "tokens": "implementer's tokens", "audit_tokens": "Audit's tokens"}


def _compare(lines: list[dict[str, Any]]) -> dict[str, Any]:
    """Every two models of a level, on every figure with enough tickets on both sides. Tokens only within a family: each
    provider counts its own way."""
    tested, few = [], []
    for level in dict.fromkeys(line["level"] for line in lines):
        for one, two in combinations([line for line in lines if line["level"] == level], 2):
            for figure in _COMPARED:
                if figure == "tokens" and one["family"] != two["family"]:
                    continue
                strata = _alike(one["read"], two["read"], figure)
                sides = [[v for pair in strata for v in pair[n]] for n in (0, 1)]
                row = {"level": level, "figure": figure, "models": [name(one["by"]), name(two["by"])],
                       "tickets": [len(side) for side in sides]}
                if min(row["tickets"]) < ENOUGH:
                    few.append(row)
                    continue
                middle = statistics.fmean if figure in ("first", "rounds") else statistics.median
                p = (exact_test([(int(sum(a)), len(a), int(sum(b)), len(b)) for a, b in strata]) if figure == "first"
                     else rank_test(strata))
                tested.append({**row, "values": [middle(side) for side in sides], "p": p})
    # Holm's correction: with many comparisons some would look different by chance alone.
    running, order = 0.0, sorted(tested, key=lambda row: row["p"])
    for done, row in enumerate(order):
        running = max(running, min(1.0, row["p"] * (len(order) - done)))
        row["p_all"] = running
        row["different"] = running < CHANCE
    return {"tested": tested, "too_few": few}


# The report.

def _figure(values: list[Any], middle: Callable[[list[float]], float]) -> dict[str, Any]:
    known = [v for v in values if v is not None]
    return {"value": middle(known) if known else None, "tickets": len(known), "not_known": len(values) - len(known),
            "enough": len(known) >= ENOUGH}


def _line(level: int | None, by: Combo, tickets: list[dict[str, Any]]) -> dict[str, Any]:
    of = lambda key, middle: _figure([t[key] for t in tickets], middle)  # noqa: E731
    # A repair's cost is in the figures of the ticket that caused it, so not in these.
    costed = [t for t in tickets if not t.get("counted_with")]
    cost = lambda key, middle: _figure([t[key] for t in costed], middle)  # noqa: E731
    # A block built on a plan shows dollars where a repair used some, and then says what each ticket used, none being $0.
    repaid = by[0] != "claude-sdk" and any(t.get("repair_on_credits") for t in costed)
    repairs = {name: count for name, count in (("repairs", sum(bool(t.get("counted_with")) for t in tickets)),
                                               ("repaired", sum(bool(t.get("repairs")) for t in tickets)),
                                               ("repairs_in_no_line", sum(bool(t.get("in_no_line")) for t in tickets))) if count}
    return {
        "level": level, "by": by, "family": tickets[0]["family"], "read": tickets, "tickets": len(tickets),
        "enough": len(tickets) >= ENOUGH, "paid_by": paid_by(by), "before_measuring": sum(not t["measured"] for t in tickets),
        "on_fallback": sum(t["fallback"] for t in tickets),
        "figures": {"first": of("first", statistics.fmean), "rounds": of("rounds", statistics.fmean),
                    "sent_back": _figure([None if t["sent_back"] is None else t["sent_back"] > 0 for t in tickets], statistics.fmean),
                    "seconds": of("seconds", statistics.median), "tokens": cost("tokens", statistics.median),
                    "audit_tokens": cost("audit_tokens", statistics.median),
                    "credits_usd": _figure([t["spent"]["credits_usd"] if repaid else t["credits_usd"] for t in costed], statistics.median)},
        **repairs, **({"repair_credits": True} if repaid else {}),
        "ratings": dict(Counter(t["rating"] or NOT_RECORDED for t in tickets)),
        "auditors": dict(Counter(" and ".join(t["auditors"]) for t in tickets)),
    }


#: What `read` and `charge` keep for working the figures out, and no reader is told.
_INSIDE = ("id", "by", "whole_work", "whole_audit", "spent", "on_credits", "repair_on_credits")


def report(facts: dict[str, Any]) -> dict[str, Any]:
    every = {t["id"]: read(t) for t in facts["tickets"]}
    tickets = [every[t["id"]] for t in facts["tickets"] if t["commit"]]
    repaired = ticket_causes.repairs(facts.get("causes"))
    charge(tickets, repaired, every)
    unknown = [t for t in tickets if t["unknown"]]
    apart = [t for t in tickets if not t["unknown"] and len(t["by"]) > 1]
    groups: dict[tuple[int | None, Combo], list[dict[str, Any]]] = {}
    for t in tickets:
        if not t["unknown"] and len(t["by"]) == 1:
            groups.setdefault((t["level"], t["by"][0]), []).append(t)
    # A repair whose first ticket is in no line, being unfinished, built by several models or by one that is not known:
    # its cost is in no line at all.
    in_a_line = {t["id"] for group in groups.values() for t in group}
    lost = {repair for repair, first in repaired.counted_with.items() if repair in every and first not in in_a_line}
    for t in tickets:
        if t["id"] in lost:
            t["in_no_line"] = True
    lines = [_line(level, by, group) for (level, by), group in
             sorted(groups.items(), key=lambda item: (item[0][0] is None, item[0][0] or 0, -len(item[1]), item[0][1]))]
    compared = _compare(lines)
    reviewers: dict[str, list[dict[str, Any]]] = {}
    for t in tickets:
        if t["rounds"]:
            reviewers.setdefault(" and ".join(t["auditors"]), []).append(t)
    row = lambda t: {"id": t["id"], "level": t["level"], "by": [name(c) for c in t["by"]]}  # noqa: E731
    return {
        "lines": [{**{k: v for k, v in line.items() if k not in ("read", "by")}, "model": line["by"][1], "effort": line["by"][2],
                   "cli": line["by"][0], "name": name(line["by"]),
                   "ids": [t["id"] for t in line["read"]]} for line in lines],
        "several_models": [{**row(t), "fallback": t["fallback"]} for t in apart],
        "model_not_known": [{**row(t), "why": t["unknown"]} for t in unknown],
        "compared": compared,
        "reviewers": [{"auditors": who, "tickets": len(group),
                       "sent_back": _figure([None if t["sent_back"] is None else t["sent_back"] > 0 for t in group], statistics.fmean),
                       # Only of those that came back: of the others nobody has said, so they are no zero.
                       "came_back": sum(bool(t["sent_back"]) for t in group),
                       "missed": _figure([t["missed"] for t in group if t["sent_back"]], sum)} for who, group in sorted(reviewers.items())],
        "left_out": {"no_session": facts["finished"] - len(facts["tickets"]), "cancelled": facts["cancelled"],
                     "no_commit": sum(not t["commit"] for t in facts["tickets"]),
                     **({"repair_in_no_line": len(lost)} if lost else {})},
        "figures": {t["id"]: {k: v for k, v in t.items() if k not in _INSIDE} for t in tickets},
    }


# The text.

def _share(value: float) -> str:
    return f"{100 * value:.0f}%"


_ROWS: tuple[tuple[str, str, Callable[[float], str]], ...] = (
    ("first", "Passed Audit first time", _share),
    ("rounds", "Review rounds, average", lambda v: f"{v:.1f}"),
    ("sent_back", "Sent back after sign-off", _share),
    ("seconds", "Time to first submission, median", review_comparison._time),
    ("tokens", "Implementer's tokens, median", review_comparison._tokens),
    ("audit_tokens", "Audit's tokens, median", review_comparison._tokens),
    ("credits_usd", "API credits used, median", lambda v: f"${v:.2f}"),
)
_SHOW = {key: show for key, _title, show in _ROWS}
_RATINGS = (("too_low", "too low"), ("fit", "right"), ("too_high", "too high"), (NOT_RECORDED, NOT_RECORDED))


def _said(figure: dict[str, Any], show: Callable[[float], str]) -> str:
    if not figure["tickets"]:
        return f"not known ({figure['not_known']} left out)" if figure["not_known"] else ticket_causes.NONE_HERE
    left = f", {figure['not_known']} not known and left out" if figure["not_known"] else ""
    return f"{show(figure['value'])} of {figure['tickets']}{left}{'' if figure['enough'] else '; too few to judge'}"


def _level(level: int | None) -> str:
    return f"Complexity {level}" if level else "Not rated"


def describe(result: dict[str, Any]) -> str:
    out = ["Results per model, from finished tickets. \"60% of 15\" is over the 15 tickets where it is known."]
    level: Any = object()
    for line in result["lines"]:
        if line["level"] != level:
            level = line["level"]
            out += ["", _level(level)]
        out.append(f"  {line['name']}: {line['tickets']} ticket{'' if line['tickets'] == 1 else 's'}"
                   + ("" if line["enough"] else f"; too few to judge ({ENOUGH} are needed)"))
        rows = [(title, _said(line["figures"][key], show)) for key, title, show in _ROWS
                if key != "credits_usd" or line["cli"] == "claude-sdk" or line.get("repair_credits")]
        rows += [("Paid by", line["paid_by"]),
                 ("Audit on the rating", ", ".join(f"{line['ratings'][k]} {title}" for k, title in _RATINGS if line["ratings"].get(k))),
                 ("Audited by", ", ".join(f"{who} ({n})" for who, n in sorted(line["auditors"].items())))]
        if line["on_fallback"]:
            rows.append(("Of these on a fallback", str(line["on_fallback"])))
        if line.get("repairs"):
            nowhere = line.get("repairs_in_no_line", 0)
            rows.append(("Of these repairs", f"{line['repairs']}, " + (
                f"{nowhere} of a ticket in no block: that cost is in none" if nowhere else
                "cost counted with the ticket that caused each")))
        if line.get("repaired"):
            rows.append(("Of these repaired later", f"{line['repaired']}, whose costs include their repairs'"))
        if line["before_measuring"]:
            rows.append(("Before rebases were told apart", str(line["before_measuring"])))
        out += [f"    {title:<34}{text}" for title, text in rows]
    if not result["lines"]:
        out += ["", "No finished ticket was built by one known model yet."]

    tested, few = result["compared"]["tested"], result["compared"]["too_few"]
    different = [row for row in tested if row["different"]]
    out += ["", "Which models differ"]
    for row in different:
        show = _SHOW[row["figure"]]
        out.append(f"  {_level(row['level'])}, {_COMPARED[row['figure']]}: " + " against ".join(
            f"{who} {show(value)} of {n}" for who, value, n in zip(row["models"], row["values"], row["tickets"]))
            + f" (p = {row['p_all']:.3f})")
    out.append(f"  {len(tested)} comparisons had enough tickets: {len(different)} differ by more than chance, "
               f"{len(tested) - len(different)} show no difference. {len(few)} had too few ({ENOUGH} are needed on each side).")
    out += ["  Compared: the same level and auditing model, finished within 14 days of the time both were in use. Tokens only",
            "  within one model family. Tests: Fisher's exact test for the share passed first time, Wilcoxon's rank sum test for",
            f"  the rest, both apart for each auditing model; different is p below {CHANCE} after Holm's correction."]

    if result["reviewers"]:
        out += ["", "Per auditing model"]
        for row in result["reviewers"]:
            missed = row["missed"]
            left = f", {missed['not_known']} not known and left out" if missed["not_known"] else ""
            found = ("none is known to have come back" if not row["came_back"] else
                     f"problems found afterwards not known ({missed['not_known']} left out)" if not missed["tickets"] else
                     f"{missed['value']} problems found afterwards in {missed['tickets']} that came back{left}"
                     + ("" if missed["enough"] else "; too few to judge"))
            out.append(f"  {row['auditors']}: {row['tickets']} tickets; sent back after sign-off {_said(row['sent_back'], _share)}; "
                       + found)
    for title, key in (("Built by several models, so credited to none", "several_models"), ("Model not known", "model_not_known")):
        if result[key]:
            out += ["", f"{title} ({len(result[key])})"]
            out += [f"  {t['id']}, {_level(t['level']).lower()}: " + (t.get("why") or ", ".join(t["by"])) for t in result[key]]
    left = result["left_out"]
    out += ["", f"Left out: {left['cancelled']} cancelled, {left['no_commit']} finished without a commit, {left['no_session']} finished "
                "tickets no implementer's session is recorded for."]
    nowhere = left.get("repair_in_no_line", 0)
    if nowhere:
        out.append(f"{nowhere} repair{'' if nowhere == 1 else 's'} of a ticket that is in no block above: the cost is in none.")
    return "\n".join(out)


# The operation and the command.

def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str,
            ticket_id: str | None = None) -> dict[str, Any]:
    if ticket_id is not None or payload:
        raise ValueError(f"{operation} takes no ticket and no fields")
    with app._pg_connect() as conn:
        with conn.transaction():
            # Not app._pg_set_caller_role: a Director's write there also ends autonomous mode (see review_trials).
            conn.execute("SELECT set_config('ticket_board.caller_role', %s, true)", (caller_role,))
            row = conn.execute("SELECT ticket_board.model_results_facts()::text AS result").fetchone()
    result = row["result"] if isinstance(row, dict) else row[0]
    if isinstance(result, (bytes, bytearray, memoryview)):
        result = bytes(result).decode("utf-8", errors="replace")
    return {"report": report(json.loads(result))}


def add_read_parser(subparsers: Any) -> None:
    if not review_trials.offered():
        return
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "model-results", help="how each model's finished tickets did, by complexity: first-time passes, rounds, time and tokens")
    parser.add_argument("--json", action="store_true", help="print JSON, with every ticket's own figures")


def run_read(board_url: str | None, as_json: bool) -> int:
    url, socket_path = write_client.resolve_endpoint(board_url, None)
    client = write_client.TicketBoardWriteClient(url, "director", socket_path=socket_path, socket_disabled=socket_path is None,
                                                 write_token=write_client.DEFAULT_WRITE_TOKEN)
    try:
        result = client._post(f"/actions/{OPERATION}", {})["report"]
    except write_client.TicketBoardWriteError as exc:
        print(f"ticket-board-read: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2) if as_json else describe(result))
    return 0
