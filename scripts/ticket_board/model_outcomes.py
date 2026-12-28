"""What the tries of other models came to (SYRD-1102): each ticket's outcome, the Director's notice and the report.

`facts` is ticket_board.model_try_facts(). A ticket is evidence for the setting it started with, and only if that setting
alone brought it to its first submission. Whatever came after, at whatever setting, is part of what it cost.
"""

from __future__ import annotations

import statistics
from collections import Counter
from typing import Any, Mapping, Sequence

try:
    from . import model_choice, model_cost, model_results, review_comparison, ticket_causes
    from .model_choice import Setting
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import ticket_causes  # type: ignore[no-redef]
    import model_choice  # type: ignore[no-redef]
    import model_cost  # type: ignore[no-redef]
    import model_results  # type: ignore[no-redef]
    import review_comparison  # type: ignore[no-redef]
    from model_choice import Setting  # type: ignore[no-redef]

_KINDS = (("input_tokens", "input"), ("cached_tokens", "cached"), ("cache_write_tokens", "cache write"), ("output_tokens", "output"))


def _sum(rounds: Sequence[Mapping[str, Any]], key: str) -> float | None:
    """A part of a figure is not the figure."""
    return None if not rounds or any(one[key] is None for one in rounds) else sum(one[key] for one in rounds)


def _paid(rounds: Sequence[Mapping[str, Any]], way: str) -> list[Mapping[str, Any]]:
    """The rounds paid this way: a ticket can go on with another when the credits run out."""
    return [one for one in rounds if model_cost.way_of(one["runtime"], one["counted_model"] or one["model"]) == way]


def outcome(ticket: dict[str, Any], decision: Mapping[str, Any], *, plan: str) -> dict[str, Any]:
    """One finished ticket. `why` is why it is no evidence, and '' when it is."""
    setting = Setting(decision["runtime"], decision["model"], decision["effort"])
    read = model_results.read(ticket)
    path = model_results._path(ticket) or []
    handed_in, _seconds = model_results._first_submission(ticket, path)
    rounds = model_results._own(ticket["rounds"])
    built = model_results._own(r for r in ticket["rounds"] if not r["audits"])
    first = [r for r in built if handed_in is not None and r["at"] <= handed_in + model_results.SKEW_SECONDS]
    by = model_results._built_by(first)
    why = decision["ended_why"] and f"it could not start: {decision['ended_why']}"
    if not why and not ticket["commit"]:
        why = "it was finished without a commit"
    if not why and read["rounds"] is None:
        why = "no review of it is recorded"
    if not why and ticket["level"] != decision["level"]:
        why = "its rating was corrected"
    if not why and any(r["fallback"] for r in first):
        why = "it was built on a provider fallback"
    if not why and read["unknown"]:
        why = read["unknown"]
    if not why and by != [model_results._combo(*setting)]:
        why = f"it was built with {', '.join(model_results.name(one) for one in by) or 'a model nobody recorded'}"
    whole = model_results.NOT_RECORDED not in read["auditors"]
    kinds = {title: _sum(rounds, key) for key, title in _KINDS} if whole else {title: None for _key, title in _KINDS}
    used = model_cost.together([model_cost.used(r, plan=plan) for r in rounds]) if whole else model_cost.UNKNOWN
    return {
        "id": ticket["id"], "level": decision["level"], "setting": setting, "tried": decision["tried"], "guarded": decision["guarded"],
        "ways": tuple(decision["ways"]),
        "decided_at": decision["decided_at"], "done_at": ticket["done_at"], "why": why or "", "auditors": read["auditors"],
        "rounds": read["rounds"], "sent_back": read["sent_back"], "missed": read["missed"], "seconds": read["seconds"],
        "used": used, "kinds": kinds, "requests": _sum(rounds, "calls") if whole else None, "usd": _sum(_paid(built, model_cost.CREDITS), "rated_usd"),
        "waited": _sum(_paid(built, model_cost.FREE), "waited_seconds"),
        # The same with none as zero, for a repair's to be added to: a ticket not paid that way says nothing above.
        "spent": {"usd": ticket_causes.total(one["rated_usd"] for one in _paid(built, model_cost.CREDITS)),
                  "waited": ticket_causes.total(one["waited_seconds"] for one in _paid(built, model_cost.FREE))},
    }


