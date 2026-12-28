"""How a trial's tickets compare with the rest (SYRD-1082): the arithmetic, from what the board measured, and its text.

`facts` is ticket_board.review_trial_facts(). Every figure is a median with the number of tickets it is a median of, a
figure the board does not know is left out of its median, and there is no score: each figure stands alone. A trial's
finished tickets with a commit are compared, level by level, with the finished tickets no trial has marked, and with
those of them the same role finished before the trial.
"""

from __future__ import annotations

import statistics
from collections import Counter
from datetime import datetime
from typing import Any, Callable, Collection, Iterable

try:
    from . import ticket_causes
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import ticket_causes  # type: ignore[no-redef]

#: Fewer tickets than this on either side is too few to judge.
ENOUGH = 10
_EFFORT = {"less": -1, "normal": 0, "more": 1}
_DOCS = "audit_documentation_kick_back"


def rebase_only(reviews: list[dict[str, Any]]) -> set[int]:
    """Which of a ticket's reviews ended only because main had moved, and are no round of their own: Audit found nothing
    to fix and by the next review the work stands on another base, or Audit approved it, the Publisher could not move it
    (`parent_return`, SYRD-1137) and Audit approved it again. One that found something is a round, whatever was done about it."""
    found = set()
    for i, (this, following) in enumerate(zip(reviews, reviews[1:])):
        if this["action"] == "audit_sign_off" and following["action"] == "audit_sign_off" and this.get("parent_return"):
            found.add(i)
        if this["action"] != "audit_kick_back" or not this["base"] or not following["base"]:
            continue
        if this["problems"] == 0 and this["base"] != following["base"]:
            found.add(i)
    return found


def figures(ticket: dict[str, Any], since: float | None) -> dict[str, float | None]:
    """One ticket's figures. None is not known; for a ticket older than the measuring that is most of them."""
    past, reviews = ticket["past"], ticket["reviews"]
    # An older ticket that had not been to Audit when the measuring began has had every review measured.
    whole = past is None or (past["reviews"] == 0 and since is not None and (ticket["done_at"] or 0) >= since)
    before = 0 if past is None else past["reviews"]
    apart, docs = rebase_only(reviews), {i for i, r in enumerate(reviews) if r["action"] == _DOCS}
    own = [r for i, r in enumerate(reviews) if i not in apart | docs]
    measured = whole and bool(reviews)
    work = ticket["implementation_seconds"] if ticket["implementation_periods"] else (None if past is None else 0)
    worked_before = 0 if past is None else past["implementation_seconds"]
    returns, answered = ticket["final_returns"], ticket["missed_answers"]
    return {
        "visits": None if before is None or not before + len(reviews) else before + len(reviews),
        "rounds": len(own) if measured else None,
        "rebases": len(apart) if measured else None,
        "docs": len(docs) if measured else None,
        "problems": sum(r["problems"] for r in own) if measured else None,
        "effort": statistics.median(_EFFORT[r["effort"]] for r in reviews) if measured else None,
        "implementer_tokens": ticket["implementer_tokens"],
        "audit_tokens": ticket["audit_tokens"],
        "implementation_seconds": None if work is None or worked_before is None else work + worked_before,
        "review_seconds": ticket["review_seconds"] if whole else None,
        "final_returns": returns if whole else None,
        "missed": ticket["missed"] if whole and answered >= returns else None,
    }


def _ran_on(session: dict[str, Any]) -> str:
    return f"{session['runtime']} / {session['model'] or 'model not recorded'}"


def _models(ticket: dict[str, Any]) -> list[str]:
    """Each runtime and model that worked on it; a runtime alone only when its model was never recorded."""
    named = {s["runtime"] for s in ticket["sessions"] if s["model"]}
    return sorted({_ran_on(s) for s in ticket["sessions"] if s["model"] or s["runtime"] not in named})


def _same_model(one: str, other: str) -> bool:
    return one.lower().removesuffix("[1m]") == other.lower().removesuffix("[1m]")


