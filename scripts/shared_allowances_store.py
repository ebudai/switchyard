"""The host's record of the allowances its projects share: root's SQLite file, and every decision made on it (SYRD-1104).

One row a reservation, keyed by the project and the id its board gave the ask, so an ask read again after a crash or a
lost answer gets the answer it already has. `settle` takes what all boards said in one pass and decides in one
transaction, which is committed before any board is told: of two projects that ask for the last part at once, the one that
asked first gets it, and the other is refused.

What is left, for an account:

* credits: the User's amount less what every project's turns cost since the reset day, or since the User last said how
  much was left. Every board counts from the moment it is told (`since`), so a count from another period is not used;
* OpenRouter: the provider's own counter, the newest any project read, less what running tickets sent since; from the
  next UTC day on, the whole limit again.

Either is None while it is not known, and a ticket that asks then starts. Of what is left, each reservation holds back its
need less what its ticket used, and never less than a tenth of the need while it is open. Going over is counted, not stopped.

A board is not trusted with more than its own rows: amounts are bounded (`clean_report`), a project has at most `MOST_OPEN`
reservations, one with no use for a day or whose board is silent for an hour holds nothing back, and the User can leave a
project out.
"""

from __future__ import annotations

import calendar
import json
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

FREE, CREDITS = "openrouter_free", "anthropic_api_credits"
ALLOWANCES = (FREE, CREDITS)
UNITS = {FREE: "requests", CREDITS: "dollars"}
NAMES = {FREE: "free OpenRouter requests", CREDITS: "API credits"}
#: OpenRouter's limit for free models, for the whole account.
A_MINUTE = 20
#: OpenRouter's maximum daily free request limit ($10+ credit tier).
MAX_FREE_LIMIT = 1000.0
#: An open reservation holds back at least this part of its need: a ticket that used it all may still be sent back.
FLOOR = 0.1
SILENT_SECONDS, IDLE_SECONDS = 3600.0, 86400.0
#: A refusal from a project that has gone silent counts for this long.
REFUSAL_SECONDS = 86400.0
#: A turn that was already running when the credits ended may finish after it; an answer this much later is news.
ANSWER_AFTER = {FREE: 0.0, CREDITS: 900.0}
MOST_OPEN = 20
MOST_NEED = {FREE: 1000.0, CREDITS: 1000.0}
MOST_USED = 1e6
MOST_ASKS = 200
ASK_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (project TEXT PRIMARY KEY, seen REAL NOT NULL, said TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (allowance TEXT NOT NULL, account TEXT NOT NULL, known TEXT NOT NULL, PRIMARY KEY (allowance, account));
CREATE TABLE IF NOT EXISTS reservations (
    project TEXT NOT NULL, ask TEXT NOT NULL, allowance TEXT NOT NULL, account TEXT NOT NULL,
    need REAL NOT NULL, used REAL NOT NULL DEFAULT 0, counted REAL NOT NULL DEFAULT 0,
    answer TEXT NOT NULL CHECK (answer IN ('granted', 'refused')), why TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL, moved REAL NOT NULL, released REAL,
    PRIMARY KEY (project, ask)
);
"""


class RecordError(RuntimeError):
    pass


def _number(value: Any, most: float, least: float = 0.0) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < least:
        return None
    return min(float(value), most)


def clean_report(answer: Any, *, now: float) -> dict[str, Any] | None:
    """What a board said, with every field checked and bounded; None from a board that is older than this."""
    if not isinstance(answer, dict) or not answer.get("available"):
        return None
    reading = answer.get("reading") if isinstance(answer.get("reading"), dict) else {}
    read_age = _number(answer.get("read_seconds"), 1e9)
    said: dict[str, Any] = {"uses": [one for one in ALLOWANCES if one in (reading.get("uses") or [])], "asks": [], "refused": {},
                            "answered": {}, "read_age": read_age, "proxies": int(_number(reading.get("proxies"), 50) or 0)}
    spent = reading.get("spent") if isinstance(reading.get("spent"), dict) else {}
    since, dollars = _number(spent.get("since"), 1e11), _number(spent.get("dollars"), MOST_USED)
    if since is not None and dollars is not None:
        said["spent"] = {"since": since, "dollars": dollars}
    counter = reading.get("counter") if isinstance(reading.get("counter"), dict) else {}
    limit, remaining, read_at = (_number(counter.get("limit"), MAX_FREE_LIMIT, 1), _number(counter.get("remaining"), MAX_FREE_LIMIT),
                                 _number(counter.get("read_at"), now + 60))
    if None not in (limit, remaining, read_at):
        said["counter"] = {"limit": limit, "remaining": min(remaining, limit), "read_at": min(read_at, now)}
    for allowance in ALLOWANCES:
        refused = (answer.get("refused") or {}).get(allowance) if isinstance(answer.get("refused"), dict) else None
        at, until = ((_number(refused.get("at"), now), _number(refused.get("until"), 1e11)) if isinstance(refused, dict) else (None, None))
        if at is not None and until is not None and until > now:
            said["refused"][allowance] = {"at": at, "until": until}
        answered = _number((reading.get("answered") or {}).get(allowance), now) if isinstance(reading.get("answered"), dict) else None
        if answered is not None:
            said["answered"][allowance] = answered
    for ask in (answer.get("asks") if isinstance(answer.get("asks"), list) else [])[:MOST_ASKS]:
        need = _number(ask.get("need"), 1e9) if isinstance(ask, dict) else None
        if not need or ask.get("allowance") not in ALLOWANCES or not ASK_ID.fullmatch(str(ask.get("id"))):
            continue
        said["asks"].append({"id": str(ask["id"]), "allowance": ask["allowance"], "need": need, "used": _number(ask.get("used"), MOST_USED) or 0.0,
                             "started": ask.get("started") is True, "answer": str(ask.get("answer") or ""), "ended": ask.get("ended") is True,
                             "asked_at": _number(ask.get("asked_at"), now) or now})
    return said


def month_start(reset_day: int, now: float) -> float:
    """The last time the credits were given, 00:00 UTC of `reset_day`, or of a shorter month's last day."""
    at = datetime.fromtimestamp(now, timezone.utc)
    year, month = at.year, at.month
    for _ in range(2):
        day = min(reset_day, calendar.monthrange(year, month)[1])
        start = datetime(year, month, day, tzinfo=timezone.utc).timestamp()
        if start <= now:
            return start
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    raise AssertionError("a month begins at least once in two")


def next_month_start(reset_day: int, now: float) -> float:
    return month_start(reset_day, month_start(reset_day, now) + 32 * 86400.0 + (3 * 86400.0 if reset_day > 28 else 0.0))


def next_utc_day(now: float) -> float:
    day = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return (day + timedelta(days=1)).timestamp()


def account_of(config: Mapping[str, Any], project: str, allowance: str) -> str:
    return str(((config["projects"].get(project) or {}).get("accounts") or {}).get(allowance) or "default")


def left_out(config: Mapping[str, Any], project: str) -> bool:
    return bool((config["projects"].get(project) or {}).get("off"))


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        try:
            fresh = not self.path.exists()
            self.db = sqlite3.connect(str(self.path), isolation_level=None, timeout=10.0)
            self.db.row_factory = sqlite3.Row
            if fresh:
                os.chmod(self.path, 0o600)
            self.db.execute("PRAGMA synchronous=FULL")
            if self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RecordError(f"{self.path} is damaged")
            self.db.executescript(SCHEMA)
        except (sqlite3.Error, OSError) as exc:
            raise RecordError(f"{self.path}: {exc}") from None

    def close(self) -> None:
        self.db.close()

    # -- one pass

    def settle(self, reports: Mapping[str, Mapping[str, Any]], config: Mapping[str, Any], *, now: float | None = None
               ) -> dict[str, dict[str, Any]]:
        """`{project: {"answer": ..., "asks": {id: ...}}}` for every project that reported, already saved."""
        now = time.time() if now is None else now
        try:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                asked = self._take(reports, config, now)
                self._accounts(config, now)
                answers = self._decide(asked, reports, config, now)
                found = {project: self._answer(project, reports[project], config, answers.get(project, {}), now) for project in reports}
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
        except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            raise RecordError(f"{self.path}: {exc}") from None
        return found

    def _take(self, reports: Mapping[str, Mapping[str, Any]], config: Mapping[str, Any], now: float) -> list[tuple[float, str, dict[str, Any]]]:
        """Bring every reporting project's rows up to date; the asks that have no answer yet."""
        asked = []
        for project, said in reports.items():
            if left_out(config, project):
                self.db.execute("DELETE FROM reservations WHERE project = ?", (project,))
                self.db.execute("DELETE FROM projects WHERE project = ?", (project,))
                continue
            if said["read_age"] is None or said["read_age"] <= SILENT_SECONDS:  # else its listener is gone, and with it its word
                kept = {key: said[key] for key in ("uses", "refused", "answered", "proxies", "counter", "spent") if key in said}
                before = self.db.execute("SELECT said FROM projects WHERE project = ?", (project,)).fetchone()
                if before is not None and "spent" not in kept and "spent" in (old := json.loads(before["said"])):
                    kept["spent"] = old["spent"]
                self.db.execute("INSERT INTO projects VALUES (?, ?, ?) ON CONFLICT (project) DO UPDATE SET seen = excluded.seen, said = excluded.said",
                                (project, now, json.dumps(kept)))
            rows = {row["ask"]: row for row in self.db.execute("SELECT * FROM reservations WHERE project = ? AND released IS NULL", (project,))}
            for ask in said["asks"]:
                account = account_of(config, project, ask["allowance"])
                row = rows.pop(ask["id"], None)
                if row is None:
                    if ask["ended"]:
                        continue
                    if self.db.execute("SELECT 1 FROM reservations WHERE project = ? AND ask = ?", (project, ask["id"])).fetchone():
                        # Given back while its board was silent, and the ticket still runs.
                        self.db.execute("UPDATE reservations SET released = NULL, used = ?, moved = ? WHERE project = ? AND ask = ?",
                                        (ask["used"], now, project, ask["id"]))
                    elif ask["answer"] == "refused":
                        continue
                    elif ask["answer"] == "granted" or ask["started"]:  # it runs already: counted whatever is left
                        self._insert(project, ask, account, "granted", "it was running already", now)
                    else:
                        asked.append((ask["asked_at"], project, {**ask, "account": account}))
                    continue
                if ask["used"] != row["used"]:
                    self.db.execute("UPDATE reservations SET used = ?, moved = ? WHERE project = ? AND ask = ?", (ask["used"], now, project, ask["id"]))
                if ask["started"] and row["answer"] == "refused":
                    self.db.execute("UPDATE reservations SET answer = 'granted', moved = ? WHERE project = ? AND ask = ?", (now, project, ask["id"]))
                if account != row["account"]:
                    self.db.execute("UPDATE reservations SET account = ? WHERE project = ? AND ask = ?", (account, project, ask["id"]))
                if ask["ended"]:
                    rows[ask["id"]] = row
            for ask_id in rows:  # ended, or no longer named at all
                self.db.execute("UPDATE reservations SET released = ? WHERE project = ? AND ask = ?", (now, project, ask_id))
        self.db.execute("UPDATE reservations SET released = ? WHERE released IS NULL AND project NOT IN (SELECT project FROM projects WHERE seen > ?)",
                        (now, now - SILENT_SECONDS))
        self.db.execute("DELETE FROM reservations WHERE released < ?", (now - 7 * 86400.0,))
        self.db.execute("DELETE FROM projects WHERE seen < ?", (now - 45 * 86400.0,))  # longer than any month's credits
        return sorted(asked, key=lambda one: (one[0], one[1], one[2]["id"]))

    def _insert(self, project: str, ask: Mapping[str, Any], account: str, answer: str, why: str, now: float) -> None:
        self.db.execute("INSERT INTO reservations (project, ask, allowance, account, need, used, counted, answer, why, at, moved) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (project, ask["id"], ask["allowance"], account, min(ask["need"], MOST_NEED[ask["allowance"]]), ask["used"], ask["used"],
                         answer, why, now, now))

    def _said(self) -> dict[str, dict[str, Any]]:
        return {row["project"]: {**json.loads(row["said"]), "seen": row["seen"]} for row in self.db.execute("SELECT * FROM projects ORDER BY project")}

    def _known(self, allowance: str, account: str) -> dict[str, Any]:
        row = self.db.execute("SELECT known FROM accounts WHERE allowance = ? AND account = ?", (allowance, account)).fetchone()
        return json.loads(row["known"]) if row else {}

    def _accounts(self, config: Mapping[str, Any], now: float) -> None:
        """OpenRouter's newest counter, and the refusal that stands, for every account a project uses."""
        said = self._said()
        for allowance in ALLOWANCES:
            for account in {account_of(config, project, allowance) for project in said}:
                members = {project: one for project, one in said.items() if account_of(config, project, allowance) == account}
                known = self._known(allowance, account)
                counters = [one["counter"] for one in members.values() if allowance == FREE and "counter" in one]
                if counters:
                    prev = known.get("counter")
                    day = max(next_utc_day(c["read_at"]) for c in counters)
                    prev_day = next_utc_day(prev["read_at"]) if prev is not None else 0.0
                    changed = False
                    if day > prev_day:
                        same_day = [c for c in counters if next_utc_day(c["read_at"]) == day]
                        limit = min(c["limit"] for c in same_day)
                        best = min(same_day, key=lambda c: (min(c["remaining"], limit), -c["read_at"]))
                        known["counter"] = {"limit": limit, "remaining": min(best["remaining"], limit), "read_at": best["read_at"]}
                        changed = True
                    elif day == prev_day and prev is not None:
                        same_day = [c for c in counters if next_utc_day(c["read_at"]) == day]
                        limit = min(prev["limit"], *(c["limit"] for c in same_day))
                        best = min(same_day, key=lambda c: (min(c["remaining"], limit), -c["read_at"]))
                        remaining = min(prev["remaining"], best["remaining"], limit)
                        if remaining < prev["remaining"] or limit < prev["limit"]:
                            read_at = best["read_at"] if best["remaining"] <= prev["remaining"] else prev["read_at"]
                            known["counter"] = {"limit": limit, "remaining": remaining, "read_at": max(read_at, prev["read_at"])}
                            changed = True
                        else:
                            confirming = [c["read_at"] for c in same_day if min(c["remaining"], limit) <= prev["remaining"]]
                            newest = max(confirming, default=0.0)
                            if newest > prev["read_at"]:
                                known["counter"] = {"limit": limit, "remaining": remaining, "read_at": newest}
                                changed = True
                    if changed:
                        self.db.execute("UPDATE reservations SET counted = used WHERE allowance = ? AND account = ?", (allowance, account))
                standing = []
                for project, one in members.items():
                    refused = one["refused"].get(allowance)
                    if refused is None or now - one["seen"] > REFUSAL_SECONDS:
                        continue
                    refused = {**refused, "until": min(refused["until"], self._renewed(config, allowance, account, refused["at"]))}
                    if refused["until"] <= now:
                        continue
                    if any(its["answered"].get(allowance, 0.0) > refused["at"] + ANSWER_AFTER[allowance] for its in members.values()):
                        continue
                    if refused["at"] < self._corrected(config, allowance, account):
                        continue
                    standing.append({**refused, "project": project})
                known["refused"] = max(standing, key=lambda one: one["until"], default=None)
                self.db.execute("INSERT INTO accounts VALUES (?, ?, ?) ON CONFLICT (allowance, account) DO UPDATE SET known = excluded.known",
                                (allowance, account, json.dumps(known)))

    @staticmethod
    def _renewed(config: Mapping[str, Any], allowance: str, account: str, at: float) -> float:
        """When the allowance next begins anew. No refusal outlasts that, whatever its board says: while one stands nobody
        starts, so no answer could end it."""
        one = config["credits"].get(account)
        return next_utc_day(at) if allowance == FREE else next_month_start(one["reset_day"] if one else 1, at)

    @staticmethod
    def _corrected(config: Mapping[str, Any], allowance: str, account: str) -> float:
        """When the User last said how much is left."""
        return float((config["credits"].get(account) or {}).get("left_at") or 0.0) if allowance == CREDITS else 0.0

    # -- what is left

    def since(self, config: Mapping[str, Any], account: str, now: float) -> float | None:
        """From when the credits' use counts."""
        one = config["credits"].get(account)
        return None if one is None else max(month_start(one["reset_day"], now), float(one.get("left_at") or 0.0))

    def budget(self, allowance: str, account: str, config: Mapping[str, Any], now: float) -> dict[str, Any]:
        """`{amount, left, reset_at, missing}`; `left` is None while it is not known, `missing` who has not counted yet."""
        if allowance == FREE:
            counter = self._known(allowance, account).get("counter")
            if counter is None:
                return {"amount": None, "left": None, "reset_at": next_utc_day(now), "missing": []}
            remaining = counter["remaining"] if next_utc_day(counter["read_at"]) == next_utc_day(now) else counter["limit"]
            row = self.db.execute("SELECT total(max(used - counted, 0)) AS sent FROM reservations WHERE allowance = ? AND account = ? "
                                  "AND answer = 'granted' AND (released IS NULL OR released > ?)",
                                  (allowance, account, counter["read_at"])).fetchone()
            return {"amount": counter["limit"], "left": max(remaining - row["sent"], 0.0), "reset_at": next_utc_day(now), "missing": []}
        one, since = config["credits"].get(account), self.since(config, account, now)
        if one is None or since is None:
            return {"amount": None, "left": None, "reset_at": None, "missing": []}
        spent, missing = 0.0, []
        for project, its in self._said().items():
            if account_of(config, project, allowance) != account:
                continue
            if (its.get("spent") or {}).get("since") == since:
                spent += its["spent"]["dollars"]
            elif allowance in its["uses"] and now - its["seen"] <= SILENT_SECONDS:
                missing.append(project)
        start = one["left"] if one.get("left") is not None and float(one.get("left_at") or 0.0) >= month_start(one["reset_day"], now) else one["amount"]
        return {"amount": one["amount"], "left": max(start - spent, 0.0), "reset_at": next_month_start(one["reset_day"], now), "missing": missing}

    def spenders(self, config: Mapping[str, Any], now: float) -> list[str]:
        """For the User: which project says it spent how much of the credits. Each project's own word, so it is named."""
        found = []
        for project, its in self._said().items():
            account = account_of(config, project, CREDITS)
            if its.get("spent") and its["spent"]["since"] == self.since(config, account, now) and its["spent"]["dollars"]:
                found.append(f"  {project} reports {amount(CREDITS, its['spent']['dollars'])} of API credits spent"
                             + ("" if account == "default" else f" ({account})"))
        return found

    def held_back(self, allowance: str, account: str, now: float) -> dict[str, float]:
        """What each project's open reservations hold back."""
        found: dict[str, float] = {}
        for row in self.db.execute("SELECT * FROM reservations WHERE allowance = ? AND account = ? AND answer = 'granted' AND released IS NULL "
                                   "AND moved > ?", (allowance, account, now - IDLE_SECONDS)):
            found[row["project"]] = found.get(row["project"], 0.0) + self._outstanding(row["need"], row["used"])
        return found

    @staticmethod
    def _outstanding(need: float, used: float) -> float:
        return max(need - used, need * FLOOR)

    # -- the answers

    def _decide(self, asked: list[tuple[float, str, dict[str, Any]]], reports: Mapping[str, Any], config: Mapping[str, Any], now: float
                ) -> dict[str, dict[str, Any]]:
        """First come, first served; every grant counts before the next ask is looked at."""
        answers: dict[str, dict[str, Any]] = {}
        for _at, project, ask in asked:
            allowance, account = ask["allowance"], ask["account"]
            budget, refused = self.budget(allowance, account, config, now), self._known(allowance, account).get("refused")
            wanted = self._outstanding(min(ask["need"], MOST_NEED[allowance]), ask["used"])
            count = self.db.execute("SELECT count(*) FROM reservations WHERE project = ? AND answer = 'granted' AND released IS NULL", (project,)).fetchone()[0]
            answer, why = "granted", ""
            if refused is not None:
                answer, why = "refused", f"the provider refused {'this project' if refused['project'] == project else refused['project']}"
            elif count >= MOST_OPEN:
                answer, why = "refused", f"this project already has {MOST_OPEN} reservations"
            elif budget["left"] is None:
                why = "what is left is not known"
            elif budget["missing"]:
                continue  # a new period began a moment ago; the next pass knows
            else:
                free = budget["left"] - sum(self.held_back(allowance, account, now).values())
                if free < wanted:
                    answer, why = "refused", (f"{amount(allowance, max(free, 0.0))} not reserved, {amount(allowance, wanted)} needed")
            self._insert(project, ask, account, answer, why, now)
        for project in reports:
            open_asks = {ask["id"] for ask in reports[project]["asks"] if not ask["answer"] and not ask["ended"]}
            answers[project] = {row["ask"]: {"answer": row["answer"], "why": row["why"]} for row in self.db.execute(
                "SELECT ask, answer, why FROM reservations WHERE project = ? AND released IS NULL", (project,)) if row["ask"] in open_asks}
        return answers

    def summary(self, config: Mapping[str, Any], now: float, *, project: str | None = None) -> list[dict[str, Any]]:
        """Every allowance and account in use, or those one project uses: amounts and project names, no tickets."""
        said, found = self._said(), []
        for allowance in ALLOWANCES:
            users: dict[str, list[str]] = {}
            for name, one in said.items():
                if allowance in one["uses"]:
                    users.setdefault(account_of(config, name, allowance), []).append(name)
            if project is None and allowance == CREDITS:
                for account in config["credits"]:
                    users.setdefault(account, [])
            for account, names in sorted(users.items()):
                if project is not None and project not in names:
                    continue
                budget, held = self.budget(allowance, account, config, now), self.held_back(allowance, account, now)
                found.append({"allowance": allowance, "account": account, "amount": budget["amount"],
                              "left": None if budget["missing"] else budget["left"],  # not known until every project has counted
                              "reset_at": budget["reset_at"], "reserved": {name: round(value, 2) for name, value in sorted(held.items())},
                              "projects": sorted(names), "refused": self._known(allowance, account).get("refused"),
                              "silent": sorted(name for name in names if now - said[name]["seen"] > SILENT_SECONDS)})
        return found

    def _answer(self, project: str, said: Mapping[str, Any], config: Mapping[str, Any], asks: Mapping[str, Any], now: float) -> dict[str, Any]:
        if left_out(config, project):
            return {"answer": {"off": True}, "asks": {}}
        answer: dict[str, Any] = {"allowances": self.summary(config, now, project=project), "refused": {}, "since": {}}
        since = self.since(config, account_of(config, project, CREDITS), now)
        if since is not None:
            answer["since"][CREDITS] = since
        for allowance in ALLOWANCES:
            refused = self._known(allowance, account_of(config, project, allowance)).get("refused")
            if refused is not None and refused["project"] != project:
                answer["refused"][allowance] = {"until": refused["until"], "project": refused["project"]}
        account = account_of(config, project, FREE)
        proxies = sum(one["proxies"] for name, one in self._said().items()
                      if account_of(config, name, FREE) == account and now - one["seen"] <= SILENT_SECONDS)
        if proxies:
            answer["a_minute"] = max(A_MINUTE // proxies, 1)
        return {"answer": answer, "asks": dict(asks)}


def amount(allowance: str, value: float) -> str:
    return f"${value:.2f}" if allowance == CREDITS else f"{value:.0f} requests"


def lines(summary: list[Mapping[str, Any]]) -> list[str]:
    """The summary for a person: `switchyard status` and the service's own `status`."""
    found = []
    for one in summary:
        name = NAMES.get(one["allowance"], one["allowance"]) + ("" if one["account"] == "default" else f" ({one['account']})")
        left = "left: unknown" if one["left"] is None else f"left: {amount(one['allowance'], one['left'])} of {amount(one['allowance'], one['amount'])}"
        if one["reset_at"] is not None:
            left += f", more from {datetime.fromtimestamp(one['reset_at'], timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
        held = {name: amount(one["allowance"], value) for name, value in one["reserved"].items()}
        reserved = "nothing reserved"
        if held:
            total = amount(one["allowance"], sum(one["reserved"].values()))
            reserved = f"reserved: {total} ({', '.join(f'{name} {value}' for name, value in held.items())})"
        found.append(f"  {name}: {left}; {reserved}; used by {', '.join(one['projects']) or 'no project yet'}")
        if one["refused"]:
            until = datetime.fromtimestamp(one["refused"]["until"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            found.append(f"    the provider refused {one['refused']['project']}: no project starts a ticket on it until {until}, or until one is answered again")
        if one["silent"]:
            found.append(f"    not heard from for an hour: {', '.join(one['silent'])}")
    return found
