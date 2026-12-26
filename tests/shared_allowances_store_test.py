#!/usr/bin/env python3
"""SYRD-1104: the host's record of what projects share, and its service, without boards: who gets the last part, what is
left on which day, what a board may say, and what happens when the record cannot be read."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import shared_allowances as service, shared_allowances_store as store, user_notify_setup as setup  # noqa: E402
from scripts.ticket_board import openrouter_free, openrouter_proxy, shared_allowance  # noqa: E402

FREE, CREDITS = store.FREE, store.CREDITS
CHECKS = 0
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc).timestamp()
DAY = 86400.0


def check(cond: object, detail: object = "") -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def at(*parts: int) -> float:
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


class Project:
    """What one board says."""

    def __init__(self, name: str) -> None:
        self.name, self.asks, self.reading, self.refused, self.read_age = name, [], {"uses": [FREE, CREDITS]}, {}, 1.0

    def ask(self, need: float, allowance: str = CREDITS, *, at: float = NOW, **more: Any) -> str:
        self.asks.append({"id": str(uuid.uuid4()), "allowance": allowance, "need": need, "started": False, "answer": "", "ended": False,
                          "asked_at": at, "used": None, **more})
        return self.asks[-1]["id"]

    def of(self, ask: str) -> dict[str, Any]:
        return next(one for one in self.asks if one["id"] == ask)

    def spent(self, dollars: float, since: float) -> None:
        self.reading["spent"] = {"since": since, "dollars": dollars}

    def raw(self) -> dict[str, Any]:
        return {"available": True, "heard_seconds": 1.0, "answer": {}, "reading": self.reading, "read_seconds": self.read_age,
                "refused": self.refused, "asks": self.asks}


class Host:
    def __init__(self, folder: Path, *projects: str, amount: float | None = 100.0, **config: Any) -> None:
        self.ledger = store.Ledger(folder / f"{uuid.uuid4().hex}.sqlite3")
        self.projects = {name: Project(name) for name in projects}
        self.config = {"credits": {} if amount is None else {"default": {"amount": amount, "reset_day": 1}}, "projects": {}, **config}
        self.now = NOW

    def __getitem__(self, name: str) -> Project:
        return self.projects[name]

    def counted(self, **dollars: float) -> None:
        """Every project has counted its dollars for the period that runs."""
        for name, one in self.projects.items():
            one.spent(dollars.get(name, 0.0), self.ledger.since(self.config, "default", self.now))

    def settle(self, *only: str) -> dict[str, dict[str, Any]]:
        """One pass; the boards take up their answers."""
        reports = {name: store.clean_report(json.loads(json.dumps(one.raw())), now=self.now) for name, one in self.projects.items()
                   if not only or name in only}
        found = self.ledger.settle(reports, self.config, now=self.now)
        for name in reports:
            for ask, answer in found[name]["asks"].items():
                self[name].of(ask)["answer"] = answer["answer"]
        return found

    def left(self, allowance: str = CREDITS) -> float | None:
        return self.ledger.budget(allowance, "default", self.config, self.now)["left"]

    def held(self, allowance: str = CREDITS) -> dict[str, float]:
        return self.ledger.held_back(allowance, "default", self.now)


def the_last_part(folder: Path) -> None:
    host = Host(folder, "one", "two")
    host.counted(one=50.0, two=20.0)
    first, second = host["two"].ask(20.0, at=NOW - 9), host["one"].ask(20.0, at=NOW - 8)
    small = host["one"].ask(8.0, at=NOW - 7)
    found = host.settle()
    check(found["two"]["asks"][first]["answer"] == "granted", "who asked first gets it, whatever the order of the boards")
    check(found["one"]["asks"][second] == {"answer": "refused", "why": "$10.00 not reserved, $20.00 needed"}, found["one"])
    check(found["one"]["asks"][small]["answer"] == "granted", "a smaller ticket may still use what is left")
    check(host.held() == {"two": 20.0, "one": 8.0}, host.held())
    # Exactly the last part, and not a cent more.
    exact, over = host["one"].ask(2.0, at=NOW - 6), host["two"].ask(0.01, at=NOW - 5)
    found = host.settle()
    check(found["one"]["asks"][exact]["answer"] == "granted" and found["two"]["asks"][over]["answer"] == "refused", found)
    # The answer was saved before it was sent: lost, it is given again, though nothing is left now.
    host["two"].of(first)["answer"] = host["one"].of(second)["answer"] = ""
    found = host.settle()
    check((found["two"]["asks"][first]["answer"], found["one"]["asks"][second]["answer"]) == ("granted", "refused"), found)
    check(host.held() == {"two": 20.0, "one": 10.0}, "and nothing is reserved twice")


def used_and_given_back(folder: Path) -> None:
    host = Host(folder, "one", "two")
    host.counted(one=60.0)
    ticket = host["one"].ask(30.0)
    host.settle()
    host["one"].of(ticket)["used"] = 12.0
    host.counted(one=72.0)
    host.settle()
    check((host.left(), host.held()) == (28.0, {"one": 18.0}), "what was used replaces the estimate")
    host["one"].of(ticket)["used"] = 45.0  # more than reserved: it goes on, and only a tenth stays held back for another round
    host.counted(one=95.0)
    host.settle()
    check((host.left(), host.held(), host["one"].of(ticket)["answer"]) == (5.0, {"one": 3.0}, "granted"), (host.left(), host.held()))
    refused = host["two"].ask(3.0)
    check(host.settle()["two"]["asks"][refused]["answer"] == "refused", "and the other project sees the difference at once")
    host["one"].of(ticket)["ended"] = True
    host.settle()
    check(host.held() == {}, "the rest is given back at the end")
    again = host["two"].ask(3.0)
    check(host.settle()["two"]["asks"][again]["answer"] == "granted", "for another ticket")
    host["two"].asks.clear()
    host.settle()
    check(host.held() == {}, "an ask the board names no more is given back too")


def gone(folder: Path) -> None:
    host = Host(folder, "one", "two")
    host.counted()
    ticket = host["one"].ask(80.0)
    host.settle()
    host.now += store.SILENT_SECONDS - 60
    host.settle("two")
    check(host.held() == {"one": 80.0}, "a board that is silent for a while keeps its share")
    host.now += 120
    host.settle("two")
    check(host.held() == {}, "and for an hour, not")
    host.settle()
    check(host.held() == {"one": 80.0}, "its ticket still runs when it is back, and is counted again")
    # The board answers, but its listener is dead.
    host["one"].read_age = store.SILENT_SECONDS + 1
    host.now += store.SILENT_SECONDS + 60
    host.settle()
    check(host.held() == {}, "a listener that is gone holds nothing back")
    host["one"].read_age = 1.0
    host.settle()
    check(host.held() == {"one": 80.0})
    host.now += store.IDLE_SECONDS + 1
    host.settle()
    check(host.held() == {}, "a ticket that used nothing for a day neither")
    host["one"].of(ticket)["used"] = 1.0
    host.settle()
    check(host.held() == {"one": 79.0}, "until it goes on")


def credits_left(folder: Path) -> None:
    check(store.month_start(1, NOW) == at(2026, 12, 1) and store.next_month_start(1, NOW) == at(2027, 1, 1))
    check(store.month_start(24, NOW) == at(2026, 12, 24) and store.month_start(25, NOW) == at(2026, 11, 25))
    check(store.month_start(31, at(2027, 3, 1)) == at(2027, 2, 28) and store.next_month_start(31, at(2027, 3, 1)) == at(2027, 3, 31))
    check(store.next_month_start(31, at(2027, 1, 31, 5)) == at(2027, 2, 28) and store.next_month_start(31, at(2027, 2, 28, 5)) == at(2027, 3, 31))
    check(store.next_month_start(15, at(2026, 12, 20)) == at(2027, 1, 15))
    host = Host(folder, "one", "two")
    found = host.settle()
    check(found["one"]["answer"]["since"] == {CREDITS: at(2026, 12, 1)}, found)
    ticket = host["one"].ask(10.0)
    check(host.settle()["one"]["asks"] == {}, "nobody has counted yet, so nothing is said yet")
    host["one"].spent(40.0, at(2026, 12, 1))
    check(host.settle()["one"]["asks"] == {}, "nor while one project has not")
    host["two"].spent(55.0, at(2026, 12, 1))
    check(host.settle()["one"]["asks"][ticket]["answer"] == "refused" and host.left() == 5.0, "the use of all projects together")
    # The reset day: the whole amount again, from what is used since.
    host.now = at(2027, 1, 1, 0, 0) + 30
    found = host.settle()
    check(found["two"]["answer"]["since"] == {CREDITS: at(2027, 1, 1)}, found["two"])
    check(host.left() == 100.0, "what last month's credits paid for is no use of these")
    shown = store.lines(host.ledger.summary(host.config, host.now))[1]
    check("API credits: left: unknown, more from 2027-02-01" in shown, ("and nothing is shown as full before everybody has counted", shown))
    host.counted(one=1.0)
    host.settle()
    check(host.left() == 99.0, host.left())
    # The User says what is left: what was used before that moment counts no more, and a wrong count is put right.
    host.config["credits"]["default"].update(left=30.0, left_at=host.now + 100)
    host.now += 200
    host.counted(two=4.0)
    host.settle()
    check(host.left() == 26.0 and host.ledger.since(host.config, "default", host.now) == at(2027, 1, 1) + 130, host.left())
    host.now = at(2027, 2, 1, 1)
    host.counted()
    host.settle()
    check(host.left() == 100.0, "until the next reset day")
    # A pass whose reading has no `spent` keeps the project's last reported spend.
    host.counted(one=40.0)
    host.settle()
    check(host.left() == 60.0, host.left())
    host["one"].reading.pop("spent", None)
    host.settle()
    check(host.left() == 60.0, "a reading without spent keeps the last spend")
    # Nobody said how much there is.
    host = Host(folder, "one", amount=None)
    ticket = host["one"].ask(10.0)
    found = host.settle()["one"]
    check(found["asks"][ticket] == {"answer": "granted", "why": "what is left is not known"} and found["answer"]["since"] == {}, found)
    line = store.lines(host.ledger.summary(host.config, host.now))
    check("API credits: left: unknown; reserved: $10.00 (one $10.00); used by one" in line[1], line)
    # Two accounts do not touch each other.
    host = Host(folder, "one", "two", projects={"two": {"accounts": {CREDITS: "work"}}})
    host.config["credits"]["work"] = {"amount": 5.0, "reset_day": 1}
    host.counted(one=99.0)
    a, b = host["one"].ask(4.0), host["two"].ask(4.0)
    found = host.settle()
    check((found["one"]["asks"][a]["answer"], found["two"]["asks"][b]["answer"]) == ("refused", "granted"), found)
    check([one["account"] for one in found["two"]["answer"]["allowances"] if one["allowance"] == CREDITS] == ["work"], "and see only their own")
    host["one"].refused = {CREDITS: {"at": NOW - 10, "until": NOW + DAY}}
    host["two"].spent(0.0, at(2026, 12, 1))
    again = host["two"].ask(0.5)
    found = host.settle()["two"]
    check(found["answer"]["refused"] == {} and found["asks"][again]["answer"] == "granted", "a refusal is the account's too")


def requests_left(folder: Path) -> None:
    host = Host(folder, "one", "two")
    ticket = host["one"].ask(180.0, FREE)
    check(host.settle()["one"]["asks"][ticket] == {"answer": "granted", "why": "what is left is not known"}, "no counter read yet")
    check(host.left(FREE) is None)
    host["one"].reading["counter"] = {"limit": 1000, "remaining": 400, "read_at": NOW - 600}
    host["two"].reading["counter"] = {"limit": 1000, "remaining": 300, "read_at": NOW - 5}
    host.settle()
    check(host.left(FREE) == 300.0, "the newest counter any project read")
    host["one"].of(ticket)["used"] = 50
    host.settle()
    check((host.left(FREE), host.held(FREE)) == (250.0, {"one": 130.0}), "requests sent since it was read are off it")
    refused, small = host["two"].ask(180.0, FREE, at=NOW - 1), host["two"].ask(75.0, FREE)
    found = host.settle()["two"]["asks"]
    check((found[refused]["answer"], found[small]["answer"]) == ("refused", "granted"), found)
    host.now += 10
    host["two"].reading["counter"] = {"limit": 1000, "remaining": 245, "read_at": NOW + 8}
    host.settle()
    check(host.left(FREE) == 245.0, "and a newer reading has them in it")
    host["one"].of(ticket).update(used=60, ended=True)
    host.settle()
    check(host.left(FREE) == 235.0, "a ticket that ended since is still off it")
    # A project cannot raise the daily free limit or raise remaining within the same UTC day (SYRD-1104 audit point 3).
    host["one"].reading["counter"] = {"limit": 1000, "remaining": 3, "read_at": host.now + 1}
    host.now += 2
    host.settle()
    check(host.left(FREE) == 3.0, host.left(FREE))
    host["two"].reading["counter"] = {"limit": 1_000_000, "remaining": 1_000_000, "read_at": host.now + 1}
    host.now += 2
    host.settle()
    budget = host.ledger.budget(FREE, "default", host.config, host.now)
    check((budget["amount"], budget["left"]) == (1000.0, 3.0), budget)
    host.now = at(2026, 12, 25, 0, 1)
    host["one"].reading.pop("counter", None)
    host["two"].reading.pop("counter", None)
    host.settle()
    check(host.left(FREE) == 1000.0, "the next day begins full")
    host["one"].reading["counter"] = {"limit": 1000, "remaining": 990, "read_at": host.now}
    host.settle()
    check(host.left(FREE) == 990.0, "the next UTC day resets to the new day's counter")
    # A newer reading with the same remaining still advances counted, so requests are not double-counted (SYRD-1104 r2 point 2).
    host["one"].reading["counter"] = {"limit": 1000, "remaining": 100, "read_at": host.now + 1}
    host.now += 2
    host.settle()
    recount_t = host["one"].ask(20.0, FREE)
    check(host.settle()["one"]["asks"][recount_t]["answer"] == "granted")
    host["one"].of(recount_t)["used"] = 60.0
    host.settle()
    check(host.left(FREE) == 40.0, host.left(FREE))
    host["two"].reading["counter"] = {"limit": 1_000_000, "remaining": 1_000_000, "read_at": host.now + 1}
    host.now += 2
    host.settle()
    check(host.left(FREE) == 40.0, "a forged higher counter does not reset counted")
    host["one"].reading["counter"] = {"limit": 1000, "remaining": 100, "read_at": host.now + 1}
    host.now += 2
    host.settle()
    check(host.left(FREE) == 100.0, ("a newer reading at the same remaining clears double-counted requests", host.left(FREE)))
    host["one"].of(recount_t)["ended"] = True
    # First report of a new day is still capped at MAX_FREE_LIMIT (1000).
    host.now = at(2026, 12, 26, 0, 1)
    host["one"].reading.pop("counter", None)
    host["two"].reading["counter"] = {"limit": 1_000_000, "remaining": 1_000_000, "read_at": host.now}
    host.settle()
    budget = host.ledger.budget(FREE, "default", host.config, host.now)
    check((budget["amount"], budget["left"]) == (1000.0, 1000.0), budget)
    # Limit cannot rise within a UTC day.
    host.now = at(2026, 12, 27, 0, 1)
    host["one"].reading["counter"] = {"limit": 50, "remaining": 40, "read_at": host.now}
    host["two"].reading.pop("counter", None)
    host.settle()
    host["two"].reading["counter"] = {"limit": 1000, "remaining": 40, "read_at": host.now + 5}
    host.now += 6
    host.settle()
    budget = host.ledger.budget(FREE, "default", host.config, host.now)
    check((budget["amount"], budget["left"]) == (50.0, 40.0), budget)
    # The requests a minute.
    host["one"].reading["proxies"], host["two"].reading["proxies"] = 1, 2
    found = host.settle()
    check([found[name]["answer"]["a_minute"] for name in ("one", "two")] == [6, 6], "twenty among three panes")
    host["two"].reading["proxies"] = 60
    check(host.settle()["one"]["answer"]["a_minute"] == 1, "never none")


def refusals(folder: Path) -> None:
    host = Host(folder, "one", "two", "three")
    host.counted()
    host["one"].refused = {CREDITS: {"at": NOW - 10, "until": NOW + 5 * DAY}}
    waiting = host["two"].ask(1.0)
    found = host.settle()
    check(found["two"]["asks"][waiting] == {"answer": "refused", "why": "the provider refused one"}, "though the count says there is something left")
    check(found["two"]["answer"]["refused"] == found["three"]["answer"]["refused"] == {CREDITS: {"until": NOW + 5 * DAY, "project": "one"}}, found["two"])
    check(found["one"]["answer"]["refused"] == {}, "its own board knows")
    host["two"].reading["answered"] = {CREDITS: NOW + 60}
    host.now += 1000
    check(host.settle()["three"]["answer"]["refused"] != {}, "a turn that was already running ends")
    host["two"].reading["answered"] = {CREDITS: NOW + 950}
    check(host.settle()["three"]["answer"]["refused"] == {}, "a later one that was answered ends the refusal for the others")
    host["two"].reading["answered"] = {}
    host.settle()
    host["one"].refused = {}
    check(host.settle()["three"]["answer"]["refused"] == {}, "so does the board that had it")
    # A project cannot hold the others back with it: its board falls silent, or the User says what is left.
    host["one"].refused = {CREDITS: {"at": host.now, "until": host.now + 9 * DAY}}
    host.settle()
    host.now += DAY - 60
    check(host.settle("two")["two"]["answer"]["refused"] != {})
    host.now += 120
    check(host.settle("two")["two"]["answer"]["refused"] == {}, "a day after it was last said")
    host["one"].refused = {CREDITS: {"at": host.now, "until": host.now + 9 * DAY}}
    host.settle()
    host.config["credits"]["default"].update(left=50.0, left_at=host.now + 1)
    host.now += 2
    check(host.settle()["two"]["answer"]["refused"] == {}, "the User's word is newer")
    host["one"].refused = {FREE: {"at": host.now, "until": host.now + 60}}
    check(host.settle()["two"]["answer"]["refused"] == {FREE: {"until": host.now + 60, "project": "one"}})
    host.now += 61
    check(host.settle()["two"]["answer"]["refused"] == {}, "and its end ends it")
    # Nor for longer than until the allowance begins anew, whatever end its board gives.
    host["one"].refused = {FREE: {"at": host.now, "until": 9e10}, CREDITS: {"at": host.now, "until": 9e10}}
    midnight, january = at(2026, 12, 26), at(2027, 1, 1)
    ends = {name: one["until"] for name, one in host.settle()["two"]["answer"]["refused"].items()}
    check(ends == {FREE: midnight, CREDITS: january}, ends)
    host.now = midnight + 1
    check(set(host.settle()["two"]["answer"]["refused"]) == {CREDITS}, "a new day's requests")
    host.config["credits"].clear()
    check(host.settle()["two"]["answer"]["refused"][CREDITS]["until"] == january, "with no reset day set, the first of the month")
    host.now = january + 1
    check(host.settle()["two"]["answer"]["refused"] == {}, "a new month's credits")


def what_a_board_may_say(folder: Path) -> None:
    check(store.clean_report(None, now=NOW) is None and store.clean_report({"available": False}, now=NOW) is None, "an older board")
    bad = {"available": True, "read_seconds": float("nan"), "refused": {CREDITS: {"at": NOW + 999, "until": "x"}, FREE: 3},
           "reading": {"uses": ["everything", FREE], "proxies": -4, "spent": {"since": 0, "dollars": -5}, "answered": {FREE: NOW + 1e6},
                       "counter": {"limit": 1000, "remaining": 5000, "read_at": NOW + 30}},
           "asks": [{"id": "../../x", "allowance": FREE, "need": 1}, {"id": str(uuid.uuid4()), "allowance": "gold", "need": 1}, 7,
                    {"id": str(uuid.uuid4()), "allowance": FREE, "need": -1}, {"id": str(uuid.uuid4()), "allowance": FREE, "need": float("inf")},
                    {"id": str(uuid.uuid4()), "allowance": FREE, "need": 5, "used": -3, "asked_at": NOW + 1e6}]}
    said = store.clean_report(bad, now=NOW)
    check(said["uses"] == [FREE] and said["proxies"] == 0 and "spent" not in said and said["refused"] == {}, said)
    check(said["counter"] == {"limit": 1000.0, "remaining": 1000.0, "read_at": NOW} and said["answered"] == {FREE: NOW}, said)
    check([(one["need"], one["used"], one["asked_at"]) for one in said["asks"]] == [(5.0, 0.0, NOW)], said["asks"])
    host = Host(folder, "one", "two", amount=1e6)
    host.counted()
    for _ in range(store.MOST_OPEN + 5):
        host["one"].ask(1e8)
    answers = [one["answer"] for one in host.settle()["one"]["asks"].values()]
    check(answers.count("granted") == store.MOST_OPEN and answers.count("refused") == 5, "so many reservations and no more")
    check(host.held()["one"] == store.MOST_OPEN * store.MOST_NEED[CREDITS], "each no larger than a month")
    # One project's report never touches another's rows, even under the same id.
    ticket = host["two"].ask(3.0)
    host.settle()
    host["one"].asks = [{**host["two"].of(ticket), "ended": True}]
    host.settle()
    check(host.held() == {"two": 3.0}, host.held())
    # The User leaves a project out: it holds nothing, it counts for nothing, and it hears no more than that.
    host["one"].refused = {CREDITS: {"at": NOW, "until": NOW + DAY}}
    host["one"].ask(1e8)
    host.config["projects"]["one"] = {"off": True}
    found = host.settle()
    check(found["one"] == {"answer": {"off": True}, "asks": {}} and host.held() == {"two": 3.0} and found["two"]["answer"]["refused"] == {}, found)
    shown = json.dumps(found["two"]["answer"])
    check(ticket not in shown, "no ask is shown")
    # A record that was lost: tickets that run are counted again, whatever is left.
    host = Host(folder, "one")
    host.counted(one=100.0)
    host["one"].ask(30.0, started=True)
    host["one"].ask(30.0, answer="granted")
    host["one"].ask(30.0, answer="refused")
    host.settle()
    check(host.held() == {"one": 60.0} and host.left() == 0.0, host.held())


class Boards:
    """Stands for the connections of the service."""

    def __init__(self, *projects: str) -> None:
        self.projects = {name: Project(name) for name in projects}
        self.said: dict[str, dict[str, Any]] = {}
        self.asked: list[str] = []
        self.down: set[str] = set()

    def read(self, name: str) -> Any:
        self.asked.append(name)
        if name in self.down:
            raise OSError("refused")
        return self.projects[name].raw() if name in self.projects else None

    def post(self, name: str, body: dict[str, Any]) -> None:
        self.said[name] = body


def the_service(folder: Path) -> None:
    paths = setup.Paths(config_dir=folder / "etc", state_dir=folder / "state", registry_dir=folder / "projects", unit_dir=folder / "units",
                        owner_uid=os.getuid(), anchor=folder)
    for place in (paths.registry_dir, paths.unit_dir):
        place.mkdir()
    for name in ("one", "two", "old"):
        (paths.registry_dir / f"{name}.json").write_text("{}")
    boards, clock, logged, printed = Boards("one", "two"), [NOW], [], []
    boards.projects["two"].reading = {"uses": []}
    running = service.Service(paths, reader=boards.read, poster=boards.post, clock=lambda: clock[0], log=lambda **f: logged.append(f))

    def command(*argv: str, uid: int = 0) -> int:
        printed.clear()
        with mock.patch.object(service.os, "geteuid", lambda: uid):
            return service.main(list(argv), paths=paths, out=printed.append, clock=lambda: clock[0])

    check(command("status") == 0 and "has not run here" in printed[0], printed)
    check(running.pass_once() == {"one": "ok", "two": "ok", "old": "predates"}, "an older board is passed over")
    check(boards.said["one"]["answer"]["allowances"][1]["left"] is None and "old" not in boards.said, boards.said)
    boards.asked.clear()
    clock[0] += service.BUSY_SECONDS
    running.pass_once()
    check(boards.asked == ["one"], "a board that uses one is asked every few seconds, the others now and then")
    boards.down.add("one")
    clock[0] += service.BUSY_SECONDS
    check(running.pass_once() == {"one": "failed"} and logged[-1]["event"] == "board_failed", logged)
    boards.down.clear()
    # The User's settings: shown first, written only by root, read by the next pass.
    check(command("set-credits", "--amount", "100", "--reset-day", "1") == 0 and not paths.config.exists() and "preview" in printed[-1], printed)
    check(command("set-credits", "--amount", "100", "--reset-day", "1", "--apply", uid=1000) == 1 and not paths.config.exists(), printed)
    check(command("set-credits", "--amount", "100", "--reset-day", "32", "--apply") == 1 and command("project", "two", "--apply") == 1, printed)
    check(command("project", "two", "--account", "gold=x", "--apply") == 1 and not paths.config.exists(), printed)
    check(command("set-credits", "--amount", "100", "--reset-day", "1", "--left", "42.5", "--apply") == 0, printed)
    check(command("project", "two", "--take-part", "no", "--apply") == 0, printed)
    written = json.loads(paths.config.read_text())
    check(written["credits"] == {"default": {"amount": 100.0, "reset_day": 1, "left": 42.5, "left_at": clock[0]}}
          and written["projects"] == {"two": {"off": True}} and paths.config.stat().st_mode & 0o777 == 0o644, written)
    running.pass_once(everyone=True)
    check(boards.said["two"] == {"answer": {"off": True}, "asks": {}} and boards.said["one"]["answer"]["since"] == {CREDITS: clock[0]}, boards.said)
    boards.projects["one"].spent(2.5, clock[0])
    ticket = boards.projects["one"].ask(10.0)
    running.pass_once(everyone=True)
    check(boards.said["one"]["asks"][ticket]["answer"] == "granted", boards.said["one"])
    check(command("status") == 0 and "  API credits: left: $40.00 of $100.00, more from 2027-01-01 00:00 UTC; reserved: $10.00 (one $10.00); used by one" in printed, printed)
    check("  one reports $2.50 of API credits spent" in printed, printed)
    check("  two is left out: its tickets start without asking" in printed and command("status", uid=1000) == 1, printed)
    check(service.record_path(paths).stat().st_mode & 0o777 == 0o600 and paths.state_dir.stat().st_mode & 0o777 == 0o700, "root's alone")
    # A damaged record, or a configuration somebody broke, is told to every board; nothing is granted or thrown away.
    running.ledger.close()
    running.ledger = None
    service.record_path(paths).write_bytes(b"not a database, " * 400)
    boards.projects["one"].ask(1.0)
    running.pass_once(everyone=True)
    check(set(boards.said["one"]["answer"]) == {"problem"} and boards.said["one"]["asks"] == {} and logged[-1]["event"] == "record_unusable", boards.said["one"])
    check(command("new-record") == 0 and service.record_path(paths).read_bytes().startswith(b"not a"), "a preview")
    check(command("new-record", "--apply") == 0 and not service.record_path(paths).exists() and len(list(paths.state_dir.glob("record.sqlite3.2026*"))) == 1, printed)
    boards.projects["one"].of(ticket)["answer"] = "granted"
    running.pass_once(everyone=True)
    check(boards.said["one"]["answer"]["allowances"][1]["reserved"] == {"one": 11.0} and logged[-1]["event"] == "record_usable", boards.said["one"])
    for text in ("{", '{"schema": "x"}', '{"schema": "%s", "credits": {"default": {"amount": "lots", "reset_day": 1}}}' % service.SCHEMA):
        paths.config.write_text(text)
        running.pass_once(everyone=True)
        check("problem" in boards.said["one"]["answer"] and command("status") == 1, text)
    paths.config.write_text(json.dumps(written))
    paths.config.chmod(0o666)
    running.pass_once(everyone=True)
    check("writable by nobody else" in boards.said["one"]["answer"].get("problem", ""), "one that others may write is not believed")
    # The unit.
    ran: list[list[str]] = []
    runner = lambda argv, **_k: ran.append(argv) or mock.Mock(returncode=0, stderr="")  # noqa: E731
    check(service.install(paths, apply=False, out=printed.append, runner=runner) == 0 and not ran and not list(paths.unit_dir.iterdir()), "a preview")
    with mock.patch.object(service.os, "geteuid", lambda: 0):
        for step in (["systemctl", "enable", "--now", service.UNIT], ["systemctl", "try-restart", service.UNIT]):
            ran.clear()
            check(service.install(paths, apply=True, out=printed.append, runner=runner) == 0 and ran == [["systemctl", "daemon-reload"], step], ran)
    unit = (paths.unit_dir / service.UNIT).read_text()
    check(all(line in unit for line in ("ProtectSystem=strict", "ProtectHome=yes", "StateDirectory=switchyard/shared-allowances", "StateDirectoryMode=0700")), unit)


def requests_a_minute(folder: Path) -> None:
    """The proxy in a Hermes pane sends no more in a minute than its part, and stops waiting when Hermes gives up."""
    record = folder / "main.openrouter.json"
    proxy = openrouter_proxy.OpenRouterProxy(key="k", owner_pid=1, owner_start=1, model="qwen/qwen3-coder:free", record_path=record)
    clock, slept, there = [1000.0], [], [True]

    def sleep(_handler: object, seconds: float) -> bool:
        slept.append(round(seconds, 2))
        clock[0] += seconds
        return there[0]

    def share(value: object, age: float = 0.0) -> None:
        (folder / openrouter_free.PACE_FILE).write_text(json.dumps({"at": NOW - age, "a_minute": value}))

    with mock.patch.object(openrouter_proxy, "time", mock.Mock(monotonic=lambda: clock[0], time=lambda: NOW)), \
            mock.patch.object(openrouter_proxy.OpenRouterProxy, "_sleep", staticmethod(sleep)):
        check(all(proxy._take_turn(None) for _ in range(30)) and slept == [], "nobody shares them out: as before")
        clock[0] += 60
        share(3)
        for _ in range(3):
            check(proxy._take_turn(None) and slept == [], slept)
            clock[0] += 10
        check(proxy._take_turn(None) and slept == [30.0], ("until the first of the three is a minute old", slept))
        check(proxy._take_turn(None) and slept == [30.0, 10.0], ("and then the second", slept))
        there[0] = False
        check(not proxy._take_turn(None) and len(proxy._starts) == 3, "a request Hermes gave up is not sent or counted")
        slept.clear()
        for value, age in ((0, 0.0), ("x", 0.0), (3, 301.0), (3, -5.0)):
            share(value, age)
            check(proxy._take_turn(None) and slept == [], (value, age))


def quiet_board_first_ask(folder: Path) -> None:
    """SYRD-1165: a board that said it uses nothing, then makes an ask, gets its answer inside ANSWER_SECONDS."""
    paths = setup.Paths(config_dir=folder / "q_etc", state_dir=folder / "q_state", registry_dir=folder / "q_projects",
                        unit_dir=folder / "q_units", owner_uid=os.getuid(), anchor=folder)
    paths.registry_dir.mkdir()
    (paths.registry_dir / "east.json").write_text("{}")
    boards, clock = Boards("east"), [NOW]
    boards.projects["east"].reading = {"uses": []}
    running = service.Service(paths, reader=boards.read, poster=boards.post, clock=lambda: clock[0], log=lambda **_: None)
    check(running.pass_once() == {"east": "ok"})
    clock[0] += 1.0
    asked_at = clock[0]
    boards.projects["east"].reading = {"uses": [CREDITS]}
    ask = boards.projects["east"].ask(10.0, at=asked_at)
    answered_at: float | None = None
    while clock[0] - asked_at < shared_allowance.ANSWER_SECONDS:
        clock[0] += 1.0
        running.pass_once()
        if ask in boards.said.get("east", {}).get("asks", {}):
            answered_at = clock[0]
            break
    check(answered_at is not None and answered_at - asked_at < shared_allowance.ANSWER_SECONDS,
          f"answer did not arrive inside {shared_allowance.ANSWER_SECONDS}s (answered_at={answered_at})")
    check(boards.said["east"]["asks"][ask]["answer"] == "granted", boards.said["east"])
    boards.asked.clear()
    clock[0] += service.BUSY_SECONDS
    running.pass_once()
    check(boards.asked == ["east"], "once it uses a shared allowance, it is polled at BUSY_SECONDS")


def a_failed_board_waits(folder: Path) -> None:
    """SYRD-1165: a board that did not answer, or did not take its answer, is not asked as often as a quiet one: one that hangs holds
    up everybody. The boards beside it keep their own times."""
    paths = setup.Paths(config_dir=folder / "f_etc", state_dir=folder / "f_state", registry_dir=folder / "f_projects",
                        unit_dir=folder / "f_units", owner_uid=os.getuid(), anchor=folder)
    paths.registry_dir.mkdir()
    for name in ("busy", "deaf", "down", "old", "quiet"):
        (paths.registry_dir / f"{name}.json").write_text("{}")
    boards, clock = Boards("busy", "deaf", "down", "quiet"), [NOW]
    boards.projects["quiet"].reading = {"uses": []}
    boards.down.add("down")

    def post(name: str, body: dict[str, Any]) -> None:
        if name == "deaf":
            raise OSError("timed out")
        boards.post(name, body)

    running = service.Service(paths, reader=boards.read, poster=post, clock=lambda: clock[0], log=lambda **_: None)
    check(running.pass_once() == {"busy": "ok", "deaf": "failed", "down": "failed", "old": "predates", "quiet": "ok"})
    for after, due in ((service.BUSY_SECONDS, ["busy"]), (service.QUIET_SECONDS, ["busy", "quiet"]),
                       (service.RETRY_SECONDS - 1, ["busy", "quiet"]), (service.RETRY_SECONDS, ["deaf", "down", "old"])):
        boards.asked.clear()
        clock[0] = NOW + after
        running.pass_once()
        check(boards.asked == due, (after, boards.asked))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1104s-") as raw:
        folder = Path(raw)
        for part in (the_last_part, used_and_given_back, gone, credits_left, requests_left, refusals, what_a_board_may_say, the_service, quiet_board_first_ask, a_failed_board_waits, requests_a_minute):
            part(folder)
    print(f"shared_allowances_store_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