def why_apart(ticket: dict[str, Any], trial: dict[str, Any], by_hand: bool) -> str:
    """Why a marked ticket is not the trial's own work, or '' when it is."""
    sessions = ticket["sessions"]
    others = {s["role"] for s in sessions} | ({ticket["role"]} if ticket["role"] else set())
    others.discard(trial["role"])
    if others:
        return f"{', '.join(sorted(others))} worked on it"
    if not sessions:
        return "the board has no record of what model did it"
    for session in sessions:
        if session["fallback"]:
            return f"it fell back to {_ran_on(session)}"
        if (session["runtime"] != trial["runtime"]
                or (session["family"] and trial["family"] and session["family"] != trial["family"])
                or (trial["model"] and session["model"] and not _same_model(session["model"], trial["model"]))):
            return f"it ran on {_ran_on(session)}"
    if not by_hand and ticket["first_work_at"] is not None and ticket["first_work_at"] < trial["started_at"]:
        return "work on it began before the trial"
    return ""


def _group(tickets: list[dict[str, Any]], since: float | None, nowhere: Collection[str]) -> dict[str, Any]:
    rows = [figures(t, since) for t in tickets]
    # A repair's tokens are in the figures of the ticket that caused it (SYRD-1232), so not here again.
    known = {key: [row[key] for t, row in zip(tickets, rows)
                   if row[key] is not None and not (key in _TOKENS and t.get("counted_with"))] for key in _TITLES}
    repairs = sum(bool(t.get("counted_with")) for t in tickets)
    lost = sum(t["id"] in nowhere for t in tickets)  # repairs here whose cost no group has
    return {
        "tickets": len(tickets),
        **({"repairs": repairs} if repairs else {}),
        **({"repairs_in_no_group": lost} if lost else {}),
        "past": sum(t["past"] is not None for t in tickets),
        "figures": {key: {"median": statistics.median(values) if values else None, "tickets": len(values)}
                    for key, values in known.items()},
        "efforts": dict(Counter(r["effort"] for t, row in zip(tickets, rows) if row["effort"] is not None
                                for r in t["reviews"])),
        "level_verdicts": dict(Counter(t["level_verdict"] for t in tickets if t["level_verdict"])),
    }


def _levels(tickets: Iterable[dict[str, Any]]) -> list[int | None]:
    return sorted({t["level"] for t in tickets}, key=lambda level: (level is None, level or 0))


_TOKENS = ("implementer_tokens", "audit_tokens")