def _repair_use(ticket: Mapping[str, Any], *, plan: str) -> dict[str, Any] | None:
    """What a done repair used, as part of the ticket it is counted with; None where the record is not whole."""
    read = model_results.read(ticket)
    if not (read["whole_work"] and read["whole_audit"]):
        return None
    rounds = model_results._own(ticket["rounds"])
    built = model_results._own(r for r in ticket["rounds"] if not r["audits"])
    part = lambda way, key: ticket_causes.total(one[key] for one in _paid(built, way))  # noqa: E731
    return {"used": model_cost.together([model_cost.used(r, plan=plan) for r in rounds]),
            "kinds": {title: _sum(rounds, key) for key, title in _KINDS}, "requests": _sum(rounds, "calls"),
            "usd": part(model_cost.CREDITS, "rated_usd"), "waited": part(model_cost.FREE, "waited_seconds")}


def _with_repairs(one: dict[str, Any], uses: Sequence[dict[str, Any] | None]) -> None:
    """The ticket's cost is its own and its repairs', and not known where one of them is not (SYRD-1232)."""
    whole = [use for use in uses if use is not None]
    known = len(whole) == len(uses)
    sum_of = lambda key, own: ticket_causes.total([own, *(use[key] for use in whole)]) if known else None  # noqa: E731
    one["used"] = model_cost.together([one["used"], *(use["used"] for use in whole)]) if known else model_cost.UNKNOWN
    one["kinds"] = {title: ticket_causes.total([own, *(use["kinds"][title] for use in whole)]) if known else None
                    for title, own in one["kinds"].items()}
    one["requests"] = sum_of("requests", one["requests"])
    for key in ("usd", "waited"):
        added = ticket_causes.total(use[key] for use in whole) if known else None
        one["spent"][key] = ticket_causes.total([one["spent"][key], added])
        if added != 0:  # repairs that used none leave the figure as it is: a ticket on a plan says no dollars
            one[key] = one["spent"][key]


def outcomes(facts: Mapping[str, Any], *, plan: str) -> list[dict[str, Any]]:
    decided = {one["ticket_id"]: one for one in facts["decisions"]}
    repaired = ticket_causes.repairs(facts.get("causes"))
    entries = {t["id"]: t for t in [*(facts.get("repairs") or []), *facts["tickets"]]}
    found = []
    for ticket in facts["tickets"]:
        one = outcome(ticket, decided[ticket["id"]], plan=plan)
        its = repaired.of.get(one["id"])
        if its:
            one["repairs"] = [repair for repair, _state in its]
            one["repair_ways"] = sorted({model_cost.way_of(r["runtime"], r["counted_model"] or r["model"]) for repair in one["repairs"]
                                         if repair in entries for r in entries[repair]["rounds"] if not r["audits"]})
            _with_repairs(one, [_repair_use(entries[repair], plan=plan) if state == "done" and repair in entries else None
                                for repair, state in its])
        if one["id"] in repaired.counted_with:  # its cost is the ticket's that caused it, so no comparison counts it here too
            one["counted_with"], one["used"] = repaired.counted_with[one["id"]], model_cost.UNKNOWN
        found.append(one)
    return found


def evidence(found: Sequence[dict[str, Any]], level: int) -> list[dict[str, Any]]:
    return [t for t in found if t["level"] == level and not t["why"]]


# What it says.

def _total(used: Mapping[str, float] | None) -> float | None:
    return None if used is None else sum(used.values())


def _average(values: Sequence[float | None]) -> tuple[float | None, int, int]:
    known = [v for v in values if v is not None]
    return (statistics.fmean(known) if known else None), len(known), len(values) - len(known)


def _said(values: Sequence[float | None], show: Any) -> str:
    value, known, unknown = _average(values)
    if value is None:
        return f"not known ({unknown} left out)" if unknown else "not known"
    return f"{show(value)} over {known}" + (f" ({unknown} not known and left out)" if unknown else "")


def _points(value: float) -> str:
    return f"{value:.2f}% of a week's allowance"