def _own_tokens(ticket: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """What a ticket itself used. One Audit never looked at used none of Audit's; anything else unsaid is not known."""
    if ticket is None:
        return None, None
    audit = ticket["audit_tokens"]
    if audit is None and not ticket["reviews"] and ticket["past"] is None:
        audit = 0
    return ticket["implementer_tokens"], audit


def _charged(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """Every ticket, with its repairs' tokens added to the first ticket of a chain (SYRD-1232); a repair is marked."""
    found = ticket_causes.repairs(facts.get("causes"))
    by_id = {t["id"]: t for t in facts["tickets"]}
    out = []
    for ticket in facts["tickets"]:
        ticket = dict(ticket)
        if ticket["id"] in found.counted_with:
            ticket["counted_with"] = found.counted_with[ticket["id"]]
        repaired = [_own_tokens(by_id.get(repair)) if state == "done" else (None, None)
                    for repair, state in found.of.get(ticket["id"], [])]
        mine = _own_tokens(ticket)
        for number, figure in enumerate(_TOKENS):
            added = ticket_causes.total(costs[number] for costs in repaired)
            if added != 0:  # repairs that used none leave the figure as it is
                ticket[figure] = ticket_causes.total([mine[number], added])
        out.append(ticket)
    return out


def _rest(facts: dict[str, Any]) -> list[dict[str, Any]]:
    return [t for t in facts["tickets"] if t["done"] and t["commit"] and not t["trials"]]


def baseline(facts: dict[str, Any]) -> dict[str, Any]:
    """Every trial, and what the tickets of no trial measure: what a trial will be compared with."""
    facts = {**facts, "tickets": _charged(facts)}
    rest = _rest(facts)
    nowhere = ticket_causes.outside(ticket_causes.repairs(facts.get("causes")), {t["id"] for t in rest})
    return {
        **({"repairs_in_no_group": len(nowhere)} if nowhere else {}),
        "trials": [{**{k: v for k, v in trial.items() if k != "id"},
                    "marked": sum(str(trial["id"]) in t["trials"] for t in facts["tickets"])}
                   for trial in facts["trials"]],
        "without_commit": sum(t["done"] and not t["commit"] and not t["trials"] for t in facts["tickets"]),
        "levels": [{"level": level, "groups": {"others": _group([t for t in rest if t["level"] == level], facts["since"], nowhere)}}
                   for level in _levels(rest)],
    }


def compare(facts: dict[str, Any], name: str) -> dict[str, Any]:
    trial = next((t for t in facts["trials"] if t["name"] == name.strip().lower()), None)
    if trial is None:
        raise ValueError(f"no trial named {name}")
    key = str(trial["id"])
    facts = {**facts, "tickets": _charged(facts)}
    marked = [t for t in facts["tickets"] if key in t["trials"]]
    finished = [t for t in marked if t["done"]]
    apart, own = [], []
    for ticket in (t for t in finished if t["commit"]):
        why = why_apart(ticket, trial, ticket["trials"][key])
        if why:
            apart.append({"id": ticket["id"], "level": ticket["level"], "why": why,
                          "ran_on": _models(ticket)})
        else:
            own.append(ticket)
    rest = _rest(facts)
    before = [t for t in rest if t["role"] == trial["role"] and (t["done_at"] or 0) < trial["started_at"]]
    # Only the levels the trial has are shown, so a repair's cost can go to a ticket that is in no group here.
    shown = {t["id"] for t in [*own, *rest] if t["level"] in _levels(own)}
    nowhere = ticket_causes.outside(ticket_causes.repairs(facts.get("causes")), shown)
    levels = []
    for level in _levels(own):
        groups = {who: _group([t for t in tickets if t["level"] == level], facts["since"], nowhere)
                  for who, tickets in (("trial", own), ("others", rest), ("before", before))}
        mine = groups["trial"]
        levels.append({
            "level": level, "groups": groups,
            "enough": {side: min(mine["tickets"], groups[side]["tickets"]) >= ENOUGH for side in ("others", "before")},
            "enough_by_figure": {figure: {side: min(mine["figures"][figure]["tickets"],
                                                    groups[side]["figures"][figure]["tickets"]) >= ENOUGH
                                          for side in ("others", "before")} for figure in _TITLES},
        })
    return {
        "trial": {k: v for k, v in trial.items() if k != "id"},
        "marked": len(marked), "compared": len(own), "apart": apart,
        **({"repairs_in_no_group": len(nowhere)} if nowhere else {}),
        "without_commit": [t["id"] for t in finished if not t["commit"]],
        "not_finished": [t["id"] for t in marked if not t["closed"]],
        "cancelled": [t["id"] for t in marked if t["closed"] and not t["done"]],
        "tickets": [{"id": t["id"], "level": t["level"], "ran_on": _models(t)}
                    for t in own],
        "levels": levels,
    }


# The text.

def _number(value: float) -> str:
    return f"{value:.1f}".removesuffix(".0")


def _tokens(value: float) -> str:
    return f"{value / 1e6:.1f}M" if value >= 1e6 else f"{value / 1e3:.0f}k" if value >= 1e4 else _number(value)


def _time(value: float) -> str:
    minutes = round(value / 60)
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def _effort(value: float) -> str:
    names = {number: name for name, number in _EFFORT.items()}
    return names.get(value) or ("less to normal" if value < 0 else "normal to more")


_ROWS: tuple[tuple[str, str, Callable[[float], str]], ...] = (
    ("visits", "Reviews by Audit, of any kind", _number),
    ("rounds", "Review rounds on the work", _number),
    ("rebases", "Returns only for a moved main", _number),
    ("docs", "Kick-backs for documentation", _number),
    ("problems", "Problems to fix", _number),
    ("effort", "Audit's effort", _effort),
    ("implementer_tokens", "Implementer's tokens", _tokens),
    ("audit_tokens", "Audit's tokens", _tokens),
    ("implementation_seconds", "Time in implementation", _time),
    ("review_seconds", "Time in review", _time),
    ("final_returns", "Returns from Final Sign-Off", _number),
    ("missed", "Problems Audit missed", _number),
)
_TITLES = tuple(key for key, _title, _show in _ROWS)


def _day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M")


def _head(trial: dict[str, Any]) -> str:
    state = f"stopped {_day(trial['stopped_at'])}" if trial["stopped_at"] else "marks by hand only" if trial["by_hand"] else "on"
    return (f"{trial['name']}: {trial['role']} on {trial['runtime']}{' / ' + trial['model'] if trial['model'] else ''}, "
            f"{state}, started {_day(trial['started_at'])}")


def _counts(counts: dict[str, int], order: Iterable[str]) -> str:
    return ", ".join(f"{counts[key]} {key.replace('_', ' ')}" for key in order if counts.get(key)) or "none"


def _table(level: dict[str, Any], names: dict[str, str]) -> list[str]:
    groups = level["groups"]
    lines = ["", f"Complexity {level['level'] or 'not rated'}: " + "; ".join(
        f"{names[who]} {group['tickets']} ticket{'' if group['tickets'] == 1 else 's'}"
        + (f" ({group['past']} from before the board measured)" if group["past"] else "") for who, group in groups.items())]
    for side, enough in level.get("enough", {}).items():
        if not enough:
            lines.append(f"  Too few tickets to judge against {names[side]}: {groups['trial']['tickets']} and "
                         f"{groups[side]['tickets']}; {ENOUGH} are needed on each side.")
    cells = [["median (tickets)", *(names[who] for who in groups)]]
    for key, title, show in _ROWS:
        row = [title]
        for who, group in groups.items():
            figure = group["figures"][key]
            few = who != "trial" and "enough_by_figure" in level and not level["enough_by_figure"][key][who]
            row.append((show(figure["median"]) if figure["tickets"] else "-") + f" ({figure['tickets']})" + (" *" if few else ""))
        cells.append(row)
    cells.append(["Audit's effort answers", *(_counts(g["efforts"], _EFFORT) for g in groups.values())])
    cells.append(["Audit on the level", *(_counts(g["level_verdicts"], ("fit", "too_low", "too_high", "unrated"))
                                          for g in groups.values())])
    widths = [max(len(row[i]) for row in cells) for i in range(len(cells[0]))]
    lines += ["  " + "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in cells]
    if any(not ok for sides in level.get("enough_by_figure", {}).values() for ok in sides.values()):
        lines.append(f"  * too few tickets to judge: fewer than {ENOUGH} with this figure on one side")
    if any(group.get("repairs") for group in groups.values()):
        lost = ", ".join(f"{group['repairs_in_no_group']} of {names[who]}" for who, group in groups.items() if group.get("repairs_in_no_group"))
        lines.append("  A repair's tokens count with the ticket that caused it, not here"
                     + (f"; of a ticket in no group, so counted nowhere: {lost}" if lost else ""))
    return lines


def _nowhere(report: dict[str, Any]) -> list[str]:
    count = report.get("repairs_in_no_group", 0)
    return [f"{count} repair{'' if count == 1 else 's'} of a ticket that is in no group above: the cost is in none."] if count else []


def describe_baseline(report: dict[str, Any]) -> str:
    lines = ["Trials:"] + [f"  {_head(t)}; {t['marked']} marked" for t in report["trials"]] if report["trials"] else ["No trials."]
    lines += ["", f"Finished tickets of no trial ({report['without_commit']} without a commit left out):"]
    for level in report["levels"]:
        lines += _table(level, {"others": "all"})
    return "\n".join([*lines, *_nowhere(report)])


def describe(report: dict[str, Any]) -> str:
    trial = report["trial"]
    lines = [f"Trial {_head(trial)}",
             f"{report['marked']} marked: {report['compared']} compared, {len(report['apart'])} counted apart, "
             f"{len(report['without_commit'])} left out without a commit, {len(report['not_finished'])} not finished, "
             f"{len(report['cancelled'])} cancelled"]
    lines += [f"  Ran on {what}: {n} ticket{'' if n == 1 else 's'}"
              for what, n in sorted(Counter(w for t in report["tickets"] for w in t["ran_on"]).items())]
    lines += [f"  Apart: {t['id']}, {t['why']}" for t in report["apart"]]
    if not report["levels"]:
        lines.append(f"No finished ticket to compare yet: too few to judge ({ENOUGH} are needed on each side).")
    names = {"trial": "trial", "others": "all others", "before": f"{trial['role']} before"}
    for level in report["levels"]:
        lines += _table(level, names)
    return "\n".join([*lines, *_nowhere(report)])