def _costed(tickets: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Without the repairs: their cost is counted with the tickets that caused them (SYRD-1232)."""
    return [t for t in tickets if not t.get("counted_with")]


def _use(setting: Setting, tickets: Sequence[dict[str, Any]], measure: str) -> str:
    """The use in the measure it was judged by."""
    if tickets and not _costed(tickets):
        return ticket_causes.NONE_HERE
    tickets = _costed(tickets)
    if measure == "tokens":
        return _said([_total(t["used"].tokens) for t in tickets], lambda v: f"{v:,.0f} weighted tokens")
    if measure == "costs_us":
        free = model_cost.COSTS_NOTHING.get(setting.way)
        said = _said([_total(t["used"].costs_us) for t in tickets], _points)
        return f"{said}; what {model_cost.WAYS[setting.way]} paid for is free, because {free}" if free else said
    if setting.way == model_cost.CREDITS:
        # The same rated dollars, back from the scale that lets Audit's part be added.
        return _said([_total(t["used"].points) for t in tickets], lambda v: f"use worth {v:.2f}% of a Claude plan's week")
    return _said([_total(t["used"].points) for t in tickets], _points)


def _named(key: str) -> str:
    setting = model_choice.setting_of(key)
    return setting.said() if setting else key


def figures(setting: Setting, tickets: Sequence[dict[str, Any]], measure: str) -> str:
    return (f"{_use(setting, tickets, measure)} a ticket, review rounds {_said([t['rounds'] for t in tickets], '{:.1f}'.format)}, "
            f"time to the first submission {_said([t['seconds'] for t in tickets], review_comparison._time)}")


def notice(level: int, changes: Sequence[dict[str, Any]], found: Sequence[dict[str, Any]]) -> str:
    """The one notice of a change. It names no ticket: which ones were tries is only for `model-tries`."""
    out = [f"Complexity {level}: the board changed what implementers start with. Nothing to decide; please tell the User in "
           "the next report."]
    for change in changes:
        new, old = (model_choice.setting_of(change[key]) for key in ("to", "from"))
        of = lambda one: [t for t in found if t["setting"] == one]  # noqa: E731
        ways = [model_cost.WAYS[change[key]] for key in ("way", "over") if key in change]
        where = f"On {ways[0]}"
        if change.get("open"):
            where = f"Where a role can use both, it no longer starts with {ways[1]}, unless that is its own"
        elif "over" in change:
            where = f"Where a role can use both, {ways[0]} now come before {ways[1]}"
        out.append(f"{where}: {new.said()} instead of {old.said()}. Why: {change['why']}. "
                   f"{new.said()}: {figures(new, of(new), change['measure'])}. {old.said()}: {figures(old, of(old), change['measure'])}.")
    out.append("All figures: ticket-board-read model-tries. To keep a level as it is: ticket-board-write model-tries --pin LEVEL.")
    return "\n".join(out)


def report(facts: Mapping[str, Any]) -> dict[str, Any]:
    levels = facts["levels"]
    plan = next((one["state"].get("plan") for one in levels.values() if one["state"].get("plan")), "")
    found = outcomes(facts, plan=plan)
    open_now = [d for d in facts["decisions"] if d["state"] not in ("done", "cancelled")]
    # The finished repairs of a ticket that is no evidence, or not among these: their cost is in no row.
    evidenced = {t["id"] for t in found if not t["why"]}
    nowhere = ticket_causes.outside(ticket_causes.repairs(facts.get("causes")), evidenced)
    out = []
    for level in (1, 2, 3):
        state = (levels.get(str(level)) or {}).get("state") or {}
        offers, best = state.get("offers") or {}, state.get("best") or {}
        here = [t for t in found if t["level"] == level]
        good = evidence(found, level)
        settings = dict.fromkeys([key for offer in offers.values() for key in offer["settings"]] + [t["setting"].key for t in here])
        rows = []
        for key in settings:
            setting = model_choice.setting_of(key)
            mine = [t for t in good if t["setting"] == setting]
            offer = offers.get(setting.way) or {}
            now = best.get(setting.way, offer.get("normal")) == key
            if not mine and not now:
                continue
            costed = _costed(mine)
            only_repairs = bool(mine) and not costed
            # Dollars and waiting show for the way they are paid, and where a repair was paid that way.
            paid = lambda way, key, show: (  # noqa: E731
                (ticket_causes.NONE_HERE if only_repairs else _said([t[key] for t in costed], show)) if setting.way == way else
                _said([t["spent"][key] for t in costed], show) if any(way in t.get("repair_ways", ()) for t in costed) else None)
            rows.append({
                "setting": setting.said(), "way": setting.way, "normal": offer.get("normal") == key, "now": now,
                "tickets": len(mine), "enough": len(mine) >= review_comparison.ENOUGH,
                "use": _use(setting, mine, model_choice.measure_of(setting.way)), "costs_us": _use(setting, mine, "costs_us"),
                "credits_usd": paid(model_cost.CREDITS, "usd", "${:.2f}".format),
                "tokens": {kind: _average([t["kinds"][kind] for t in costed])[0] for _key, kind in _KINDS},
                "tokens_not_known": _average([t["kinds"]["input"] for t in costed])[2],
                "requests": ticket_causes.NONE_HERE if only_repairs else _said([t["requests"] for t in costed], "{:.0f}".format),
                "rounds": _said([t["rounds"] for t in mine], "{:.1f}".format),
                "sent_back": _said([t["sent_back"] for t in mine], "{:.2f}".format),
                "missed": _said([t["missed"] for t in mine if t["sent_back"]], "{:.1f}".format) if any(t["sent_back"] for t in mine) else "",
                "seconds": _said([t["seconds"] for t in mine], review_comparison._time),
                "waited": paid(model_cost.FREE, "waited", review_comparison._time),
                "ids": [t["id"] for t in mine]})
            for name, count in (("repairs", len(mine) - len(costed)), ("repaired", sum(bool(t.get("repairs")) for t in costed)),
                                ("repairs_in_no_row", sum(t["id"] in nowhere for t in mine))):
                if count:
                    rows[-1][name] = count
        ids = {t["id"] for t in here}
        lost = sum(repair in ids or first in ids for repair, first in nowhere.items())
        out.append({
            **({"repairs_in_no_row": lost} if lost else {}),
            "level": level, "pinned": level in (facts["settings"].get("pinned") or []), "rows": rows,
            "cheaper": [[model_cost.WAYS[one], model_cost.WAYS[two]] for one, two, _key in state.get("cheaper") or []],
            "best_not_free": _named(state["not_free"]) if state.get("not_free") else "",
            "left_out": dict(Counter(t["why"] for t in here if t["why"])),
            "changes": (levels.get(str(level)) or {}).get("changes") or [],
        })
    tried = lambda d: {"id": d["ticket_id"], "role": d["role"], "level": d["level"],  # noqa: E731
                       "setting": Setting(d["runtime"], d["model"], d["effort"]).said(), "ended": d["ended_why"]}
    return {
        "settings": facts["settings"], "plan": plan, "levels": out, "mapped": {
            key: sorted(entries) for key, entries in (facts["mappings"] or {}).items() if entries},
        "tries_now": [tried(d) for d in open_now if d["tried"]],
        "tries_done": [tried(d) for d in facts["decisions"] if d["tried"] and d["state"] in ("done", "cancelled")],
        "decided": len(facts["decisions"]),
        "no_rate": sorted({r["counted_model"] for t in [*facts["tickets"], *(facts.get("repairs") or [])] for r in t["rounds"]
                           if r["runtime"] in ("claude", "claude-sdk") and r["counted_model"] and not model_cost.has_rate(r["counted_model"])}),
    }


def describe(result: Mapping[str, Any]) -> str:
    settings = result["settings"]
    out = [f"Tries are {'on: chance gives 1 in ' + str(settings['one_in']) + ' rated tickets another model or effort' if settings['enabled'] else 'off'}."]
    if result["mapped"]:
        out.append("Pinned by the project's own mapping: " + "; ".join(f"{key} level {', '.join(levels)}" for key, levels in result["mapped"].items()) + ".")
    for level in result["levels"]:
        out += ["", f"Complexity {level['level']}" + (" (pinned)" if level["pinned"] else "")]
        if not level["rows"]:
            out.append("  Nothing is known yet: every ticket starts with the level table.")
        for row in level["rows"]:
            marks = [mark for mark, on in (("used now", row["now"]), ("the level table's", row["normal"])) if on]
            out.append(f"  {row['setting']}{' (' + ', '.join(marks) + ')' if marks else ''}: {row['tickets']} "
                       f"ticket{'' if row['tickets'] == 1 else 's'}" + ("" if row["enough"] else f"; too few to judge ({review_comparison.ENOUGH} are needed)"))
            if not row["tickets"]:
                continue
            kinds = ", ".join(f"{review_comparison._tokens(round(value))} {kind}" for kind, value in row["tokens"].items() if value is not None)
            unsaid = ticket_causes.NONE_HERE if row.get("repairs") == row["tickets"] else "not known"
            lost = row.get("repairs_in_no_row")
            lines = [("Paid with", model_cost.WAYS.get(row["way"], "not known")), ("Used, whole ticket", row["use"]), ("Costs us", row["costs_us"]),
                     ("API credits used", row["credits_usd"]),
                     ("Tokens by kind", (kinds or unsaid) + (f" ({row['tokens_not_known']} not known and left out)" if kinds and row["tokens_not_known"] else "")),
                     ("Requests", row["requests"]), ("Review rounds", row["rounds"]), ("Sent back after sign-off", row["sent_back"]),
                     ("Problems found afterwards", row["missed"]), ("Time to first submission", row["seconds"]),
                     ("Waited, repairs included" if row.get("repaired") else "Of it, waited for the provider", row["waited"]),
                     ("Repairs, counted with their cause", None if not row.get("repairs") else str(row["repairs"]) + (
                         f", but {lost} of a ticket in no row: that cost is in none" if lost else "")),
                     ("Repaired later, repairs included", str(row["repaired"]) if row.get("repaired") else None)]
            out += [f"    {title:<32}{text}" for title, text in lines if text]
        lost = level.get("repairs_in_no_row")
        if lost:
            out.append(f"  {lost} repair{'' if lost == 1 else 's'} of a ticket that is in no row: the cost is in none.")
        out += [f"  Where a role can use both, {one} come before {two}." for one, two in level["cheaper"]]
        if level["best_not_free"]:
            out.append(f"  Best that is not free: {level['best_not_free']}.")
        if level["left_out"]:
            out.append("  Left out: " + "; ".join(f"{count} because {why}" for why, count in level["left_out"].items()) + ".")
        out += [f"  Changed: {_named(c['from'])} to {_named(c['to'])}: {c['why']}." for c in level["changes"][-5:]]
    for title, key in (("Tries going on", "tries_now"), ("Tries finished", "tries_done")):
        if result[key]:
            out += ["", f"{title} ({len(result[key])})"]
            out += [f"  {t['id']}, complexity {t['level']}, {t['role']}: {t['setting']}" + (f"; ended: {t['ended']}" if t["ended"] else "")
                    for t in result[key]]
    if result["no_rate"]:
        out += ["", f"No list price is recorded for {', '.join(result['no_rate'])}, so what it uses is not known (model_cost.py)."]
    plan = result["plan"] if result["plan"] in model_cost.CLAUDE_POINTS_PER_USD else ""
    out += ["", "How use is measured: agy says what is left of its allowance, and each ticket is a difference of two readings (error about "
                f"{model_cost.ERRORS[model_cost.AGY]:.0%}).",
            "Claude does not, so its tokens are rated at the list prices, and one week of the plan is taken for "
            + ("$950 on Max 5x, from what syrd had used when it reached the limit (error about " if plan else "that of a Max 5x plan, because this one is not known (error about ")
            + f"{model_cost.ERRORS[model_cost.CLAUDE if plan else model_cost.CLAUDE_UNKNOWN_PLAN]:.0%}).",
            "Free models are compared by tokens, weighted by kind. A difference counts only if it is larger than these errors and",
            f"than chance explains, on {review_comparison.ENOUGH} tickets each side. Codex, GLM and Copilot are not tried: their use cannot be measured yet."]
    return "\n".join(out)
